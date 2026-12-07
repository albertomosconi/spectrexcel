"""Assert required workbook XML values before converting them to numbers."""

import posixpath
from xml.etree import ElementTree
from xml.etree.ElementTree import Element
from zipfile import ZipFile


def required_text(
    element: Element, path: str, namespaces: dict[str, str] | None = None
) -> str:
    value = element.findtext(path, namespaces=namespaces)
    assert value, f"Missing XML text: {path}"
    return value


def required_attribute(element: Element | None, name: str) -> str:
    assert element is not None, f"Missing XML element for attribute: {name}"
    value = element.get(name)
    assert value is not None, f"Missing XML attribute: {name}"
    return value


_RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _relationship_targets(archive: ZipFile, part: str) -> dict[str, str]:
    folder, name = posixpath.split(part)
    rels = ElementTree.fromstring(archive.read(f"{folder}/_rels/{name}.rels"))
    return {
        required_attribute(rel, "Id"): posixpath.normpath(
            posixpath.join(folder, required_attribute(rel, "Target"))
        )
        for rel in rels.iter(_RELS)
    }


def worksheet_part(archive: ZipFile, sheet_name: str) -> str:
    """Return the zip path of a worksheet, independent of tab order."""
    workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    targets = _relationship_targets(archive, "xl/workbook.xml")
    for sheet in workbook.iter(f"{_MAIN}sheet"):
        if sheet.get("name") == sheet_name:
            return targets[required_attribute(sheet, _REL_ID)]
    raise AssertionError(f"Missing worksheet: {sheet_name}")


def worksheet_xml(archive: ZipFile, sheet_name: str) -> bytes:
    return archive.read(worksheet_part(archive, sheet_name))


def drawing_part(archive: ZipFile, sheet_name: str) -> str:
    sheet_targets = _relationship_targets(archive, worksheet_part(archive, sheet_name))
    drawings = [target for target in sheet_targets.values() if "/drawings/" in target]
    assert len(drawings) == 1, f"Expected one drawing on {sheet_name}"
    return drawings[0]


def drawing_xml(archive: ZipFile, sheet_name: str) -> bytes:
    return archive.read(drawing_part(archive, sheet_name))


def chart_part(archive: ZipFile, sheet_name: str) -> str:
    """Return the zip path of the single chart drawn on a worksheet."""
    drawing = drawing_part(archive, sheet_name)
    charts = [t for t in _relationship_targets(archive, drawing).values() if "/charts/" in t]
    assert len(charts) == 1, f"Expected one chart on {sheet_name}"
    return charts[0]


def chart_xml(archive: ZipFile, sheet_name: str) -> bytes:
    """Return the XML of the single chart drawn on a worksheet."""
    return archive.read(chart_part(archive, sheet_name))


def related_parts(archive: ZipFile, part: str) -> dict[str, str]:
    """Return the parts `part` refers to, by relationship type."""
    folder, name = posixpath.split(part)
    rels = ElementTree.fromstring(archive.read(f"{folder}/_rels/{name}.rels"))
    return {
        required_attribute(rel, "Type"): posixpath.normpath(
            posixpath.join(folder, required_attribute(rel, "Target"))
        )
        for rel in rels.iter(_RELS)
    }
