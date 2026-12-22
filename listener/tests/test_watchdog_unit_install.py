#!/usr/bin/env python3
"""install_unit_atomic in watchdog.sh: atomic unit replacement.

Candidate 38 follow-up (2026-12-22 discussion, fixed 2026-12-23):
a plain cp onto /etc/systemd/system/<unit> lets an external start
grab a partially written unit. The helper writes a temp file in the
destination directory and renames it over the destination, so the
destination is only ever the complete old or new unit.

watchdog.sh itself touches systemd/Slack/backfill, so the function is
extracted between its BEGIN/END markers and run in a temp dir.
"""
import os
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WATCHDOG = os.path.join(HERE, "..", "watchdog.sh")


def extract_function():
    with open(WATCHDOG, encoding="utf-8") as f:
        lines = f.read().splitlines()
    start = next(i for i, l in enumerate(lines)
                 if l.startswith("# BEGIN install_unit_atomic"))
    end = next(i for i, l in enumerate(lines)
               if l.startswith("# END install_unit_atomic"))
    return "\n".join(lines[start + 1:end]) + "\n"


class InstallUnitAtomicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = os.path.join(self.tmp.name, "src.service")
        self.dst = os.path.join(self.tmp.name, "dst.service")
        with open(self.src, "w", encoding="utf-8") as f:
            f.write("[Service]\nExecStart=/bin/true\n")
        os.chmod(self.src, 0o660)

    def run_helper(self, src, dst):
        script = extract_function() + 'install_unit_atomic "$1" "$2"\n'
        return subprocess.run(["bash", "-c", script, "bash", src, dst],
                              capture_output=True, text=True)

    def leftovers(self):
        return [n for n in os.listdir(self.tmp.name)
                if n not in ("src.service", "dst.service")]

    def test_replaces_existing_unit_and_keeps_source_mode(self):
        with open(self.dst, "w", encoding="utf-8") as f:
            f.write("old\n")
        proc = self.run_helper(self.src, self.dst)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(self.dst, encoding="utf-8") as f:
            self.assertIn("ExecStart=/bin/true", f.read())
        self.assertEqual(stat.S_IMODE(os.stat(self.dst).st_mode), 0o660)
        self.assertEqual(self.leftovers(), [])

    def test_creates_missing_unit(self):
        proc = self.run_helper(self.src, self.dst)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.exists(self.dst))
        self.assertEqual(self.leftovers(), [])

    def test_missing_source_leaves_destination_untouched(self):
        with open(self.dst, "w", encoding="utf-8") as f:
            f.write("old\n")
        proc = self.run_helper(os.path.join(self.tmp.name, "nope"), self.dst)
        self.assertNotEqual(proc.returncode, 0)
        with open(self.dst, encoding="utf-8") as f:
            self.assertEqual(f.read(), "old\n")
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
