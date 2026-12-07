import subprocess
import sys
import unittest

from helpers import ROOT


class Bundle(unittest.TestCase):
    def test_the_backends_are_written_from_the_sources(self):
        check = subprocess.run([sys.executable, "-I", str(ROOT / "dev" / "bundle.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_the_sources_run_on_the_python_of_macos(self):
        # macOS has Python 3.9: its syntax only, and the annotations (`str | None`) never evaluated.
        import ast

        for path in sorted([*(ROOT / "harness").rglob("*.py"), *(ROOT / "src").rglob("*.py"), ROOT / "bin" / "harness"]):
            source = path.read_text(encoding="utf-8")
            with self.subTest(path=path.relative_to(ROOT)):
                tree = ast.parse(source, feature_version=(3, 9))
                annotated = any(
                    isinstance(node, ast.AnnAssign) or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (node.returns or any(a.annotation for a in ast.walk(node.args) if isinstance(a, ast.arg))))
                    for node in ast.walk(tree)
                )
                if annotated:
                    self.assertIn("from __future__ import annotations", source)


class StartLayout(unittest.TestCase):
    def test_the_control_panel_layout_has_the_panel_and_notes_side_by_side_three_to_one(self):
        import json

        manifest = json.loads((ROOT / "panesmith-harness.json").read_text(encoding="utf-8"))
        layout = json.loads((ROOT / manifest["start"]).read_text(encoding="utf-8"))
        self.assertEqual(layout["name"], "Control panel")
        row = layout["tiles"]["row"]
        self.assertEqual([tile["window"]["app"] for tile in row], ["harness-panel", "harness-notes"])
        self.assertAlmostEqual(row[0]["share"] / row[1]["share"], 3)
        apps = {json.loads((ROOT / path / "panesmith-app.json").read_text(encoding="utf-8"))["name"] for path in manifest["apps"]}
        self.assertLessEqual({tile["window"]["app"] for tile in row}, apps)
