"""Add the sheets of a generated workbook to an existing one.

XlsxWriter cannot open existing files, and libraries that can (openpyxl,
WolfXL) rebuild charts and drop their formatting when saving. Instead, the
export is written with XlsxWriter to a temporary file and its sheets, drawings
and charts are copied as-is into the existing package. Parts of the existing
workbook are never re-serialized: only workbook.xml, its relationships,
styles.xml and [Content_Types].xml receive textual insertions, so everything
Excel or the user added survives unchanged.

The copied sheets keep the export's look whatever the existing workbook's
theme: their cells and charts use the export's fonts, and chart settings that
XlsxWriter leaves to Excel 2007 defaults are written out. Workbook structure
protection is not enforced; the user explicitly chose the workbook to add to.

A password-protected workbook is decrypted in memory and encrypted again with
the same password, so its unencrypted contents never reach the disk.
"""

import copy
import io
import os
import posixpath
import re
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from xml.etree import ElementTree
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

import msoffcrypto
import xlsxwriter.workbook
from msoffcrypto.exceptions import InvalidKeyError
from msoffcrypto.format.ooxml import OOXMLFile

from spectrexcel.i18n import _

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
STRICT_MAIN_NS = "http://purl.oclc.org/ooxml/spreadsheetml/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WORKSHEET_REL = f"{REL_NS}/worksheet"
THEME_REL = f"{REL_NS}/theme"
CHART_TYPE = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
MAX_SHEET_NAME = 31
FIRST_CUSTOM_NUMFMT = 164
# Excel stores password-protected workbooks in an OLE compound file.
OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class WorkbookPasswordError(ValueError):
    """The workbook to add to is password-protected; the password is missing or wrong."""

    def __init__(self, path: Path, *, wrong: bool) -> None:
        self.path = path
        self.wrong = wrong
        message = (
            _("incorrect password for {name}") if wrong
            else _("{name} is protected by a password")
        )
        super().__init__(message.format(name=path.name))


# Set while this thread writes an export that is read back at once.
_UNCOMPRESSED = threading.local()


class _XlsxWriterZipFile(ZipFile):
    """The ZipFile XlsxWriter saves with, storing parts uncompressed when asked.

    The temporary export `save_export` adds sheets from is read straight back,
    so compressing it would only take time; the sheets are compressed when
    written into the target workbook.
    """

    def __init__(
        self, file: Any, mode: Any = "r", compression: int = ZIP_STORED, *args: Any, **kwargs: Any
    ) -> None:
        if mode == "w" and getattr(_UNCOMPRESSED, "active", False):
            compression = ZIP_STORED
        super().__init__(file, mode, compression, *args, **kwargs)


# XlsxWriter's workbook module creates its ZipFile by this name. Replaced once,
# at import: exports outside `save_export`'s temporary file are unaffected.
if getattr(xlsxwriter.workbook, "ZipFile", None) is ZipFile:
    setattr(xlsxwriter.workbook, "ZipFile", _XlsxWriterZipFile)


def save_export(
    write: Callable[[Path], object],
    output_path: Path,
    *,
    append: bool,
    password: str | None = None,
) -> None:
    """Run an `export_*` writer, either creating `output_path` or adding to it."""
    if not append:
        write(output_path)
        return
    # Report a locked file or a wrong password before the export, which can be
    # slow. The workbook is read again afterwards, in case it was saved since.
    _read_workbook(output_path, password)
    with tempfile.TemporaryDirectory() as folder:
        generated = Path(folder) / "export.xlsx"
        _UNCOMPRESSED.active = True
        try:
            write(generated)
        finally:
            _UNCOMPRESSED.active = False
        append_sheets(generated, output_path, password)


def append_sheets(source: Path, target: Path, password: str | None = None) -> list[str]:
    """Copy every sheet of `source` into `target`, returning the new sheet names.

    Sheets whose names already exist in `target` get a numeric suffix. An
    encrypted `target` needs its `password` and stays encrypted with it.
    """
    package, encryption = _read_workbook(target, password)
    merged = io.BytesIO()
    with ZipFile(source) as src, ZipFile(io.BytesIO(package)) as dst, ZipFile(merged, "w") as out:
        merge = _Merge(src, dst)
        names = merge.run()
        for info in dst.infolist():
            data = merge.changed.pop(info.filename, None)
            out.writestr(info, data if data is not None else dst.read(info))
        for name, data in merge.changed.items():
            out.writestr(name, data, compress_type=ZIP_DEFLATED)
    result = merged.getvalue()
    if encryption is not None:
        result = _encrypt(result, encryption, target)
    _replace(target, result)
    return names


def _locked(path: Path) -> ValueError:
    return ValueError(_(
        "cannot save {name}: close it in Excel or any other program using it, "
        "and make sure it is not read-only"
    ).format(name=path.name))


def _read_workbook(path: Path, password: str | None) -> tuple[bytes, str | None]:
    """Return the workbook's package, decrypted, and the password it is encrypted with."""
    try:
        # Excel keeps open workbooks locked against writing.
        with path.open("r+b") as handle:
            data = handle.read()
    except PermissionError as error:
        raise _locked(path) from error
    if not data.startswith(OLE_SIGNATURE):
        return _check_package(data, path), None
    try:
        office = msoffcrypto.OfficeFile(io.BytesIO(data))
    except Exception:
        office = None
    if not isinstance(office, OOXMLFile) or not office.is_encrypted():
        # For example an old .xls file, or a sensitivity label's encryption.
        raise ValueError(_(
            "{name} cannot be opened: it uses a format or protection SpectrExcel does not support"
        ).format(name=path.name))
    if password is None:
        raise WorkbookPasswordError(path, wrong=False)
    try:
        office.load_key(password=password, verify_password=True)
    except InvalidKeyError:
        raise WorkbookPasswordError(path, wrong=True) from None
    package = io.BytesIO()
    office.decrypt(package, verify_integrity=True)
    return _check_package(package.getvalue(), path), password


def _check_package(data: bytes, path: Path) -> bytes:
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
    except BadZipFile:
        names = set()
    if not {"[Content_Types].xml", "xl/workbook.xml"} <= names:
        # For example a binary .xlsb workbook or a renamed file.
        raise ValueError(_("{name} is not a valid Excel workbook (.xlsx or .xlsm)").format(name=path.name))
    return data


def _encrypt(package: bytes, password: str, path: Path) -> bytes:
    encrypted = io.BytesIO()
    try:
        OOXMLFile(io.BytesIO(package)).encrypt(password, encrypted)
        # The library calls its encryption experimental: only a result that
        # decrypts back to the merged workbook may replace the user's file.
        check = OOXMLFile(io.BytesIO(encrypted.getvalue()))
        check.load_key(password=password, verify_password=True)
        decrypted = io.BytesIO()
        check.decrypt(decrypted, verify_integrity=True)
        valid = decrypted.getvalue() == package
    except Exception as error:
        raise _not_encrypted(path) from error
    if not valid:
        raise _not_encrypted(path)
    return encrypted.getvalue()


def _not_encrypted(path: Path) -> ValueError:
    return ValueError(
        _("could not encrypt {name} again; it was not changed").format(name=path.name)
    )


def _replace(path: Path, data: bytes) -> None:
    """Replace `path` with `data` atomically, leaving it intact on failure."""
    try:
        handle, temporary = tempfile.mkstemp(suffix=".xlsx", dir=path.parent)
    except PermissionError as error:
        raise _locked(path) from error
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        # Windows refuses to replace a file that is open, here or in Excel.
        os.replace(temporary, path)
    except BaseException as error:
        os.unlink(temporary)
        if isinstance(error, PermissionError):
            raise _locked(path) from error
        raise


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


# Elements that precede <c:overlay> in a title or legend.
_BEFORE_OVERLAY = re.compile(
    r"<c:layout/>|</c:layout>|</c:tx>|<c:legendPos\b[^>]*/>|</c:legendEntry>"
)
_CHART_SHAPE = re.compile(r"<c:spPr/>|<c:spPr>.*?</c:spPr>", re.S)
# A number cell without style or type, as XlsxWriter writes nearly every
# exported value. `_sheet_xml` restyles these with one template substitution
# instead of a Python callback per cell.
_PLAIN_CELL = re.compile(r'<c r="([A-Z]+[0-9]+)"><v>')
_OTHER_CELL = re.compile(r'<c\b(?! r="[A-Z]+[0-9]+"><v>)([^>]*?)(?:/>|>(.*?)</c>)', re.S)
_TAB_SELECTED = 'tabSelected="1"'


def _drop_tab_selected(xml: str) -> str:
    r"""Return ``re.sub(r'\s*\btabSelected="1"', "", xml)``, computed faster.

    The regular expression cannot skip ahead to a literal and so tries every
    character of a multi-megabyte sheet; this looks only at occurrences.
    """
    pieces = []
    kept = 0
    at = xml.find(_TAB_SELECTED)
    while at != -1:
        before = xml[at - 1] if at else " "
        if before.isalnum() or before == "_":
            # No word boundary before "tabSelected": not a match.
            at = xml.find(_TAB_SELECTED, at + 1)
            continue
        start = at
        while start > kept and xml[start - 1].isspace():
            start -= 1
        pieces.append(xml[kept:start])
        kept = at + len(_TAB_SELECTED)
        at = xml.find(_TAB_SELECTED, kept)
    pieces.append(xml[kept:])
    return "".join(pieces)


def _explicit_chart_defaults(xml: str) -> str:
    """Write out the chart settings XlsxWriter leaves to Excel 2007 defaults.

    XlsxWriter omits elements whose defaults changed after Excel 2007, and its
    workbooks declare Excel 2007. Excel applies the defaults of the version
    that saved the workbook holding the chart, so in a workbook saved by a
    later Excel or by LibreOffice the axes would vanish and the title and
    legend would cover the plot. Each value written is the Excel 2007 default.
    """
    def axis(match: re.Match[str]) -> str:
        body = match.group(0)
        if re.search(r"<c:delete\b", body):
            return body
        return body.replace("</c:scaling>", '</c:scaling><c:delete val="0"/>', 1)

    def overlay(match: re.Match[str]) -> str:
        body = match.group(0)
        if re.search(r"<c:overlay\b", body):
            return body
        ends = [found.end() for found in _BEFORE_OVERLAY.finditer(body)]
        at = ends[-1] if ends else body.index(">") + 1
        return body[:at] + '<c:overlay val="0"/>' + body[at:]

    xml = re.sub(r"<c:(valAx|catAx|dateAx|serAx)>.*?</c:\1>", axis, xml, flags=re.S)
    xml = re.sub(r"<c:(title|legend)>.*?</c:\1>", overlay, xml, flags=re.S)
    if not re.search(r"<c:autoTitleDeleted\b", xml):
        xml = re.sub(
            r"<c:(?:pivotFmts|view3D|floor|sideWall|backWall|plotArea)\b",
            lambda m: '<c:autoTitleDeleted val="0"/>' + m.group(0), xml, count=1,
        )
    xml = re.sub(
        r"(<c:(?:scatterStyle|grouping|radarStyle)\b[^>]*/>)(?!<c:varyColors\b)",
        r'\1<c:varyColors val="0"/>', xml,
    )
    if not re.search(r"<c:roundedCorners\b", xml):
        # Schema order: date1904, lang, roundedCorners, ...
        for anchor in (r"<c:lang\b[^>]*/>", r"<c:date1904\b[^>]*/>", r"<c:chartSpace\b[^>]*>"):
            found = re.search(anchor, xml)
            if found is not None:
                xml = xml[:found.end()] + '<c:roundedCorners val="0"/>' + xml[found.end():]
                break
    return xml


def _pin_chart_font(xml: str, typeface: str) -> str:
    """Set the chart's fonts so they do not follow the workbook theme."""
    # Fully formatted charts (see chart_style) name the theme font on each text.
    xml = xml.replace('<a:latin typeface="+mn-lt"/>', f"<a:latin typeface={quoteattr(typeface)}/>")
    text = (
        f'<c:txPr><a:bodyPr/><a:lstStyle/><a:p><a:pPr><a:defRPr>'
        f'<a:latin typeface={quoteattr(typeface)}/></a:defRPr></a:pPr>'
        f'<a:endParaRPr lang="en-US"/></a:p></c:txPr>'
    )
    # Schema order: chart, spPr, txPr, ...
    at = xml.find("</c:chart>")
    if at < 0:
        return xml
    at += len("</c:chart>")
    shape = _CHART_SHAPE.match(xml, at)
    if shape is not None:
        at = shape.end()
    if xml.startswith("<c:txPr>", at):
        return xml
    return xml[:at] + text + xml[at:]


class _Merge:
    def __init__(self, src: ZipFile, dst: ZipFile) -> None:
        self.src = src
        self.dst = dst
        self.dst_workbook = ElementTree.fromstring(dst.read("xl/workbook.xml"))
        if self.dst_workbook.tag == f"{{{STRICT_MAIN_NS}}}workbook":
            raise ValueError(_(
                'Strict Open XML workbooks are not supported; save the file in Excel '
                'as "Excel Workbook (*.xlsx)" and try again'
            ))
        if self.dst_workbook.tag != f"{{{MAIN_NS}}}workbook":
            raise ValueError(_("unsupported Excel file: missing {tag}").format(tag="workbook"))
        self.changed: dict[str, bytes] = {}
        # Part names are compared ignoring case, and a content type left behind
        # for a missing part still claims its name.
        dst_types = ElementTree.fromstring(dst.read("[Content_Types].xml"))
        self.taken = {name.casefold() for name in dst.namelist()} | {
            item.get("PartName", "").lstrip("/").casefold()
            for item in dst_types.iter(f"{{{CT_NS}}}Override")
        }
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
            raise ValueError(_("unsupported Excel file: missing {tag}").format(tag="sheets"))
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

        typeface = self._chart_typeface()
        for part, content_type in self.content_types:
            if content_type == CHART_TYPE:
                # Chart formulas name their sheets; point them at the renamed copies.
                xml = self._chart_xml(self.changed[part].decode("utf-8"), renames)
                xml = _explicit_chart_defaults(xml)
                if typeface is not None:
                    xml = _pin_chart_font(xml, typeface)
                self.changed[part] = xml.encode()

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

    def _chart_typeface(self) -> str | None:
        """Return the export theme's body font, which its charts are drawn in."""
        for rel in _read_rels(self.src, "xl/workbook.xml"):
            if rel.get("Type") == THEME_REL:
                theme = ElementTree.fromstring(self.src.read(_resolve("xl/workbook.xml", rel["Target"])))
                latin = theme.find(f".//{{{DRAWING_NS}}}minorFont/{{{DRAWING_NS}}}latin")
                if latin is not None:
                    return latin.get("typeface")
        return None

    def _new_names(self, names: list[str]) -> dict[str, str]:
        taken = {
            sheet.get("name", "").casefold()
            for sheet in self.dst_workbook.iter(f"{{{MAIN_NS}}}sheet")
        }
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
        while True:
            candidate = posixpath.join(folder, f"{stem}{number}{extension}")
            names = {candidate.casefold(), _rels_part(candidate).casefold()}
            if not names & self.taken:
                self.taken |= names
                return candidate
            number += 1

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
            self.changed[_rels_part(new_part)] = _rels_xml(relationships)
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
            if re.search(r'\bs="\d+"', attributes):
                attributes = re.sub(r'\bs="(\d+)"', lambda m: f's="{style_map[int(m.group(1))]}"', attributes)
            else:
                # Unstyled cells would take the target's default font.
                attributes += f' s="{style_map[0]}"'
            if body is not None and re.search(r'\bt="s"', attributes):
                index = int(re.search(r"<v>(\d+)</v>", body).group(1))  # type: ignore[union-attr]
                attributes = attributes.replace('t="s"', 't="inlineStr"')
                body = f'<is><t xml:space="preserve">{escape(strings[index])}</t></is>'
            return f"<c{attributes}/>" if body is None else f"<c{attributes}>{body}</c>"

        # Shared strings become inline so the target's string table stays untouched.
        # Plain number cells are left for the template below; `cell` gives
        # them the same result, the default style appended.
        xml = _OTHER_CELL.sub(cell, xml)
        if _PLAIN_CELL.search(xml):
            xml = _PLAIN_CELL.sub(rf'<c r="\1" s="{style_map[0]}"><v>', xml)
        xml = re.sub(
            r'(<row\b[^>]*?\bs=")(\d+)"',
            lambda m: f'{m.group(1)}{style_map[int(m.group(2))]}"', xml,
        )
        xml = re.sub(
            r'(<col\b[^>]*?\bstyle=")(\d+)"',
            lambda m: f'{m.group(1)}{style_map[int(m.group(2))]}"', xml,
        )
        # Two selected tabs would group the sheets in Excel.
        return _drop_tab_selected(xml)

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
        """Append the generated cell formats to the target, mapping old to new indexes.

        Every format is copied, the default one included, with its fonts
        detached from the theme so the cells keep the export's fonts.
        """
        src = ElementTree.fromstring(self.src.read("xl/styles.xml"))
        dst_xml = self.dst.read("xl/styles.xml").decode("utf-8")
        root = re.search(r"<((?:\w+:)?)styleSheet\b[^>]*>", dst_xml)
        if root is None:
            raise ValueError(_("unsupported Excel file: missing {tag}").format(tag="styleSheet"))
        prefix = root.group(1)

        def section(tag: str) -> list[ElementTree.Element]:
            parent = src.find(f"{{{MAIN_NS}}}{tag}")
            return list(parent) if parent is not None else []

        xfs = section("cellXfs")
        added: dict[str, list[str]] = {"fonts": [], "fills": [], "borders": [], "cellXfs": []}
        maps: dict[str, dict[int, int]] = {"fonts": {}, "fills": {0: 0, 1: 1}, "borders": {0: 0}}
        attribute = {"fonts": "fontId", "fills": "fillId", "borders": "borderId"}
        numfmts = {
            int(item.get("numFmtId", "0")): item.get("formatCode", "")
            for item in section("numFmts")
        }
        existing_ids = [int(value) for value in re.findall(r'<(?:\w+:)?numFmt\b[^>]*?\bnumFmtId="(\d+)"', dst_xml)]
        next_numfmt = max([FIRST_CUSTOM_NUMFMT - 1, *existing_ids]) + 1
        numfmt_map: dict[int, int] = {}
        new_numfmts: list[str] = []
        style_map: dict[int, int] = {}
        base = _count(dst_xml, "cellXfs")
        for index, xf in enumerate(xfs):
            xf = copy.deepcopy(xf)
            for tag, attr in attribute.items():
                old = int(xf.get(attr, "0"))
                if old not in maps[tag]:
                    maps[tag][old] = _count(dst_xml, tag) + len(added[tag])
                    element = copy.deepcopy(section(tag)[old])
                    # A scheme font is drawn in the theme's font, whatever its name.
                    for scheme in element.findall(f"{{{MAIN_NS}}}scheme"):
                        element.remove(scheme)
                    added[tag].append(_element_xml(element, prefix))
                xf.set(attr, str(maps[tag][old]))
            xf.set("applyFont", "1")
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
