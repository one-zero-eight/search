"""MediaWiki tables ({| ... |}) -> markdown tables, deterministically.

The model garbles big tables with rowspan/colspan (cells slip to the wrong row) and loops on long ones, so tables never
reach it: `extract` swaps each table for a `@@TABLE_n@@` token and returns the finished markdown separately.
A spanned cell is repeated in every row/column it covers, so each row can be read (and found by search) on its own.
"""

import re

_ATTR_SPAN = re.compile(r'''\b(rowspan|colspan)\s*=\s*["']?([0-9]+)''', re.I)
TOKEN = "@@TABLE_{}@@"
TOKEN_PATTERN = re.compile(r"@@TABLE_([0-9]{1,6})@@")
MAX_SPAN = 64
MAX_ROWS = 512
MAX_COLUMNS = 64
MAX_CELLS = 16_384
MAX_TEXT = 2 * 1024 * 1024  # source text and expanded tables per page
_LINE_CELLS = re.compile(r"!!|\|\|")
_PLAIN_CELLS = re.compile(r"\|\|")


class TableLimit(ValueError):
    """The wiki table cannot be safely expanded."""


def inline(text: str, cell: bool = True) -> str:
    """Wiki inline markup -> markdown (links keep the wiki: scheme, resolved later by compile.link). cell=False: running text, not a table cell."""
    t = re.sub(r"\[\[(?:File|Image|Category):[^\]]*\]\]", "", text, flags=re.I)
    t = re.sub(r"\[\[([^\]|]+)\|([^\]]*)\]\]", lambda m: f"[{m.group(2).strip()}](wiki:{m.group(1).strip()})", t)
    t = re.sub(r"\[\[([^\]]+)\]\]", lambda m: f"[{m.group(1).strip()}](wiki:{m.group(1).strip()})", t)
    t = re.sub(r"\[((?:https?|mailto):[^\s\]]+)\s+([^\]]+)\]", r"[\2](\1)", t)
    t = re.sub(r"\[((?:https?|mailto):[^\s\]]+)\]", r"<\1>", t)
    t = re.sub(r"'''(.+?)'''", r"**\1**", t)
    t = re.sub(r"''(.+?)''", r"*\1*", t)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"</?(?:span|div|font|small|big|center|u|s|sup|sub|p)\b[^>]*>", "", t, flags=re.I)
    t = re.sub(r"\{\{[^{}]*\}\}", "", t)
    t = t.replace("&nbsp;", " ")
    if not cell:
        return t
    t = t.replace("|", "\\|")
    return " <br> ".join(p.strip() for p in t.split("\n") if p.strip())


def _split_cell(raw: str) -> tuple[dict, str]:
    """'attrs | content' -> (attrs, content); a pipe inside a link or without attributes is content."""
    if "|" in raw and "[[" not in raw.split("|", 1)[0] and not raw.lstrip().startswith("[["):
        head, content = raw.split("|", 1)
        if "=" in head or not head.strip():
            attrs = {}
            for name, value in _ATTR_SPAN.findall(head):
                if len(value) > len(str(MAX_SPAN)) or not 1 <= (span := int(value)) <= MAX_SPAN:
                    raise TableLimit("wiki table span exceeds its limit")
                attrs[name.lower()] = span
            return attrs, content
    return {}, raw


def _rows(body: str) -> tuple[str, list[list[tuple[bool, dict, list[str]]]]]:
    caption, rows, row = "", [], None
    depth = 0
    cells = 0

    for line in body.splitlines():
        s = line.strip()
        if s.startswith("{|"):
            depth += 1
        if depth > 1:  # a nested table stays inside its cell as plain text
            if row is not None and row:
                row[-1][2].append(line)
            if s.startswith("|}"):
                depth -= 1
            continue
        if s.startswith("|+"):
            caption = inline(s[2:])
        elif s.startswith("|-"):
            row = []
            rows.append(row)
            if len(rows) > MAX_ROWS:
                raise TableLimit("wiki table has too many rows")
        elif s.startswith("!") or s.startswith("|"):
            if row is None:
                row = []
                rows.append(row)
            header = s.startswith("!")
            parts = (_LINE_CELLS if header else _PLAIN_CELLS).split(s[1:], maxsplit=MAX_COLUMNS)
            cells += len(parts)
            if cells > MAX_CELLS or len(row) + len(parts) > MAX_COLUMNS:
                raise TableLimit("wiki table has too many cells")
            for p in parts:
                attrs, content = _split_cell(p)
                row.append((header, attrs, [content.strip()]))
        elif row:  # continuation line of the last cell
            row[-1][2].append(line)
    return caption, [r for r in rows if r]


def to_markdown(table: str) -> str:
    inner = table.strip()[2:]
    inner = inner[: inner.rfind("|}")] if "|}" in inner else inner
    caption, rows = _rows(inner.partition("\n")[2])  # the first line holds only the table's attributes
    grid: list[list[str | None]] = []
    header_rows = width = expanded = 0
    text_size = len(caption)
    for r, row in enumerate(rows):
        while len(grid) <= r:
            grid.append([])
        c = 0
        for is_header, attrs, content in row:
            while c < len(grid[r]) and grid[r][c] is not None:
                c += 1
            height, columns = attrs.get("rowspan", 1), attrs.get("colspan", 1)
            width = max(width, c + columns)
            bottom = max(len(grid), r + height)
            expanded += height * columns
            if bottom > MAX_ROWS or width > MAX_COLUMNS or bottom * width > MAX_CELLS or expanded > MAX_CELLS:
                raise TableLimit("wiki table grid exceeds its limit")
            text = inline("\n".join(content))
            text_size += (len(text) + 8) * height * columns  # include space for column separators
            if text_size > MAX_TEXT:
                raise TableLimit("wiki table output exceeds its limit")
            for dr in range(height):
                while len(grid) <= r + dr:
                    grid.append([])
                for dc in range(columns):
                    line = grid[r + dr]
                    while len(line) <= c + dc:
                        line.append(None)
                    line[c + dc] = text
            c += columns
        if all(h for h, _, _ in row) and header_rows == r:
            header_rows += 1
    grid = [[(cell or "") for cell in r + [None] * (width - len(r))] for r in grid]
    grid = [r for r in grid if any(r)]  # rows without any text
    keep = [i for i in range(width) if any(r[i] for r in grid)]  # columns without any text
    grid = [[r[i] for i in keep] for r in grid]
    if not grid:
        return ""
    header_rows = max(1, min(header_rows, len(grid) - 1 if len(grid) > 1 else 1))
    header = [" / ".join(dict.fromkeys(x for x in col if x)) for col in zip(*grid[:header_rows])]
    lines = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    lines += ["| " + " | ".join(r) + " |" for r in grid[header_rows:]]
    return (f"**{caption}**\n\n" if caption else "") + "\n".join(lines)


def extract(wikitext: str) -> tuple[str, list[str]]:
    """Wikitext without tables (each replaced by a token on its own line) and the markdown of the tables."""
    if len(wikitext) > MAX_TEXT:
        raise TableLimit("wiki page exceeds its text limit")
    out, tables, table, depth, expanded = [], [], [], 0, 0

    def append_table() -> None:
        nonlocal expanded
        if md := to_markdown("\n".join(table)):
            expanded += len(md)
            if expanded > MAX_TEXT:
                raise TableLimit("wiki page tables exceed their output limit")
            out.append(TOKEN.format(len(tables)))
            tables.append(md)

    wikitext = re.sub(r"<!--.*?-->", "", wikitext, flags=re.S)  # commented-out tables are not content
    for line in wikitext.splitlines():
        s = line.strip()
        if s.startswith("{|"):
            depth += 1
        if depth:
            table.append(line)
            if s.startswith("|}"):
                depth -= 1
                if depth == 0:
                    append_table()
                    table = []
        else:
            out.append(line)
    if table:  # a table the editors never closed
        append_table()
    return "\n".join(out), tables
