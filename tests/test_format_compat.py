"""真实文件格式矩阵回归：六种输入格式保真读取 × 五种导出格式。"""

from __future__ import annotations

import csv
import html
import json
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import Workbook

from universal_table_splitter.core.job import SplitJob, run_split
from universal_table_splitter.core.readers import ReadOptions, open_table

COLUMNS = ["id", "name", "note", "date", "amount"]
INPUT_ROWS = [
    ["001", "中文", "=1+1", "2024-01-02", "42"],
    ["002", "O'Brien", "safe", "2024-02-03", "7"],
    ["003", "A&B", "@cmd", "2024-03-04", "1.5"],
]
ESCAPED_ROWS = [
    ["001", "中文", "'=1+1", "2024-01-02", "42"],
    ["002", "O'Brien", "safe", "2024-02-03", "7"],
    ["003", "A&B", "'@cmd", "2024-03-04", "1.5"],
]
EXPECTED = [dict(zip(COLUMNS, row, strict=True)) for row in INPUT_ROWS]
ESCAPED_EXPECTED = [dict(zip(COLUMNS, row, strict=True)) for row in ESCAPED_ROWS]
XLS_FIXTURE = Path(__file__).parent / "data" / "sample_compat.xls"
INPUT_KEYS = ["csv", "tsv", "xlsx", "xls", "json", "jsonl"]
EXPORT_KEYS = ["csv", "tsv", "xlsx", "json", "html"]


def _write_delimited(path: Path, delimiter: str) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=delimiter)
        writer.writerow(COLUMNS)
        writer.writerows(INPUT_ROWS)


def _write_xlsx(path: Path) -> None:
    book = Workbook()
    sheet = book.active
    sheet.title = "Data"
    sheet.append(COLUMNS)
    for row_index, row in enumerate(INPUT_ROWS, start=2):
        for col_index, value in enumerate(row, start=1):
            cell = sheet.cell(row=row_index, column=col_index, value=value)
            # openpyxl 会把以 = 开头的字符串写成公式；夹具要模拟“文本单元格”。
            cell.data_type = "s"
    book.save(path)


@pytest.fixture
def make_input(tmp_path):
    records = [dict(zip(COLUMNS, row, strict=True)) for row in INPUT_ROWS]

    def _make(key: str) -> Path:
        if key == "xls":
            assert XLS_FIXTURE.exists(), f"缺少真实 xls 夹具：{XLS_FIXTURE}"
            return XLS_FIXTURE
        path = tmp_path / f"input.{key}"
        if key == "csv":
            _write_delimited(path, ",")
        elif key == "tsv":
            _write_delimited(path, "\t")
        elif key == "xlsx":
            _write_xlsx(path)
        elif key == "json":
            path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        elif key == "jsonl":
            path.write_text(
                "\n".join(json.dumps(record, ensure_ascii=False) for record in records),
                encoding="utf-8",
            )
        else:
            pytest.fail(f"未知输入格式 {key}")
        return path

    return _make


@pytest.mark.parametrize("input_key", INPUT_KEYS)
def test_real_file_fidelity_read(input_key, make_input):
    path = make_input(input_key)
    source = open_table(path, ReadOptions(fidelity=True))
    try:
        frame = pd.concat(source.iter_chunks(3), ignore_index=True)
    finally:
        source.close()
    assert list(frame.columns) == COLUMNS
    assert frame.to_dict("records") == EXPECTED
    assert all(pd.api.types.is_string_dtype(dtype) for dtype in frame.dtypes)


@pytest.mark.parametrize("export_key", EXPORT_KEYS)
@pytest.mark.parametrize("input_key", INPUT_KEYS)
def test_real_file_split_and_export_matrix(input_key, export_key, make_input, tmp_path):
    input_path = make_input(input_key)
    out_dir = tmp_path / "out"
    job = SplitJob(
        input_path=input_path,
        output_dir=out_dir,
        chunk_size=3,
        digits=3,
        export_format=export_key,
        fidelity=True,
        escape_formulas=True,
    )
    result = run_split(job)
    assert len(result.files) == 1 and result.rows == len(EXPECTED)
    target = result.files[0]
    if export_key == "csv":
        frame = pd.read_csv(target, dtype=str, keep_default_na=False, encoding="utf-8-sig")
        assert frame.to_dict("records") == ESCAPED_EXPECTED
    elif export_key == "tsv":
        frame = pd.read_csv(target, sep="\t", dtype=str, keep_default_na=False)
        assert frame.to_dict("records") == ESCAPED_EXPECTED
    elif export_key == "xlsx":
        frame = pd.read_excel(target, dtype=str, keep_default_na=False)
        assert frame.to_dict("records") == ESCAPED_EXPECTED
    elif export_key == "json":
        assert json.loads(target.read_text(encoding="utf-8")) == ESCAPED_EXPECTED
    else:
        raw = target.read_text(encoding="utf-8")
        plain = html.unescape(raw)
        assert "<table" in raw and "中文" in raw
        assert "'=1+1" in plain and "'@cmd" in plain
