import re
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

import pandas as pd
import pytest
from xlsxwriter import Workbook

from tests.xml_helpers import chart_part, related_parts

from spectrexcel.assays.chart_style import (
    CHART_STYLE_REL, CHART_STYLE_TYPE, COLOR_STYLE_REL, COLOR_STYLE_TYPE, COLOR_STYLE_XML,
    complete_chart_xml, use_chart_style,
)
from spectrexcel.assays.cinetiche import export_kinetics
from spectrexcel.assays.excel_writing import add_scatter_chart
from spectrexcel.assays.famiglia_di_spettri import export_spectrum_family
from spectrexcel.assays.titolazione import export_binding
from spectrexcel.assays.workbook_merge import save_export

CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
CS = {"cs": "http://schemas.microsoft.com/office/drawing/2012/chartStyle",
      "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
SPECTRA = pd.DataFrame({0: [0.2, 0.1], 10: [0.3, 0.1]}, index=[300, 800])


def kinetics(path: Path) -> None:
    export_kinetics([("sample", SPECTRA)], path, 300, 800)


def spectrum_family(path: Path) -> None:
    export_spectrum_family(SPECTRA, Path("input.KD"), path)


def binding(path: Path) -> None:
    dataframe = pd.DataFrame([{"#Sample": "a", "190": 0.1, "191": 0.2}, {"#Sample": "b", "190": 0.3, "191": 0.4}])
    export_binding(dataframe, path, 190, 191, 0.0, 1.0)


def content_types(archive: ZipFile) -> dict[str, str]:
    types = ElementTree.fromstring(archive.read("[Content_Types].xml"))
    return {item.get("PartName", ""): item.get("ContentType", "") for item in types.iter(f"{CT}Override")}


def style_parts(archive: ZipFile, sheet: str) -> tuple[str, str, str]:
    """Check the chart's style parts are linked and typed; return chart, style, colors XML."""
    chart = chart_part(archive, sheet)
    related = related_parts(archive, chart)
    assert set(related) == {CHART_STYLE_REL, COLOR_STYLE_REL}
    types = content_types(archive)
    assert types["/" + related[CHART_STYLE_REL]] == CHART_STYLE_TYPE
    assert types["/" + related[COLOR_STYLE_REL]] == COLOR_STYLE_TYPE
    return (
        archive.read(chart).decode(),
        archive.read(related[CHART_STYLE_REL]).decode(),
        archive.read(related[COLOR_STYLE_REL]).decode(),
    )


def style_line_width(style: str) -> str | None:
    line = ElementTree.fromstring(style).find("cs:dataPointLine/cs:spPr/a:ln", CS)
    assert line is not None
    return line.get("w")


@pytest.mark.parametrize(("export", "line_width"), [
    (kinetics, "15875"), (spectrum_family, "12700"), (binding, "15875"),
])
def test_exported_charts_have_a_chart_style_with_their_line_width(tmp_path, export, line_width):
    # Excel's Change Colors gallery resets series lines to the chart style's
    # width; without a chart style it used Excel 2007's 2.25 pt.
    output = tmp_path / "export.xlsx"

    export(output)

    with ZipFile(output) as archive:
        chart, style, colors = style_parts(archive, "data")
    assert set(re.findall(r'<c:ser>.*?<a:ln w="(\d+)"', chart, re.S)) == {line_width}
    assert style_line_width(style) == line_width
    # Temporary part files are written in text mode, as XlsxWriter writes its own.
    assert colors.replace("\r\n", "\n") == COLOR_STYLE_XML


def test_exported_charts_spell_out_every_format(tmp_path):
    # Excel drops the style parts of a chart that leaves any of these unset.
    output = tmp_path / "export.xlsx"
    kinetics(output)
    with ZipFile(output) as archive:
        chart, _style, _colors = style_parts(archive, "data")

    shapes = re.findall(r"<c:spPr>(.*?)</c:spPr>", chart, re.S)
    assert len(shapes) == 9  # series, 3 titles, 2 axes, plot area, legend, chart area
    for shape in shapes:
        assert re.fullmatch(r"(<a:noFill/>|<a:solidFill>.*?</a:solidFill>)?<a:ln\b.*?<a:effectLst/>", shape, re.S)
    for body in re.findall(r"<a:bodyPr\b[^>]*/>", chart):
        for name in ("rot", "spcFirstLastPara", "vertOverflow", "vert", "wrap", "anchor", "anchorCtr"):
            assert f' {name}="' in body, body
    characters = re.findall(r"<a:defRPr\b[^>]*>.*?</a:defRPr>", chart, re.S)
    assert len(characters) == 9  # rich text and text properties of 3 titles, 2 axes, legend
    for character in characters:
        for name in ("sz", "b", "i", "u", "strike", "kern", "baseline"):
            assert f' {name}="' in character, character
        assert re.search(r"<a:solidFill>.*</a:solidFill><a:latin [^>]*/><a:ea [^>]*/><a:cs [^>]*/></a:defRPr>$", character)
    for title in re.findall(r"<c:(?:title|legend)>.*?</c:(?:title|legend)>", chart, re.S):
        assert re.search(r'<c:overlay val="0"/><c:spPr>.*?</c:spPr><c:txPr>.*?</c:txPr></c:(title|legend)>$', title)
    chart_title = re.search(r"<c:chart><c:title>.*?</c:title>", chart, re.S)
    assert chart_title is not None and chart_title.group(0).count(' spc="0"') == 2
    assert '<c:scatterStyle val="smoothMarker"/><c:varyColors val="0"/>' in chart
    assert complete_chart_xml(chart) == chart


def test_completion_keeps_set_formats_and_adds_excel_2007_defaults(tmp_path):
    # The export sets these; Excel 2007 drew the rest as below.
    output = tmp_path / "chart.xlsx"
    workbook = Workbook(output)
    sheet = workbook.add_worksheet()
    sheet.write_column(0, 0, [1, 2])
    chart = add_scatter_chart(workbook)
    chart.add_series({"categories": "=Sheet1!$A$1:$A$2", "values": "=Sheet1!$A$1:$A$2", "line": {"width": 1.25, "color": "#123456"}})
    chart.set_title({"name": "title", "name_font": {"size": 14, "bold": False, "color": "gray"}})
    chart.set_y_axis({"name": "absorbance"})
    chart.set_chartarea({"border": {"none": True}})
    use_chart_style(workbook, chart)
    sheet.insert_chart(0, 2, chart)
    workbook.close()

    with ZipFile(output) as archive:
        xml = archive.read("xl/charts/chart1.xml").decode()

    title = re.search(r"<c:chart><c:title>.*?</c:title>", xml, re.S)
    assert title is not None
    assert '<a:defRPr sz="1400" b="0" i="0" u="none" strike="noStrike" kern="1200" spc="0" baseline="0">' in title.group(0)
    assert '<a:srgbClr val="808080"/>' in title.group(0)
    y_axis = re.search(r'<c:valAx><c:axId val="\d+"/><c:scaling>.*?<c:axPos val="l"/>.*?</c:valAx>', xml, re.S)
    assert y_axis is not None
    assert 'rot="-5400000"' in y_axis.group(0)
    assert '<a:defRPr sz="1000" b="1" ' in y_axis.group(0)  # axis title
    assert 'rot="-60000000"' in y_axis.group(0)  # tick labels, rotated automatically
    assert '<a:ln w="15875"><a:solidFill><a:srgbClr val="123456"/></a:solidFill></a:ln><a:effectLst/>' in xml
    assert xml.endswith(
        '</c:chart><c:spPr><a:solidFill><a:schemeClr val="bg1"/></a:solidFill><a:ln><a:noFill/></a:ln>'
        "<a:effectLst/></c:spPr><c:printSettings>", 0, xml.index("<c:headerFooter/>")
    )


@pytest.mark.parametrize("in_memory", [False, True])
def test_only_styled_charts_get_style_parts(tmp_path, in_memory):
    output = tmp_path / "charts.xlsx"
    workbook = Workbook(output, {"in_memory": in_memory})
    sheet = workbook.add_worksheet()
    sheet.write_column(0, 0, [1, 2])
    for index, styled in enumerate((False, True)):
        chart = add_scatter_chart(workbook)
        chart.add_series({"categories": "=Sheet1!$A$1:$A$2", "values": "=Sheet1!$A$1:$A$2", "line": {"width": 1}})
        if styled:
            use_chart_style(workbook, chart)
        sheet.insert_chart(index * 20, 2, chart)
    workbook.close()

    with ZipFile(output) as archive:
        names = set(archive.namelist())
        types = content_types(archive)
        plain = archive.read("xl/charts/chart1.xml").decode()
        styled_chart = archive.read("xl/charts/chart2.xml").decode()
        assert related_parts(archive, "xl/charts/chart2.xml") == {
            CHART_STYLE_REL: "xl/charts/style2.xml", COLOR_STYLE_REL: "xl/charts/colors2.xml",
        }
        assert style_line_width(archive.read("xl/charts/style2.xml").decode()) == "12700"
    assert {name for name in names if re.search(r"/(style|colors)\d|charts/_rels", name)} == {
        "xl/charts/style2.xml", "xl/charts/colors2.xml", "xl/charts/_rels/chart2.xml.rels",
    }
    assert types["/xl/charts/style2.xml"] == CHART_STYLE_TYPE
    assert types["/xl/charts/colors2.xml"] == COLOR_STYLE_TYPE
    assert "<a:effectLst/>" not in plain
    assert "<a:effectLst/>" in styled_chart


def test_appended_charts_keep_their_chart_style_and_export_font(tmp_path):
    target = tmp_path / "existing.xlsx"
    binding(target)

    save_export(kinetics, target, append=True)

    with ZipFile(target) as archive:
        style_parts(archive, "data")
        chart, style, colors = style_parts(archive, "data 2")
    assert style_line_width(style) == "15875"
    # Temporary part files are written in text mode, as XlsxWriter writes its own.
    assert colors.replace("\r\n", "\n") == COLOR_STYLE_XML
    # The appended chart keeps the export's font whatever the workbook's theme.
    assert "+mn-lt" not in chart
    assert chart.count('<a:latin typeface="Calibri"/>') == 10  # every text, and the chart default
