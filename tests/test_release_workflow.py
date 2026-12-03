import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class ReleaseWorkflowTests(unittest.TestCase):
    version = '1.2.3'
    revision = 'a' * 40
    old_revision = 'b' * 40
    tag_object = 'c' * 40

    def setUp(self):
        bash = shutil.which('bash')
        if bash is None:
            self.skipTest('Bash is required to exercise the release workflow shell')
        self.bash = bash
        source = (Path(__file__).resolve().parents[1] / '.github/workflows/release.yml').read_text(encoding='utf-8')
        step = source.split('      - name: Publish new version after every platform passed\n', 1)[1]
        body = step.split('        run: |\n', 1)[1]
        lines = []
        for line in body.splitlines():
            if line and not line.startswith('          '):
                break
            lines.append(line[10:])
        self.script = '\n'.join(lines)

    def run_publish(self, remote='', git_status=0, release_exists=False):
        with tempfile.TemporaryDirectory(prefix='release-shell-') as temporary:
            root = Path(temporary)
            binary = root / 'bin'
            binary.mkdir()
            stubs = {
                'git': (
                    '#!/bin/bash\n'
                    'printf "%s\\n" "$*" >> git-calls.log\n'
                    'printf "%s" "$FIXTURE_REMOTE_TAGS"\n'
                    'exit "$FIXTURE_GIT_STATUS"\n'),
                'gh': (
                    '#!/bin/bash\n'
                    'printf "%s\\n" "$1 $2" >> gh-calls.log\n'
                    'case "$1 $2" in\n'
                    '  "release view") exit "$FIXTURE_RELEASE_STATUS" ;;\n'
                    '  "release create") exit 0 ;;\n'
                    '  *) exit 99 ;;\n'
                    'esac\n'),
            }
            for name, content in stubs.items():
                path = binary / name
                path.write_text(content, encoding='utf-8', newline='\n')
                path.chmod(0o755)
            environment = os.environ.copy()
            environment.update(RELEASE_VERSION=self.version, GITHUB_SHA=self.revision,
                FIXTURE_REMOTE_TAGS=remote, FIXTURE_GIT_STATUS=str(git_status),
                FIXTURE_RELEASE_STATUS='0' if release_exists else '1')
            # Only the two local stubs are executable through PATH, so this
            # test cannot fall back to real remote queries or publication.
            result = subprocess.run([self.bash, '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c',
                'export PATH="$PWD/bin"\n' + self.script], cwd=root, env=environment,
                capture_output=True, text=True, timeout=10)
            calls = {}
            for name in stubs:
                path = root / (name + '-calls.log')
                calls[name] = path.read_text(encoding='utf-8').splitlines() if path.exists() else []
            return result, calls

    def remote(self, revision, *, annotated=False):
        reference = 'refs/tags/v' + self.version
        if annotated:
            return f'{self.tag_object}\t{reference}\n{revision}\t{reference}^{{}}\n'
        return f'{revision}\t{reference}\n'

    def test_absent_tag_can_be_created_at_the_current_revision(self):
        result, calls = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls['gh'], ['release view', 'release create'])
        self.assertEqual(calls['git'], [f'ls-remote --tags origin refs/tags/v{self.version} refs/tags/v{self.version}^{{}}'])
        self.assertIn('--target "$GITHUB_SHA"', self.script)

    def test_lightweight_and_annotated_tags_at_current_revision_can_publish(self):
        for annotated in (False, True):
            with self.subTest(annotated=annotated):
                result, calls = self.run_publish(self.remote(self.revision, annotated=annotated))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('release create', calls['gh'])

    def test_lightweight_and_annotated_tags_at_another_revision_stop_release(self):
        for annotated in (False, True):
            with self.subTest(annotated=annotated):
                result, calls = self.run_publish(self.remote(self.old_revision, annotated=annotated))
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('release create', calls['gh'])
                self.assertIn('different source revision', result.stdout)

    def test_failed_remote_query_stops_even_if_it_returned_partial_output(self):
        for output in ('', self.remote(self.revision)):
            with self.subTest(output=bool(output)):
                result, calls = self.run_publish(output, git_status=128)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('release create', calls['gh'])
                self.assertIn('Cannot verify', result.stdout)

    def test_unexpected_or_incomplete_remote_response_stops_release(self):
        for remote in (f'{self.revision}\trefs/heads/main\n',
                       f'{self.revision}\trefs/tags/v{self.version}^{{}}\n'):
            with self.subTest(remote=remote):
                result, calls = self.run_publish(remote)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('release create', calls['gh'])

    def test_existing_release_still_stops_before_tag_query(self):
        result, calls = self.run_publish(release_exists=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls['gh'], ['release view'])
        self.assertEqual(calls['git'], [])


if __name__ == '__main__':
    unittest.main()
