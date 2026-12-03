import unittest

from scripts.verify_release import verify_runtime_modules


class RuntimeModuleTests(unittest.TestCase):
    def test_build_toolchain_and_package_hooks_are_rejected(self):
        for module in ("PyInstaller", "PyInstaller.utils.hooks", "setuptools", "setuptools._distutils",
                       "webview.__pyinstaller", "webview.__pyinstaller.hook-webview"):
            with self.subTest(module=module), self.assertRaisesRegex(RuntimeError, "仅用于构建"):
                verify_runtime_modules({"cliproxy_config": (), module: ()})

    def test_runtime_backends_and_similarly_named_modules_are_allowed(self):
        verify_runtime_modules({name: () for name in (
            "cliproxy_config", "cryptography", "webview", "webview.platforms.cocoa",
            "webview.platforms.edgechromium", "tkinterdnd2", "setuptools_scm", "PyInstallerRuntime")})


if __name__ == "__main__":
    unittest.main()
