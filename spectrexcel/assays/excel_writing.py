"""Write cells and charts with XlsxWriter faster, producing identical workbooks.

``DataFrame.to_excel`` builds, styles and converts one Python object per cell,
which dominated export time for spectrum families of several hundred
thousand values. These helpers write whole columns with XlsxWriter instead
and keep the workbook identical: the same cell values, types, header style
and order of writes (which numbers the shared strings).

Values follow pandas' conversion: missing values leave the cell blank,
infinities are written as the text ``inf`` or ``-inf``, and other values keep
their number, boolean or text type. Date and time values are not supported;
the parsed spectra never contain them.

Storing and saving these values otherwise goes through generic XlsxWriter
code once per value. `write_numbers` stores number columns as XlsxWriter
does; `add_worksheet` and `add_scatter_chart` give the plain numbers of sheets
and chart value caches shortcuts that write the same markup, leaving every
other cell and value to XlsxWriter. The shortcuts rely on XlsxWriter
internals; without them, its own code is used throughout.
"""

import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from math import isfinite
from types import MethodType
from typing import Any, cast

import numpy as np
import pandas as pd
import xlsxwriter.worksheet
from pandas.api.types import is_bool, is_float, is_integer, is_scalar
from xlsxwriter import Workbook
from xlsxwriter.chart import Chart
from xlsxwriter.chart_scatter import ChartScatter
from xlsxwriter.utility import xl_col_to_name
from xlsxwriter.worksheet import Worksheet

# pandas' ExcelFormatter.header_style, as pandas converts it for XlsxWriter.
HEADER_FORMAT = {
    "bold": True,
    "align": "center",
    "valign": "top",
    "top": 1,
    "right": 1,
    "bottom": 1,
    "left": 1,
}
# pandas refuses frames larger than an Excel worksheet instead of truncating.
MAX_ROWS = 1_048_576
MAX_COLUMNS = 16_384


def excel_value(value: Any) -> Any:
    """Convert one value as pandas does before writing it to a cell."""
    if is_scalar(value) and pd.isna(value):
        return ""
    if is_float(value):
        if value == np.inf:
            return "inf"
        if value == -np.inf:
            return "-inf"
        return float(value)
    if is_bool(value):
        return bool(value)
    if is_integer(value):
        return int(value)
    return value if isinstance(value, str) else str(value)


def check_size(frame: pd.DataFrame) -> None:
    rows, columns = frame.shape
    if rows > MAX_ROWS or columns > MAX_COLUMNS:
        raise ValueError(
            f"This sheet is too large! Your sheet size is: {rows}, {columns} "
            f"Max sheet size is: {MAX_ROWS}, {MAX_COLUMNS}"
        )


def write_numbers(sheet: Worksheet, row: int, column: int, numbers: list[Any]) -> None:
    """``sheet.write_column(row, column, numbers)`` for finite Python floats and ints.

    The cells are stored as XlsxWriter's number writer stores them, without
    its per-value dispatch and checks, which these numbers would all pass.
    """
    table = getattr(sheet, "table", None)
    last = row + len(numbers) - 1
    if (
        not numbers
        or _NUMBER_CELL is None
        or not isinstance(table, defaultdict)
        or getattr(sheet, "constant_memory", True)
        or getattr(sheet, "write_handlers", True)
        or not callable(getattr(sheet, "_check_dimensions", None))
        # Records the first and last cell's position in the sheet's extent.
        or sheet._check_dimensions(row, column)
        or sheet._check_dimensions(last, column)
    ):
        sheet.write_column(row, column, numbers)
        return
    number_cell = _NUMBER_CELL
    for cell_row, number in zip(range(row, last + 1), numbers):
        table[cell_row][column] = number_cell(number, None)


def write_values(sheet: Worksheet, row: int, column: int, values: Sequence[Any]) -> None:
    """Write `values` down one column, starting at (`row`, `column`)."""
    if all(
        (value.__class__ is float and isfinite(value)) or value.__class__ is int
        for value in values
    ):
        write_numbers(sheet, row, column, list(values))
        return
    for offset, value in enumerate(values):
        sheet.write(row + offset, column, excel_value(value))


def write_frame_body(sheet: Worksheet, frame: pd.DataFrame, row: int, column: int) -> None:
    """Write the frame's values without labels, column by column as pandas does."""
    check_size(frame)
    for offset in range(frame.shape[1]):
        series = frame.iloc[:, offset]
        dtype = series.dtype
        # NumPy integers and finite floats become Python numbers unchanged;
        # nullable and object columns may hold missing values to blank out.
        if isinstance(dtype, np.dtype) and (
            dtype.kind in "iu" or (dtype.kind == "f" and np.isfinite(series.to_numpy()).all())
        ):
            write_numbers(sheet, row, column + offset, series.tolist())
        else:
            write_values(sheet, row, column + offset, series.tolist())


def write_frame(workbook: Workbook, sheet: Worksheet, frame: pd.DataFrame) -> None:
    """Write the frame like ``frame.to_excel(index=True, header=True)``.

    Column labels and the index, with its name in the corner cell, are bold
    and framed in pandas' header style.
    """
    check_size(frame)
    header = workbook.add_format(HEADER_FORMAT)
    for offset, label in enumerate(frame.columns.tolist(), start=1):
        sheet.write(0, offset, excel_value(label), header)
    if frame.index.name:
        sheet.write(0, 0, excel_value(frame.index.name), header)
    for offset, label in enumerate(frame.index.tolist(), start=1):
        sheet.write(offset, 0, excel_value(label), header)
    write_frame_body(sheet, frame, 1, 1)


# The cell type XlsxWriter stores numbers as.
_NUMBER_CELL = getattr(xlsxwriter.worksheet, "CellNumberTuple", None)
_COLUMN_NAMES: dict[int, str] = {}


def _column_name(column: int) -> str:
    name = _COLUMN_NAMES.get(column)
    if name is None:
        name = _COLUMN_NAMES.setdefault(column, xl_col_to_name(column))
    return name


def _write_rows(self: Worksheet) -> None:
    """XlsxWriter's ``Worksheet._write_rows`` with a shortcut for plain numbers.

    Each row's numbers without a cell, row or column format are written as
    XlsxWriter writes them, in one piece; rows and other cells are left to
    XlsxWriter. Rows and cells are visited in the same order, and cells
    outside the sheet's extent skipped, as XlsxWriter does.
    """
    self._calculate_spans()
    table = self.table
    set_rows = self.set_rows
    col_info = self.col_info
    first_row, last_row = self.dim_rowmin, self.dim_rowmax
    # Unset only in sheets without cells, which have formatted rows alone.
    first_column = cast(int, self.dim_colmin)
    last_column = cast(int, self.dim_colmax)
    fh = self.fh
    # XlsxWriter writes rows only into its open file, for sheets with rows.
    assert fh is not None
    assert first_row is not None and last_row is not None
    number_cell = _NUMBER_CELL
    column_names = _COLUMN_NAMES
    for row in range(first_row, last_row + 1):
        # Read for every row, as XlsxWriter does: the table adds empty rows.
        cells = table[row]
        if not (row in set_rows or row in self.comments or cells):
            continue
        span = self.row_spans.get(int(row / 16))
        if not cells:
            # Formatting or comments only.
            self._write_empty_row(row, span, set_rows[row])
            continue
        if row in set_rows:
            self._write_row(row, span, set_rows[row])
            plain_row = False
        else:
            self._write_row(row, span)
            plain_row = True
        reference_row = row + 1
        pieces: list[str] = []
        for column in sorted(cells):
            if column < first_column or column > last_column:
                continue
            cell = cells[column]
            if (
                cell.__class__ is number_cell
                and cell.format is None
                and plain_row
                and column not in col_info
            ):
                name = column_names.get(column) or _column_name(column)
                pieces.append(f'<c r="{name}{reference_row}"><v>{cell.number:.16G}</v></c>')
            else:
                if pieces:
                    fh.write("".join(pieces))
                    pieces = []
                self._write_cell(row, column, cell)
        if pieces:
            fh.write("".join(pieces))
        self._xml_end_tag("row")


# The shortcut relies on these XlsxWriter internals; without them the stock
# (slower) implementation is used.
_SHEET_ATTRIBUTES = (
    "set_rows", "col_info", "comments", "table", "row_spans", "fh",
    "dim_rowmin", "dim_rowmax", "dim_colmin", "dim_colmax", "constant_memory",
)
_SHEET_METHODS = ("_write_rows", "_calculate_spans", "_write_row", "_write_empty_row",
                  "_write_cell", "_xml_end_tag")


def add_worksheet(workbook: Workbook, name: str) -> Worksheet:
    """Add a worksheet that writes its plain number cells quickly."""
    sheet = workbook.add_worksheet(name)
    if (
        _NUMBER_CELL is not None
        and all(hasattr(sheet, attribute) for attribute in _SHEET_ATTRIBUTES)
        and all(callable(getattr(sheet, method, None)) for method in _SHEET_METHODS)
        and isinstance(sheet.table, defaultdict)
        and isinstance(sheet.row_spans, dict)
        and not sheet.constant_memory
    ):
        # Bound per instance: other worksheets stay untouched.
        sheet._write_rows = MethodType(_write_rows, sheet)  # type: ignore[method-assign]
    return sheet


# Text XlsxWriter's escaping leaves unchanged, such as the "%.16g" strings it
# caches numbers as.
_UNESCAPED_TEXT = re.compile(r"[0-9A-Za-z.+-]+")


def _num_cache_xml(chart: Chart, data: Sequence[Any] | None) -> str:
    """The markup XlsxWriter's ``Chart._write_num_cache`` writes, one string per point.

    The same skipped empty cells, text that is not a number written as 0, and
    other values escaped as XlsxWriter escapes them.
    """
    count = len(data) if data else 0
    points = []
    for index, token in enumerate(data or ()):
        if token is None:
            continue
        if token.__class__ is not float and token.__class__ is not int:
            try:
                float(token)
            except ValueError:
                token = 0
            else:
                if token.__class__ is not str or not _UNESCAPED_TEXT.fullmatch(token):
                    token = chart._escape_control_characters(chart._escape_data(token))
        points.append(f'<c:pt idx="{index}"><c:v>{token}</c:v></c:pt>')
    return (
        '<c:numCache><c:formatCode>General</c:formatCode>'
        f'<c:ptCount val="{count}"/>{"".join(points)}</c:numCache>'
    )


def _cached_num_cache_writer(chart: Chart) -> Callable[[Sequence[Any] | None], None]:
    """A ``_write_num_cache`` for `chart` that renders each data list once.

    XlsxWriter passes the same list to every series sharing a range, such as
    the wavelengths all spectra are plotted against.
    """
    rendered: dict[int, tuple[Sequence[Any] | None, str]] = {}

    def write_num_cache(data: Sequence[Any] | None) -> None:
        cached = rendered.get(id(data))
        if cached is None or cached[0] is not data:
            # The list is kept alive with its markup, so its id stays unique.
            cached = rendered[id(data)] = (data, _num_cache_xml(chart, data))
        # XlsxWriter opens the chart's file handle before assembling its XML.
        assert chart.fh is not None
        chart.fh.write(cached[1])

    return write_num_cache


def _cached_data_type(chart: Chart) -> Callable[[Sequence[Any] | None], str]:
    """A ``_get_data_type`` for `chart` that classifies each data list once.

    XlsxWriter classifies the shared x values again for every series.
    """
    stock = chart._get_data_type
    found: dict[int, tuple[Sequence[Any] | None, str]] = {}

    def get_data_type(data: Sequence[Any] | None) -> str:
        cached = found.get(id(data))
        if cached is None or cached[0] is not data:
            cached = found[id(data)] = (data, stock(data))
        return cached[1]

    return get_data_type


# The replacements rely on these XlsxWriter internals; without them the
# stock (slower) implementations are used.
_FAST_NUM_CACHE = all(
    callable(getattr(Chart, name, None))
    for name in ("_write_num_cache", "_escape_data", "_escape_control_characters")
)
_FAST_DATA_TYPE = callable(getattr(Chart, "_get_data_type", None))


def add_scatter_chart(workbook: Workbook) -> ChartScatter:
    """Add a smooth-line scatter chart that writes its value caches quickly."""
    chart = cast(ChartScatter, workbook.add_chart({"type": "scatter", "subtype": "smooth"}))
    # Set per instance: other workbooks and chart types stay untouched.
    if _FAST_NUM_CACHE:
        chart._write_num_cache = _cached_num_cache_writer(chart)  # type: ignore[method-assign]
    if _FAST_DATA_TYPE:
        chart._get_data_type = _cached_data_type(chart)  # type: ignore[method-assign]
    return chart
