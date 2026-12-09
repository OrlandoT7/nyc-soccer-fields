"""The image copies every module the server imports: a file left out of the Dockerfile's COPY
works on a laptop and fails only on Railway (permits.py, 2026-12-09)."""
import os
import re
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")


class Dockerfile(unittest.TestCase):
    def test_every_top_level_module_is_copied(self):
        with open(os.path.join(ROOT, "Dockerfile")) as f:
            copied = set(re.findall(r"[\w.-]+\.py", " ".join(l for l in f if l.startswith("COPY"))))
        modules = {n for n in os.listdir(ROOT) if n.endswith(".py")}
        self.assertEqual(modules - copied, set())


if __name__ == "__main__":
    unittest.main()
