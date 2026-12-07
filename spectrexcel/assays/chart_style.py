"""Give exported charts an Excel chart style, so recolouring keeps their line width.

Excel's Change Colors gallery resets every series line to the width of the
chart's style. XlsxWriter charts only name a legacy Excel 2007 style, whose
lines are 2.25 pt, so recolouring an export made its thin lines thick. Each
chart styled here is saved with a chart style part (Excel 2013's default
scatter style, its line width set to the chart's own) and a colour style part
naming the palette its series colours come from.

Excel uses those parts only for a chart whose formatting is fully spelled out,
as Excel 2013 and later save charts: every shape with its fill, line and
effects, every text with complete body and character properties. A chart
missing any of them is read as a legacy chart and its style parts are
dropped. XlsxWriter writes just the settings it was given, so the chart XML is
completed while the workbook is saved. Text and areas left unset get the
values Excel 2007 drew for them, keeping the chart's look.
"""

import io
import re
from collections.abc import Callable
from typing import Any
from weakref import WeakKeyDictionary

from xlsxwriter import Workbook
from xlsxwriter.chart import Chart
from xlsxwriter.packager import Packager

CHART_STYLE_TYPE = "application/vnd.ms-office.chartstyle+xml"
COLOR_STYLE_TYPE = "application/vnd.ms-office.chartcolorstyle+xml"
CHART_STYLE_REL = "http://schemas.microsoft.com/office/2011/relationships/chartStyle"
COLOR_STYLE_REL = "http://schemas.microsoft.com/office/2011/relationships/chartColorStyle"

# Excel draws a legacy chart's unformatted series lines this wide (2.25 pt).
LEGACY_LINE_WIDTH = 28575

_DECLARATION = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

# Excel 2013's default style for scatter charts (style 240), as Excel saves it.
# Only the series line width (dataPointLine) is filled in per chart.
_CHART_STYLE = "".join((
    '<cs:chartStyle xmlns:cs="http://schemas.microsoft.com/office/drawing/2012/chartStyle" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" id="240">',
    '<cs:axisTitle><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:defRPr sz="1000" kern="1200"/></cs:axisTitle>',
    '<cs:categoryAxis><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="25000"/><a:lumOff val="75000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr><cs:defRPr sz="900" kern="1200"/></cs:categoryAxis>',
    '<cs:chartArea mods="allowNoFillOverride allowNoLineOverride"><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:solidFill><a:schemeClr val="bg1"/></a:solidFill><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="15000"/><a:lumOff val="85000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr><cs:defRPr sz="1000" kern="1200"/></cs:chartArea>',
    '<cs:dataLabel><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="75000"/><a:lumOff val="25000"/></a:schemeClr></cs:fontRef><cs:defRPr sz="900" kern="1200"/></cs:dataLabel>',
    '<cs:dataLabelCallout><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="dk1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:spPr><a:solidFill><a:schemeClr val="lt1"/></a:solidFill><a:ln><a:solidFill><a:schemeClr val="dk1"><a:lumMod val="25000"/><a:lumOff val="75000"/></a:schemeClr></a:solidFill></a:ln></cs:spPr><cs:defRPr sz="900" kern="1200"/><cs:bodyPr rot="0" spcFirstLastPara="1" vertOverflow="clip" horzOverflow="clip" vert="horz" wrap="square" lIns="36576" tIns="18288" rIns="36576" bIns="18288" anchor="ctr" anchorCtr="1"><a:spAutoFit/></cs:bodyPr></cs:dataLabelCallout>',
    '<cs:dataPoint><cs:lnRef idx="0"/><cs:fillRef idx="1"><cs:styleClr val="auto"/></cs:fillRef><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef></cs:dataPoint>',
    '<cs:dataPoint3D><cs:lnRef idx="0"/><cs:fillRef idx="1"><cs:styleClr val="auto"/></cs:fillRef><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef></cs:dataPoint3D>',
    '<cs:dataPointLine><cs:lnRef idx="0"><cs:styleClr val="auto"/></cs:lnRef><cs:fillRef idx="1"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="{line_width}" cap="rnd"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:round/></a:ln></cs:spPr></cs:dataPointLine>',
    '<cs:dataPointMarker><cs:lnRef idx="0"><cs:styleClr val="auto"/></cs:lnRef><cs:fillRef idx="1"><cs:styleClr val="auto"/></cs:fillRef><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></cs:spPr></cs:dataPointMarker>',
    '<cs:dataPointMarkerLayout symbol="circle" size="5"/>',
    '<cs:dataPointWireframe><cs:lnRef idx="0"><cs:styleClr val="auto"/></cs:lnRef><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="dk1"/></cs:fontRef><cs:spPr><a:ln w="9525" cap="rnd"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:round/></a:ln></cs:spPr></cs:dataPointWireframe>',
    '<cs:dataTable><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:spPr><a:noFill/><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="15000"/><a:lumOff val="85000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr><cs:defRPr sz="900" kern="1200"/></cs:dataTable>',
    '<cs:downBar><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:solidFill><a:schemeClr val="dk1"><a:lumMod val="75000"/><a:lumOff val="25000"/></a:schemeClr></a:solidFill><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:downBar>',
    '<cs:dropLine><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="35000"/><a:lumOff val="65000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:dropLine>',
    '<cs:errorBar><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:errorBar>',
    '<cs:floor><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:noFill/><a:ln><a:noFill/></a:ln></cs:spPr></cs:floor>',
    '<cs:gridlineMajor><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="15000"/><a:lumOff val="85000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:gridlineMajor>',
    '<cs:gridlineMinor><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="5000"/><a:lumOff val="95000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:gridlineMinor>',
    '<cs:hiLoLine><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="50000"/><a:lumOff val="50000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:hiLoLine>',
    '<cs:leaderLine><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="35000"/><a:lumOff val="65000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:leaderLine>',
    '<cs:legend><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:defRPr sz="900" kern="1200"/></cs:legend>',
    '<cs:plotArea mods="allowNoFillOverride allowNoLineOverride"><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef></cs:plotArea>',
    '<cs:plotArea3D mods="allowNoFillOverride allowNoLineOverride"><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef></cs:plotArea3D>',
    '<cs:seriesAxis><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:defRPr sz="900" kern="1200"/></cs:seriesAxis>',
    '<cs:seriesLine><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="35000"/><a:lumOff val="65000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:seriesLine>',
    '<cs:title><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:defRPr sz="1400" b="0" kern="1200" spc="0" baseline="0"/></cs:title>',
    '<cs:trendline><cs:lnRef idx="0"><cs:styleClr val="auto"/></cs:lnRef><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:ln w="19050" cap="rnd"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:prstDash val="sysDot"/></a:ln></cs:spPr></cs:trendline>',
    '<cs:trendlineLabel><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:defRPr sz="900" kern="1200"/></cs:trendlineLabel>',
    '<cs:upBar><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:solidFill><a:schemeClr val="lt1"/></a:solidFill><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr></cs:upBar>',
    '<cs:valueAxis><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/></a:schemeClr></cs:fontRef><cs:spPr><a:ln w="9525" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="25000"/><a:lumOff val="75000"/></a:schemeClr></a:solidFill><a:round/></a:ln></cs:spPr><cs:defRPr sz="900" kern="1200"/></cs:valueAxis>',
    '<cs:wall><cs:lnRef idx="0"/><cs:fillRef idx="0"/><cs:effectRef idx="0"/><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef><cs:spPr><a:noFill/><a:ln><a:noFill/></a:ln></cs:spPr></cs:wall>',
    "</cs:chartStyle>",
))

# Excel's "Monochromatic Palette 3": shades of accent 3, the colours chart
# style 5 gives its series and `chart_colors.series_colors` writes out.
COLOR_STYLE_XML = (
    _DECLARATION
    + '<cs:colorStyle xmlns:cs="http://schemas.microsoft.com/office/drawing/2012/chartStyle" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" meth="withinLinear" id="16">'
    '<a:schemeClr val="accent3"/></cs:colorStyle>'
)


def chart_style_xml(line_width: int) -> str:
    """Return the chart style part for series lines `line_width` EMU wide."""
    return _DECLARATION + _CHART_STYLE.replace("{line_width}", str(line_width))


# What Excel 2007 used for settings an export leaves unset.
_TEXT_COLOR = '<a:solidFill><a:schemeClr val="tx1"/></a:solidFill>'
_NO_OVERLAY = '<c:overlay val="0"/>'
_NO_FILL = "<a:noFill/>"
_NO_LINE = "<a:ln><a:noFill/></a:ln>"
_WHITE = '<a:solidFill><a:schemeClr val="bg1"/></a:solidFill>'
# The exports set every axis and border line. One left unset gets a thin line
# in the text colour, and gridlines Excel 2013's light grey.
_THIN_LINE = '<a:ln w="9525"><a:solidFill><a:schemeClr val="tx1"/></a:solidFill></a:ln>'
_LIGHT_LINE = (
    '<a:ln w="9525"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="15000"/>'
    '<a:lumOff val="85000"/></a:schemeClr></a:solidFill></a:ln>'
)

_FILL = re.compile(r"<a:noFill/>|<a:(solidFill|gradFill|blipFill|pattFill|grpFill)\b.*?</a:\1>", re.S)
_LINE = re.compile(r"<a:ln\b[^>]*/>|<a:ln\b.*?</a:ln>", re.S)
_ATTRIBUTE = re.compile(r'([\w:]+)="([^"]*)"')
_FONTS = re.compile(r"<a:(latin|ea|cs)\b[^>]*/>")
_BODY = re.compile(r"<a:bodyPr\b([^>]*?)/>")
_CHARACTER = re.compile(r"<a:defRPr\b([^>]*?)(?:/>|>(.*?)</a:defRPr>)", re.S)
_SHAPE = re.compile(r"<c:spPr>(.*?)</c:spPr>", re.S)
_TEXT = re.compile(r"<c:txPr>.*?</c:txPr>", re.S)


def _shape(sp_pr: str | None, fill: str | None, line: str) -> str:
    """Complete a shape's properties: its fill (unless `fill` is None), line and effects."""
    body = "" if sp_pr is None else sp_pr[len("<c:spPr>"):-len("</c:spPr>")]
    found = _FILL.match(body)
    shape_fill = found.group(0) if found else (fill or "")
    body = body[found.end():] if found else body
    found = _LINE.match(body)
    shape_line = found.group(0) if found else line
    body = body[found.end():] if found else body
    effects = "" if body.startswith(("<a:effectLst", "<a:effectDag")) else "<a:effectLst/>"
    return f"<c:spPr>{shape_fill}{shape_line}{effects}{body}</c:spPr>"


def _attributes(text: str, defaults: dict[str, str]) -> str:
    values = dict(defaults)
    values.update(_ATTRIBUTE.findall(text))
    return "".join(f' {name}="{value}"' for name, value in values.items())


def _text(xml: str, rotation: str, size: str, bold: str, *, chart_title: bool = False) -> str:
    """Complete every body and character property in a text element."""
    def body(match: re.Match[str]) -> str:
        attributes = _attributes(match.group(1), {
            "rot": rotation, "spcFirstLastPara": "1", "vertOverflow": "ellipsis",
            "vert": "horz", "wrap": "square", "anchor": "ctr", "anchorCtr": "1",
        })
        return f"<a:bodyPr{attributes}/>"

    character_defaults = {
        "sz": size, "b": bold, "i": "0", "u": "none", "strike": "noStrike", "kern": "1200",
    }
    if chart_title:
        # The chart style sets the title's character spacing, so Excel expects it.
        character_defaults["spc"] = "0"
    character_defaults["baseline"] = "0"

    def character(match: re.Match[str]) -> str:
        attributes = _attributes(match.group(1), character_defaults)
        children = match.group(2) or ""
        fonts = {found.group(1): found.group(0) for found in _FONTS.finditer(children)}
        children = _FONTS.sub("", children)
        if not _FILL.search(children):
            children = _TEXT_COLOR + children
        children += (
            fonts.get("latin", '<a:latin typeface="+mn-lt"/>')
            + fonts.get("ea", '<a:ea typeface="+mn-ea"/>')
            + fonts.get("cs", '<a:cs typeface="+mn-cs"/>')
        )
        return f"<a:defRPr{attributes}>{children}</a:defRPr>"

    return _CHARACTER.sub(character, _BODY.sub(body, xml))


def _text_properties(rotation: str, size: str, bold: str, *, chart_title: bool = False) -> str:
    return _text(
        '<c:txPr><a:bodyPr/><a:lstStyle/><a:p><a:pPr><a:defRPr/></a:pPr>'
        '<a:endParaRPr lang="en-US"/></a:p></c:txPr>',
        rotation, size, bold, chart_title=chart_title,
    )


_TITLE = re.compile(r"<c:title>.*?</c:title>", re.S)
# A title's children, in schema order. Titles of other shapes stay as they are.
_TITLE_PARTS = re.compile(
    r"<c:title>(?P<tx><c:tx>.*?</c:tx>)?(?P<layout><c:layout/>|<c:layout>.*?</c:layout>)?"
    r"(?P<overlay><c:overlay\b[^>]*/>)?(?P<sp><c:spPr>.*?</c:spPr>)?"
    r"(?P<txpr><c:txPr>.*?</c:txPr>)?(?P<rest>(?:<c:extLst>.*?</c:extLst>)?)</c:title>",
    re.S,
)
_RICH_PARTS = re.compile(
    r"<c:rich>(<a:bodyPr\b[^>]*/>).*?<a:pPr>(<a:defRPr\b[^>]*/>|<a:defRPr\b[^>]*>.*?</a:defRPr>)", re.S
)


def _titles(xml: str) -> str:
    def title(found: re.Match[str]) -> str:
        match = _TITLE_PARTS.fullmatch(found.group(0))
        if match is None:
            return found.group(0)
        chart_title = xml.endswith("<c:chart>", 0, found.start())
        # Excel 2007 drew the chart title at 18 pt and axis titles at 10 pt, bold.
        size = "1800" if chart_title else "1000"
        tx = _text(match.group("tx") or "", "0", size, "1", chart_title=chart_title)
        text = match.group("txpr")
        if text is None:
            # Excel writes a title's formats both in its text and on their own.
            rich = _RICH_PARTS.search(tx)
            text = (
                f"<c:txPr>{rich.group(1)}<a:lstStyle/><a:p><a:pPr>{rich.group(2)}</a:pPr>"
                f'<a:endParaRPr lang="en-US"/></a:p></c:txPr>'
                if rich else _text_properties("0", size, "1", chart_title=chart_title)
            )
        else:
            text = _text(text, "0", size, "1", chart_title=chart_title)
        return (
            f"<c:title>{tx}{match.group('layout') or ''}{match.group('overlay') or _NO_OVERLAY}"
            f"{_shape(match.group('sp'), _NO_FILL, _NO_LINE)}{text}{match.group('rest')}</c:title>"
        )

    return _TITLE.sub(title, xml)


_AXIS = re.compile(r"<c:(valAx|catAx|dateAx|serAx)>.*?</c:\1>", re.S)
_AXIS_FORMAT = re.compile(
    r"(<c:tickLblPos\b[^>]*/>)(<c:spPr>.*?</c:spPr>)?(<c:txPr>.*?</c:txPr>)?", re.S
)
_GRIDLINES = re.compile(r"<c:(major|minor)Gridlines(?:/>|>(.*?)</c:\1Gridlines>)", re.S)


def _axes(xml: str) -> str:
    def gridlines(match: re.Match[str]) -> str:
        kind, shape = match.group(1), _SHAPE.search(match.group(2) or "")
        sp_pr = _shape(shape.group(0) if shape else None, None, _LIGHT_LINE)
        return f"<c:{kind}Gridlines>{sp_pr}</c:{kind}Gridlines>"

    def axis_format(match: re.Match[str]) -> str:
        text = match.group(3)
        return (
            match.group(1) + _shape(match.group(2), _NO_FILL, _THIN_LINE)
            # Tick labels are rotated automatically unless set otherwise.
            + (_text(text, "-60000000", "1000", "0") if text else _text_properties("-60000000", "1000", "0"))
        )

    def axis(match: re.Match[str]) -> str:
        # Axis titles are completed with the other titles. The axis's own line
        # and labels follow its tick label position.
        return _AXIS_FORMAT.sub(axis_format, _GRIDLINES.sub(gridlines, match.group(0)), count=1)

    return _AXIS.sub(axis, xml)


_LEGEND = re.compile(r"<c:legend>.*?</c:legend>", re.S)
# The legend's children, in schema order.
_LEGEND_PARTS = re.compile(
    r"<c:legend>(?P<head>(?:<c:legendPos\b[^>]*/>)?(?:<c:legendEntry>.*?</c:legendEntry>)*)"
    r"(?P<layout><c:layout/>|<c:layout>.*?</c:layout>)?"
    r"(?P<overlay><c:overlay\b[^>]*/>)?(?P<sp><c:spPr>.*?</c:spPr>)?"
    r"(?P<txpr><c:txPr>.*?</c:txPr>)?(?P<rest>(?:<c:extLst>.*?</c:extLst>)?)</c:legend>",
    re.S,
)


def _legend(xml: str) -> str:
    def legend(found: re.Match[str]) -> str:
        match = _LEGEND_PARTS.fullmatch(found.group(0))
        if match is None:
            return found.group(0)
        head = _TEXT.sub(lambda text: _text(text.group(0), "0", "1000", "0"), match.group("head"))
        text = match.group("txpr")
        text = _text(text, "0", "1000", "0") if text else _text_properties("0", "1000", "0")
        return (
            f"<c:legend>{head}{match.group('layout') or ''}{match.group('overlay') or _NO_OVERLAY}"
            f"{_shape(match.group('sp'), _NO_FILL, _NO_LINE)}{text}{match.group('rest')}</c:legend>"
        )

    return _LEGEND.sub(legend, xml, count=1)


# A series' name and shape, which cannot run past their closing tags.
_SERIES_SHAPE = re.compile(
    r"(<c:ser><c:idx\b[^>]*/><c:order\b[^>]*/>(?:<c:tx>(?:(?!</c:tx>).)*</c:tx>)?)"
    r"(<c:spPr>(?:(?!</c:spPr>).)*</c:spPr>)",
    re.S,
)


def _series(xml: str) -> str:
    # Line series need no fill. A series without a shape of its own (the
    # exports give each one its colour and width) is left as it is.
    return _SERIES_SHAPE.sub(lambda match: match.group(1) + _shape(match.group(2), None, ""), xml)


def _area_shape(xml: str, closing: str, fill: str, line: str, before: bool) -> str:
    """Complete the shape properties just before (or after) `closing`."""
    at = xml.find(closing)
    if at < 0:
        return xml
    if before:
        start = xml.rfind("<c:spPr>", 0, at) if xml.endswith("</c:spPr>", 0, at) else at
        return xml[:start] + _shape(xml[start:at] or None, fill, line) + xml[at:]
    at += len(closing)
    found = _SHAPE.match(xml, at)
    end = found.end() if found else at
    return xml[:at] + _shape(xml[at:end] or None, fill, line) + xml[end:]


def complete_chart_xml(xml: str) -> str:
    """Spell out every format of an XlsxWriter chart, as Excel 2013 saves charts."""
    xml = _titles(xml)
    xml = _axes(xml)
    xml = _legend(xml)
    xml = _series(xml)
    xml = _area_shape(xml, "</c:plotArea>", _NO_FILL, _NO_LINE, before=True)
    xml = _area_shape(xml, "</c:chart>", _WHITE, _THIN_LINE, before=False)
    return re.sub(
        r"(<c:(?:scatterStyle|grouping|radarStyle)\b[^>]*/>)(?!<c:varyColors\b)",
        r'\1<c:varyColors val="0"/>', xml,
    )


def series_line_width(xml: str) -> int:
    """Return the first series line width in a chart, in EMU."""
    found = re.search(r'<c:ser>.*?<c:spPr><a:ln\b[^>]*?\bw="(\d+)"', xml, re.S)
    return int(found.group(1)) if found else LEGACY_LINE_WIDTH


# Charts to style, per workbook, with their series line width once written.
_STYLED: "WeakKeyDictionary[Workbook, dict[Chart, int | None]]" = WeakKeyDictionary()


def use_chart_style(workbook: Workbook, chart: Chart) -> None:
    """Save `chart` fully formatted, with a chart style that keeps its line width."""
    charts = _STYLED.get(workbook)
    if charts is None:
        charts = _STYLED[workbook] = {}
        # Set per instance: other workbooks are saved as usual.
        workbook._get_packager = lambda: _StylePackager(charts)  # type: ignore[method-assign]
    charts[chart] = None
    chart._assemble_xml_file = _completing_assembler(chart, charts)  # type: ignore[method-assign]


def _completing_assembler(chart: Chart, charts: dict[Chart, int | None]) -> Callable[[], None]:
    assemble = chart._assemble_xml_file

    def assemble_completed() -> None:
        target, internal = chart.fh, chart.internal_fh
        buffer = io.StringIO()
        chart.fh, chart.internal_fh = buffer, False
        try:
            assemble()
        finally:
            chart.fh, chart.internal_fh = target, internal
        xml = complete_chart_xml(buffer.getvalue())
        charts[chart] = series_line_width(xml)
        assert target is not None
        target.write(xml)
        if internal:
            target.close()

    return assemble_completed


class _StylePackager(Packager):
    """XlsxWriter's packager, adding style parts for the charts styled here."""

    def __init__(self, charts: dict[Chart, int | None]) -> None:
        super().__init__()
        self._styled_charts = charts

    def _create_package(self) -> list[Any]:
        filenames = super()._create_package()
        assert self.workbook is not None
        overrides = []
        # XlsxWriter numbers chart parts in this order.
        for index, chart in enumerate(self.workbook.charts, start=1):
            line_width = self._styled_charts.get(chart)
            if line_width is None:
                continue
            self._write_part(f"xl/charts/style{index}.xml", chart_style_xml(line_width))
            self._write_part(f"xl/charts/colors{index}.xml", COLOR_STYLE_XML)
            self._write_part(
                f"xl/charts/_rels/chart{index}.xml.rels",
                _DECLARATION
                + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{CHART_STYLE_REL}" Target="style{index}.xml"/>'
                f'<Relationship Id="rId2" Type="{COLOR_STYLE_REL}" Target="colors{index}.xml"/>'
                "</Relationships>",
            )
            overrides.append(f'<Override PartName="/xl/charts/style{index}.xml" ContentType="{CHART_STYLE_TYPE}"/>')
            overrides.append(f'<Override PartName="/xl/charts/colors{index}.xml" ContentType="{COLOR_STYLE_TYPE}"/>')
        if overrides:
            self._edit_part("[Content_Types].xml", lambda xml: xml.replace("</Types>", "".join(overrides) + "</Types>"))
        return filenames

    def _write_part(self, name: str, xml: str) -> None:
        target = self._filename(name)
        if isinstance(target, io.StringIO):
            target.write(xml)
        else:
            with open(target, "w", encoding="utf-8") as file:
                file.write(xml)

    def _edit_part(self, name: str, edit: Callable[[str], str]) -> None:
        for target, part, _binary in self.filenames:
            if part != name:
                continue
            if isinstance(target, io.StringIO):
                xml = edit(target.getvalue())
                target.seek(0)
                target.truncate()
                target.write(xml)
            else:
                with open(target, encoding="utf-8") as file:
                    xml = edit(file.read())
                with open(target, "w", encoding="utf-8") as file:
                    file.write(xml)
            return
        raise ValueError(f"missing package part: {name}")
