"""Prepare RNNoise training and validation audio for the 8 kHz and 48 kHz models."""

import argparse
import csv
import hashlib
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import requests
import soundfile as sf
import soxr
import tomllib
from filelock import FileLock
from requests.adapters import HTTPAdapter
from scipy.io import wavfile
from tqdm import tqdm
from urllib3.util.retry import Retry

LIST_ROOT = Path("data")
DATA = Path(__file__).resolve().parent / LIST_ROOT
SAMPLE_RATE = 48_000
CLIP_SAMPLES = 10 * SAMPLE_RATE
VALIDATION_PAIRS = 24
SNR_DB = (0, 5, 10, 15)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download(session: requests.Session, url: str, cache: Path) -> Path:
    path = cache / Path(urlsplit(url).path).name
    checksum = path.with_suffix(path.suffix + ".sha256")
    if checksum.is_file() and path.is_file() and sha256(path) == checksum.read_text().strip():
        return path

    partial = path.with_suffix(path.suffix + ".part")
    validator = path.with_suffix(path.suffix + ".if-range")
    offset = partial.stat().st_size if partial.exists() and validator.exists() else 0
    headers = {"Accept-Encoding": "identity"}
    if offset:
        headers.update({"Range": f"bytes={offset}-", "If-Range": validator.read_text()})
    with session.get(url, headers=headers, stream=True, timeout=(15, 120)) as response:
        if offset and response.status_code == 416:
            validator.unlink()
            response.close()
            return download(session, url, cache)
        response.raise_for_status()
        if response.status_code == 206:
            bounds, _, size = response.headers.get("Content-Range", "").partition("/")
            total = int(size)
            if not offset or bounds != f"bytes {offset}-{total - 1}":
                raise ValueError(f"{url}: unexpected byte range {bounds}")
        elif response.status_code == 200:
            offset = 0
            length = response.headers.get("Content-Length")
            total = int(length) if length is not None else None
        else:
            raise ValueError(f"{url}: unexpected HTTP status {response.status_code}")
        tag = response.headers.get("ETag", "")
        if not tag or tag.startswith("W/"):
            tag = response.headers.get("Last-Modified", "")
        with partial.open("ab" if offset else "wb") as stream:
            if tag:
                validator.write_text(tag)
            else:
                validator.unlink(missing_ok=True)
            with tqdm(
                total=total, initial=offset, desc=path.name, unit="B", unit_scale=True
            ) as bar:
                for block in response.raw.stream(1024 * 1024, decode_content=False):
                    stream.write(block)
                    bar.update(len(block))
    received = partial.stat().st_size
    if not received or (total is not None and received != total):
        raise ValueError(f"{url}: incomplete download ({received} bytes)")
    digest = sha256(partial)
    partial.replace(path)
    checksum.write_text(digest + "\n")
    validator.unlink(missing_ok=True)
    return path


def split_pcm(source: Path, directory: Path, validation_limit: int):
    samples, extra = divmod(source.stat().st_size, 2)
    full_clips = samples // CLIP_SAMPLES
    if extra or full_clips < 2:
        raise ValueError(f"{source}: expected at least two full clips of 16-bit PCM")
    buckets = min(validation_limit, full_clips // 2)
    last_held_out = -1
    training, validation = [], []
    with source.open("rb") as stream:
        for index, block in enumerate(iter(lambda: stream.read(2 * CLIP_SAMPLES), b"")):
            audio = np.frombuffer(block, dtype="<i2")
            if not audio.any():
                continue
            bucket = index * buckets // full_clips
            if index < full_clips and bucket != last_held_out:
                validation.append(audio)
                last_held_out = bucket
                continue
            path = directory / f"{source.stem}-{index:06d}.wav"
            sf.write(path, audio, SAMPLE_RATE, subtype="PCM_16")
            training.append(path)
    if not training or not validation:
        raise ValueError(f"{source}: insufficient non-silent audio for training and validation")
    return training, validation


def prepare_rirs(source: Path, directory: Path):
    paths = []
    with tarfile.open(source, "r|gz") as archive:
        for member in archive:
            if not member.isfile() or not member.name.endswith(".f32"):
                continue
            with archive.extractfile(member) as stream:
                audio = np.frombuffer(stream.read(), dtype="<f4")
            if not np.isfinite(audio).all() or not audio.any():
                raise ValueError(f"{member.name}: invalid impulse response")
            path = directory / f"rir-{len(paths):05d}.wav"
            wavfile.write(path, SAMPLE_RATE, audio)
            paths.append(path)
    if not paths:
        raise ValueError(f"{source}: no .f32 impulse responses found")
    return paths


def mix_at_snr(clean, noise, snr_db):
    clean = clean.astype(np.float64) / 32768
    noise = noise.astype(np.float64) / 32768
    noisy = clean + noise * (np.linalg.norm(clean) / np.linalg.norm(noise) * 10 ** (-snr_db / 20))
    gain = min(1.0, 0.99 / max(np.abs(noisy).max(), np.abs(clean).max()))
    return noisy * gain, clean * gain


def prepare_validation(out, speech, background, foreground):
    fast8_clean = out / "validation/clean_8k"
    fast8_clean.mkdir()
    with (out / "lists/validation.tsv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(("noisy_path", "clean_path", "group"))
        for index, clean in enumerate(speech):
            noises = (background, foreground)[index % 2]
            noise = noises[(index // 2) % len(noises)]
            snr_db = SNR_DB[(index // 2) % len(SNR_DB)]
            noisy, reference = mix_at_snr(clean, noise, snr_db)
            name = f"rnnoise-{index:03d}.wav"
            clean_path = Path("validation/clean") / name
            noisy_path = Path("validation/noisy") / name
            sf.write(out / clean_path, reference, SAMPLE_RATE, subtype="PCM_16")
            sf.write(out / noisy_path, noisy, SAMPLE_RATE, subtype="PCM_16")
            # Use the same PCM16 reference and resampler as the validation loader.
            clean_pcm, _ = sf.read(out / clean_path, dtype="float32")
            clean_8k = soxr.resample(clean_pcm, SAMPLE_RATE, 8000, quality="HQ")
            wavfile.write(fast8_clean / name, 8000, clean_8k)
            writer.writerow(
                (
                    (LIST_ROOT / noisy_path).as_posix(),
                    (LIST_ROOT / clean_path).as_posix(),
                    "rnnoise",
                )
            )


def prepare(sources, out):
    for directory in ("clean", "noise", "rir", "lists", "validation/clean", "validation/noisy"):
        (out / directory).mkdir(parents=True)
    speech, held_speech = split_pcm(sources["speech"], out / "clean", VALIDATION_PAIRS)
    background, held_background = split_pcm(
        sources["background"], out / "noise", VALIDATION_PAIRS // 2
    )
    foreground, held_foreground = split_pcm(
        sources["foreground"], out / "noise", VALIDATION_PAIRS // 2
    )
    rirs = prepare_rirs(sources["rir"], out / "rir")
    noise = background + foreground
    for key, files in (("clean", speech), ("noise", noise), ("rir", rirs)):
        lines = [(LIST_ROOT / file.relative_to(out)).as_posix() for file in files]
        (out / "lists" / f"{key}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    prepare_validation(out, held_speech, held_background, held_foreground)
    return len(speech), len(noise), len(rirs), len(held_speech)


def publish(out: Path) -> None:
    marker = DATA / ".prepared"
    previous = set(marker.read_text(encoding="utf-8").splitlines()) if marker.is_file() else set()
    files = sorted(
        (p.relative_to(out) for p in out.rglob("*") if p.is_file()),
        key=lambda p: (p.parts[0] == "lists", p),
    )
    for file in files:
        dest = DATA / file
        if dest.resolve() != dest:
            raise SystemExit(f"Cannot install prepared data through a symlink: {dest}")
        if dest.exists() and file.as_posix() not in previous:
            if not dest.is_file() or sha256(dest) != sha256(out / file):
                raise SystemExit(f"A different file already exists at {dest}.")

    for file in files:
        dest = DATA / file
        dest.parent.mkdir(parents=True, exist_ok=True)
        (out / file).replace(dest)

    names = [file.as_posix() for file in files]
    folders = {file.parts[0] for file in files}
    for name in previous.difference(names):
        file = Path(name)
        if len(file.parts) > 1 and file.parts[0] in folders and ".." not in file.parts:
            dest = DATA / file
            if dest.resolve() == dest and dest.is_file():
                dest.unlink()
    (out / marker.name).write_text("".join(name + "\n" for name in names), encoding="utf-8")
    (out / marker.name).replace(marker)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, help="Use RNNoise files already downloaded here")
    args = parser.parse_args()
    with (DATA / "sources.toml").open("rb") as stream:
        urls = tomllib.load(stream)["sources"]
    with (
        FileLock(DATA / ".prepare.lock"),
        tempfile.TemporaryDirectory(dir=DATA, prefix=".prepare-") as work,
    ):
        if args.source_dir is None:
            cache = DATA / ".downloads" / "rnnoise"
            cache.mkdir(parents=True, exist_ok=True)
            retries = Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
            with requests.Session() as session:
                session.mount("https://", HTTPAdapter(max_retries=retries))
                sources = {key: download(session, url, cache) for key, url in urls.items()}
        else:
            sources = {
                key: args.source_dir / Path(urlsplit(url).path).name for key, url in urls.items()
            }
            legacy_background = args.source_dir / "background_noise.sw"
            if not sources["background"].is_file() and legacy_background.is_file():
                sources["background"] = legacy_background
        out = Path(work)
        speech, noise, rirs, pairs = prepare(sources, out)
        publish(out)
    print(
        f"Ready in {DATA}: {speech} speech clips, {noise} noise clips, {rirs} impulse responses, "
        f"{pairs} validation pairs."
    )


if __name__ == "__main__":
    main()
