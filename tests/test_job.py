"""任务编排测试：校验、预检、执行、取消、冲突策略与失败清理。"""

from __future__ import annotations

import csv
import errno
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from universal_table_splitter.core import job as job_module
from universal_table_splitter.core import writers as writers_module
from universal_table_splitter.core.job import (
    SplitJob,
    build_job,
    cleanup_files,
    collect_errors,
    preflight,
    run_split,
)
from universal_table_splitter.core.writers import ConflictPolicy, ExportSpec
from universal_table_splitter.errors import AppError, CanceledByUser

from .conftest import ROW_COUNT


def make_job(csv: Path, out: Path, **overrides) -> SplitJob:
    params = {
        "input_path": csv,
        "output_dir": out,
        "chunk_size": 3,
        "digits": 3,
        "export_format": "csv",
        "fidelity": True,
    }
    params.update(overrides)
    return SplitJob(**params)


class _TrackingSource:
    def __init__(self) -> None:
        self.info = SimpleNamespace(total_rows=10, encoding="utf-8", sheet=None, streaming=False)
        self.closed = False

    def iter_chunks(self, size: int, cancel=None):
        return iter(())

    def close(self) -> None:
        self.closed = True


# --------------------------------------------------------------------------- 校验


def test_build_job_resolves_defaults_and_parses_text(basic_csv):
    job = build_job(basic_csv, chunk_size=" 2,000 ", digits="03")
    assert job.input_path == basic_csv
    assert job.output_dir == basic_csv.parent
    assert job.chunk_size == 2000
    assert job.digits == 2
    assert job.export_format == "csv"
    assert job.sheet is None
    assert job.fidelity is True
    assert job.escape_formulas is False
    assert job.conflict_policy is ConflictPolicy.OVERWRITE
    assert job.force_stream is False


def test_build_job_uses_input_type_default_export(json_file):
    job = build_job(json_file, chunk_size="3", digits="001")
    assert job.export_format == "json"


def test_build_job_passes_through_explicit_options(basic_csv, tmp_path):
    out = tmp_path / "out"
    job = build_job(
        basic_csv,
        output_dir=out,
        chunk_size="3",
        digits="001",
        export_format="xlsx",
        sheet="Sheet1",
        fidelity=False,
        escape_formulas=True,
        conflict_policy=ConflictPolicy.INDEX,
        force_stream=True,
    )
    assert job.output_dir == out
    assert job.export_format == "xlsx"
    assert job.sheet == "Sheet1"
    assert job.fidelity is False
    assert job.escape_formulas is True
    assert job.conflict_policy is ConflictPolicy.INDEX
    assert job.force_stream is True


@pytest.mark.parametrize(
    ("overrides", "expected_key"),
    [
        ({"chunk_size": "0"}, "err.invalid_chunk_size"),
        ({"chunk_size": "abc"}, "err.invalid_chunk_size"),
        ({"digits": "03d"}, "err.invalid_number"),
        ({"digits": ""}, "err.invalid_number"),
    ],
)
def test_build_job_validates_raw_inputs(basic_csv, overrides, expected_key):
    with pytest.raises(AppError) as info:
        build_job(basic_csv, **overrides)
    assert info.value.key == expected_key


def test_collect_errors_accepts_valid_job(basic_csv, out_dir):
    assert collect_errors(make_job(basic_csv, out_dir)) == []


@pytest.mark.parametrize(
    ("overrides", "expected_key"),
    [
        ({"input_path": Path("does-not-exist.csv")}, "err.file_missing"),
        ({"chunk_size": 0}, "err.invalid_chunk_size"),
        ({"chunk_size": 10**9}, "err.invalid_chunk_size"),
        ({"digits": 0}, "err.invalid_number"),
        ({"digits": 11}, "err.invalid_number"),
        ({"export_format": "xls"}, "err.invalid_export_format"),
    ],
)
def test_collect_errors_reports_specific_problems(basic_csv, out_dir, overrides, expected_key):
    errors = collect_errors(make_job(basic_csv, out_dir, **overrides))
    assert [error.key for error in errors] == [expected_key]


def test_collect_errors_rejects_unsupported_extension(tmp_path, out_dir):
    path = tmp_path / "data.txt"
    path.write_text("x", encoding="utf-8")
    errors = collect_errors(make_job(path, out_dir))
    assert [error.key for error in errors] == ["err.invalid_file"]


def test_collect_errors_rejects_file_as_output_dir(basic_csv, tmp_path):
    file_as_dir = tmp_path / "not-a-dir"
    file_as_dir.write_text("x", encoding="utf-8")
    errors = collect_errors(make_job(basic_csv, file_as_dir))
    assert [error.key for error in errors] == ["err.output_not_dir"]


def test_output_path_through_a_file_is_rejected(basic_csv, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file", encoding="utf-8")
    errors = collect_errors(make_job(basic_csv, blocker / "sub" / "out"))
    assert [error.key for error in errors] == ["err.output_not_dir"]


# --------------------------------------------------------------------------- 执行


def test_run_split_writes_expected_files(basic_csv, out_dir):
    result = run_split(make_job(basic_csv, out_dir))
    assert [path.name for path in result.files] == [
        "artists_001.csv",
        "artists_002.csv",
        "artists_003.csv",
        "artists_004.csv",
    ]
    sizes = [len(pd.read_csv(path, dtype=str)) for path in result.files]
    assert sizes == [3, 3, 3, 1]
    assert result.rows == ROW_COUNT
    assert result.canceled is False
    assert not list(out_dir.glob(".*part*"))


def test_run_split_preserves_content_and_fidelity(basic_csv, out_dir):
    run_split(make_job(basic_csv, out_dir))
    merged = pd.concat(
        [pd.read_csv(path, dtype=str) for path in sorted(out_dir.glob("*.csv"))],
        ignore_index=True,
    )
    original = pd.read_csv(basic_csv, dtype=str)
    assert merged.equals(original)
    assert merged["id"].tolist()[0] == "001"
    assert merged["note"].tolist()[3] == "=1+1"  # 默认不转义


def test_output_dir_is_created_when_missing(basic_csv, tmp_path):
    target = tmp_path / "nested" / "deep"
    result = run_split(make_job(basic_csv, target))
    assert target.is_dir() and len(result.files) == 4


def test_progress_events_are_monotonic_and_finish_at_total(basic_csv, out_dir):
    seen: list[tuple[int, int]] = []
    run_split(
        make_job(basic_csv, out_dir),
        on_progress=lambda event: seen.append((event.index, event.rows_written)),
    )
    assert seen == sorted(seen)
    assert seen[-1][1] == ROW_COUNT
    assert seen[0][0] == 1


def test_escape_formulas_end_to_end(basic_csv, out_dir):
    run_split(make_job(basic_csv, out_dir, escape_formulas=True))
    merged = pd.concat(
        [pd.read_csv(path, dtype=str) for path in sorted(out_dir.glob("*.csv"))],
        ignore_index=True,
    )
    assert "'=1+1" in merged["note"].tolist()


def test_export_to_xlsx(basic_csv, out_dir):
    result = run_split(make_job(basic_csv, out_dir, export_format="xlsx"))
    assert all(path.suffix == ".xlsx" for path in result.files)
    assert len(pd.read_excel(result.files[0])) == 3


def test_single_chunk_when_size_exceeds_rows(basic_csv, out_dir):
    result = run_split(make_job(basic_csv, out_dir, chunk_size=1000))
    assert len(result.files) == 1
    assert result.files[0].name == "artists_001.csv"


def test_empty_table_raises(tmp_path, out_dir):
    empty = tmp_path / "empty.csv"
    empty.write_text("id,artist\n", encoding="utf-8")
    with pytest.raises(AppError) as info:
        run_split(make_job(empty, out_dir))
    assert info.value.key == "err.empty_table"


def test_missing_input_file_raises(tmp_path, out_dir):
    with pytest.raises(AppError) as info:
        run_split(make_job(tmp_path / "nope.csv", out_dir))
    assert info.value.key == "err.file_missing"


def test_write_failure_is_translated_and_leaves_no_temp(monkeypatch, basic_csv, out_dir):
    def boom(frame: pd.DataFrame, path: Path) -> None:
        Path(path).write_text("partial", encoding="utf-8")
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(writers_module, "EXPORT_FORMATS", {"csv": ExportSpec("csv", ".csv", boom)})
    with pytest.raises(AppError) as info:
        run_split(make_job(basic_csv, out_dir))
    assert info.value.key == "err.permission"
    assert list(out_dir.iterdir()) == []  # 目标文件与临时文件都不应留下


def test_failure_carries_created_and_overwritten_files_separately(monkeypatch, basic_csv, out_dir):
    stale = out_dir / "artists_001.csv"
    stale.write_text("stale\n", encoding="utf-8")
    real_spec = writers_module.get_spec("csv")
    calls = {"count": 0}

    def flaky(frame: pd.DataFrame, path: Path) -> None:
        calls["count"] += 1
        if calls["count"] == 3:
            raise OSError(errno.ENOSPC, "full")
        real_spec.write(frame, path)

    monkeypatch.setattr(writers_module, "EXPORT_FORMATS", {"csv": ExportSpec("csv", ".csv", flaky)})
    with pytest.raises(AppError) as info:
        run_split(make_job(basic_csv, out_dir))
    error = info.value
    assert error.key == "err.disk_full"
    assert error.partial_files == (out_dir / "artists_002.csv",)
    assert error.overwritten_files == (stale,)
    assert len(pd.read_csv(stale, dtype=str)) == 3  # 已覆盖为本次产物
    assert cleanup_files(error.partial_files) == 1
    assert not (out_dir / "artists_002.csv").exists()
    assert stale.exists() and len(pd.read_csv(stale, dtype=str)) == 3


def test_csv_error_is_translated_and_tracks_partial_files(basic_csv, out_dir):
    """底层 csv.Error 必须翻译为带部分文件信息的 AppError，而不是裸异常。"""

    class _CsvErrorSource:
        def __init__(self):
            self.info = SimpleNamespace(total_rows=10, encoding="utf-8", sheet=None, streaming=True)
            self.closed = False

        def iter_chunks(self, size, cancel=None):
            yield pd.DataFrame({"id": ["001", "002"], "artist": ["a", "b"]})
            raise csv.Error("field larger than field limit (131072)")  # noqa: TRY003

        def close(self):
            self.closed = True

    source = _CsvErrorSource()
    job = make_job(basic_csv, out_dir, chunk_size=3)
    with pytest.raises(AppError) as excinfo:
        run_split(job, source=source)

    error = excinfo.value
    assert error.key == "err.read_failed"
    assert "field larger" in error.ctx["message"]
    assert error.partial_files == (out_dir / "artists_001.csv",)
    assert (out_dir / "artists_001.csv").exists()
    assert source.closed is True


def test_success_tracks_created_files_excluding_overwritten(basic_csv, out_dir):
    stale = out_dir / "artists_001.csv"
    stale.write_text("stale\n", encoding="utf-8")
    result = run_split(make_job(basic_csv, out_dir))
    assert stale in result.files
    assert result.created_files == tuple(result.files[1:])


def test_caller_source_is_closed_when_validation_fails(basic_csv, out_dir):
    source = _TrackingSource()
    with pytest.raises(AppError) as info:
        run_split(make_job(basic_csv, out_dir, chunk_size=0), source=source)
    assert info.value.key == "err.invalid_chunk_size"
    assert source.closed


def test_caller_source_is_closed_when_output_dir_creation_fails(monkeypatch, basic_csv, tmp_path):
    source = _TrackingSource()

    def deny_mkdir(self, *args, **kwargs):
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(Path, "mkdir", deny_mkdir)
    with pytest.raises(AppError) as info:
        run_split(make_job(basic_csv, tmp_path / "out"), source=source)
    assert info.value.key == "err.permission"
    assert source.closed


# --------------------------------------------------------------------------- 取消


def test_cancel_before_first_chunk(basic_csv, out_dir):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CanceledByUser) as info:
        run_split(make_job(basic_csv, out_dir), cancel=cancel)
    assert info.value.partial is not None
    assert info.value.partial.files == ()
    assert list(out_dir.iterdir()) == []


def test_cancel_after_first_chunk_stops_writing(basic_csv, out_dir):
    cancel = threading.Event()

    def on_progress(event) -> None:
        cancel.set()  # 一个分块写完后立即要求取消

    with pytest.raises(CanceledByUser) as info:
        run_split(make_job(basic_csv, out_dir), cancel=cancel, on_progress=on_progress)
    partial = info.value.partial
    assert partial is not None
    assert len(partial.files) == 1
    assert len(list(out_dir.glob("*.csv"))) == 1
    assert not list(out_dir.glob(".*part*"))


def test_cancel_partial_tracks_created_separately_from_overwritten(monkeypatch, basic_csv, out_dir):
    monkeypatch.setattr(job_module, "PROGRESS_MIN_INTERVAL_S", 0.0)
    stale = out_dir / "artists_001.csv"
    stale.write_text("stale\n", encoding="utf-8")
    cancel = threading.Event()

    def on_progress(event) -> None:
        if event.index == 2:
            cancel.set()

    with pytest.raises(CanceledByUser) as info:
        run_split(make_job(basic_csv, out_dir), cancel=cancel, on_progress=on_progress)
    partial = info.value.partial
    assert partial is not None
    assert [path.name for path in partial.files] == ["artists_001.csv", "artists_002.csv"]
    assert partial.created_files == (out_dir / "artists_002.csv",)


def test_cancel_is_not_reported_as_success(basic_csv, out_dir):
    """迭代器遇到取消会静默停止产出，必须在循环后补判，否则会误报成功。"""
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CanceledByUser):
        run_split(make_job(basic_csv, out_dir, chunk_size=1, force_stream=True), cancel=cancel)


# --------------------------------------------------------------------------- 冲突


def test_conflict_overwrite_policy(basic_csv, out_dir):
    stale = out_dir / "artists_001.csv"
    stale.write_text("stale\n", encoding="utf-8")
    result = run_split(make_job(basic_csv, out_dir))
    assert stale in result.files
    assert len(pd.read_csv(stale, dtype=str)) == 3


def test_conflict_index_policy(basic_csv, out_dir):
    stale = out_dir / "artists_001.csv"
    stale.write_text("stale\n", encoding="utf-8")
    result = run_split(make_job(basic_csv, out_dir, conflict_policy=ConflictPolicy.INDEX))
    names = [path.name for path in result.files]
    assert names[0] == "artists_001_1.csv"
    assert stale.read_text(encoding="utf-8") == "stale\n"


# --------------------------------------------------------------------------- 预检


def test_preflight_reports_rows_files_and_conflicts(basic_csv, out_dir):
    report = preflight(make_job(basic_csv, out_dir))
    try:
        assert report.total_rows == ROW_COUNT
        assert report.file_count == 4
        assert report.conflicts == ()
    finally:
        report.close()


def test_preflight_detects_existing_targets(basic_csv, out_dir):
    (out_dir / "artists_002.csv").write_text("x", encoding="utf-8")
    report = preflight(make_job(basic_csv, out_dir))
    try:
        assert [path.name for path in report.conflicts] == ["artists_002.csv"]
    finally:
        report.close()


def test_preflight_unknown_total_scans_conflicts_by_output_name(xlsx_unsized, out_dir):
    stale = out_dir / "unsized_002.xlsx"
    stale.write_text("x", encoding="utf-8")
    (out_dir / "unsized_1.xlsx").write_text("x", encoding="utf-8")
    (out_dir / "unsized_001.csv").write_text("x", encoding="utf-8")
    (out_dir / "other_001.xlsx").write_text("x", encoding="utf-8")
    report = preflight(make_job(xlsx_unsized, out_dir, export_format="xlsx"))
    try:
        assert report.total_rows is None
        assert report.total_known is False
        assert report.file_count is None
        assert report.conflicts_known is True
        assert report.conflicts == (stale,)
    finally:
        report.close()


def test_preflight_unknown_total_index_policy_has_no_conflicts(xlsx_unsized, out_dir):
    stale = out_dir / "unsized_001.xlsx"
    stale.write_text("x", encoding="utf-8")
    report = preflight(
        make_job(
            xlsx_unsized,
            out_dir,
            export_format="xlsx",
            conflict_policy=ConflictPolicy.INDEX,
        )
    )
    try:
        assert report.file_count is None
        assert report.conflicts == ()
        assert report.conflicts_known is True
    finally:
        report.close()


def test_preflight_unknown_total_marks_scan_failure(monkeypatch, xlsx_unsized, out_dir):
    real_iterdir = Path.iterdir

    def deny_iterdir(self):
        if self == out_dir:
            raise PermissionError(errno.EACCES, "denied")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", deny_iterdir)
    report = preflight(make_job(xlsx_unsized, out_dir, export_format="xlsx"))
    try:
        assert report.total_rows is None
        assert report.file_count is None
        assert report.conflicts == ()
        assert report.conflicts_known is False
    finally:
        report.close()


def test_preflight_keeps_source_open_for_reuse(basic_csv, out_dir):
    report = preflight(make_job(basic_csv, out_dir))
    assert report.handle is not None
    job_with_total = replace(report.job, total_rows=report.total_rows)
    handle, report.handle = report.handle, None
    result = run_split(job_with_total, source=handle)
    assert len(result.files) == 4
    report.close()  # 所有权已转移，这里是空操作


def test_preflight_can_close_immediately(basic_csv, out_dir):
    report = preflight(make_job(basic_csv, out_dir), keep_open=False)
    assert report.handle is None
    report.close()


# --------------------------------------------------------------------------- 清理


def test_cleanup_files_removes_only_existing(tmp_path):
    first = tmp_path / "a.csv"
    second = tmp_path / "b.csv"
    first.write_text("x", encoding="utf-8")
    assert cleanup_files([first, second, tmp_path / "missing.csv"]) == 1
    assert not first.exists()


def test_cleanup_is_idempotent(tmp_path):
    assert cleanup_files([tmp_path / "nope.csv"]) == 0
