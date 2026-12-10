"""Ownership parsing is pure: no launchctl, filesystem access or processes."""
from pathlib import Path
import plistlib
import tempfile
from types import SimpleNamespace
import unittest

from cliproxy_config.launchd_service import (ServiceIdentityError, check_definition, owned_job,
                                           service_identity)


class LaunchdServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.gettempdir()).absolute() / "fixture-launchd"
        self.path = self.root / "owned.plist"
        self.program = str(self.root / "python")
        self.script = self.root / "support/runtime.py"
        self.raw = plistlib.dumps({"Label": "local.codex.api", "ProgramArguments": [self.program, str(self.script)]})
        self.identity = service_identity(self.path, self.raw, label="local.codex.api", runtime_script=self.script, mode=0o600)
        self.body = ("path = " + str(self.path) + "\nprogram = " + self.program + "\narguments = {\n"
                     + self.program + "\n" + str(self.script) + "\n}\nstate = running\npid = 123\n")

    def result(self, body=None, *, code=0, error=b""):
        return SimpleNamespace(returncode=code, stdout=(self.body if body is None else body).encode(), stderr=error)

    def test_exact_identity_reports_running_and_waiting_without_exposing_values(self):
        job = owned_job(self.result(), self.identity)
        self.assertTrue(job.running)
        self.assertEqual(job.pid, 123)
        self.assertNotIn(self.program, repr(self.identity))
        self.assertFalse(owned_job(self.result(self.body.replace("state = running", "state = waiting")), self.identity).running)
        self.assertFalse(owned_job(self.result(self.body.replace("pid = 123", "pid = 0")), self.identity).running)

    def test_only_explicit_absence_is_accepted(self):
        for text in (b"Could not find service", b"Could not find specified service"):
            self.assertIsNone(owned_job(self.result("", code=1, error=text), self.identity))
            self.assertIsNone(owned_job(self.result("", code=1, error=text), None))
        for text in (b"permission denied", b"fixture-private-value", b""):
            with self.assertRaises(ServiceIdentityError) as caught:
                owned_job(self.result("", code=1, error=text), self.identity)
            self.assertNotIn("fixture-private-value", str(caught.exception))

    def test_foreign_missing_duplicate_or_extra_identity_fields_are_rejected(self):
        bodies = [self.body.replace("path = " + str(self.path), "path = fixture-foreign"),
                  self.body.replace("program = " + self.program, "program = fixture-foreign"),
                  self.body.replace(str(self.script), "fixture-foreign-runtime"),
                  self.body.replace("arguments = {", "other = {"),
                  self.body.replace("\n}\n", "\nfixture-extra-argument\n}\n"),
                  self.body + "program = " + self.program + "\n",
                  self.body + "path = " + str(self.path) + "\n"]
        for number, body in enumerate(bodies):
            with self.subTest(case=number), self.assertRaises(ServiceIdentityError):
                owned_job(self.result(body), self.identity)
        with self.assertRaises(ServiceIdentityError):
            owned_job(self.result(), None)

    def test_definition_label_arguments_and_cas_bytes_modes_are_strict(self):
        for value in ({"Label": "other", "ProgramArguments": [self.program, str(self.script)]},
                      {"Label": "local.codex.api", "ProgramArguments": [self.program, "other-runtime"]},
                      {"Label": "local.codex.api", "ProgramArguments": [self.program, str(self.script), "extra"]}):
            with self.assertRaises(ServiceIdentityError):
                service_identity(self.path, plistlib.dumps(value), label="local.codex.api", runtime_script=self.script)
        check_definition(self.identity, self.raw, 0o600)
        for raw, mode in ((self.raw + b" ", 0o600), (self.raw, 0o640)):
            with self.assertRaises(ServiceIdentityError):
                check_definition(self.identity, raw, mode)


if __name__ == "__main__":
    unittest.main()
