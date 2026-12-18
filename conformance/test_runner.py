"""Malformed suite metadata must fail before any implementation is invoked."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import run


class RunnerValidation(unittest.TestCase):
    def test_invalid_metadata(self):
        for body, exemptions, reason in (
            ("expect:\n  exit: 1\n  exit: 0\n  diagnostics: []\n", "{}", "duplicate mapping key"),
            ("expect:\n  exit: 0\n  stderr_contains: missing is missing\n  diagnostics: []\n", "{}", "expect.stderr_contains"),
            ("expect:\n  exit: 0\n  stderr_absent: bad\n  diagnostics: []\n", "{}", "expect.stderr_absent"),
            ("expect:\n  exit: 0\n  stdout_contains: ok\n  diagnostics: []\n", "{}", "expect.stdout_contains"),
            ("expect:\n  exit: 0\n  stdout_absent: bad\n  diagnostics: []\n", "{}", "expect.stdout_absent"),
            ("env: {CLAUDE_CONFIG_DIR: replacement}\nexpect: {exit: 0, diagnostics: []}\n", "{}", "unsupported env keys"),
            ("env: {HOME: replacement, PATH: replacement}\nexpect: {exit: 0, diagnostics: []}\n", "{}", "unsupported env keys"),
            ("env: {STRINGLINE_DEBUG: 1}\nexpect: {exit: 0, diagnostics: []}\n", "{}", "env must map"),
            ("env: {BAD-NAME: '1'}\nexpect: {exit: 0, diagnostics: []}\n", "{}", "unsupported env keys"),
            ('env: {STRINGLINE_DEBUG: "\\0"}\nexpect: {exit: 0, diagnostics: []}\n', "{}", "env must map"),
            ("expect: {exit: 1, diagnostics: [], traceback: 'true'}\n", "{}", "expect.traceback must be a boolean"),
            ("expect: {exit: 0, diagnostics: [], traceback: true}\n", "{}", "expect.traceback needs a failing exit"),
            ("expect: {exit: 1, diagnostics: [{code: SL-CLI-001, path: null}], traceback: true}\n", "{}",
             "expect.traceback needs a failing exit and no diagnostics"),
            ("unborn: true\nbranches:\n  main: {}\nexpect:\n  exit: 0\n  diagnostics: []\n", "{}", "branches cannot be used with unborn"),
            ("branches:\n  work: {}\nexpect:\n  exit: 0\n  diagnostics: []\n", "{}", "invalid branch name"),
            ("expect:\n  exit: 0\n  files: []\n  diagnostics: []\n", "{}", "expect.files"),
            ("expect:\n  exit: 0\n  files:\n    a.txt: {}\n  diagnostics: []\n", "{}", "invalid file expectation"),
            ("expect:\n  exit: 0\n  files:\n    a.txt:\n      contains: ok\n  diagnostics: []\n", "{}", "invalid file expectation"),
            ("expect:\n  exit: 0\n  diagnostics: []\n", "SL-MAN-004: [42]", "one-line reasons"),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                suite = Path(tmp)
                case = suite / "cases/cli/sample/case.yaml"
                case.parent.mkdir(parents=True)
                case.write_text(f"description: Example.\nbase: empty\n{body}")
                (suite / "uncovered.yaml").write_text(exemptions)
                errors = StringIO()
                with (
                    patch.object(run, "HERE", suite),
                    patch("sys.argv", ["run.py"]),
                    redirect_stderr(errors),
                    patch.object(run, "execute", side_effect=AssertionError("invalid metadata reached the CLI")),
                    self.assertRaises(SystemExit) as result,
                ):
                    run.main()
                self.assertEqual(result.exception.code, 2)
                self.assertIn(reason, errors.getvalue())

    def test_json_exact_rejects_extra_members(self):
        self.assertIsNone(run.subset_diff({"a": [1, 2]}, {"a": [2, 1]}, exact=True))
        self.assertIn("unexpected keys ['b']", run.subset_diff({"a": 1}, {"a": 1, "b": 2}, exact=True))
        self.assertIn("expected 1 items, got 2", run.subset_diff([{"id": 1}], [{"id": 1}, {"id": 2}], exact=True))
        self.assertIn("expected 0 items, got 1", run.subset_diff({"parents": []}, {"parents": [{"id": "g"}]}, exact=True))
        self.assertIn("no matching item", run.subset_diff([{"id": 1}], [{"id": 1, "extra": 2}], exact=True))

    def test_check_files_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            (repo / "crlf.txt").write_bytes(b"a\r\nb\r\n")
            (repo / "data.json").write_text('{"rev": "abc123"}\n')
            (repo / "link.txt").symlink_to("crlf.txt")
            self.assertEqual(run.check_files(repo, {"files": {
                "crlf.txt": "a\r\nb\r\n",
                "data.json": {"contains": ["abc123"], "absent": ["xyz"], "json_exact": {"rev": "@ESTATE_REV@"}},
                "gone.txt": None,
            }}, "abc123"), [])
            issues = run.check_files(repo, {"files": {
                "crlf.txt": "a\nb\n",
                "data.json": None,
                "link.txt": "a\r\nb\r\n",
            }}, "")
            self.assertTrue(any("content mismatch" in i for i in issues))
            self.assertTrue(any("unexpectedly exists: data.json" in i for i in issues))
            self.assertTrue(any("missing output file link.txt" in i for i in issues))


if __name__ == "__main__":
    unittest.main()
