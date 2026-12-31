"""Tests for scripts/selfcheck.py (loaded by path; scripts/ is not a package)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock


def _load_selfcheck() -> ModuleType:
    path = Path(__file__).resolve().parent.parent / "scripts" / "selfcheck.py"
    spec = importlib.util.spec_from_file_location("selfcheck", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


selfcheck = _load_selfcheck()


class TestParseJobLine(unittest.TestCase):
    def test_standard_format(self) -> None:
        self.assertEqual(selfcheck.parse_job_line("- job #8 | merged | 标题"), "job #8  merged  标题")

    def test_without_pipe(self) -> None:
        self.assertEqual(selfcheck.parse_job_line("- job #8 merged 标题"), "job #8  merged 标题")

    def test_indented_line_is_none(self) -> None:
        self.assertIsNone(selfcheck.parse_job_line("  - job #8 | merged | 标题"))

    def test_non_job_line_is_none(self) -> None:
        self.assertIsNone(selfcheck.parse_job_line("## 小本本"))
        self.assertIsNone(selfcheck.parse_job_line("- 随便记一笔"))

    def test_long_line_truncated(self) -> None:
        out = selfcheck.parse_job_line("- job #8 | merged | " + "长" * 100)
        self.assertEqual(len(out), 71)
        self.assertTrue(out.endswith("…"))


class TestCheckJobs(unittest.TestCase):
    def test_only_last_limit_items(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            nb = Path(d) / "claude_任务小本本.md"
            nb.write_text(
                "\n".join(f"- job #{i} | merged | t{i}\n  - 子项" for i in range(1, 8)),
                encoding="utf-8",
            )
            with mock.patch.object(selfcheck, "NOTEBOOK", nb):
                jobs = selfcheck.check_jobs(limit=3)
        self.assertEqual(jobs, ["job #5  merged  t5", "job #6  merged  t6", "job #7  merged  t7"])

    def test_missing_file_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(selfcheck, "NOTEBOOK", Path(d) / "nope.md"):
                self.assertEqual(selfcheck.check_jobs(), [])


class TestCheckWorkspace(unittest.TestCase):
    def test_counts_todo_files(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "待办_a.md").write_text("x", encoding="utf-8")
            (Path(d) / "待办_b.md").write_text("x", encoding="utf-8")
            (Path(d) / "其它.md").write_text("x", encoding="utf-8")
            with mock.patch.object(selfcheck, "WORKSPACE", Path(d)):
                ws = selfcheck.check_workspace()
        self.assertEqual(ws["todos"], 2)
        self.assertEqual(ws["names"], ["待办_a.md", "待办_b.md"])

    def test_missing_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(selfcheck, "WORKSPACE", Path(d) / "nope"):
                self.assertEqual(selfcheck.check_workspace()["todos"], 0)


class TestCheckMypy(unittest.TestCase):
    def _check(self, code: int, out: str) -> dict[str, object]:
        with mock.patch.object(selfcheck, "run", return_value=(code, out)):
            return dict(selfcheck.check_mypy())

    def test_success(self) -> None:
        r = self._check(0, "Success: no issues found in 40 source files\n")
        self.assertTrue(r["ok"])
        self.assertEqual(r["errors"], 0)

    def test_errors(self) -> None:
        r = self._check(1, "src/a.py:1: error: x\nFound 3 errors in 2 files (checked 40 source files)\n")
        self.assertFalse(r["ok"])
        self.assertEqual(r["errors"], 3)

    def test_unparseable_failure_is_minus_one(self) -> None:
        r = self._check(2, "boom")
        self.assertFalse(r["ok"])
        self.assertEqual(r["errors"], -1)

    def test_uv_missing_is_skipped(self) -> None:
        r = self._check(127, "命令不存在")
        self.assertTrue(r["skipped"])
        self.assertIsNone(r["ok"])


class TestCheckUnittest(unittest.TestCase):
    def test_no_tests_dir_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(selfcheck, "REPO", Path(d)):
                r = selfcheck.check_unittest()
        self.assertTrue(r["skipped"])
        self.assertIsNone(r["ok"])

    def test_parses_ran_count(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tests").mkdir()
            with (
                mock.patch.object(selfcheck, "REPO", Path(d)),
                mock.patch.object(selfcheck, "run", return_value=(0, "Ran 12 tests in 0.1s\n\nOK\n")),
            ):
                r = selfcheck.check_unittest()
        self.assertTrue(r["ok"])
        self.assertEqual(r["ran"], 12)


class TestMain(unittest.TestCase):
    def _main(self, ut_ok: bool, mypy_ok: bool) -> int:
        ut = {"ok": ut_ok, "ran": 3, "code": 0 if ut_ok else 1, "tail": ["FAILED"]}
        my = {"ok": mypy_ok, "errors": 0 if mypy_ok else 2, "code": 0 if mypy_ok else 1, "tail": ["Found 2 errors"]}
        with (
            mock.patch.object(selfcheck, "check_unittest", return_value=ut),
            mock.patch.object(selfcheck, "check_mypy", return_value=my),
            mock.patch.object(selfcheck, "check_workspace", return_value={"todos": 0, "names": []}),
            mock.patch.object(selfcheck, "check_jobs", return_value=[]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return int(selfcheck.main())

    def test_healthy_returns_zero(self) -> None:
        self.assertEqual(self._main(True, True), 0)

    def test_mypy_fail_returns_one(self) -> None:
        self.assertEqual(self._main(True, False), 1)

    def test_unittest_fail_returns_one(self) -> None:
        self.assertEqual(self._main(False, True), 1)


if __name__ == "__main__":
    unittest.main()
