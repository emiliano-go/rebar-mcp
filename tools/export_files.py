"""File writers for data exports: CSV, Markdown, JSON, PDF and DOCX.

The spreadsheet writer lives with the database layer (db_tool.write_xlsx)
because grouped database answers already produce exports there. Everything
here is the standard library: the PDF is a real text PDF assembled from its
own objects, and the DOCX is the minimal OOXML package Word and LibreOffice
open. No new dependency is needed for any format.
"""
import csv
import json
import re
import textwrap
import zipfile

# XML 1.0 has no way to represent most C0 controls, and a single one in a
# cell makes the whole DOCX/XLSX part unparseable - Word refuses to open it.
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _cell(value):
    return "" if value is None else str(value)


_NUMBER = re.compile(r"-?\d+(?:\.\d+)?$")


def _csv_cell(value):
    """One CSV cell that a spreadsheet cannot read as a formula.

    Excel (and LibreOffice) evaluate a cell starting with = + - @, tab or CR
    even in a CSV, so a document value like "=HYPERLINK(...)" becomes code
    when the export is opened. A leading apostrophe is the spreadsheet's own
    "this is text" marker. A plain negative number keeps its sign: it is a
    number, not a formula.
    """
    text = _cell(value)
    if not text:
        return text
    if text[0] in "=+@\t\r" or (text[0] == "-" and not _NUMBER.match(text)):
        return "'" + text
    return text


def write_csv(path, headers, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([_csv_cell(h) for h in headers])
        for row in rows:
            writer.writerow([_csv_cell(v) for v in row])


def _md_table(headers, rows):
    def cell(v):
        # a CR is a line break to a markdown reader just like an LF
        return (_cell(v).replace("\r\n", " ").replace("\r", " ")
                .replace("\n", " ").replace("|", "\\|").strip())

    out = ["| " + " | ".join(cell(h) for h in headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        out.append("| " + " | ".join(cell(v) for v in row) + " |")
    return "\n".join(out)


def write_md(path, title, headers, rows):
    with open(path, "w", encoding="utf-8") as fh:
        if title:
            fh.write("# %s\n\n" % title)
        fh.write(_md_table(headers, rows))
        fh.write("\n")


def write_json(path, title, headers, rows):
    payload = {"title": title,
               "headers": [_cell(h) for h in headers],
               "rows": [[_cell(v) for v in row] for row in rows]}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1, ensure_ascii=False)
        fh.write("\n")


# ---- PDF -------------------------------------------------------------------
def _pdf_text(value):
    return (_cell(value).replace("\\", "\\\\").replace("(", "\\(")
            .replace(")", "\\)"))


def _table_lines(title, headers, rows, width=88):
    """The table as fixed-width text lines, wrapped rather than cut."""
    headers = [_cell(h) for h in headers]
    body = [[_cell(v) for v in row] for row in rows]
    cols = len(headers)
    for row in body:
        while len(row) < cols:
            row.append("")
    widths = []
    for i in range(cols):
        widest = max([len(headers[i])] + [len(row[i]) for row in body])
        widths.append(max(6, min(30, widest)))
    # the total has to fit a Courier line: shrink the widest column first
    while sum(widths) + 3 * (cols - 1) > width and max(widths) > 6:
        widths[widths.index(max(widths))] -= 1

    def cells_line(cells):
        return "   ".join(c[:w].ljust(w) for c, w in zip(cells, widths)).rstrip()

    lines = []
    if title:
        lines += [title, ""]
    lines += [cells_line(headers), "-" * min(width, sum(widths)
                                              + 3 * (cols - 1))]
    for row in body:
        wrapped = [textwrap.wrap(row[i] or "", widths[i]) or [""]
                   for i in range(cols)]
        for k in range(max(len(w) for w in wrapped)):
            lines.append(cells_line([w[k] if k < len(w) else ""
                                     for w in wrapped]))
    return lines


def _paginate(lines, per_page=54):
    return [lines[i:i + per_page] for i in range(0, len(lines), per_page)] \
        or [[]]


def write_pdf(path, title, headers, rows):
    pages = _paginate(_table_lines(title, headers, rows))
    n = len(pages)
    font_id = 3 + 2 * n
    objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: ("<< /Type /Pages /Kids [%s] /Count %d >>"
                % (" ".join("%d 0 R" % (3 + 2 * i) for i in range(n)),
                   n)).encode()}
    for i, lines in enumerate(pages):
        page_id, content_id = 3 + 2 * i, 4 + 2 * i
        objs[page_id] = (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            "/Contents %d 0 R /Resources << /Font << /F1 %d 0 R >> >> >>"
            % (content_id, font_id)).encode()
        ops = ["BT /F1 9 Tf 36 756 Td"]
        for k, line in enumerate(lines):
            if k:
                ops.append("0 -12 Td")
            ops.append("(%s) Tj" % _pdf_text(line))
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1", "replace")
        objs[content_id] = (b"<< /Length %d >>\nstream\n" % len(stream)
                            + stream + b"\nendstream")
    objs[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for i in range(1, font_id + 1):
        offsets[i] = len(out)
        out += ("%d 0 obj\n" % i).encode() + objs[i] + b"\nendobj\n"
    xref = len(out)
    out += ("xref\n0 %d\n" % (font_id + 1)).encode()
    out += b"0000000000 65535 f \n"
    for i in range(1, font_id + 1):
        out += ("%010d 00000 n \n" % offsets[i]).encode()
    out += ("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
            % (font_id + 1, xref)).encode()
    with open(path, "wb") as fh:
        fh.write(bytes(out))


# ---- DOCX ------------------------------------------------------------------
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _x(value):
    return (_XML_ILLEGAL.sub("", _cell(value))
            .replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _docx_par(text, bold=False):
    run = ("<w:r><w:rPr><w:b/></w:rPr><w:t xml:space=\"preserve\">%s</w:t></w:r>"
           % _x(text) if bold
           else "<w:r><w:t xml:space=\"preserve\">%s</w:t></w:r>" % _x(text))
    return "<w:p>%s</w:p>" % run


def _docx_cell(value):
    return ("<w:tc><w:tcPr><w:tcW w:w=\"0\" w:type=\"auto\"/></w:tcPr>"
            "<w:p><w:r><w:t xml:space=\"preserve\">%s</w:t></w:r></w:p>"
            "</w:tc>" % _x(value))


def _docx_table(headers, rows):
    def tr(cells):
        return "<w:tr>%s</w:tr>" % "".join(_docx_cell(c) for c in cells)

    body = "".join(tr(row) for row in rows)
    return ("<w:tbl><w:tblPr><w:tblW w:w=\"0\" w:type=\"auto\"/></w:tblPr>"
            "<w:tblGrid/>%s%s</w:tbl>" % (tr(headers), body))


def write_docx(path, title, headers, rows):
    body = []
    if title:
        body += [_docx_par(title, bold=True), _docx_par("")]
    body.append(_docx_table(headers, rows))
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="%s"><w:body>%s'
                '<w:sectPr/></w:body></w:document>'
                % (_W, "".join(body)))
    parts = {
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
            'content-types"><Default Extension="rels" ContentType="application/'
            'vnd.openxmlformats-package.relationships+xml"/><Default '
            'Extension="xml" ContentType="application/xml"/><Override '
            'PartName="/word/document.xml" ContentType="application/vnd.'
            'openxmlformats-officedocument.wordprocessingml.document.main+'
            'xml"/></Types>',
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships"><Relationship Id="rId1" Type="http://schemas.'
            'openxmlformats.org/officeDocument/2006/relationships/'
            'officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": document,
        "word/_rels/document.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships"/>',
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in parts.items():
            zf.writestr(name, text)


def write_any(path, fmt, title, headers, rows):
    """Write one export in the requested format; raise on an unknown one."""
    if fmt == "xlsx":
        from tools import db_tool
        db_tool.write_xlsx(path, headers, rows)
    elif fmt == "csv":
        write_csv(path, headers, rows)
    elif fmt == "md":
        write_md(path, title, headers, rows)
    elif fmt == "json":
        write_json(path, title, headers, rows)
    elif fmt == "pdf":
        write_pdf(path, title, headers, rows)
    elif fmt == "docx":
        write_docx(path, title, headers, rows)
    else:
        raise ValueError("no writer for format %r" % fmt)
