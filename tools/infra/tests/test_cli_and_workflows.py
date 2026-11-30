import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from infra import cli, workflows


class CliTest(unittest.TestCase):
    def test_metadata_action_prints_value(self):
        output = io.StringIO()
        with mock.patch.object(cli, "container_image_digest", return_value="digest"), \
             mock.patch("sys.stdout", output):
            cli.ci_main(["image-key", "native"])
        self.assertEqual(output.getvalue(), "digest\n")

    def test_wheel_cache_shares_sources_and_isolates_compiler_outputs(self):
        def keys(target):
            output = io.StringIO()
            with mock.patch("sys.stdout", output):
                cli.ci_main(["cache-key", target])
            return dict(line.split("=", 1) for line in output.getvalue().splitlines())

        wheel_scopes = set()
        for system, arch, preset in (
            ("Linux", "x86_64", "python-release-onnx"),
            ("Darwin", "arm64", "macos-arm64-release-onnx"),
            ("Darwin", "x86_64", "macos-x86_64-release-onnx"),
            ("Windows", "AMD64", "windows-x64-release-onnx"),
        ):
            with self.subTest(preset=preset), \
                 mock.patch("platform.system", return_value=system), \
                 mock.patch("platform.machine", return_value=arch):
                native, wheels = keys(preset), keys("python-wheels")
                self.assertEqual(native["source_cache_key"], wheels["source_cache_key"])
                wheel_scopes.add(wheels["compiler_cache_restore_key"])
                for producer, consumer in ((native, wheels), (wheels, native)):
                    self.assertFalse(producer["compiler_cache_key_prefix"].startswith(
                        consumer["compiler_cache_restore_key"]))
        self.assertEqual(len(wheel_scopes), 4)

    def test_restore_requires_archive(self):
        with self.assertRaises(SystemExit):
            cli.ci_main(["restore-deps", "native-release-onnx"])

    def test_platform_action_dispatches(self):
        with mock.patch.object(cli, "android_workflow") as android:
            cli.build_main(["android", "--host"])
        android.assert_called_once_with("build", True)

    def test_invalid_platform_action_fails_without_dispatch(self):
        with mock.patch.object(cli, "android_workflow") as android, self.assertRaises(SystemExit):
            cli.package_main(["android"])
        android.assert_not_called()


class WorkflowsTest(unittest.TestCase):
    def test_container_cmake_build_uses_expected_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(workflows, "ROOT", root), \
                 mock.patch.object(workflows, "find_prebuilt_dependency", return_value=None), \
                 mock.patch.object(workflows, "compiler_cache_environment", return_value={}), \
                 mock.patch.object(workflows, "print_compiler_cache_stats"), \
                 mock.patch.object(workflows, "run") as run:
                workflows.cmake_workflow("build", "native-release-onnx", False)
        configure = run.call_args_list[0]
        build = run.call_args_list[1]
        self.assertEqual(configure.args[0][:3], ["cmake", "--preset", "native-release-onnx"])
        self.assertIn("-DCMAKE_AR=/usr/bin/llvm-ar", configure.args[0])
        self.assertEqual(configure.kwargs["container_stage"], "native")
        self.assertEqual(build.args[0][:2], ["cmake", "--build"])

    def test_container_install_verifies_external_consumer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_dir = (root / "out" / "build" / "container-clang-llvm-tools" /
                         "native-release-onnx")
            build_dir.mkdir(parents=True)
            with mock.patch.object(workflows, "ROOT", root), \
                 mock.patch.object(workflows, "find_prebuilt_dependency", return_value=None), \
                 mock.patch.object(workflows, "compiler_cache_environment", return_value={}), \
                 mock.patch.object(workflows, "write_artifact_checksums"), \
                 mock.patch.object(workflows, "run") as run:
                workflows.cmake_workflow("install", "native-release-onnx", False)

        self.assertEqual(run.call_count, 4)
        self.assertEqual(run.call_args_list[0].args[0][:2], ["cmake", "--install"])
        self.assertEqual(run.call_args_list[1].args[0][0:2], ["cmake", "-S"])
        self.assertEqual(run.call_args_list[2].args[0][0:2], ["cmake", "--build"])
        self.assertIn("LD_LIBRARY_PATH", run.call_args_list[3].kwargs["environment"])

    def test_native_package_keeps_only_the_final_archive(self):
        for preset in ("native-release-onnx", "native-release-tflite"):
            with self.subTest(preset=preset), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "out/build" / preset).mkdir(parents=True)
                package_dir = root / "out/artifacts" / preset
                package_dir.mkdir(parents=True)
                (package_dir / "stale-file").touch()

                def create_package(command, **_kwargs):
                    output_dir = Path(command[command.index("-B") + 1])
                    (output_dir / "_CPack_Packages").mkdir(parents=True)
                    (output_dir / "giga-edge-enhance-0.0.1-Linux.tar.gz").touch()

                with mock.patch.object(workflows, "ROOT", root), \
                     mock.patch.object(workflows, "compiler_cache_environment", return_value={}), \
                     mock.patch.object(workflows, "run", side_effect=create_package):
                    workflows.cmake_workflow("package", preset, True)

                self.assertEqual(
                    [path.name for path in package_dir.iterdir()],
                    ["giga-edge-enhance-0.0.1-Linux.tar.gz"])
                self.assertFalse((root / "out/build/package" / preset).exists())

    def test_macos_x86_install_verifies_matching_consumer_architecture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_dir = root / "out" / "build" / "macos-x86_64-release-onnx"
            build_dir.mkdir(parents=True)
            with mock.patch.object(workflows, "ROOT", root), \
                 mock.patch.object(workflows, "find_prebuilt_dependency", return_value=None), \
                 mock.patch.object(workflows, "compiler_cache_environment", return_value={}), \
                 mock.patch.object(workflows, "write_artifact_checksums"), \
                 mock.patch.object(workflows.platform, "system", return_value="Darwin"), \
                 mock.patch.object(workflows, "run") as run:
                workflows.cmake_workflow("install", "macos-x86_64-release-onnx", True)

        self.assertIn("-DCMAKE_OSX_ARCHITECTURES=x86_64", run.call_args_list[1].args[0])
        self.assertIn("DYLD_LIBRARY_PATH", run.call_args_list[3].kwargs["environment"])

    def test_windows_install_uses_visual_studio_consumer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_dir = root / "out" / "build" / "windows-x64-release-onnx"
            build_dir.mkdir(parents=True)
            with mock.patch.object(workflows, "ROOT", root), \
                 mock.patch.object(workflows, "find_prebuilt_dependency", return_value=None), \
                 mock.patch.object(workflows, "compiler_cache_environment", return_value={}), \
                 mock.patch.object(workflows, "write_artifact_checksums"), \
                 mock.patch.object(workflows.os, "name", "nt"), \
                 mock.patch.object(workflows, "run") as run:
                workflows.cmake_workflow("install", "windows-x64-release-onnx", True)

        self.assertIn("Visual Studio 17 2022", run.call_args_list[1].args[0])
        self.assertEqual(run.call_args_list[2].args[0][-2:], ["--config", "Release"])
        self.assertTrue(run.call_args_list[3].args[0][0].endswith("/Release/enhance_package_consumer.exe"))

    def test_android_workflow_sets_dependency_root(self):
        with mock.patch.object(workflows, "compiler_cache_environment", return_value={}), \
             mock.patch.object(workflows, "run") as run:
            workflows.android_workflow("test", False)
        self.assertEqual(run.call_args.args[0], ["android/scripts/test-all.sh"])
        self.assertEqual(run.call_args.kwargs["container_stage"], "android")
        self.assertEqual(
            run.call_args.kwargs["environment"]["GEE_PREBUILT_DEPENDENCIES_ROOT"],
            "/workspace/out/artifacts/dependencies")

    def test_web_package_uses_repository_artifact_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(workflows, "ROOT", root), \
                 mock.patch.object(workflows, "compiler_cache_environment", return_value={}), \
                 mock.patch.object(workflows, "run_web_node") as run_web_node:
                workflows.web_workflow("package", False)

        self.assertEqual(
            run_web_node.call_args.args[0][-2:],
            ["--pack-destination", "../out/artifacts/web"])
        self.assertEqual(run_web_node.call_args.kwargs["workdir"], root / "web")

    def test_prepare_android_target_dispatches_single_abi(self):
        with mock.patch.object(workflows, "prepare_android_tflite") as prepare:
            workflows.prepare_platform_dependencies(
                "android-release-tflite-x86_64", False)
        prepare.assert_called_once_with("x86_64", "Release", False)

    def test_web_package_destination_is_relative_to_root_web_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(workflows, "ROOT", root), \
                 mock.patch.object(workflows, "compiler_cache_environment", return_value={}), \
                 mock.patch.object(workflows, "run_web_node") as run_web_node:
                workflows.web_workflow("package", False)

        self.assertEqual(
            run_web_node.call_args.args[0][-2:],
            ["--pack-destination", "../out/artifacts/web"])
        self.assertEqual(run_web_node.call_args.kwargs["workdir"], root / "web")

    def test_container_playwright_runs_all_browsers_with_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            installed_sdk = (root / "web/apps/site/node_modules" /
                             "@gigaedge/enhance-web-sdk/package.json")
            installed_sdk.parent.mkdir(parents=True)
            installed_sdk.touch()
            with mock.patch.object(workflows, "ROOT", root), \
                 mock.patch.object(workflows, "run_web_node") as run_web_node:
                workflows.web_workflow("playwright", False)

        install_command = run_web_node.call_args_list[0].args[0]
        test_command = run_web_node.call_args_list[2].args[0]
        self.assertEqual(install_command[-3:], ["chromium", "firefox", "webkit"])
        self.assertEqual(test_command[:3], ["bash", "-c", 'pulseaudio --start --exit-idle-time=-1 && exec "$@"'])
        self.assertEqual(test_command[-3:], ["--project=chromium", "--project=firefox", "--project=webkit"])
        self.assertEqual(run_web_node.call_args_list[2].kwargs["container_stage"], "web")

    def test_container_playwright_honors_ci_browser_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            installed_sdk = (root / "web/apps/site/node_modules" /
                             "@gigaedge/enhance-web-sdk/package.json")
            installed_sdk.parent.mkdir(parents=True)
            installed_sdk.touch()
            with mock.patch.object(workflows, "ROOT", root), \
                 mock.patch.dict(workflows.os.environ, {
                     "CI": "true",
                     "GEE_PLAYWRIGHT_BROWSERS": "chromium",
                 }), \
                 mock.patch.object(workflows, "run_web_node") as run_web_node:
                workflows.web_workflow("playwright", False)

        self.assertEqual(run_web_node.call_args_list[0].args[0][-1:], ["chromium"])
        self.assertEqual(run_web_node.call_args_list[2].args[0][-1:], ["--project=chromium"])
        self.assertEqual(run_web_node.call_args_list[2].kwargs["environment"]["CI"], "true")


if __name__ == "__main__":
    unittest.main()
