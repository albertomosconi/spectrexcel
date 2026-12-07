import re
import struct
from bisect import bisect_left, bisect_right
from pathlib import Path
from collections.abc import Callable, Sequence

import numpy as np
import pandas as pd

from spectrexcel.i18n import _

WAVELENGTH_MIN = 190
WAVELENGTH_MAX = 1100
WAVELENGTH_COUNT = WAVELENGTH_MAX - WAVELENGTH_MIN + 1
SPECTRUM_BYTES = WAVELENGTH_COUNT * 8


class ParseError(Exception):
    pass


def _any_within(sorted_positions: Sequence[int], start: int, end: int) -> bool:
    """Whether any position satisfies ``start <= position < end``."""
    index = bisect_left(sorted_positions, start)
    return index < len(sorted_positions) and sorted_positions[index] < end


def _read_spectra(contents: bytes, starts: list[int]) -> np.ndarray:
    """Little-endian absorbances, one row per spectrum starting at each offset."""
    spectra = np.empty((len(starts), WAVELENGTH_COUNT))
    for row, start in enumerate(starts):
        spectra[row] = np.frombuffer(contents, "<f8", WAVELENGTH_COUNT, start)
    return spectra


def parse_txt_file(filepath: Path, *, contents: bytes | None = None) -> pd.DataFrame:
    try:
        if contents is None:
            contents = filepath.read_bytes()
    except OSError as error:
        raise ParseError(
            _("Unable to read file contents: {error}").format(error=error)
        ) from error
    # Decode identically on every OS: UTF-8, else the instrument PC's ANSI bytes.
    try:
        text = contents.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = contents.decode("latin1")

    text = re.sub(r"[ \t]+", " ", text.strip())
    lines = text.splitlines()
    if len(lines) < 2:
        raise ParseError(_("Unable to read file contents: no spectra found."))

    first_line = lines[0]
    if re.fullmatch(r'"[^"\n]+"(?: "[^"\n]+")+', first_line) is None:
        raise ParseError(_("Unable to read file contents: invalid text table."))
    first_line = re.sub(r"<(\d+) nm>", r"\g<1>", first_line)
    columns = first_line[1:-1].split('" "')
    rows = [line.split() for line in lines[1:]]
    if "WL Result" not in columns or any(not row or len(row) > len(columns) for row in rows):
        raise ParseError(_("Unable to read file contents: invalid text table."))
    padded = [row + [None] * (len(columns) - len(row)) for row in rows]
    kept = [index for index, name in enumerate(columns) if name != "WL Result"]
    try:
        # pd.to_numeric on each column's raw cells, as DataFrame.apply would
        # call it, without building an intermediate frame and Series.
        cells = list(zip(*padded))
        df = pd.DataFrame(
            {
                position: pd.to_numeric(np.array(cells[index], dtype=object))
                for position, index in enumerate(kept)
            },
            index=pd.RangeIndex(len(padded)),
        )
        df.columns = pd.Index([columns[index] for index in kept])
        return df
    except ValueError as error:
        raise ParseError(
            _("Unable to read file contents: invalid text table.")
        ) from error


def parse_sd_file(filepath: Path, *, contents: bytes | None = None) -> pd.DataFrame:

    if filepath.suffix.upper() != ".SD":
        raise ParseError(_("Invalid file extension"))

    try:
        if contents is None:
            contents = filepath.read_bytes()
    except OSError as error:
        raise ParseError(
            _("Unable to read file contents: {error}").format(error=error)
        ) from error

    headers = {
        "S a m p l e N a m e ": (
            b"\x53\x00\x61\x00\x6d\x00\x70\x00\x6c\x00\x65"
            b"\x00\x4e\x00\x61\x00\x6d\x00\x65\x00",
            28,
            b"\x09",
        ),
        "(`DataType": (b"\x28\x60\x44\x61\x74\x61\x54\x79\x70\x65", 33, b"\x02"),
    }
    header, spacing, end_char = next(
        (values for values in headers.values() if contents.find(values[0], 0) != -1),
        (None, 0, b""),
    )

    wide_names = header == headers["S a m p l e N a m e "][0]
    position = 0
    out = []
    sample_regions = []
    while header is not None:
        header_idx = contents.find(header, position)
        if header_idx == -1:
            break

        start_idx = header_idx + spacing
        end_idx = contents.find(end_char, start_idx)
        next_name_idx = contents.find(header, start_idx)
        if end_idx == -1 or 0 <= next_name_idx < end_idx:
            raise ParseError(
                _("Unable to read file contents: unterminated sample name.")
            )

        out.append(
            decode_string_with_fallback(contents[start_idx:end_idx], wide=wide_names)
        )
        sample_regions.append((header_idx, end_idx + 1))
        position = end_idx

    df = pd.DataFrame([[s] for s in out], columns=["#Sample"])
    # Name regions are found left to right and never overlap, so their starts
    # and ends are both sorted.
    sample_starts = [start for start, _end in sample_regions]
    sample_ends = [end for _start, end in sample_regions]
    sample_start_by_end = dict(zip(sample_ends, sample_starts))

    def find_spectrum_header(marker: bytes, position: int) -> int:
        # Sample names may contain literal (AU), including its UTF-16 signature.
        header_idx = contents.find(marker, position)
        while header_idx != -1:
            region = bisect_right(sample_starts, header_idx) - 1
            if region < 0 or header_idx >= sample_ends[region]:
                return header_idx
            header_idx = contents.find(marker, sample_ends[region])
        return -1

    headers = {
        "( A U ) ": (b"\x28\x00\x41\x00\x55\x00\x29\x00", 17),
        "(AU) ": (b"\x28\x41\x55\x29\x00", 5),
    }
    for _key, (header, spacing) in headers.items():
        if find_spectrum_header(header, 0) != -1:
            break
    else:
        raise ParseError(_("Unable to read file contents: no headers found."))

    # Recover a contiguous tail of complete spectra and known name metadata.
    # Legacy exports may put names after their spectrum payloads. This
    # detects an unlabeled next record swallowed by a truncated payload, without
    # interpreting arbitrary (AU) bytes inside absorbances as record headers.
    spectrum_boundaries = []
    record_end = len(contents)
    record_size = spacing + SPECTRUM_BYTES
    while record_end:
        name_start = sample_start_by_end.get(record_end)
        if name_start is not None:
            record_end = name_start
            continue
        if record_end < record_size:
            break
        record_start = record_end - record_size
        if not contents.startswith(header, record_start):
            break
        spectrum_boundaries.append(record_start)
        record_end = record_start
    # Collected from the end of the file backwards.
    spectrum_boundaries.reverse()

    position = 0
    spectrum_starts = []
    while True:
        header_idx = find_spectrum_header(header, position)
        if header_idx == -1:
            break

        start_idx = header_idx + spacing
        end_idx = start_idx + SPECTRUM_BYTES
        if (
            end_idx > len(contents)
            or _any_within(sample_starts, start_idx, end_idx)
            or _any_within(spectrum_boundaries, start_idx, end_idx)
        ):
            raise ParseError(_("Unable to read file contents: truncated spectrum."))

        spectrum_starts.append(start_idx)
        position = end_idx

    # Keep legacy label ordering; missing label entries must not discard
    # complete spectra. More labels than spectra still indicates missing data.
    if not spectrum_starts or len(df) > len(spectrum_starts):
        raise ParseError(
            _("Unable to read file contents: sample and spectrum counts differ.")
        )
    spectra = pd.DataFrame(
        _read_spectra(contents, spectrum_starts),
        columns=range(WAVELENGTH_MIN, WAVELENGTH_MAX + 1),
    )
    df = pd.concat([df, spectra], axis=1)

    for i in range(len(df)):
        if pd.isna(df.at[i, "#Sample"]) or df.at[i, "#Sample"] == "":
            df.at[i, "#Sample"] = i + 1

    return df


def parse_kd_file(filepath: Path, *, contents: bytes | None = None) -> pd.DataFrame:

    def _extract_data(
        data: bytes, header: dict, parse_func: Callable
    ) -> tuple[list, list[int]]:
        data_list = []
        header_positions = []
        position = 0
        data_header = header["header"]
        spacing = header["spacing"]
        chunk = SPECTRUM_BYTES

        while True:
            header_idx = data.find(data_header, position)
            if header_idx == -1:
                break

            data_idx = header_idx + spacing
            data_list.append(parse_func(data, data_idx))
            header_positions.append(header_idx)
            position = data_idx + chunk

        return data_list, header_positions

    def _parse_spectratimes(data: bytes, data_start: int) -> float:
        if data_start + 8 > len(data):
            raise ParseError(
                _("Unable to read file contents: truncated acquisition time.")
            )
        return float(struct.unpack_from("<d", data, data_start)[0])

    def _parse_spectra(data, data_start: int) -> int:
        data_end = data_start + SPECTRUM_BYTES
        # Marker-shaped bytes may represent finite double absorbances; only
        # recognized time headers or complete metadata pairs delimit records.
        if data_end > len(data) or _any_within(record_positions, data_start, data_end):
            raise ParseError(_("Unable to read file contents: truncated spectrum."))
        # Absorbances are decoded together once every record is validated.
        return data_start

    if filepath.suffix.upper() != ".KD":
        raise ParseError(_("Invalid file extension"))

    try:
        if contents is None:
            contents = filepath.read_bytes()
    except OSError as error:
        raise ParseError(
            _("Unable to read file contents: {error}").format(error=error)
        ) from error

    HEADERS = {
        "NEW": (
            b"\x52\x00\x65\x00\x6c\x00\x54\x00\x69\x00\x6d\x00\x65\x00",
            20,
            b"\x28\x00\x41\x00\x55\x00\x29\x00",
            17,
        ),
        "OLD": (
            b"\x52\x65\x6c\x54\x69\x6d\x65",
            21,
            b"\x28\x41\x55\x29",
            5,
        ),
    }

    for H in HEADERS.values():
        if contents.find(H[0], 0) != -1:
            break
    else:
        raise ParseError(_("Unable to read file contents: no headers found."))

    spectra_times, time_positions = _extract_data(
        contents, {"header": H[0], "spacing": H[1]}, _parse_spectratimes
    )
    boundaries = set(time_positions)
    position = contents.find(H[0])
    while position != -1:
        # A truncated compact record can make the fixed-size scanner skip the
        # next acquisition. Recover boundaries with paired time/AU metadata,
        # supporting both compact and spectrum-sized-padding layouts.
        after_time = position + H[1] + 8
        if any(
            contents.startswith(H[2], offset)
            for offset in (after_time, after_time + SPECTRUM_BYTES)
        ):
            boundaries.add(position)
        position = contents.find(H[0], position + len(H[0]))
    record_positions = sorted(boundaries)
    spectrum_starts, _spectrum_positions = _extract_data(
        contents, {"header": H[2], "spacing": H[3]}, _parse_spectra
    )
    if not spectra_times or not spectrum_starts:
        raise ParseError(_("Unable to read file contents: no spectra found."))
    if len(spectra_times) != len(spectrum_starts):
        raise ParseError(
            _("Unable to read file contents: time and spectrum counts differ.")
        )

    return pd.DataFrame(
        _read_spectra(contents, spectrum_starts).T,
        index=pd.Index(range(WAVELENGTH_MIN, WAVELENGTH_MAX + 1), name="Wavelength (nm)"),
        columns=spectra_times,
    )


def decode_string_with_fallback(byte_string: bytes, *, wide: bool = False) -> str:
    stripped = byte_string.replace(b"\x00", b"")
    # New-header names are UTF-16; names without null bytes or with an odd
    # length are narrow or unaligned and keep the byte-wise path.
    if wide and b"\x00" in byte_string and len(byte_string) % 2 == 0:
        try:
            return byte_string.decode("utf-16-le").replace("\x00", "")
        except UnicodeDecodeError:
            pass
    try:
        return stripped.decode("utf8")
    except UnicodeDecodeError:
        return stripped.decode("latin1")
