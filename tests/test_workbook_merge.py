import io
import os
import re
import stat
import tempfile
import threading
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pandas as pd
import pytest
from msoffcrypto.exceptions import InvalidKeyError
from msoffcrypto.format.ooxml import OOXMLFile
from xlsxwriter import Workbook

from tests.xml_helpers import chart_xml, required_attribute, worksheet_part, worksheet_xml

from spectrexcel import i18n
from spectrexcel.assays.cinetiche import export_kinetics
from spectrexcel.assays.export_info import SourceInfo
from spectrexcel.assays.titolazione import export_binding
from spectrexcel.assays.workbook_merge import (
    OLE_SIGNATURE, WorkbookPasswordError, _drop_tab_selected, _explicit_chart_defaults, _Merge,
    append_sheets, save_export,
)

NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
STRICT_NS = "http://purl.oclc.org/ooxml/spreadsheetml/main"
PASSWORD = "pässwort 1"


@pytest.fixture(autouse=True)
def english():
    previous = i18n.get_language()
    i18n.set_language("en")
    yield
    i18n.set_language(previous)


def spectra(scale: float) -> pd.DataFrame:
    return pd.DataFrame([
        {"#Sample": f"sample-{sample}", "190": 0.1 * sample * scale, "191": 0.2 * sample * scale}
        for sample in (1, 2)
    ])


def write(dataframe: pd.DataFrame, info: bool = False):
    sources = (SourceInfo("a&b'.SD", "0" * 64),) if info else None
    return lambda path: export_binding(dataframe, path, 190, 191, 0.0, 1.0, info_sources=sources)


def sheet_names(path) -> list[str]:
    with ZipFile(path) as archive:
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    return [sheet.get("name", "") for sheet in workbook.iter(f"{{{NS['s']}}}sheet")]


def write_kinetics(path) -> None:
    """An export whose chart has a title, a legend and axis titles."""
    spectra = pd.DataFrame({0: [0.2, 0.1], 10: [0.3, 0.1]}, index=[300, 800])
    export_kinetics([("sample", spectra)], path, 300, 800)


def rewrite_parts(path, edit) -> None:
    """Rewrite a workbook, passing each part's name and bytes through `edit`."""
    with ZipFile(path) as archive:
        parts = [edit(info.filename, archive.read(info)) for info in archive.infolist()]
    with ZipFile(path, "w") as archive:
        for name, data in parts:
            archive.writestr(name, data)


def encrypt(path: Path, password: str) -> None:
    """Protect a workbook with a password, as Excel's "Encrypt with Password" does."""
    encrypted = io.BytesIO()
    OOXMLFile(io.BytesIO(path.read_bytes())).encrypt(password, encrypted)
    path.write_bytes(encrypted.getvalue())


def decrypt(path: Path, password: str) -> io.BytesIO:
    office = OOXMLFile(io.BytesIO(path.read_bytes()))
    office.load_key(password=password, verify_password=True)
    package = io.BytesIO()
    office.decrypt(package, verify_integrity=True)
    return package


def test_save_export_without_append_writes_the_file(tmp_path):
    output = tmp_path / "new.xlsx"

    save_export(write(spectra(1)), output, append=False)

    assert sheet_names(output) == ["data"]


def test_append_adds_renamed_sheets_and_keeps_existing_parts(tmp_path):
    target = tmp_path / "existing.xlsx"
    write(spectra(1), info=True)(target)
    with ZipFile(target) as archive:
        before = {name: archive.read(name) for name in archive.namelist()}

    save_export(write(spectra(2), info=True), target, append=True)

    assert sheet_names(target) == ["data", "info", "data 2", "info 2"]
    with ZipFile(target) as archive:
        for name, data in before.items():
            if name not in ("xl/workbook.xml", "xl/_rels/workbook.xml.rels",
                            "[Content_Types].xml", "xl/styles.xml"):
                assert archive.read(name) == data, name
        for name in archive.namelist():
            if name.endswith((".xml", ".rels")):
                ElementTree.fromstring(archive.read(name))
        chart = chart_xml(archive, "data 2").decode()
        sheet = ElementTree.fromstring(worksheet_xml(archive, "data 2"))
        info = ElementTree.fromstring(worksheet_xml(archive, "info 2"))
        styles = ElementTree.fromstring(archive.read("xl/styles.xml"))

    formulas = re.findall(r"<c:f>([^<]*)</c:f>", chart)
    assert formulas and all(f.startswith("'data 2'!") for f in formulas)
    assert sheet.findtext(".//s:c[@r='A2']/s:is/s:t", namespaces=NS) == "sample-1"
    assert float(sheet.findtext(".//s:c[@r='B3']/s:v", namespaces=NS) or "") == pytest.approx(0.4)
    assert info.findtext(".//s:c[@r='B7']/s:is/s:t", namespaces=NS) == "a&b'.SD"
    assert 'tabSelected' not in ElementTree.tostring(sheet).decode()
    header = info.find(".//s:c[@r='A6']", NS)
    assert header is not None
    xf = styles.findall("s:cellXfs/s:xf", NS)[int(header.get("s", "0"))]
    font = styles.findall("s:fonts/s:font", NS)[int(xf.get("fontId", "0"))]
    assert font.find("s:b", NS) is not None


def test_append_continues_sheet_numbering(tmp_path):
    target = tmp_path / "existing.xlsx"
    write(spectra(1))(target)
    save_export(write(spectra(2)), target, append=True)

    generated = tmp_path / "generated.xlsx"
    write(spectra(3))(generated)
    assert append_sheets(generated, target) == ["data 3"]
    assert sheet_names(target) == ["data", "data 2", "data 3"]


def compression(path: Path) -> set[int]:
    with ZipFile(path) as archive:
        return {info.compress_type for info in archive.infolist()}


def test_append_writes_only_its_temporary_export_uncompressed(tmp_path):
    target = tmp_path / "existing.xlsx"
    write(spectra(1))(target)
    seen = {}

    def export(path):
        # Another thread's export, saved meanwhile, is compressed as usual.
        other = tmp_path / "other.xlsx"
        thread = threading.Thread(target=write(spectra(3)), args=(other,))
        thread.start()
        thread.join()
        seen["other thread"] = compression(other)
        write(spectra(2))(path)
        seen["temporary export"] = compression(path)

    save_export(export, target, append=True)
    seen["result"] = compression(target)
    later = tmp_path / "later.xlsx"
    save_export(write(spectra(2)), later, append=False)
    seen["later export"] = compression(later)

    assert seen == {
        "other thread": {ZIP_DEFLATED},
        "temporary export": {ZIP_STORED},
        "result": {ZIP_DEFLATED},
        "later export": {ZIP_DEFLATED},
    }
    assert sheet_names(target) == ["data", "data 2"]


def test_copied_charts_spell_out_excel_2007_defaults(tmp_path):
    # XlsxWriter omits these elements; in a workbook saved by a later Excel or
    # by LibreOffice their absence deletes the axes and overlays the title and
    # legend on the plot.
    target = tmp_path / "existing.xlsx"
    write(spectra(1))(target)

    save_export(write_kinetics, target, append=True)

    with ZipFile(target) as archive:
        chart = chart_xml(archive, "data 2").decode()
    axes = re.findall(r"<c:valAx>.*?</c:valAx>", chart, re.S)
    assert len(axes) == 2
    for axis in axes:
        assert axis.count("<c:delete ") == 1
        assert '</c:scaling><c:delete val="0"/><c:axPos ' in axis
    titles = re.findall(r"<c:(?:title|legend)>.*?</c:(?:title|legend)>", chart, re.S)
    assert len(titles) == 4  # chart title, two axis titles, legend
    for title in titles:
        assert title.count("<c:overlay ") == 1
        assert '<c:layout/><c:overlay val="0"/>' in title
    assert '<c:autoTitleDeleted val="0"/><c:plotArea>' in chart
    assert re.search(r'<c:scatterStyle [^>]*/><c:varyColors val="0"/><c:ser>', chart)
    assert re.search(r'<c:lang [^>]*/><c:roundedCorners val="0"/>', chart)
    assert _explicit_chart_defaults(chart) == chart


def test_appended_sheets_keep_the_export_fonts(tmp_path):
    target = tmp_path / "existing.xlsx"
    workbook = Workbook(target, {"default_format_properties": {"font_name": "Aptos Narrow"}})
    workbook.add_worksheet("notes").write(0, 0, "kept")
    workbook.close()

    save_export(write(spectra(1), info=True), target, append=True)

    assert sheet_names(target) == ["notes", "data", "info"]
    with ZipFile(target) as archive:
        styles = ElementTree.fromstring(archive.read("xl/styles.xml"))
        sheets = {name: ElementTree.fromstring(worksheet_xml(archive, name)) for name in ("data", "info")}
        chart = chart_xml(archive, "data").decode()
    xfs = styles.findall("s:cellXfs/s:xf", NS)
    fonts = styles.findall("s:fonts/s:font", NS)

    def font_name(xf: ElementTree.Element) -> str:
        return required_attribute(fonts[int(xf.get("fontId", "0"))].find("s:name", NS), "val")

    assert font_name(xfs[0]) == "Aptos Narrow"
    for name, sheet in sheets.items():
        cells = sheet.findall(".//s:c", NS)
        assert cells, name
        for cell in cells:
            xf = xfs[int(required_attribute(cell, "s"))]
            assert font_name(xf) == "Calibri", (name, cell.get("r"))
            # A scheme font follows the workbook theme instead of its name.
            assert fonts[int(xf.get("fontId", "0"))].find("s:scheme", NS) is None
            assert xf.get("applyFont") == "1"
    assert re.search(
        r'</c:chart><c:spPr>.*?</c:spPr><c:txPr>.*?<a:latin typeface="Calibri"/>.*?</c:txPr><c:printSettings>',
        chart, re.S,
    )


def test_append_refuses_strict_workbooks_and_leaves_them_untouched(tmp_path):
    target = tmp_path / "strict.xlsx"
    write(spectra(1))(target)
    rewrite_parts(target, lambda name, data: (
        name, data.replace(NS["s"].encode(), STRICT_NS.encode()) if name == "xl/workbook.xml" else data
    ))
    before = target.read_bytes()

    with pytest.raises(ValueError, match="Strict Open XML"):
        save_export(write(spectra(2)), target, append=True)

    assert target.read_bytes() == before
    assert list(tmp_path.iterdir()) == [target]


def test_new_parts_never_share_a_name_ignoring_case(tmp_path):
    target = tmp_path / "existing.xlsx"
    write(spectra(1))(target)
    with ZipFile(target) as archive:
        sheet_part = worksheet_part(archive, "data")
    folder, name = sheet_part.rsplit("/", 1)
    renames = {
        sheet_part: f"{folder}/{name.capitalize()}",
        f"{folder}/_rels/{name}.rels": f"{folder}/_rels/{name.capitalize()}.rels",
    }
    # A content type left behind for a part that no longer exists.
    stale = '<Override PartName="/xl/drawings/drawing2.xml" ContentType="application/xml"/>'

    def edit(part, data):
        if part in ("[Content_Types].xml", "xl/_rels/workbook.xml.rels"):
            data = data.replace(f"/{name}".encode(), f"/{name.capitalize()}".encode())
        if part == "[Content_Types].xml":
            data = data.replace(b"</Types>", stale.encode() + b"</Types>")
        return renames.get(part, part), data

    rewrite_parts(target, edit)

    save_export(write(spectra(2)), target, append=True)

    with ZipFile(target) as archive:
        names = [name.casefold() for name in archive.namelist()]
        types = ElementTree.fromstring(archive.read("[Content_Types].xml"))
        assert float(
            ElementTree.fromstring(worksheet_xml(archive, "data 2"))
            .findtext(".//s:c[@r='B3']/s:v", namespaces=NS) or ""
        ) == pytest.approx(0.4)
    overrides = [
        item.get("PartName", "").casefold()
        for item in types.iter("{http://schemas.openxmlformats.org/package/2006/content-types}Override")
    ]
    assert len(names) == len(set(names))
    assert len(overrides) == len(set(overrides))
    assert sheet_names(target) == ["data", "data 2"]


def not_a_workbook(path: Path) -> None:
    path.write_bytes(b"not a workbook")


def zip_without_workbook(path: Path) -> None:
    # For example a Word document.
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        archive.writestr("word/document.xml", "<document/>")


def encrypted_zip_without_workbook(path: Path) -> None:
    zip_without_workbook(path)
    # msoffcrypto cannot encrypt packages under 4 KB; documents are larger.
    with ZipFile(path, "a") as archive:
        archive.writestr("word/media/image1.bin", bytes(8192))
    encrypt(path, PASSWORD)


def other_compound_file(path: Path) -> None:
    # The container of old .xls files and of other kinds of protection.
    path.write_bytes(OLE_SIGNATURE + bytes(1024))


@pytest.mark.parametrize("make,message", [
    (not_a_workbook, "broken.xlsx is not a valid Excel workbook (.xlsx or .xlsm)"),
    (zip_without_workbook, "broken.xlsx is not a valid Excel workbook (.xlsx or .xlsm)"),
    (encrypted_zip_without_workbook, "broken.xlsx is not a valid Excel workbook (.xlsx or .xlsm)"),
    (other_compound_file,
     "broken.xlsx cannot be opened: it uses a format or protection SpectrExcel does not support"),
])
def test_append_refuses_files_that_are_not_workbooks_before_exporting(tmp_path, make, message):
    target = tmp_path / "broken.xlsx"
    make(target)
    before = target.read_bytes()
    exported = []

    with pytest.raises(ValueError) as raised:
        save_export(exported.append, target, append=True, password=PASSWORD)

    assert str(raised.value) == message
    assert exported == []
    assert target.read_bytes() == before
    assert list(tmp_path.iterdir()) == [target]


def test_append_to_a_password_protected_workbook_keeps_it_encrypted(tmp_path):
    target = tmp_path / "secret.xlsx"
    write(spectra(1))(target)
    with ZipFile(target) as archive:
        before = {name: archive.read(name) for name in archive.namelist()}
    encrypt(target, PASSWORD)

    save_export(write(spectra(2)), target, append=True, password=PASSWORD)

    assert target.read_bytes().startswith(OLE_SIGNATURE)
    with pytest.raises(InvalidKeyError):
        decrypt(target, "wrong")
    package = decrypt(target, PASSWORD)
    assert sheet_names(package) == ["data", "data 2"]
    with ZipFile(package) as archive:
        for name, data in before.items():
            if name not in ("xl/workbook.xml", "xl/_rels/workbook.xml.rels",
                            "[Content_Types].xml", "xl/styles.xml"):
                assert archive.read(name) == data, name
        sheet = ElementTree.fromstring(worksheet_xml(archive, "data 2"))
    assert float(sheet.findtext(".//s:c[@r='B3']/s:v", namespaces=NS) or "") == pytest.approx(0.4)
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("password,message", [
    (None, "secret.xlsx is protected by a password"),
    ("wrong", "incorrect password for secret.xlsx"),
])
def test_append_to_a_password_protected_workbook_needs_its_password(tmp_path, password, message):
    target = tmp_path / "secret.xlsx"
    write(spectra(1))(target)
    encrypt(target, PASSWORD)
    before = target.read_bytes()
    exported = []

    with pytest.raises(WorkbookPasswordError) as raised:
        save_export(exported.append, target, append=True, password=password)

    assert str(raised.value) == message
    assert raised.value.path == target
    assert raised.value.wrong == (password is not None)
    # The password is checked before the export, which can be slow.
    assert exported == []
    assert target.read_bytes() == before
    assert list(tmp_path.iterdir()) == [target]


def test_decrypted_contents_never_reach_the_disk(tmp_path, monkeypatch):
    marker = "confidential-result-8461"
    target = tmp_path / "secret.xlsx"
    workbook = Workbook(target)
    workbook.add_worksheet("notes").write_string(0, 0, marker)
    workbook.close()
    # Store the parts uncompressed, so the marker shows in any plain copy.
    rewrite_parts(target, lambda name, data: (name, data))
    assert marker.encode() in target.read_bytes()
    encrypt(target, PASSWORD)
    # Temporary files, including the export's, are created inside tmp_path.
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    seen: dict[Path, list[bytes]] = {}

    def look(*paths):
        for path in map(Path, paths or tmp_path.rglob("*")):
            if path.is_file():
                seen.setdefault(path, []).append(path.read_bytes())

    real_replace, real_unlink = os.replace, os.unlink

    def replace(source, destination):
        look()
        real_replace(source, destination)

    def unlink(path, *args, **kwargs):
        look(path)
        real_unlink(path, *args, **kwargs)

    def export(path):
        look()
        write(spectra(2))(path)
        look()

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "unlink", unlink)

    save_export(export, target, append=True, password=PASSWORD)
    look()

    assert len(seen) > 1
    assert [path for path, versions in seen.items()
            if any(marker.encode() in data for data in versions)] == []
    assert marker.encode() in decrypt(target, PASSWORD).getvalue()
    assert sheet_names(decrypt(target, PASSWORD)) == ["notes", "data"]
    assert sorted(tmp_path.rglob("*")) == [target, temporary]


@pytest.mark.parametrize("change", ["wrong password", "different contents"])
def test_append_keeps_the_workbook_when_encrypting_it_again_fails(tmp_path, monkeypatch, change):
    other = tmp_path / "other.xlsx"
    write(spectra(3))(other)
    other_package = other.read_bytes()
    other.unlink()
    target = tmp_path / "secret.xlsx"
    write(spectra(1))(target)
    encrypt(target, PASSWORD)
    before = target.read_bytes()
    real_encrypt = OOXMLFile.encrypt

    def faulty_encrypt(self, password, outfile):
        if change == "wrong password":
            real_encrypt(self, password + "!", outfile)
        else:
            real_encrypt(OOXMLFile(io.BytesIO(other_package)), password, outfile)

    monkeypatch.setattr(OOXMLFile, "encrypt", faulty_encrypt)

    with pytest.raises(ValueError, match="^could not encrypt secret.xlsx again; it was not changed$"):
        save_export(write(spectra(2)), target, append=True, password=PASSWORD)

    assert target.read_bytes() == before
    assert list(tmp_path.iterdir()) == [target]


LOCKED = (
    "cannot save existing.xlsx: close it in Excel or any other program using it, "
    "and make sure it is not read-only"
)


def test_append_explains_a_workbook_open_in_another_program(tmp_path, monkeypatch):
    target = tmp_path / "existing.xlsx"
    write(spectra(1))(target)
    before = target.read_bytes()

    def locked(_source, _destination):
        # What Windows reports while Excel has the workbook open.
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(os, "replace", locked)

    with pytest.raises(ValueError) as raised:
        save_export(write(spectra(2)), target, append=True)

    assert str(raised.value) == LOCKED
    assert isinstance(raised.value.__cause__, PermissionError)
    assert target.read_bytes() == before
    assert list(tmp_path.iterdir()) == [target]


def test_append_explains_a_read_only_workbook_before_exporting(tmp_path):
    target = tmp_path / "existing.xlsx"
    write(spectra(1))(target)
    before = target.read_bytes()
    target.chmod(stat.S_IREAD)
    exported = []
    try:
        if os.access(target, os.W_OK):
            pytest.skip("this user may write read-only files")
        with pytest.raises(ValueError) as raised:
            save_export(exported.append, target, append=True)
    finally:
        target.chmod(stat.S_IREAD | stat.S_IWRITE)

    assert str(raised.value) == LOCKED
    assert exported == []
    assert target.read_bytes() == before
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("xml", [
    '<sheetView tabSelected="1" workbookViewId="0"/>',
    '<sheetView  \t\n tabSelected="1"/><sheetView tabSelected="1"/>',
    'tabSelected="1"',
    '"tabSelected="1"',
    'xtabSelected="1" _tabSelected="1" étabSelected="1"',
    '  tabSelected="1"tabSelected="1"',
    '<sheetView tabSelected="0"/>',
    '',
])
def test_dropping_tab_selection_matches_the_regular_expression(xml):
    assert _drop_tab_selected(xml) == re.sub(r'\s*\btabSelected="1"', "", xml)


def reference_sheet_xml(xml: str, strings: list[str], style_map: dict[int, int]) -> str:
    """The original one-callback-per-cell rewrite `_Merge._sheet_xml` must match."""
    def cell(match: re.Match[str]) -> str:
        attributes, body = match.group(1), match.group(2)
        if re.search(r'\bs="\d+"', attributes):
            attributes = re.sub(r'\bs="(\d+)"', lambda m: f's="{style_map[int(m.group(1))]}"', attributes)
        else:
            attributes += f' s="{style_map[0]}"'
        if body is not None and re.search(r'\bt="s"', attributes):
            index = int(re.search(r"<v>(\d+)</v>", body).group(1))  # type: ignore[union-attr]
            attributes = attributes.replace('t="s"', 't="inlineStr"')
            body = f'<is><t xml:space="preserve">{escape(strings[index])}</t></is>'
        return f"<c{attributes}/>" if body is None else f"<c{attributes}>{body}</c>"

    xml = re.sub(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", cell, xml, flags=re.S)
    xml = re.sub(r'(<row\b[^>]*?\bs=")(\d+)"', lambda m: f'{m.group(1)}{style_map[int(m.group(2))]}"', xml)
    xml = re.sub(r'(<col\b[^>]*?\bstyle=")(\d+)"', lambda m: f'{m.group(1)}{style_map[int(m.group(2))]}"', xml)
    return re.sub(r'\s*\btabSelected="1"', "", xml)


def test_sheet_rewrite_matches_the_per_cell_rewrite(tmp_path):
    path = tmp_path / "cells.xlsx"
    workbook = Workbook(path)
    sheet = workbook.add_worksheet("data")
    bold = workbook.add_format({"bold": True})
    sheet.set_row(2, None, bold)
    sheet.set_column(4, 4, None, bold)
    for row in range(6):
        for col in range(6):
            sheet.write_number(row, col, row * 10 + col + 0.5)
    sheet.write_string(0, 7, "a & <b>")
    sheet.write_string(1, 7, "a & <b>", bold)
    sheet.write_formula(2, 7, "=A1+B1", None, 3)
    sheet.write_formula(3, 7, '="x"')
    sheet.write_blank(4, 7, None, bold)
    sheet.write_boolean(5, 7, False)
    sheet.write_number(6, 0, 1.5, bold)
    sheet.write_rich_string(7, 0, "plain ", bold, "bold")
    sheet.activate()
    workbook.close()
    with ZipFile(path) as archive:
        xml = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
        strings = [
            "".join(text.text or "" for text in item.iter(f"{{{NS['s']}}}t"))
            for item in ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
        ]
    style_map = {0: 40, 1: 41, 2: 42}

    assert 'tabSelected="1"' in xml and '<c r="A1"><v>' in xml
    assert _Merge._sheet_xml(xml, strings, style_map) == reference_sheet_xml(xml, strings, style_map)
