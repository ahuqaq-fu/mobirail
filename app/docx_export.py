"""零依赖标准库 Word (.docx) 导出器（支持中文微软雅黑、标题、要点列表与段落）。"""

from __future__ import annotations

import io
import re
import zipfile
from xml.sax.saxutils import escape

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""

_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""


def _para_xml(text: str, *, bold: bool = False, size_half_pt: int = 24, space_after: int = 120) -> str:
    safe = escape(text)
    b_tag = "<w:b/>" if bold else ""
    return (
        "<w:p>"
        f"<w:pPr><w:spacing w:after=\"{space_after}\" w:line=\"360\" w:lineRule=\"auto\"/></w:pPr>"
        "<w:r>"
        "<w:rPr>"
        "<w:rFonts w:ascii=\"Microsoft YaHei\" w:hAnsi=\"Microsoft YaHei\" w:eastAsia=\"Microsoft YaHei\"/>"
        f"{b_tag}<w:sz w:val=\"{size_half_pt}\"/><w:szCs w:val=\"{size_half_pt}\"/>"
        "</w:rPr>"
        f"<w:t xml:space=\"preserve\">{safe}</w:t>"
        "</w:r></w:p>"
    )


def markdown_to_docx_bytes(title: str, markdown_text: str) -> bytes:
    """将 Markdown/纯文本成果转换为标准 .docx 字节流。"""
    paras: list[str] = []
    clean_title = (title or "").strip()
    if clean_title:
        paras.append(_para_xml(clean_title, bold=True, size_half_pt=34, space_after=200))

    in_code = False
    for raw_line in (markdown_text or "").splitlines():
        line = raw_line.rstrip()
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            paras.append(_para_xml(line, size_half_pt=20, space_after=40))
            continue
        stripped = line.strip()
        if not stripped:
            continue
        m_head = re.match(r"^(#{1,3})\s+(.*)$", stripped)
        if m_head:
            lvl = len(m_head.group(1))
            sz = 30 if lvl == 1 else (26 if lvl == 2 else 24)
            paras.append(_para_xml(m_head.group(2).replace("**", ""), bold=True, size_half_pt=sz, space_after=140))
            continue
        m_list = re.match(r"^[-*•]\s+(.*)$", stripped)
        if m_list:
            item = re.sub(r"\*\*(.+?)\*\*", r"\1", m_list.group(1))
            paras.append(_para_xml(f"• {item}", size_half_pt=22, space_after=80))
            continue
        plain = re.sub(r"\*\*(.+?)\*\*", r"\1", stripped)
        plain = re.sub(r"`([^`]+)`", r"\1", plain)
        paras.append(_para_xml(plain, size_half_pt=22, space_after=120))

    if not paras:
        paras.append(_para_xml("（无正文内容）", size_half_pt=22))

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        + "".join(paras)
        + "<w:sectPr><w:pgSz w:w=\"11906\" w:h=\"16838\"/>"
        "<w:pgMar w:top=\"1440\" w:right=\"1440\" w:bottom=\"1440\" w:left=\"1440\"/></w:sectPr>"
        "</w:body></w:document>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def safe_filename(title: str, fallback: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", (title or "")).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)[:42].strip()
    return cleaned or fallback
