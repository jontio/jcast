"""Runs the extension's own logic tests (tests/js) so one command covers everything."""
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
from harness import ROOT  # noqa: E402


def find_deno():
    own = os.path.expanduser("~/.local/share/jcast/bin/deno")
    return own if os.access(own, os.X_OK) else shutil.which("deno")


class ExtensionLogic(unittest.TestCase):
    @unittest.skipUnless(find_deno(), "needs Deno (jcast setup installs it)")
    def test_sync_logic(self):
        out = subprocess.run([find_deno(), "test", "--no-lock", os.path.join(ROOT, "tests", "js")], capture_output=True,
                             text=True, timeout=180, env=dict(os.environ, NO_COLOR="1"))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertRegex(out.stdout, r"ok \| \d+ passed \| 0 failed")

    def test_manifest_lists_only_files_that_exist(self):
        import json
        ext = os.path.join(ROOT, "extension")
        with open(os.path.join(ext, "manifest.json")) as f:
            m = json.load(f)
        files = list(m["background"]["scripts"]) + [m["browser_action"]["default_popup"], m["options_ui"]["page"]]
        files += list(m["icons"].values()) + [m["browser_action"]["default_icon"]]
        for script in m["content_scripts"]:
            files += script["js"]
        for name in files:
            self.assertTrue(os.path.isfile(os.path.join(ext, name)), name)
        self.assertEqual(m["permissions"], ["storage"], "the extension asks for nothing beyond its own storage")


if __name__ == "__main__":
    unittest.main()
