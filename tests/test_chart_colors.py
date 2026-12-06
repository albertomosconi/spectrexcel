from xml.etree import ElementTree
from zipfile import ZipFile

import pandas as pd

from tests.xml_helpers import chart_xml

from spectrexcel.assays.chart_colors import series_colors
from spectrexcel.assays.titolazione import export_binding


def brightness(color: str) -> int:
    return sum(int(color[i:i + 2], 16) for i in (1, 3, 5))


def test_series_colors_shade_accent_from_dark_to_light():
    colors = series_colors(3)

    assert colors[1] == "#9BBB59"
    assert brightness(colors[0]) < brightness(colors[1]) < brightness(colors[2])
    assert series_colors(0) == []
    assert series_colors(1) == ["#9BBB59"]


def test_exported_series_lines_have_explicit_color_and_width(tmp_path):
    dataframe = pd.DataFrame([
        {"#Sample": sample, "190": 0.1 * sample, "191": 0.2 * sample}
        for sample in (1, 2, 3)
    ])
    output = tmp_path / "colors.xlsx"

    export_binding(dataframe, output, 190, 191, 0.0, 1.0)

    ns = {
        "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    }
    with ZipFile(output) as workbook:
        chart = ElementTree.fromstring(chart_xml(workbook, "data"))
    lines = chart.findall(".//c:ser/c:spPr/a:ln", ns)
    assert [line.get("w") for line in lines] == ["15875"] * 3
    assert [
        "#" + (line.find("a:solidFill/a:srgbClr", ns).get("val") or "")
        for line in lines
    ] == series_colors(3)
