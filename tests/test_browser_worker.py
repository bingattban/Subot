"""Offline contract for the separate optional Browser Run worker."""
import os
from pathlib import Path
import shutil
import subprocess
import unittest


class BrowserWorkerTests(unittest.TestCase):
    def test_offline_browser_contract(self):
        node = shutil.which("node")
        if not node and os.environ.get("GITHUB_ACTIONS") != "true":
            self.skipTest("Node.js not installed locally")
        self.assertIsNotNone(node, "Node.js required in CI")
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run([node, "--test", str(root / "cloudflare" / "browser" / "resolver.test.mjs")],
                                capture_output=True, text=True, timeout=45, cwd=root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_browser_disabled_and_separate_from_metadata_worker(self):
        root = Path(__file__).resolve().parents[1]
        config = (root / "cloudflare" / "browser" / "wrangler.toml").read_text()
        self.assertIn('SUBOT_BROWSER_ENABLED = "0"', config)
        self.assertIn('SUBOT_BROWSER_PAGES = "[]"', config)
        self.assertIn('binding = "BROWSER"', config)
        self.assertNotIn('SUBOT_BROWSER_TOKEN', config)
        from tools.publish_space import MANAGED
        self.assertFalse(any(path.startswith("cloudflare/") for path in MANAGED))


if __name__ == "__main__":
    unittest.main()
