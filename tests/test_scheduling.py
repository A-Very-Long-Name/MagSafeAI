"""Never run launchctl, ask for authorization, or access the installed service."""

import plistlib
import subprocess
import unittest
from unittest.mock import patch

from magai import privileged as p


class GuardProfiles(unittest.TestCase):
    def test_only_launch_priority_changes(self):
        base = plistlib.loads(p.manifest("Background"))
        standard = plistlib.loads(p.manifest())
        self.assertEqual(base.pop("ProcessType"), "Background")
        self.assertEqual(standard.pop("ProcessType"), "Standard")
        self.assertEqual(base, standard)
        self.assertEqual(base["ProgramArguments"], [str(p.BIN)])

    def test_known_profile_transitions_have_rollback_and_lint(self):
        for a, b in [("Standard", "Background"), ("Background", "Standard")]:
            script = p.schedule_script(a, b)
            subprocess.run(["/bin/sh", "-n"], input=script, text=True, check=True)
            self.assertIn("trap cleanup EXIT", script)
            self.assertIn("test ! -s " + str(p.LEASE), script)
            self.assertIn(p.digest(p.SOURCE), script)
            self.assertNotIn("sudoers", script)
            self.assertNotIn("/bin/ln", script)
            self.assertNotIn("chmod 0777", script)

    def test_no_unknown_profile(self):
        for v in ["Adaptive", "Interactive", "standard", None, {}, "background; exit"]:
            with self.assertRaises(ValueError):
                p.manifest(v)

    def test_unrecognised_helper_untouched(self):
        with (
            patch.object(p, "safe_dirs"),
            patch.object(p, "guard_schedule", return_value=None),
            patch.object(p, "admin") as auth,
        ):
            with self.assertRaises(RuntimeError):
                p.set_guard_schedule("Standard")
            auth.assert_not_called()
