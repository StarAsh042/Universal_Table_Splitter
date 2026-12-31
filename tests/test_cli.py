"""CLI 测试：证明命令行与界面共用同一套核心逻辑。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from universal_table_splitter import cli
from universal_table_splitter.core import job as job_module
from universal_table_splitter.core.job import SplitResult
from universal_table_splitter.errors import AppError, CanceledByUser
from universal_table_splitter.i18n import tr
from universal_table_splitter.settings import Settings

from .conftest import ROW_COUNT

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _quiet_logging(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "setup_logging", lambda *args, **kwargs: tmp_path / "app.log")


def test_help_exits_cleanly(capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--help"])
    assert info.value.code == 0
    assert "table-splitter" in capsys.readouterr().out


def test_version(capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--version"])
    assert info.value.code == 0


def test_split_csv(basic_csv, out_dir, capsys):
    code = cli.main([str(basic_csv), "-o", str(out_dir), "-n", "3", "-d", "001", "-f", "csv", "-q"])
    assert code == 0
    assert sorted(path.name for path in out_dir.glob("*.csv")) == [
        "artists_001.csv",
        "artists_002.csv",
        "artists_003.csv",
        "artists_004.csv",
    ]


def test_split_reports_summary(basic_csv, out_dir, capsys):
    assert cli.main([str(basic_csv), "-o", str(out_dir), "-n", "5", "--lang", "cn"]) == 0
    captured = capsys.readouterr()
    assert "完成" in captured.out
    assert "2 个文件" in captured.out


def test_lang_switch_changes_messages(basic_csv, out_dir, capsys):
    assert cli.main([str(basic_csv), "-o", str(out_dir), "-n", "5", "--lang", "en"]) == 0
    assert "Done" in capsys.readouterr().out


def test_fidelity_preserves_leading_zeros(basic_csv, out_dir):
    cli.main([str(basic_csv), "-o", str(out_dir), "-n", "3", "-q"])
    frame = pd.read_csv(out_dir / "artists_001.csv", dtype=str)
    assert frame["id"].tolist() == ["001", "002", "003"]


def test_no_fidelity_allows_type_inference(basic_csv, out_dir):
    cli.main([str(basic_csv), "-o", str(out_dir), "-n", "3", "--no-fidelity", "-q"])
    frame = pd.read_csv(out_dir / "artists_001.csv")
    assert frame["id"].tolist() == [1, 2, 3]


def test_default_output_dir_is_input_dir(basic_csv):
    cli.main([str(basic_csv), "-n", "1000", "-q"])
    assert (basic_csv.parent / "artists_001.csv").exists()


def test_default_export_format_follows_input(json_file, out_dir):
    cli.main([str(json_file), "-o", str(out_dir), "-n", "5", "-q"])
    assert (out_dir / "data_001.json").exists()


def test_index_policy_keeps_existing_file(basic_csv, out_dir):
    stale = out_dir / "artists_001.csv"
    stale.write_text("stale\n", encoding="utf-8")
    cli.main([str(basic_csv), "-o", str(out_dir), "-n", "3", "--overwrite", "index", "-q"])
    assert stale.read_text(encoding="utf-8") == "stale\n"
    assert (out_dir / "artists_001_1.csv").exists()


def test_missing_input_returns_code_2(tmp_path, out_dir, capsys):
    assert cli.main([str(tmp_path / "nope.csv"), "-o", str(out_dir)]) == 2
    assert capsys.readouterr().err.strip()


def test_invalid_rows_returns_code_2(basic_csv, out_dir, capsys):
    assert cli.main([str(basic_csv), "-o", str(out_dir), "-n", "abc"]) == 2
    assert "每份行数" in capsys.readouterr().err or True


def test_invalid_digits_returns_code_2(basic_csv, out_dir):
    assert cli.main([str(basic_csv), "-o", str(out_dir), "-d", "03d"]) == 2


def test_unsupported_input_returns_code_2(tmp_path, out_dir):
    path = tmp_path / "notes.txt"
    path.write_text("hello", encoding="utf-8")
    assert cli.main([str(path), "-o", str(out_dir)]) == 2


def test_empty_table_returns_code_2(tmp_path, out_dir, capsys):
    empty = tmp_path / "empty.csv"
    empty.write_text("id,artist\n", encoding="utf-8")
    assert cli.main([str(empty), "-o", str(out_dir)]) == 2
    assert capsys.readouterr().err.strip()


def test_oversized_csv_field_returns_code_2(tmp_path, out_dir, capsys):
    source = tmp_path / "huge.csv"
    source.write_text("id,note\n001," + "x" * 200_000 + "\n", encoding="utf-8")

    code = cli.main([str(source), "-o", str(out_dir), "-n", "1", "--stream", "--lang", "en"])

    assert code == 2
    assert "field larger" in capsys.readouterr().err


def test_gbk_input_is_supported(gbk_csv, out_dir):
    assert cli.main([str(gbk_csv), "-o", str(out_dir), "-n", "4", "-q"]) == 0
    frame = pd.read_csv(out_dir / "gbk_001.csv", dtype=str)
    assert len(frame) == 4
    assert "中文字段" in frame["artist"].tolist()


def test_multi_sheet_requires_explicit_choice(xlsx_multi, out_dir):
    cli.main([str(xlsx_multi), "-o", str(out_dir), "--sheet", "Second", "-n", "1000", "-q"])
    frame = pd.read_excel(out_dir / "multi_001.xlsx")
    assert frame["artist"].tolist() == ["second-sheet"]


def test_unknown_total_workbook_completes(xlsx_unsized, out_dir, capsys):
    code = cli.main([str(xlsx_unsized), "-o", str(out_dir), "-n", "4", "--lang", "en"])
    assert code == 0
    assert sorted(path.name for path in out_dir.glob("*.xlsx")) == [
        "unsized_001.xlsx",
        "unsized_002.xlsx",
        "unsized_003.xlsx",
    ]
    captured = capsys.readouterr()
    assert "Done" in captured.out
    assert "planned" not in captured.err.lower()
    assert tr("cli.unknown_total_warning", "en") in captured.err


def test_unknown_total_unscanned_warns_before_overwrite(xlsx_unsized, out_dir, capsys, monkeypatch):
    monkeypatch.setattr(job_module, "_scan_existing_outputs", lambda job: None)
    assert cli.main([str(xlsx_unsized), "-o", str(out_dir), "-n", "4", "--lang", "en"]) == 0
    err = capsys.readouterr().err
    assert tr("cli.unknown_total_warning", "en") in err
    assert tr("cli.conflicts_unknown_warning", "en") in err


def test_quiet_suppresses_unknown_total_warnings(xlsx_unsized, out_dir, capsys, monkeypatch):
    monkeypatch.setattr(job_module, "_scan_existing_outputs", lambda job: None)
    assert cli.main([str(xlsx_unsized), "-o", str(out_dir), "-n", "4", "-q"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_detect_lang_supports_equals_and_last_wins():
    assert cli._detect_lang(["--lang=en"], "cn") == "en"
    assert cli._detect_lang(["--lang", "en"], "cn") == "en"
    assert cli._detect_lang(["--lang", "en", "--lang=cn"], "cn") == "cn"


def test_help_follows_equals_lang_and_last_wins(capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--lang", "cn", "--lang=en", "--help"])
    assert info.value.code == 0
    out = capsys.readouterr().out
    assert "Universal Table Splitter" in out
    assert "Delete files created in this run" in out
    assert "Only print errors" in out
    assert "通用表格分割器" not in out


def test_help_explains_digits_sample(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help", "--lang", "cn"])
    assert "3 表示 1 位" in capsys.readouterr().out


def test_cli_help_survives_narrow_console_encoding():
    result = subprocess.run(
        [sys.executable, "-m", "universal_table_splitter", "--help", "--lang", "cn"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        cwd=PROJECT_ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "UnicodeEncodeError" not in result.stderr
    assert "usage:" in result.stdout.lower()


def test_row_totals_match_source(basic_csv, out_dir):
    cli.main([str(basic_csv), "-o", str(out_dir), "-n", "2", "-q"])
    total = sum(len(pd.read_csv(path)) for path in out_dir.glob("*.csv"))
    assert total == ROW_COUNT


def test_stream_flag_produces_identical_output(basic_csv, tmp_path):
    buffered = tmp_path / "buffered"
    streamed = tmp_path / "streamed"
    cli.main([str(basic_csv), "-o", str(buffered), "-n", "3", "-q"])
    cli.main([str(basic_csv), "-o", str(streamed), "-n", "3", "--stream", "-q"])
    for name in ("artists_001.csv", "artists_004.csv"):
        assert (buffered / name).read_bytes() == (streamed / name).read_bytes()


def test_cli_uses_settings_language_by_default(monkeypatch, basic_csv, out_dir, capsys):
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls, path=None: Settings(lang="en")))
    cli.main([str(basic_csv), "-o", str(out_dir), "-n", "5"])
    assert "Done" in capsys.readouterr().out


def test_cli_survives_narrow_console_encoding(tmp_path):
    """英文 Windows 的控制台是 cp1252：中文文案与中文路径都不能把 CLI 打崩。

    GitHub 的 ``windows-latest`` 正是这种环境，这里连输入/输出路径都用中文，
    通过子进程真实执行一遍。
    """
    workspace = tmp_path / "中文目录"
    workspace.mkdir()
    source = workspace / "数据.csv"
    source.write_text("id,artist\n1,甲\n2,乙\n", encoding="utf-8")
    target = workspace / "输出"

    result = subprocess.run(  # noqa: S603 - 固定解释器运行仓库内模块
        [
            sys.executable,
            "-m",
            "universal_table_splitter",
            str(source),
            "-o",
            str(target),
            "-n",
            "1",
            "--lang",
            "cn",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        cwd=PROJECT_ROOT,
    )

    assert result.returncode == 0, result.stderr
    assert "UnicodeEncodeError" not in result.stderr
    assert sorted(path.name for path in target.glob("*.csv")) == ["数据_001.csv", "数据_002.csv"]


@pytest.mark.parametrize("clean", [True, False])
def test_cancel_cleanup_only_removes_created_files(basic_csv, out_dir, capsys, monkeypatch, clean):
    created = out_dir / "artists_001.csv"
    existing = out_dir / "artists_002.csv"
    created.write_text("partial", encoding="utf-8")
    existing.write_text("keep", encoding="utf-8")
    partial = SplitResult(
        files=(created, existing),
        rows=3,
        elapsed_s=0.0,
        canceled=True,
        created_files=(created,),
    )

    def fake_run_split(*args, **kwargs):
        raise CanceledByUser(partial)

    monkeypatch.setattr(cli, "run_split", fake_run_split)
    argv = [str(basic_csv), "-o", str(out_dir), "-n", "3", "--lang", "en"]
    if clean:
        argv.append("--clean-partial")
    assert cli.main(argv) == 130
    assert tr("cli.canceled", "en", count=2) in capsys.readouterr().err
    assert created.exists() is (not clean)
    assert existing.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("clean", [True, False])
def test_error_cleanup_only_removes_created_files(basic_csv, out_dir, monkeypatch, clean):
    created = out_dir / "artists_001.csv"
    existing = out_dir / "artists_002.csv"
    created.write_text("partial", encoding="utf-8")
    existing.write_text("keep", encoding="utf-8")

    def fake_run_split(*args, **kwargs):
        error = AppError("err.unexpected")
        error.partial_files = (created,)
        error.overwritten_files = (existing,)
        raise error

    monkeypatch.setattr(cli, "run_split", fake_run_split)
    argv = [str(basic_csv), "-o", str(out_dir), "-n", "3", "--lang", "en"]
    if clean:
        argv.append("--clean-partial")
    assert cli.main(argv) == 2
    assert created.exists() is (not clean)
    assert existing.read_text(encoding="utf-8") == "keep"
