"""Tests for the helper scripts under tools/ that the release job runs."""

import importlib.util
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)  # run from tests/ too
SCRIPT = os.path.join(ROOT, "tools", "release-notes.py")

spec = importlib.util.spec_from_file_location("release_notes", SCRIPT)
release_notes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_notes)

LOG = """# Changelog

Newest version first.

## Unreleased

- not out yet

## 0.1.10

- ten

## 0.1.1

- one
- **two** with `## not a heading`
"""


class TestReleaseNotes(unittest.TestCase):
    def test_section_of_a_version(self):
        self.assertEqual(release_notes.section(LOG, "0.1.10"), "- ten")
        self.assertEqual(release_notes.section(LOG, "v0.1.1"), "- one\n- **two** with `## not a heading`")

    def test_a_version_is_not_matched_by_its_prefix(self):
        self.assertEqual(release_notes.section(LOG, "0.1"), "")
        self.assertEqual(release_notes.section(LOG, "0.1.100"), "")

    def test_unknown_version_fails(self):
        r = subprocess.run([sys.executable, SCRIPT, "v99.0.0"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")

    def test_the_current_version_has_notes_or_is_unreleased(self):
        """The release job stops without notes, so a version bump must come with its changelog section."""
        from boreas import __version__
        with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertTrue(release_notes.section(text, __version__), __version__)


class TestReviewedInstall(unittest.TestCase):
    def test_packaged_copy_is_refused_before_staging_or_live_changes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            commands = root / 'bin'
            commands.mkdir()
            log = root / 'calls'
            # Stop at the first side effect if the guard regresses; never run the live installer.
            for name in ('mktemp', 'sh', 'systemctl', 'rm', 'install', 'cp', 'python3', 'boreasctl'):
                command = commands / name
                command.write_text('#!/bin/sh\necho "${0##*/} $*" >> "$CALL_LOG"\nexit 97\n')
                command.chmod(0o755)
            (commands / 'id').write_text('#!/bin/sh\necho 0\n')
            (commands / 'id').chmod(0o755)
            mark = root / 'packaged'
            mark.write_text('aur\n')
            env = dict(os.environ, PATH=f"{commands}:{os.environ['PATH']}",
                       CALL_LOG=str(log), BOREAS_PACKAGED_MARK=str(mark))
            result = subprocess.run(['/bin/sh', os.path.join(ROOT, 'tools', 'install-reviewed.sh')],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('package manager', result.stderr)
            self.assertFalse(log.exists(), log.read_text() if log.exists() else '')
            self.assertEqual(mark.read_text(), 'aur\n')


class TestReleaseCompatibility(unittest.TestCase):
    def step_script(self, name):
        workflow = (Path(ROOT) / '.github/workflows/tests.yml').read_text()
        release = workflow.split('  release:\n', 1)[1]
        step = release.split('      - name: ' + name + '\n', 1)[1].split('      - ', 1)[0]
        return textwrap.dedent(step.split('        run: |\n', 1)[1])

    def check_release(self, existing_draft=False, fail_upload=False):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'tools').mkdir()
            (root / 'tools/release-notes.py').write_text(Path(SCRIPT).read_text())
            (root / 'CHANGELOG.md').write_text(LOG)
            generate = self.step_script('Create compatibility assets for old updaters')
            result = subprocess.run(['sh', '-e', '-c', generate], cwd=root,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            helper = root / 'dist/boreas-gpu-engine'
            digest = hashlib.sha256(helper.read_bytes()).hexdigest()
            self.assertEqual(helper.with_suffix('.sha256').read_text(),
                             f'{digest}  boreas-gpu-engine\n')
            result = subprocess.run([str(helper)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            self.assertEqual(result.stderr, 'The Boreas GPU helper was retired; eBPF GPU switching '
                             'now uses cardwire (https://github.com/OpenGamingCollective/cardwire).\n')
            commands = root / 'bin'
            commands.mkdir()
            gh = commands / 'gh'
            gh.write_text('''#!/bin/sh
set -eu
echo "$*" >> "$CALL_LOG"
[ "$1" = release ] || exit 90
case "$2" in
    view)
        [ -f "$RELEASE_STATE" ] || exit 1
        case "$*" in
            *'--json isDraft'*) echo true ;;
            *'--json body'*) echo '' ;;
        esac ;;
    create)
        case " $* " in *' --draft '*) ;; *) exit 91 ;; esac
        echo draft > "$RELEASE_STATE" ;;
    upload)
        [ "$(cat "$RELEASE_STATE")" = draft ] || exit 92
        [ -f "$4" ] && [ -f "$5" ] || exit 93
        [ "${FAIL_UPLOAD:-0}" = 0 ] || exit 94
        touch "$RELEASE_STATE.uploaded" ;;
    edit)
        if [ "$4" = --draft=false ]; then
            [ -f "$RELEASE_STATE.uploaded" ] || exit 95
            echo published > "$RELEASE_STATE"
        fi ;;
    *) exit 96 ;;
esac
''')
            gh.chmod(0o755)
            state = root / 'state'
            if existing_draft:
                state.write_text('draft\n')
            log = root / 'calls'
            env = dict(os.environ, PATH=f"{commands}:{os.environ['PATH']}",
                       CALL_LOG=str(log), RELEASE_STATE=str(state),
                       GITHUB_REF_NAME='v0.1.10', FAIL_UPLOAD=str(int(fail_upload)))
            publish = self.step_script('Attach compatibility assets and publish the GitHub Release')
            result = subprocess.run(['sh', '-e', '-c', publish], cwd=root, env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode == 0, not fail_upload, result.stderr)
            calls = log.read_text().splitlines()
            upload = next(i for i, call in enumerate(calls) if call.startswith('release upload '))
            creates = [i for i, call in enumerate(calls) if call.startswith('release create ')]
            self.assertEqual(len(creates), 0 if existing_draft else 1)
            if creates:
                self.assertLess(creates[0], upload)
            publishes = [i for i, call in enumerate(calls) if '--draft=false' in call]
            if fail_upload:
                self.assertEqual(publishes, [])
                self.assertEqual(state.read_text(), 'draft\n')
            else:
                self.assertEqual(len(publishes), 1)
                self.assertLess(upload, publishes[0])
                self.assertEqual(state.read_text(), 'published\n')
            self.assertEqual((root / 'notes.md').read_text(), '- ten\n')

    def test_new_release_is_drafted_uploaded_then_published(self):
        self.check_release()

    def test_existing_draft_is_uploaded_then_published(self):
        self.check_release(existing_draft=True)

    def test_failed_upload_leaves_the_release_as_a_draft(self):
        self.check_release(fail_upload=True)


if __name__ == "__main__":
    unittest.main()
