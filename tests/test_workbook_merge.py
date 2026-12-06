import re
from xml.etree import ElementTree
from zipfile import ZipFile

import pandas as pd
import pytest

from tests.xml_helpers import chart_xml, worksheet_xml

from spectrexcel.assays.export_info import SourceInfo
from spectrexcel.assays.titolazione import export_binding
from spectrexcel.assays.workbook_merge import append_sheets, save_export

NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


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


def test_failed_append_leaves_the_target_untouched(tmp_path):
    target = tmp_path / "broken.xlsx"
    target.write_bytes(b"not a workbook")

    with pytest.raises(Exception):
        save_export(write(spectra(1)), target, append=True)

    assert target.read_bytes() == b"not a workbook"
    assert list(tmp_path.iterdir()) == [target]
