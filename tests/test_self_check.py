from pathlib import Path
import tempfile
import unittest

from cliproxy_config.gui import App
from cliproxy_config.self_check import run_self_check
from cliproxy_config import VERSION


class RuntimeSelfCheckTests(unittest.TestCase):
    def test_native_credential_helper_and_migration_roundtrip(self):
        with tempfile.TemporaryDirectory() as temp:
            app = App(preferences_path=Path(temp) / 'preferences.json')
            app.withdraw()
            try:
                report = run_self_check(app)
            finally:
                app.destroy()
        self.assertEqual(report["version"], VERSION)
        for name in ("crypto", "migration", "credential_helper", "agents", "layout"):
            self.assertEqual(report[name], "ok")


if __name__ == "__main__":
    unittest.main()
