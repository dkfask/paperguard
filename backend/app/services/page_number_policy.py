"""Prepare a reviewed, section-bound footer for body page numbers."""
from __future__ import annotations

import hashlib
import re
import zipfile

from lxml import etree

from app.core.extract.xml_utils import NS, load_part, qn
from app.services.source_template_profile import ProfileError

PART = "word/footerPGBody.xml"
REL_ID = "rIdPGBodyFooter"
REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer"
CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"


def sections(root):
    body = root.find(qn("w:body"))
    if body is None:
        raise ProfileError("母版缺少正文，无法定位页码区域")
    result = []
    for node in body:
        section = node if node.tag == qn("w:sectPr") else node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
        if section is not None:
            result.append(section)
    return result


_FIELD_INSTR = {
    "PAGE": re.compile(r"^\s*PAGE\b", re.I),
    "NUMPAGES": re.compile(r"^\s*NUMPAGES\b", re.I),
}


def _field_kind(instruction):
    for kind, pattern in _FIELD_INSTR.items():
        if pattern.match(instruction or ""):
            return kind
    return None


def _normalize_ws(text):
    return re.sub(r"[\s ]+", " ", text).strip()


_PAGE_PATTERNS = [
    (re.compile(r"^\{PAGE\}$"), "page_only"),
    (re.compile(r"^第\s*\{PAGE\}\s*页$"), "decorated_page"),
    (re.compile(r"^第\s*\{PAGE\}\s*页\s*共\s*\{NUMPAGES\}\s*页$"), "page_of_total"),
    (re.compile(r"^第\s*\{PAGE\}\s*页\s*/\s*共\s*\{NUMPAGES\}\s*页$"), "page_of_total"),
    (re.compile(r"^[-—]\s*\{PAGE\}\s*[-—]$"), "decorated_page"),
    (re.compile(r"^\{PAGE\}\s*/\s*\{NUMPAGES\}$"), "page_of_total"),
    (re.compile(r"^Page\s+\{PAGE\}$", re.I), "decorated_page"),
    (re.compile(r"^Page\s+\{PAGE\}\s+of\s+\{NUMPAGES\}$", re.I), "page_of_total"),
]


def _match_page_pattern(text):
    for pattern, name in _PAGE_PATTERNS:
        if pattern.match(text):
            return name
    return None


def _paragraph_text_and_fields(paragraph):
    """Tokenize one footer paragraph: literal run text is kept verbatim and
    a recognized PAGE/NUMPAGES field becomes a {PAGE}/{NUMPAGES} marker.
    Returns (ok, canonical); ok is False for any unsupported structure."""
    parts, state, instruction = [], None, ""
    for child in paragraph:
        if child.tag == qn("w:pPr"):
            continue
        if child.tag == qn("w:fldSimple"):
            kind = _field_kind(child.get(qn("w:instr"), ""))
            if kind is None or state:
                return False, ""
            if any(n.tag not in {qn("w:fldSimple"), qn("w:r"), qn("w:rPr"), qn("w:t")} and
                   not any(a.tag == qn("w:rPr") for a in n.iterancestors()) for n in child.iter()):
                return False, ""
            parts.append("{" + kind + "}")
            continue
        if child.tag != qn("w:r"):
            return False, ""
        for item in child:
            if item.tag == qn("w:rPr"):
                continue
            if item.tag == qn("w:fldChar"):
                fld_kind = item.get(qn("w:fldCharType"))
                if fld_kind == "begin" and state is None:
                    state, instruction = "instruction", ""
                elif fld_kind == "separate" and state == "instruction":
                    kind = _field_kind(instruction)
                    if kind is None:
                        return False, ""
                    state = "result"
                    parts.append("{" + kind + "}")
                elif fld_kind == "end" and state == "result":
                    state = None
                else:
                    return False, ""
            elif item.tag == qn("w:instrText") and state == "instruction":
                instruction += item.text or ""
            elif item.tag == qn("w:t"):
                if state == "instruction":
                    return False, ""
                if state is None:
                    parts.append(item.text or "")
            else:
                return False, ""
    if state is not None:
        return False, ""
    return True, "".join(parts)


def _single_row_table_text(table):
    rows = table.findall(qn("w:tr"))
    if len(rows) != 1:
        return None
    texts = []
    for cell in rows[0].findall(qn("w:tc")):
        combined = ""
        for para in cell.findall(qn("w:p")):
            ok, canon = _paragraph_text_and_fields(para)
            if not ok:
                return None
            combined += canon
        normalized = _normalize_ws(combined)
        if normalized:
            texts.append(normalized)
    return " ".join(texts) if texts else None


def _footer_is_page_only(root):
    """Classify a footer's page-number content.

    Returns (ok, footer_format). footer_format is one of "page_only",
    "decorated_page", "page_of_total" or "table_page" when ok is True,
    and None when the footer is rejected.
    """
    children = list(root)
    if len(children) == 1 and children[0].tag == qn("w:tbl"):
        text = _single_row_table_text(children[0])
        if text is None or _match_page_pattern(text) is None:
            return False, None
        return True, "table_page"
    canonical_parts = []
    for paragraph in children:
        if paragraph.tag != qn("w:p"):
            return False, None
        ok, canon = _paragraph_text_and_fields(paragraph)
        if not ok:
            return False, None
        canonical_parts.append(canon)
    combined = _normalize_ws("".join(canonical_parts))
    if combined == "":
        # A footer with no fields and no visible text carries nothing to
        # preserve, so it is as safe to overwrite as a bare PAGE field.
        return True, "page_only"
    footer_format = _match_page_pattern(combined)
    if footer_format is None:
        return False, None
    return True, footer_format


def footer_bytes(settings, *, dirty=False):
    footer = etree.Element(qn("w:ftr"), nsmap={"w": NS["w"]})
    paragraph = etree.SubElement(footer, qn("w:p"))
    ppr = etree.SubElement(paragraph, qn("w:pPr"))
    etree.SubElement(ppr, qn("w:jc")).set(qn("w:val"), "center")
    field = etree.SubElement(paragraph, qn("w:fldSimple"))
    field.set(qn("w:instr"), " PAGE ")
    field.set(qn("w:dirty"), "true" if dirty else "false")
    run = etree.SubElement(field, qn("w:r"))
    rpr = etree.SubElement(run, qn("w:rPr"))
    fonts = etree.SubElement(rpr, qn("w:rFonts"))
    for slot in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(qn("w:" + slot), settings["font"])
    for tag in ("sz", "szCs"):
        etree.SubElement(rpr, qn("w:" + tag)).set(qn("w:val"), str(round(settings["size_pt"] * 2)))
    etree.SubElement(run, qn("w:t")).text = "1"
    return etree.tostring(footer, xml_declaration=True, encoding="UTF-8", standalone=True)


def compile_page_number_policy(archive: zipfile.ZipFile, root, headings, settings):
    if not settings:
        return None
    body = root.find(qn("w:body"))
    first = next((h for h in headings if h.get("kind") == "heading1"), None)
    if body is None or first is None:
        raise ProfileError("正文页码规则需要可识别的一级标题")
    children = list(body)
    index = first["index"]
    if not 0 <= index < len(children):
        raise ProfileError("正文页码起始章节已失效")
    boundaries, start, body_index = sections(root), 0, None
    for pos, node in enumerate(children):
        if pos == index:
            body_index = start
        section = node if node.tag == qn("w:sectPr") else node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
        if section is not None:
            start += 1
    if body_index is None or body_index >= len(boundaries):
        raise ProfileError("无法将正文标题绑定到分节")
    previous_boundary = max((i for i, node in enumerate(children[:index])
        if node.tag == qn("w:sectPr") or node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") is not None), default=-1)
    if any(node.xpath(".//w:t[normalize-space(.)] | .//w:drawing | .//w:pict | self::w:tbl", namespaces=NS)
           for node in children[previous_boundary + 1:index]):
        raise ProfileError("正文起始分节包含前置内容，无法单独设置正文页码")
    settings_xml = load_part(archive, "word/settings.xml")
    even_node = settings_xml.find(qn("w:evenAndOddHeaders")) if settings_xml is not None else None
    even_odd_active = even_node is not None and even_node.get(qn("w:val"), "1") not in {"0", "false", "off"}
    rels = load_part(archive, "word/_rels/document.xml.rels")
    by_id = {node.get("Id"): node for node in rels}
    if PART in archive.namelist() or REL_ID in by_id:
        raise ProfileError("正文页码部件与母版已有关系冲突")

    def _resolve_footer(rel_id, label):
        if not rel_id:
            raise ProfileError(f"正文{label}页脚关系无法安全解析")
        rel = by_id.get(rel_id)
        target = rel.get("Target", "") if rel is not None else ""
        if rel is None or rel.get("Type") != REL_TYPE or rel.get("TargetMode") is not None or not re.fullmatch(r"footer[^/]*\.xml", target):
            raise ProfileError(f"正文{label}页脚关系无法安全解析")
        part = "word/" + target
        if part not in archive.namelist():
            raise ProfileError(f"正文{label}页脚含其他内容，不能自动替换；请先完成模板适配")
        ok, fmt = _footer_is_page_only(load_part(archive, part))
        if not ok:
            raise ProfileError(f"正文{label}页脚含其他内容，不能自动替换；请先完成模板适配")
        return fmt

    current = current_even = None
    footer_format = even_footer_format = None
    for i, section in enumerate(boundaries):
        refs = section.findall(qn("w:footerReference"))
        by_type = {}
        for ref in refs:
            ref_type = ref.get(qn("w:type"))
            if ref_type not in {"default", "first", "even"} or ref_type in by_type:
                raise ProfileError("母版页脚关系不唯一")
            by_type[ref_type] = ref
        if "default" in by_type:
            current = by_type["default"].get(qn("r:id"))
        if "even" in by_type:
            current_even = by_type["even"].get(qn("r:id"))
        if i < body_index:
            continue
        has_title_pg = section.find(qn("w:titlePg")) is not None
        if has_title_pg and i != body_index:
            raise ProfileError("正文特殊首页尚不能自动套用页码规则")
        if not has_title_pg and "first" in by_type:
            raise ProfileError("正文特殊首页或奇偶页页脚尚不能自动套用页码规则")
        if "even" in by_type and not even_odd_active:
            raise ProfileError("奇偶页页脚尚不能自动套用正文页码规则")
        if current:
            footer_format = _resolve_footer(current, "默认")
        if even_odd_active:
            if not current_even:
                raise ProfileError("奇偶页页脚缺少偶数页页码")
            even_footer_format = _resolve_footer(current_even, "偶数页")
    payload = footer_bytes(settings)
    return {"settings": settings, "section_count": len(boundaries), "body_section_start": body_index,
            "part": PART, "relationship_id": REL_ID, "footer_sha256": hashlib.sha256(payload).hexdigest(),
            "footer_format": footer_format, "even_footer_format": even_footer_format}


def apply_page_number_sections(root, policy, *, collapsed_section_count: int = 0):
    if not policy:
        return
    found = sections(root)
    start = policy["body_section_start"]
    expected_count = policy["section_count"] - collapsed_section_count
    if len(found) != expected_count or not 0 <= start < len(found):
        raise ProfileError("正文页码分节映射已变化")
    for section in found[start:]:
        refs = [ref for ref in section.findall(qn("w:footerReference")) if ref.get(qn("w:type")) == "default"]
        if len(refs) > 1:
            raise ProfileError("正文页脚关系不唯一")
        if refs:
            ref = refs[0]
        else:
            ref = etree.Element(qn("w:footerReference"))
            position = sum(1 for node in section if node.tag in {qn("w:headerReference"), qn("w:footerReference")})
            section.insert(position, ref)
        ref.set(qn("w:type"), "default")
        ref.set(qn("r:id"), policy["relationship_id"])
