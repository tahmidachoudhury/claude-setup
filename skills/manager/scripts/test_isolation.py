"""Guards for the test suite itself: every script test loads fixtures before any script
module and bases its classes on fixtures.TestCase, and fixtures refuses to run after a
script module was loaded with the live paths."""
import ast
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import fixtures

HERE = os.path.dirname(os.path.abspath(__file__))
PRODUCT = {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(HERE, "*.py"))} \
    - {"fixtures"} - {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(HERE, "test*.py"))}


def imported(node):
    if isinstance(node, ast.Import):
        return [a.name.split(".")[0] for a in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module.split(".")[0]]
    return []


class SuiteRules(fixtures.TestCase):
    def modules(self):
        for path in sorted(glob.glob(os.path.join(HERE, "test*.py"))):
            with open(path) as f:
                yield os.path.basename(path), ast.parse(f.read())

    def test_fixtures_is_imported_before_any_script_module(self):
        self.assertIn("board", PRODUCT)
        for name, tree in self.modules():
            seen_fixtures = False
            for node in tree.body:
                for mod in imported(node):
                    if mod == "fixtures":
                        seen_fixtures = True
                    elif mod in PRODUCT:
                        self.assertTrue(seen_fixtures, f"{name} imports {mod} before fixtures")
            self.assertTrue(seen_fixtures, f"{name} never imports fixtures")

    def test_every_test_class_is_based_on_fixtures_testcase(self):
        for name, tree in self.modules():
            local = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                bases = [ast.unparse(b) for b in node.bases]
                if any("TestCase" in b for b in bases):
                    self.assertTrue(all(b == "fixtures.TestCase" or b in local for b in bases),
                                    f"{name}: {node.name}({', '.join(bases)})")


class LoudFailure(fixtures.TestCase):
    def test_fixtures_refuses_a_script_module_loaded_first(self):
        home = tempfile.mkdtemp(dir=os.path.dirname(fixtures.ROOT))
        self.addCleanup(shutil.rmtree, home, True)
        env = {**os.environ, "HOME": home}
        r = subprocess.run([sys.executable, "-c", "import board, fixtures"], cwd=HERE, env=env,
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("imported before fixtures", r.stderr)
        self.assertIn("board.BOARD_URL_FILE", r.stderr)

    def test_paths_are_inside_the_scratch_folder(self):
        import board
        import cmuxlib
        for path in (board.BOARD_URL_FILE, board.CARDED, cmuxlib.CONFIG):
            self.assertTrue(path.startswith(fixtures.ROOT + os.sep), path)


if __name__ == "__main__":
    unittest.main()
