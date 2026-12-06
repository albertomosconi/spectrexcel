"""Add the sheets of a generated workbook to an existing one.

XlsxWriter cannot open existing files, and libraries that can (openpyxl,
WolfXL) rebuild charts and drop their formatting when saving. Instead, the
export is written with XlsxWriter to a temporary file and its sheets, drawings
and charts are copied as-is into the existing package. Parts of the existing
workbook are never re-serialized: only workbook.xml, its relationships,
styles.xml and [Content_Types].xml receive textual insertions, so everything
Excel or the user added survives unchanged.
"""

import copy
import os
import posixpath
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile

from spectrexcel.i18n import _

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
WORKSHEET_REL = f"{REL_NS}/worksheet"
MAX_SHEET_NAME = 31
FIRST_CUSTOM_NUMFMT = 164


def save_export(write: Callable[[Path], object], output_path: Path, *, append: bool) -> None:
    """Run an `export_*` writer, either creating `output_path` or adding to it."""
    if not append:
        write(output_path)
        return
    with tempfile.TemporaryDirectory() as folder:
        generated = Path(folder) / "export.xlsx"
        write(generated)
        append_sheets(generated, output_path)


def append_sheets(source: Path, target: Path) -> list[str]:
    """Copy every sheet of `source` into `target`, returning the new sheet names.

    Sheets whose names already exist in `target` get a numeric suffix.
    """
    handle, temporary = tempfile.mkstemp(suffix=".xlsx", dir=target.parent)
    os.close(handle)
    try:
        with ZipFile(source) as src, ZipFile(target) as dst, ZipFile(temporary, "w") as out:
            merge = _Merge(src, dst)
            names = merge.run()
            for info in dst.infolist():
                data = merge.changed.pop(info.filename, None)
                out.writestr(info, data if data is not None else dst.read(info))
            for name, data in merge.changed.items():
                out.writestr(name, data, compress_type=ZIP_DEFLATED)
        # Windows refuses to replace a file that is open, here or in Excel;
        # either way the target is left intact.
        os.replace(temporary, target)
    except BaseException:
        os.unlink(temporary)
        raise
    return names


def _read_rels(archive: ZipFile, part: str) -> list[dict[str, str]]:
    rels_part = _rels_part(part)
    if rels_part not in archive.namelist():
        return []
    root = ElementTree.fromstring(archive.read(rels_part))
    return [dict(rel.attrib) for rel in root.iter(f"{{{PKG_REL_NS}}}Relationship")]


def _resolve(part: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    return posixpath.normpath(posixpath.join(posixpath.dirname(part), target))


def _rels_part(part: str) -> str:
    folder, name = posixpath.split(part)
    return posixpath.join(folder, "_rels", f"{name}.rels")


def _rels_xml(relationships: list[dict[str, str]]) -> bytes:
    items = "".join(
        "<Relationship "
        + " ".join(f"{key}={quoteattr(value)}" for key, value in rel.items())
        + "/>"
        for rel in relationships
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{PKG_REL_NS}">{items}</Relationships>'
    ).encode()


def _quote_sheet(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def _element_xml(element: ElementTree.Element, prefix: str) -> str:
    """Serialize a generated styles element using the target's main-namespace prefix."""
    tag = prefix + element.tag.rpartition("}")[2]
    attributes = "".join(f" {key}={quoteattr(value)}" for key, value in element.attrib.items())
    body = escape(element.text or "") + "".join(_element_xml(child, prefix) for child in element)
    return f"<{tag}{attributes}>{body}</{tag}>" if body else f"<{tag}{attributes}/>"


def _count(xml: str, tag: str) -> int:
    match = re.search(rf'<(?:\w+:)?{tag}\b[^>]*?\bcount="(\d+)"', xml)
    if match is None:
        raise ValueError(_("unsupported Excel file: missing {tag}").format(tag=tag))
    return int(match.group(1))


def _insert_children(xml: str, tag: str, children: list[str]) -> str:
    """Append serialized children to `<tag count="n">` and update its count."""
    if not children:
        return xml
    opening = re.search(rf"<((?:\w+:)?){tag}\b([^>]*?)(/?)>", xml)
    if opening is None:
        raise ValueError(_("unsupported Excel file: missing {tag}").format(tag=tag))
    prefix, attributes, empty = opening.groups()
    total = _count(xml, tag) + len(children)
    attributes = re.sub(r'\bcount="\d+"', f'count="{total}"', attributes)
    body = "".join(children)
    if empty:
        return (
            xml[:opening.start()] + f"<{prefix}{tag}{attributes}>{body}</{prefix}{tag}>"
            + xml[opening.end():]
        )
    closing = xml.index(f"</{prefix}{tag}>", opening.end())
    return (
        xml[:opening.start()] + f"<{prefix}{tag}{attributes}>"
        + xml[opening.end():closing] + body + xml[closing:]
    )


class _Merge:
    def __init__(self, src: ZipFile, dst: ZipFile) -> None:
        self.src = src
        self.dst = dst
        self.changed: dict[str, bytes] = {}
        self.taken = set(dst.namelist())
        self.content_types: list[tuple[str, str]] = []
        src_types = ElementTree.fromstring(src.read("[Content_Types].xml"))
        self.src_overrides = {
            item.get("PartName", "").lstrip("/"): item.get("ContentType", "")
            for item in src_types.iter(f"{{{CT_NS}}}Override")
        }

    def run(self) -> list[str]:
        workbook = ElementTree.fromstring(self.src.read("xl/workbook.xml"))
        src_targets = {
            rel["Id"]: _resolve("xl/workbook.xml", rel["Target"])
            for rel in _read_rels(self.src, "xl/workbook.xml")
        }
        sheets = [
            (sheet.get("name", ""), src_targets[sheet.get(f"{{{REL_NS}}}id", "")])
            for sheet in workbook.iter(f"{{{MAIN_NS}}}sheet")
        ]
        renames = self._new_names([name for name, _part in sheets])
        strings = self._shared_strings()
        style_map = self._merge_styles()

        workbook_xml = self.dst.read("xl/workbook.xml").decode("utf-8")
        rels_xml = self.dst.read("xl/_rels/workbook.xml.rels").decode("utf-8")
        used_ids = set(re.findall(r'\bId="([^"]+)"', rels_xml))
        sheet_ids = [int(value) for value in re.findall(r"<(?:\w+:)?sheet\b[^>]*?\bsheetId=\"(\d+)\"", workbook_xml)]
        next_sheet_id = max(sheet_ids, default=0) + 1
        sheets_close = re.search(r"</((?:\w+:)?)sheets>", workbook_xml)
        if sheets_close is None:
            raise ValueError(_("unsupported Excel file: missing sheets"))
        root = re.search(r"<(?:\w+:)?workbook\b[^>]*>", workbook_xml)
        rel_prefix = root and re.search(rf'xmlns:(\w+)="{re.escape(REL_NS)}"', root.group(0))

        new_sheets = []
        new_rels = []
        for name, part in sheets:
            new_part = self._copy_part(part, lambda xml: self._sheet_xml(xml, strings, style_map))
            rel_id = self._unique_id(used_ids)
            new_rels.append(
                f'<Relationship Id="{rel_id}" Type="{WORKSHEET_REL}" '
                f'Target="{posixpath.relpath(new_part, "xl")}"/>'
            )
            if rel_prefix:
                id_attr = f'{rel_prefix.group(1)}:id="{rel_id}"'
            else:
                id_attr = f'xmlns:sxr="{REL_NS}" sxr:id="{rel_id}"'
            new_sheets.append(
                f"<{sheets_close.group(1)}sheet name={quoteattr(renames[name])} "
                f'sheetId="{next_sheet_id}" {id_attr}/>'
            )
            next_sheet_id += 1

        # Chart formulas name their sheets; point them at the renamed copies.
        for part, data in list(self.changed.items()):
            if part.startswith("xl/charts/") and part.endswith(".xml"):
                self.changed[part] = self._chart_xml(data.decode("utf-8"), renames).encode()

        at = sheets_close.start()
        self.changed["xl/workbook.xml"] = (workbook_xml[:at] + "".join(new_sheets) + workbook_xml[at:]).encode()
        at = rels_xml.rindex("</")
        self.changed["xl/_rels/workbook.xml.rels"] = (rels_xml[:at] + "".join(new_rels) + rels_xml[at:]).encode()
        types_xml = self.dst.read("[Content_Types].xml").decode("utf-8")
        overrides = "".join(
            f'<Override PartName="/{part}" ContentType={quoteattr(content_type)}/>'
            for part, content_type in self.content_types
        )
        at = types_xml.rindex("</")
        self.changed["[Content_Types].xml"] = (types_xml[:at] + overrides + types_xml[at:]).encode()
        return [renames[name] for name, _part in sheets]

    def _new_names(self, names: list[str]) -> dict[str, str]:
        workbook = ElementTree.fromstring(self.dst.read("xl/workbook.xml"))
        taken = {sheet.get("name", "").casefold() for sheet in workbook.iter(f"{{{MAIN_NS}}}sheet")}
        renames = {}
        for name in names:
            candidate, number = name, 2
            while candidate.casefold() in taken:
                suffix = f" {number}"
                candidate = name[:MAX_SHEET_NAME - len(suffix)] + suffix
                number += 1
            taken.add(candidate.casefold())
            renames[name] = candidate
        return renames

    @staticmethod
    def _unique_id(used: set[str]) -> str:
        number = 1
        while f"rIdSpx{number}" in used:
            number += 1
        used.add(f"rIdSpx{number}")
        return f"rIdSpx{number}"

    def _free_name(self, part: str) -> str:
        folder, name = posixpath.split(part)
        stem, extension = posixpath.splitext(name)
        stem = stem.rstrip("0123456789")
        number = 1
        while posixpath.join(folder, f"{stem}{number}{extension}") in self.taken:
            number += 1
        new_part = posixpath.join(folder, f"{stem}{number}{extension}")
        self.taken.add(new_part)
        return new_part

    def _copy_part(self, part: str, transform: Callable[[str], str] | None = None) -> str:
        """Copy `part` and everything it references, returning its new name."""
        new_part = self._free_name(part)
        data = self.src.read(part)
        if transform is not None:
            data = transform(data.decode("utf-8")).encode()
        self.changed[new_part] = data
        content_type = self.src_overrides.get(part)
        if content_type is None:
            raise ValueError(_("unsupported generated part: {part}").format(part=part))
        self.content_types.append((new_part, content_type))
        relationships = []
        for rel in _read_rels(self.src, part):
            if rel.get("TargetMode") != "External":
                child = self._copy_part(_resolve(part, rel["Target"]))
                rel = {**rel, "Target": posixpath.relpath(child, posixpath.dirname(new_part))}
            relationships.append(rel)
        if relationships:
            rels_part = _rels_part(new_part)
            self.taken.add(rels_part)
            self.changed[rels_part] = _rels_xml(relationships)
        return new_part

    def _shared_strings(self) -> list[str]:
        if "xl/sharedStrings.xml" not in self.src.namelist():
            return []
        root = ElementTree.fromstring(self.src.read("xl/sharedStrings.xml"))
        return [
            "".join(text.text or "" for text in item.iter(f"{{{MAIN_NS}}}t"))
            for item in root.iter(f"{{{MAIN_NS}}}si")
        ]

    @staticmethod
    def _sheet_xml(xml: str, strings: list[str], style_map: dict[int, int]) -> str:
        def cell(match: re.Match[str]) -> str:
            attributes, body = match.group(1), match.group(2)
            attributes = re.sub(r'\bs="(\d+)"', lambda m: f's="{style_map[int(m.group(1))]}"', attributes)
            if body is not None and re.search(r'\bt="s"', attributes):
                index = int(re.search(r"<v>(\d+)</v>", body).group(1))  # type: ignore[union-attr]
                attributes = attributes.replace('t="s"', 't="inlineStr"')
                body = f'<is><t xml:space="preserve">{escape(strings[index])}</t></is>'
            return f"<c{attributes}/>" if body is None else f"<c{attributes}>{body}</c>"

        # Shared strings become inline so the target's string table stays untouched.
        xml = re.sub(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", cell, xml, flags=re.S)
        xml = re.sub(
            r'(<row\b[^>]*?\bs=")(\d+)"',
            lambda m: f'{m.group(1)}{style_map[int(m.group(2))]}"', xml,
        )
        xml = re.sub(
            r'(<col\b[^>]*?\bstyle=")(\d+)"',
            lambda m: f'{m.group(1)}{style_map[int(m.group(2))]}"', xml,
        )
        # Two selected tabs would group the sheets in Excel.
        return re.sub(r'\s*\btabSelected="1"', "", xml)

    @staticmethod
    def _chart_xml(xml: str, renames: dict[str, str]) -> str:
        reference = re.compile(r"(?:'((?:[^']|'')+)'|([^\s'!:,()&;]+))!")

        def rename(match: re.Match[str]) -> str:
            name = match.group(1).replace("''", "'") if match.group(1) else match.group(2)
            return escape(_quote_sheet(renames.get(name, name))) + "!"

        def formula(match: re.Match[str]) -> str:
            text = match.group(2).replace("&apos;", "'")
            return f"<{match.group(1)}f>{reference.sub(rename, text)}</{match.group(1)}f>"

        return re.sub(r"<(\w+:)f>(.*?)</\1f>", formula, xml, flags=re.S)

    def _merge_styles(self) -> dict[int, int]:
        """Append the generated cell formats to the target, mapping old to new indexes."""
        src = ElementTree.fromstring(self.src.read("xl/styles.xml"))
        dst_xml = self.dst.read("xl/styles.xml").decode("utf-8")
        root = re.search(r"<((?:\w+:)?)styleSheet\b[^>]*>", dst_xml)
        if root is None:
            raise ValueError(_("unsupported Excel file: missing styleSheet"))
        prefix = root.group(1)

        def section(tag: str) -> list[ElementTree.Element]:
            parent = src.find(f"{{{MAIN_NS}}}{tag}")
            return list(parent) if parent is not None else []

        xfs = section("cellXfs")
        added: dict[str, list[str]] = {"fonts": [], "fills": [], "borders": [], "cellXfs": []}
        maps: dict[str, dict[int, int]] = {"fonts": {0: 0}, "fills": {0: 0, 1: 1}, "borders": {0: 0}}
        attribute = {"fonts": "fontId", "fills": "fillId", "borders": "borderId"}
        numfmts = {
            int(item.get("numFmtId", "0")): item.get("formatCode", "")
            for item in section("numFmts")
        }
        existing_ids = [int(value) for value in re.findall(r'<(?:\w+:)?numFmt\b[^>]*?\bnumFmtId="(\d+)"', dst_xml)]
        next_numfmt = max([FIRST_CUSTOM_NUMFMT - 1, *existing_ids]) + 1
        numfmt_map: dict[int, int] = {}
        new_numfmts: list[str] = []
        style_map = {0: 0}
        base = _count(dst_xml, "cellXfs")
        for index, xf in enumerate(xfs[1:], start=1):
            xf = copy.deepcopy(xf)
            for tag, attr in attribute.items():
                old = int(xf.get(attr, "0"))
                if old not in maps[tag]:
                    maps[tag][old] = _count(dst_xml, tag) + len(added[tag])
                    added[tag].append(_element_xml(section(tag)[old], prefix))
                xf.set(attr, str(maps[tag][old]))
            numfmt = int(xf.get("numFmtId", "0"))
            if numfmt >= FIRST_CUSTOM_NUMFMT:
                if numfmt not in numfmt_map:
                    numfmt_map[numfmt] = next_numfmt
                    element = ElementTree.Element(
                        f"{{{MAIN_NS}}}numFmt",
                        {"numFmtId": str(next_numfmt), "formatCode": numfmts[numfmt]},
                    )
                    new_numfmts.append(_element_xml(element, prefix))
                    next_numfmt += 1
                xf.set("numFmtId", str(numfmt_map[numfmt]))
            xf.set("xfId", "0")
            style_map[index] = base + len(added["cellXfs"])
            added["cellXfs"].append(_element_xml(xf, prefix))

        if new_numfmts:
            if re.search(r"<(?:\w+:)?numFmts\b", dst_xml):
                dst_xml = _insert_children(dst_xml, "numFmts", new_numfmts)
            else:
                block = f'<{prefix}numFmts count="{len(new_numfmts)}">{"".join(new_numfmts)}</{prefix}numFmts>'
                dst_xml = dst_xml[:root.end()] + block + dst_xml[root.end():]
        for tag in ("fonts", "fills", "borders", "cellXfs"):
            dst_xml = _insert_children(dst_xml, tag, added[tag])
        if any(added.values()) or new_numfmts:
            self.changed["xl/styles.xml"] = dst_xml.encode("utf-8")
        return style_map
