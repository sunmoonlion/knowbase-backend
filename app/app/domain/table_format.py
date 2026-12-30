"""本人按版阅读和孵化共用文件解析。孵化只返回表轴：第一行、第一列的标签，不含表格数据区，也不求值公式。

沿用孵化契约的有界投影：50 张表、200 列、500 行、每个标签 200 字。
CSV 第一行视为表头，先按 UTF-8、读不通再按 GB18030（国内常见导出，账 186）；
xlsx 按工作簿关系定位工作表，不猜 sheet1.xml，单元格省略 `r` 时按出现顺序
记为下一列（OOXML 允许）。
旧 xls、PDF、正文文件没有可可靠提取的表轴，回空；坏表格拒绝而非伪装为空。
"""

from __future__ import annotations

import csv
import io
import posixpath
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal
from xml.etree import ElementTree as ET

from app.domain.user_data import refused, workbook_sheets

MAX_XML = 8 * 1024 * 1024
MAX_TOTAL_XML = 32 * 1024 * 1024
MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


@dataclass(frozen=True)
class TableFormat:
    name: str
    columns: tuple[str, ...] = ()
    rows: tuple[str, ...] = ()
    complete_header: bool = False


def column_status(
    tables: tuple[TableFormat, ...], sheet: str, column: str
) -> Literal["present", "missing", "unknown"]:
    matches = [table for table in tables if table.name == sheet]
    if len(matches) != 1:
        return "unknown"
    table = matches[0]
    if column in table.columns and (len(column) < 200 or table.complete_header):
        return "present"
    return "missing" if table.complete_header else "unknown"


def _label(value: str) -> str:
    return value.strip()[:200]


def _row_label(value: str) -> str:
    value = _label(value)
    # 第一列可能就是数值，不将它误作行标签。
    if not value or value.startswith("="):
        return ""
    try:
        Decimal(value.replace(",", ""))
    except InvalidOperation:
        return value
    return ""


def _csv_text(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        # GB18030 覆盖 GBK、GB2312；再不通就照旧当坏表拒绝
        return content.decode("gb18030")


Row = tuple[int, list[str | None]]


def table_formats(
    media_type: str, content: bytes, header_sheet: str | None = None
) -> tuple[TableFormat, ...]:
    result = []
    for names, index, records in sheets_of(
        media_type, content, header_sheet=header_sheet
    ):
        header: list[str] = []
        labels: list[str] = []
        complete = False
        for number, row in records:
            if number == 1:
                header = [_label(v or "") for v in row[:200]]
                complete = (
                    bool(header)
                    and len(row) <= 200
                    and all(v and len(v.strip()) <= 200 for v in row)
                    and all(header)
                )
                if header_sheet is not None:
                    break
            elif header_sheet is not None or number > 501:
                break
            elif row and (label := _row_label(row[0] or "")):
                labels.append(label)
        result.append(TableFormat(names[index], tuple(header), tuple(labels), complete))
    return tuple(result)


def _records(rows: Iterator[Row]) -> Iterator[Row]:
    with _checked():
        yield from rows


def sheets_of(
    media_type: str,
    content: bytes,
    *,
    header_sheet: str | None = None,
    index: int | None = None,
) -> Iterator[tuple[list[str], int, Iterator[Row]]]:
    """原件按指定工作表读单元格。没有指定序号时只解表轴。"""
    with _checked():
        if (
            media_type.split(";", 1)[0] == "text/csv"
            and header_sheet in (None, "")
            and index in (None, 0)
        ):

            def csv_rows() -> Iterator[Row]:
                for i, record in enumerate(
                    csv.reader(io.StringIO(_csv_text(content)), strict=True), 1
                ):
                    yield i, list(record)

            yield [""], 0, _records(csv_rows())
        if (
            media_type
            == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ):
            yield from _xlsx(content, header_sheet, index)


def _xlsx(
    content: bytes, header_sheet: str | None, index: int | None
) -> Iterator[tuple[list[str], int, Iterator[Row]]]:
    with zipfile.ZipFile(io.BytesIO(content)) as book:
        consumed = 0

        def xml(path: str) -> ET.Element:
            nonlocal consumed
            info = book.getinfo(path)
            consumed += info.file_size
            if info.file_size > MAX_XML or consumed > MAX_TOTAL_XML:
                raise ValueError("XML limit")
            data = book.read(info)
            if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
                raise ValueError("XML declarations")
            return ET.fromstring(data)

        sheets = workbook_sheets(book)
        consumed = book.getinfo("xl/workbook.xml").file_size
        links = xml("xl/_rels/workbook.xml.rels")
        targets = {
            link.get("Id"): link.get("Target", "")
            for link in links
            if link.get("TargetMode") != "External"
        }
        strings: list[str] = []
        if "xl/sharedStrings.xml" in book.namelist():
            strings = [
                "".join(t.text or "" for t in item.iter(f"{MAIN}t"))
                for item in xml("xl/sharedStrings.xml")
            ]

        def cell_value(cell: ET.Element) -> str | None:
            if cell.find(f"{MAIN}f") is not None:
                return None  # 不使用公式及其缓存值
            kind = cell.get("t")
            if kind == "inlineStr":
                return "".join(t.text or "" for t in cell.iter(f"{MAIN}t"))
            value = cell.findtext(f"{MAIN}v", "")
            if kind == "s":
                index = int(value)
                if not 0 <= index < len(strings):
                    raise ValueError("shared string index")
                return strings[index]
            return value if kind in (None, "n", "str") else None

        def sheet_rows(document: ET.Element) -> Iterator[Row]:
            number = 0
            for row in document.iter(f"{MAIN}row"):
                logical_row = int(row.get("r", str(number + 1)))
                if not number < logical_row <= 1_048_576:
                    raise ValueError("invalid row order")
                number = logical_row
                if index is None and (
                    number > 501 or (header_sheet is not None and number > 1)
                ):
                    break
                values: list[str | None] = []
                column = 0
                for cell in row.findall(f"{MAIN}c"):
                    last = column
                    letters = ""
                    ref = cell.get("r")
                    if ref is None:
                        column += 1  # 省略 r：紧接上一格的下一列
                    else:
                        letters = ref.rstrip("0123456789")
                        if not 1 <= len(letters) <= 3 or not all(
                            "A" <= c <= "Z" for c in letters
                        ):
                            raise ValueError("invalid cell reference")
                        column = 0
                        for letter in letters:
                            column = column * 26 + ord(letter) - ord("A") + 1
                    if (
                        column <= last
                        or column > 16384
                        or (ref and int(ref[len(letters) :]) != number)
                    ):
                        raise ValueError("invalid cell position")
                    if index is None and column > (201 if number == 1 else 1):
                        if number == 1 and len(values) <= 200:
                            values.extend([""] * (201 - len(values)))
                        continue
                    values.extend([""] * (column - 1 - len(values)))
                    values.append(cell_value(cell))
                yield number, values

        names = [sheet.get("name", "")[:255] for sheet in sheets]
        for i, sheet in enumerate(sheets):
            if index is not None and index != i:
                continue
            if header_sheet is not None and sheet.get("name") != header_sheet:
                continue
            target = targets.get(sheet.get(f"{REL}id"))
            if not target:
                raise ValueError("missing sheet relationship")
            path = posixpath.normpath(posixpath.join("xl", target))
            if target.startswith("/"):
                path = target.lstrip("/")
            if not path.startswith("xl/") or "\\" in path:
                raise ValueError("invalid sheet path")
            document = xml(path)
            yield names, i, _records(sheet_rows(document))


@contextmanager
def _checked() -> Iterator[None]:
    try:
        yield
    except (
        ValueError,
        KeyError,
        UnicodeError,
        csv.Error,
        ET.ParseError,
        zipfile.BadZipFile,
        RuntimeError,
        OSError,
    ):
        raise refused(
            "format_unreadable", "table format is malformed or exceeds limits"
        ) from None
