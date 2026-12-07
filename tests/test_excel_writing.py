"""The fast cell and chart writers must produce the workbooks pandas and XlsxWriter do."""

import io
from collections.abc import Callable
from datetime import datetime
from zipfile import ZipFile

import numpy as np
import pandas as pd
import pytest
from xlsxwriter import Workbook

from spectrexcel.assays import excel_writing
from spectrexcel.assays.excel_writing import (
    add_scatter_chart,
    add_worksheet,
    excel_value,
    write_frame,
    write_frame_body,
    write_numbers,
)


def parts(build: Callable[[io.BytesIO], None]) -> dict[str, bytes]:
    """Every part of the built workbook except its creation timestamp."""
    buffer = io.BytesIO()
    build(buffer)
    with ZipFile(buffer) as archive:
        return {
            name: archive.read(name)
            for name in archive.namelist()
            if name != "docProps/core.xml"
        }


def spectra() -> pd.DataFrame:
    frame = pd.DataFrame(
        np.linspace(-0.5, 2.5, 4 * 6).reshape(4, 6) / 3,
        index=pd.Index(range(190, 194), name="Wavelength (nm)"),
        columns=[0.0, 1.5, 3.25, 7.0, 11.125, 20.0],
    )
    frame.iloc[0, 1] = np.nan
    frame.iloc[1, 2] = np.inf
    frame.iloc[2, 2] = -np.inf
    return frame


FRAMES = {
    "spectra with missing and infinite values": spectra(),
    "finite spectra": spectra().fillna(0.25).replace([np.inf, -np.inf], 1.0),
    "unnamed index and missing label": spectra().rename_axis(None).set_axis(
        [0.0, 1.5, np.nan, 7.0, np.inf, 20.0], axis=1
    ),
    "mixed sample labels": pd.DataFrame({
        "#Sample": ["first", 2, np.nan, "=SUM(1)", "https://example.com", "a&b <c>", None],
        "count": [1, 2, 3, 4, 5, 6, 7],
        "flag": [True, False, True, False, True, False, True],
        "absorbance": [0.1, np.nan, 1e-300, -2.5e12, np.inf, 1 / 3, 0.0],
        "big": np.array([2**63 + 5] * 7, dtype=np.uint64),
    }),
    "nullable numbers": pd.DataFrame({
        "integers": pd.array([1, None, 3], dtype="Int64"),
        "floats": pd.array([0.5, None, 1.5], dtype="Float64"),
    }),
    "empty": pd.DataFrame({"190": pd.Series([], dtype=float)}),
}


@pytest.mark.parametrize("frame", FRAMES.values(), ids=FRAMES.keys())
def test_write_frame_matches_pandas_with_labels(frame):
    def with_pandas(buffer):
        with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
            frame.to_excel(writer, sheet_name="data", index=True, header=True)

    def with_writer(buffer):
        with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
            write_frame(writer.book, add_worksheet(writer.book, "data"), frame)

    assert parts(with_writer) == parts(with_pandas)


@pytest.mark.parametrize("frame", FRAMES.values(), ids=FRAMES.keys())
def test_write_frame_body_matches_pandas_without_labels(frame):
    def with_pandas(buffer):
        with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
            frame.to_excel(
                writer, sheet_name="data", index=False, header=False, startrow=1, startcol=2,
            )

    def with_writer(buffer):
        with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
            write_frame_body(add_worksheet(writer.book, "data"), frame, 1, 2)

    assert parts(with_writer) == parts(with_pandas)


def test_write_frame_rejects_frames_larger_than_a_worksheet_like_pandas():
    frame = pd.DataFrame(np.zeros((1, excel_writing.MAX_COLUMNS + 1)))
    workbook = Workbook(io.BytesIO())
    with pytest.raises(ValueError, match="This sheet is too large!"):
        write_frame(workbook, workbook.add_worksheet(), frame)
    with pytest.raises(ValueError, match="This sheet is too large!"):
        write_frame_body(workbook.add_worksheet(), frame, 0, 0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (np.nan, ""), (None, ""), (pd.NA, ""), (np.inf, "inf"), (-np.inf, "-inf"),
        (np.float64(0.5), 0.5), (np.int64(3), 3), (np.bool_(True), True), ("text", "text"),
    ],
)
def test_excel_value_converts_like_pandas(value, expected):
    converted = excel_value(value)
    assert converted == expected
    assert type(converted) is type(expected)


def fill_cells(workbook: Workbook, sheet) -> None:
    """Every kind of cell, including numbers styled by their row or column."""
    bold = workbook.add_format({"bold": True})
    sheet.set_row(3, None, bold)
    sheet.set_row(4, 20)
    sheet.set_column(5, 5, None, bold)
    sheet.set_column(6, 6, 12)
    numbers = [0.1, 1 / 3, -2.5e-300, 1e300, 7, -12, 2**63 + 5, 0.0, 1234567890.0987654]
    for row in range(8):
        for col, number in enumerate(numbers):
            sheet.write_number(row, col, number * (row + 1))
    sheet.write_number(0, 10, 4.5, bold)
    sheet.write_string(1, 10, "text & <markup>")
    sheet.write_blank(2, 10, None, bold)
    sheet.write_formula(3, 10, "=A1+B1", None, 0.43)
    sheet.write_boolean(4, 10, True)
    sheet.write_datetime(5, 10, datetime(2026, 1, 2, 3, 4, 5), workbook.add_format({"num_format": "yyyy-mm-dd"}))
    sheet.write_rich_string(6, 10, "a", bold, "b", "c")
    sheet.write_url(7, 10, "https://example.com")
    # Rows with formatting or comments alone, and cells written out of order.
    sheet.set_row(9, 30)
    sheet.write_comment(11, 2, "a note")
    sheet.write_comment(1, 3, "on a row with cells")
    sheet.write_number(12, 4, 2.5)
    sheet.write_number(12, 1, 0.5)


def test_fast_rows_write_sheets_without_cells_as_xlsxwriter_does():
    def build(add):
        def run(buffer):
            workbook = Workbook(buffer)
            add(workbook, "empty")
            add(workbook, "formatted rows").set_row(2, 30)
            add(workbook, "comments").write_comment(4, 1, "only a note")
            workbook.close()
        return run

    stock = build(lambda workbook, name: workbook.add_worksheet(name))
    assert parts(build(add_worksheet)) == parts(stock)


@pytest.mark.parametrize(
    ("options", "row"),
    [({}, 1), ({}, excel_writing.MAX_ROWS - 3), ({}, -1), ({"constant_memory": True}, 1)],
    ids=["inside the sheet", "past its last row", "before its first row", "constant memory"],
)
def test_write_numbers_stores_what_write_column_stores(options, row):
    numbers = [0.5, 3, -1e-300, 2**63 + 5, 0.0, 1 / 3]

    def build(write):
        def run(buffer):
            workbook = Workbook(buffer, options)
            sheet = add_worksheet(workbook, "data")
            sheet.write_number(0, 1, 9)
            write(sheet)
            workbook.close()
        return run

    stock = build(lambda sheet: sheet.write_column(row, 0, numbers))
    assert parts(build(lambda sheet: write_numbers(sheet, row, 0, numbers))) == parts(stock)


def test_fast_number_cells_write_what_xlsxwriter_writes():
    def build(add):
        def run(buffer):
            workbook = Workbook(buffer)
            fill_cells(workbook, add(workbook, "data"))
            workbook.close()
        return run

    stock = build(lambda workbook, name: workbook.add_worksheet(name))
    assert parts(build(add_worksheet)) == parts(stock)


def test_fast_chart_caches_write_what_xlsxwriter_writes():
    # XlsxWriter caches a series as numbers when every value parses as one:
    # numeric text, possibly with control characters float() ignores and the
    # cache must escape.
    numeric = [
        0.1, 1 / 3, -2.5e-300, 7, None, "12.5", "\x1f3", "4\x0b", "\x1c5\x1d",
        "inf", "-Infinity", "nan", "1e3", "+.5", True,
    ]
    # Any other text makes it a text cache.
    text = [0.1, None, "", " 1\x1f", "1_000", "_x0041_", "a&b", "<1>", "not a number"]

    def build(add_chart):
        def run(buffer):
            workbook = Workbook(buffer)
            sheet = workbook.add_worksheet("data")
            for column, values in enumerate((numeric, text), start=1):
                for row, value in enumerate(values, start=1):
                    sheet.write_number(row, 0, row * 10)
                    if value is not None:
                        sheet.write(row, column, value)
            sheet.write_formula(len(numeric) + 1, 0, "=1+1", None, 2)
            sheet.write_formula(len(numeric) + 1, 1, "=1+2", None, 3)
            chart = add_chart(workbook)
            last = len(numeric) + 1
            for column in (0, 1, 2):
                chart.add_series({
                    "categories": ["data", 1, 0, last, 0],
                    "values": ["data", 1, column, last, column],
                })
            # Text x values are cached as text, numeric ones as numbers.
            chart.add_series({
                "categories": ["data", 1, 2, last, 2], "values": ["data", 1, 0, last, 0],
            })
            # A range outside the written cells caches nothing.
            chart.add_series({"categories": ["data", 50, 0, 52, 0], "values": ["data", 50, 1, 52, 1]})
            sheet.insert_chart(2, 4, chart)
            workbook.close()
        return run

    stock = build(lambda workbook: workbook.add_chart({"type": "scatter", "subtype": "smooth"}))
    assert parts(build(add_scatter_chart)) == parts(stock)


def test_shortcuts_are_used_with_this_xlsxwriter():
    # Otherwise the tests above compare XlsxWriter with itself, and exports
    # silently lose their speed after an XlsxWriter upgrade.
    workbook = Workbook(io.BytesIO())
    sheet = add_worksheet(workbook, "data")
    chart = add_scatter_chart(workbook)
    assert "_write_rows" in vars(sheet)
    assert {"_write_num_cache", "_get_data_type"} <= set(vars(chart))
    write_numbers(sheet, 0, 0, [1.5])
    assert sheet.table[0][0] == (1.5, None)


def test_shortcuts_are_skipped_without_xlsxwriter_internals(monkeypatch):
    monkeypatch.setattr(excel_writing, "_FAST_NUM_CACHE", False)
    monkeypatch.setattr(excel_writing, "_FAST_DATA_TYPE", False)
    monkeypatch.setattr(excel_writing, "_NUMBER_CELL", None)
    workbook = Workbook(io.BytesIO())
    sheet = add_worksheet(workbook, "data")
    chart = add_scatter_chart(workbook)
    assert "_write_rows" not in vars(sheet)
    assert not {"_write_num_cache", "_get_data_type"} & set(vars(chart))
    write_numbers(sheet, 0, 0, [1.5, 2])
    assert sheet.table[1][0] == (2, None)
