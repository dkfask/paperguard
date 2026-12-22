"""Fill mapped regions in a copy of the original OOXML package."""
from __future__ import annotations

import copy
import hashlib
import io
import math
import posixpath
import re
import zipfile
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Cm
from lxml import etree

from app.core.extract.xml_utils import NS, load_part, qn
from app.models.project import BlockType
from app.services.document_assets import resolve_document_image_path
from app.services.docx_smartart import append_inline_smartart, diagram_token
from app.services.digit_font_rules import BODY_KINDS, HEADING_KINDS, apply_digit_font
from app.services.master_layout_anchors import (
    block_bookmark_name, block_requires_layout_bookmark, leading_blank_heading_blocks,
    section_has_meaningful_content,
)
from app.services.references import (
    ReferenceInlineMappingError, has_multi_entry_reference_break, reference_block_text,
    reference_inline_runs, reference_number_for,
)
from app.services.source_template_profile import (
    ProfileError, verify_profile, commentless_source, package_manifest, digest, _heading_instruction,
    resolve_effective_headings, _BODY_HEADING_KINDS,
)

REL = "http://schemas.openxmlformats.org/package/2006/relationships"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def xml_bytes(root):
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def child(parent, tag, **attrs):
    node = parent.find(qn(tag))
    if node is None:
        node = etree.SubElement(parent, qn(tag))
    for key, value in attrs.items():
        node.set(qn("w:" + key), str(value))
    return node


_SECTPR_ORDER = (
    "w:headerReference", "w:footerReference", "w:footnotePr", "w:endnotePr", "w:type",
    "w:pgSz", "w:pgMar", "w:paperSrc", "w:pgBorders", "w:lnNumType", "w:pgNumType",
    "w:cols", "w:formProt", "w:vAlign", "w:noEndnote", "w:titlePg", "w:textDirection",
    "w:bidi", "w:rtlGutter", "w:docGrid", "w:printerSettings", "w:sectPrChange",
)


def _section_property(section, tag):
    target = qn(tag)
    existing = section.find(target)
    if existing is not None:
        return existing
    node = OxmlElement(tag)
    order = {qn(name): index for index, name in enumerate(_SECTPR_ORDER)}
    target_order = order[target]
    for index, current in enumerate(section):
        if order.get(current.tag, -1) > target_order:
            section.insert(index, node)
            break
    else:
        section.append(node)
    return node


def apply_page_layout(root, page_layout: dict[str, float] | None):
    """Apply signed template page settings to every section in the emitted document."""
    layout = page_layout or {}
    attributes = {
        "page_width_cm": ("w:pgSz", "w:w"),
        "page_height_cm": ("w:pgSz", "w:h"),
        "left_margin_cm": ("w:pgMar", "w:left"),
        "right_margin_cm": ("w:pgMar", "w:right"),
        "top_margin_cm": ("w:pgMar", "w:top"),
        "bottom_margin_cm": ("w:pgMar", "w:bottom"),
        "header_distance_cm": ("w:pgMar", "w:header"),
        "footer_distance_cm": ("w:pgMar", "w:footer"),
    }
    active = [(key, *attributes[key]) for key in attributes if key in layout]
    if not active:
        return
    section_properties = root.xpath(".//w:sectPr", namespaces=NS)
    if not section_properties:
        body = root.find(qn("w:body"))
        if body is None:
            raise ProfileError("母版缺少页面布局")
        section = OxmlElement("w:sectPr")
        body.append(section)
        section_properties = [section]
    for section in section_properties:
        for key, tag, attribute in active:
            node = _section_property(section, tag)
            node.set(qn(attribute), str(round(float(layout[key]) * 567)))


_PPR_ORDER = (
    "w:pStyle", "w:keepNext", "w:keepLines", "w:pageBreakBefore", "w:framePr",
    "w:widowControl", "w:numPr", "w:suppressLineNumbers", "w:pBdr", "w:shd",
    "w:tabs", "w:suppressAutoHyphens", "w:kinsoku", "w:wordWrap", "w:overflowPunct",
    "w:topLinePunct", "w:autoSpaceDE", "w:autoSpaceDN", "w:bidi", "w:adjustRightInd",
    "w:snapToGrid", "w:spacing", "w:ind", "w:contextualSpacing", "w:mirrorIndents",
    "w:suppressOverlap", "w:jc", "w:textDirection", "w:textAlignment",
    "w:textboxTightWrap", "w:outlineLvl", "w:divId", "w:cnfStyle", "w:rPr",
    "w:sectPr", "w:pPrChange",
)
_PPR_RANK = {qn(name): index for index, name in enumerate(_PPR_ORDER)}


def _ppr_child(ppr, tag, **attrs):
    target = qn(tag)
    node = ppr.find(target)
    if node is None:
        node = etree.Element(target)
        target_rank = _PPR_RANK.get(target, len(_PPR_ORDER))
        for index, current in enumerate(ppr):
            if _PPR_RANK.get(current.tag, len(_PPR_ORDER)) > target_rank:
                ppr.insert(index, node)
                break
        else:
            ppr.append(node)
    for key, value in attrs.items():
        node.set(qn("w:" + key), str(value))
    return node


def fit_image_dimensions_cm(
    source_width_emu: float,
    source_height_emu: float,
    requested_w_cm: float | None,
    requested_h_cm: float | None,
    max_width_cm: float,
    max_height_cm: float,
) -> tuple[float, float]:
    """Fit an image inside optional requested bounds and the page box, preserving aspect ratio."""
    if source_width_emu <= 0 or source_height_emu <= 0:
        raise ProfileError("图片原始尺寸无效")
    ratio = float(source_width_emu) / float(source_height_emu)
    if requested_w_cm is not None and requested_h_cm is not None:
        image_w = min(float(requested_w_cm), float(requested_h_cm) * ratio)
        image_h = image_w / ratio
    elif requested_w_cm is not None:
        image_w = float(requested_w_cm)
        image_h = image_w / ratio
    elif requested_h_cm is not None:
        image_h = float(requested_h_cm)
        image_w = image_h * ratio
    else:
        image_w = min(float(max_width_cm), float(source_width_emu) / 360000.0)
        image_h = image_w / ratio
    scale = min(1.0, float(max_width_cm) / image_w, float(max_height_cm) / image_h)
    return image_w * scale, image_h * scale


def apply_properties(paragraph, properties: dict):
    """Write normalized properties with their original units; no point/line mixing."""
    ppr = paragraph.find(qn("w:pPr"))
    if ppr is None:
        ppr = etree.Element(qn("w:pPr")); paragraph.insert(0, ppr)
    for prop, tag in (("keep_next", "keepNext"), ("page_break_before", "pageBreakBefore"), ("keep_lines", "keepLines"), ("widow_control", "widowControl")):
        key = "paragraph." + prop
        if key in properties:
            _ppr_child(ppr, "w:" + tag, val=int(properties[key]))
    for name in ("before", "after", "line"):
        value = properties.get("paragraph.spacing." + name)
        if not isinstance(value, dict):
            continue
        spacing = _ppr_child(ppr, "w:spacing")
        if name == "line":
            kind = value.get("kind", "auto")
            spacing.set(qn("w:lineRule"), kind)
            spacing.set(qn("w:line"), str(round(value["value"] * (240 if kind == "auto" else 20))))
        else:
            for suffix in (name, name + "Lines", name + "Autospacing"):
                spacing.attrib.pop(qn("w:" + suffix), None)
            attr = name + "Lines" if value.get("unit") == "line" else name
            spacing.set(qn("w:" + attr), str(round(value["value"] * (100 if attr.endswith("Lines") else 20))))
    hanging = properties.get("paragraph.indent.hanging")
    first_line = properties.get("paragraph.indent.first_line")
    has_hanging = isinstance(hanging, dict) and hanging.get("value", 0) != 0
    if has_hanging and isinstance(first_line, dict) and first_line.get("value", 0) != 0:
        raise ProfileError("段落不能同时设置首行缩进和悬挂缩进")
    if has_hanging:
        existing_indent = ppr.find(qn("w:ind"))
        if existing_indent is not None:
            for attr in ("firstLine", "firstLineChars"):
                existing_indent.attrib.pop(qn("w:" + attr), None)
    for name, attr in (("first_line", "firstLine"), ("hanging", "hanging"), ("left", "left"), ("right", "right")):
        value = properties.get("paragraph.indent." + name)
        if not isinstance(value, dict):
            continue
        indent = _ppr_child(ppr, "w:ind")
        indent.attrib.pop(qn("w:" + attr), None); indent.attrib.pop(qn("w:" + attr + "Chars"), None)
        # First-line and hanging indents are alternatives in one w:ind.
        # Even an explicit firstLine=0 can suppress a nonzero hanging indent.
        if name == "first_line" and has_hanging:
            continue
        chars = value.get("unit") == "character"
        indent.set(qn("w:" + attr + ("Chars" if chars else "")), str(round(value["value"] * (100 if chars else 20))))
        # Retain a matching physical twips fallback alongside hangingChars so
        # readers that ignore *Chars still align continuation lines properly.
        if name == "hanging" and chars and value["value"] != 0:
            size = properties.get("font.size")
            if isinstance(size, dict) and size.get("unit") == "pt":
                size_pt = size.get("value")
                if (isinstance(size_pt, (int, float)) and not isinstance(size_pt, bool)
                        and math.isfinite(size_pt) and size_pt > 0):
                    indent.set(qn("w:hanging"), str(round(value["value"] * size_pt * 20)))
        # Word can retain an inherited physical first-line offset even when
        # firstLineChars is explicitly zero. Reset both representations.
        if name == "first_line" and chars and value["value"] == 0:
            indent.set(qn("w:firstLine"), "0")
    if "paragraph.align" in properties:
        align = properties["paragraph.align"]
        _ppr_child(ppr, "w:jc", val="both" if align == "justify" else align)
    for run in paragraph.iter(qn("w:r")):
        rpr = run.find(qn("w:rPr"))
        if rpr is None:
            rpr = etree.Element(qn("w:rPr")); run.insert(0, rpr)
        for slot in ("eastAsia", "ascii", "hAnsi", "cs"):
            value = properties.get("font." + slot)
            if isinstance(value, str) and value:
                fonts = child(rpr, "w:rFonts")
                fonts.set(qn("w:" + slot), value)
                fonts.attrib.pop(qn("w:" + slot + "Theme"), None)
        size = properties.get("font.size", {})
        if size:
            child(rpr, "w:sz", val=round(size["value"] * 2)); child(rpr, "w:szCs", val=round(size["value"] * 2))
        for prop, tag in (("bold", "b"), ("italic", "i")):
            if "font." + prop in properties:
                child(rpr, "w:" + tag, val=int(properties["font." + prop]))
        if "font.underline" in properties:
            value = properties["font.underline"]
            if value not in {"none", "single", "double", "thick", "dotted", "dash", "dotDash", "wave", "words"}:
                raise ProfileError("母版使用了当前排版器不支持的下划线类型")
            child(rpr, "w:u", val=value)
        if "font.highlight" in properties:
            value = properties["font.highlight"]
            if value not in {"black", "blue", "cyan", "green", "magenta", "red", "yellow", "white", "darkBlue", "darkCyan", "darkGreen", "darkMagenta", "darkRed", "darkYellow", "darkGray", "lightGray", "none"}:
                raise ProfileError("母版使用了当前排版器不支持的文字底纹")
            child(rpr, "w:highlight", val=value)
        if "font.vertical_alignment" in properties:
            value = properties["font.vertical_alignment"]
            if value not in {"baseline", "superscript", "subscript"}:
                raise ProfileError("母版使用了当前排版器不支持的上下标格式")
            child(rpr, "w:vertAlign", val=value)
        if properties.get("font.color"):
            color = child(rpr, "w:color", val=properties["font.color"])
            for attr in ("themeColor", "themeTint", "themeShade"):
                color.attrib.pop(qn("w:" + attr), None)


def text_paragraph(text: str, properties: dict):
    paragraph = OxmlElement("w:p")
    run = etree.SubElement(paragraph, qn("w:r"))
    for index, line in enumerate(text.split("\n")):
        if index:
            etree.SubElement(run, qn("w:br"))
        for col, part in enumerate(line.split("\t")):
            if col:
                etree.SubElement(run, qn("w:tab"))
            t = etree.SubElement(run, qn("w:t")); t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve"); t.text = part
    apply_properties(paragraph, properties)
    return paragraph


def caption_paragraph(prefix, caption, properties, gap="space"):
    if gap == "none" or not caption:
        return text_paragraph(f"{prefix}{caption}".rstrip(), properties)
    if gap != "one_character":
        return text_paragraph(f"{prefix} {caption}".rstrip(), properties)
    from app.core.export.caption_format import set_one_character_gap_width
    paragraph = text_paragraph(prefix, properties)
    for value in ("\u3000", caption):
        fragment = text_paragraph(value, properties)
        run = fragment.find(qn("w:r"))
        if value == "\u3000":
            set_one_character_gap_width(run)
        paragraph.append(run)
    return paragraph


def image_line_spacing(properties: dict) -> dict:
    """Let an inline picture expand beyond a template's fixed text line."""
    line = properties.get("paragraph.spacing.line")
    if line is None:
        return {"kind": "auto", "unit": "multiple", "value": 1}
    if not isinstance(line, dict):
        raise ProfileError("图片段落的行距规则无效")
    kind = line.get("kind", "auto")
    value = line.get("value")
    expected_unit = "multiple" if kind == "auto" else "pt"
    if (kind not in {"auto", "exact", "atLeast"}
            or isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0
            or line.get("unit", expected_unit) != expected_unit):
        raise ProfileError("图片段落的行距规则无效")
    if kind == "auto":
        # A sub-single multiple may make the graphic's line smaller than its
        # natural height; use a normal single line for the image only.
        return {"kind": "auto", "unit": "multiple", "value": max(1, value)}
    if round(value * 20) < 1:
        raise ProfileError("图片段落的行距规则无效")
    return {"kind": "atLeast", "unit": "pt", "value": value}


def make_generated_content_visible(root):
    """Override hidden formatting on student-owned content, not the source master."""
    controls = root.xpath(
        ".//w:sdt[starts-with(w:sdtPr/w:tag/@w:val,'pg-field:') "
        "or starts-with(w:sdtPr/w:tag/@w:val,'pg-block:')]/w:sdtContent",
        namespaces=NS,
    )
    for content in controls:
        for run in content.iter(qn("w:r")):
            if not any(run.find(qn("w:" + tag)) is not None for tag in ("t", "drawing", "pict")):
                continue
            properties = run.find(qn("w:rPr"))
            if properties is None:
                properties = etree.Element(qn("w:rPr"))
                run.insert(0, properties)
            for name in ("vanish", "webHidden"):
                for old in properties.findall(qn("w:" + name)):
                    properties.remove(old)
                child(properties, "w:" + name, val="0")


def apply_content_decoration(run, block, inline=None):
    rpr = run.find(qn("w:rPr"))
    for flag, tag in (("bold", "b"), ("italic", "i"), ("underline", "u")):
        if getattr(block, flag, False) or (inline is not None and getattr(inline, flag, False)):
            child(rpr, "w:" + tag, val="single" if tag == "u" else "1")
    highlight = inline.highlight if inline is not None and inline.highlight is not None else block.highlight
    if highlight is not None:
        names = {name.lower(): name for name in (
            "yellow", "green", "cyan", "magenta", "red", "blue", "darkBlue", "darkCyan", "darkGreen",
            "darkMagenta", "darkRed", "darkYellow", "lightGray", "darkGray", "black",
        )}
        value = names.get(highlight.lower())
        if value is None:
            raise ProfileError("段落包含不支持的文字高亮颜色")
        child(rpr, "w:highlight", val=value)
    vertical = inline.vert_align if inline is not None and inline.vert_align is not None else block.vert_align
    if vertical is not None:
        if vertical not in {"superscript", "subscript"}:
            raise ProfileError("段落包含不支持的上下标格式")
        child(rpr, "w:vertAlign", val=vertical)


def control(tag: str, nodes):
    sdt = etree.Element(qn("w:sdt"), nsmap={"w15":W15,"mc":MC})
    pr = etree.SubElement(sdt, qn("w:sdtPr"))
    # Keep the binding for artifact inspection without the editing rectangle.
    # Scope the extension to properties so older readers can ignore it safely.
    pr.set("{"+MC+"}Ignorable", "w15")
    child(pr, "w:tag", val=tag)
    etree.SubElement(pr,"{"+W15+"}appearance").set("{"+W15+"}val","hidden")
    content = etree.SubElement(sdt, qn("w:sdtContent"))
    content.extend(nodes)
    return sdt


def add_block_bookmarks(root, project, profile, effective_headings):
    """Place zero-width anchors on each block boundary and its caption."""
    blocks = [block for section in project.sections for block in section.paragraphs]
    if len({block.id for block in blocks}) != len(blocks):
        raise ProfileError("项目内容块 ID 重复，无法建立稳定锚点")
    existing = root.findall(".//" + qn("w:bookmarkStart"))
    existing_names = {item.get(qn("w:name"), "").casefold() for item in existing}
    ids = [int(item.get(qn("w:id"))) for item in root.xpath(
        ".//w:bookmarkStart | .//w:bookmarkEnd", namespaces=NS
    ) if (item.get(qn("w:id")) or "").isdigit()]
    next_id = max(ids + [-1]) + 1
    headings = {heading["key"]: heading for heading in effective_headings}
    controls = {}
    for content in root.xpath(".//w:sdt[w:sdtPr/w:tag]/w:sdtContent", namespaces=NS):
        tag = content.getparent().find(f"{qn('w:sdtPr')}/{qn('w:tag')}").get(qn("w:val"), "")
        if tag.startswith("pg-block:"):
            controls.setdefault(tag, []).append(content)

    def put(parent, role, block_id, *, at_end=False):
        nonlocal next_id
        name = block_bookmark_name(block_id, role)
        if name.casefold() in existing_names or next_id > 2147483647:
            raise ProfileError("内容锚点与现有书签冲突")
        existing_names.add(name.casefold())
        start = OxmlElement("w:bookmarkStart")
        start.set(qn("w:id"), str(next_id)); start.set(qn("w:name"), name)
        end = OxmlElement("w:bookmarkEnd"); end.set(qn("w:id"), str(next_id))
        next_id += 1
        position = len(parent) if at_end else (1 if parent.find(qn("w:pPr")) is not None else 0)
        parent.insert(position, start); parent.insert(position + 1, end)

    for section in project.sections:
        heading = headings.get(section.key)
        if heading is None or heading["kind"] == "toc":
            continue
        for block in section.paragraphs:
            if not block_requires_layout_bookmark(block):
                continue
            matches = controls.get("pg-block:" + block.id, [])
            if len(matches) != 1:
                raise ProfileError("无法定位内容块以建立稳定锚点")
            content = matches[0]
            nodes = list(content)
            caption = None
            if heading.get("inline"):
                first = last = content
            elif block.type in {BlockType.PARAGRAPH, BlockType.IMAGE, BlockType.EQUATION}:
                first = last = nodes[0]
                if block.type == BlockType.IMAGE and block.image:
                    caption = nodes[-1]
            elif block.type == BlockType.TABLE and block.table:
                table = next((node for node in nodes if node.tag == qn("w:tbl")), None)
                paragraphs = table.findall(".//" + qn("w:p")) if table is not None else []
                if not paragraphs:
                    raise ProfileError("表格缺少可定位的单元格")
                first, last = paragraphs[0], paragraphs[-1]
                caption = nodes[0]
            else:
                raise ProfileError("当前内容类型不支持建立稳定锚点")
            put(first, "start", block.id)
            put(last, "end", block.id, at_end=True)
            if caption is not None:
                put(caption, "caption", block.id)


def _clear_instructional_ppr_red(paragraph):
    """Drop stale instructional red color on an emptied placeholder paragraph mark."""
    properties = paragraph.find(qn("w:pPr"))
    if properties is None:
        return
    run_properties = properties.find(qn("w:rPr"))
    if run_properties is None:
        return
    for color in list(run_properties.findall(qn("w:color"))):
        if (color.get(qn("w:val")) or "").strip().upper() in {"FF0000", "RED"}:
            run_properties.remove(color)
    if len(run_properties) == 0:
        properties.remove(run_properties)


def _style_inherits_active_num_pr(styles_root, style_id: str | None) -> bool:
    """Return True when the effective w:pStyle chain activates list numbering."""
    if styles_root is None:
        return False
    styles = styles_root.findall(qn("w:style"))
    if not style_id:
        default = next(
            (s for s in styles
             if s.get(qn("w:type")) == "paragraph"
             and s.get(qn("w:default"), "").lower() in {"1", "true", "on"}),
            None,
        )
        style_id = default.get(qn("w:styleId")) if default is not None else None
    if not style_id:
        return False
    by_id = {s.get(qn("w:styleId")): s for s in styles if s.get(qn("w:styleId"))}
    chain = []
    seen = set()
    current = style_id
    while current in by_id and current not in seen:
        seen.add(current)
        style = by_id[current]
        chain.append(style)
        based_on = style.find(qn("w:basedOn"))
        current = based_on.get(qn("w:val")) if based_on is not None else None
    num_id = None
    for style in reversed(chain):
        num_pr = style.find(f"{qn('w:pPr')}/{qn('w:numPr')}")
        if num_pr is None:
            continue
        ni = num_pr.find(qn("w:numId"))
        if ni is not None:
            num_id = ni.get(qn("w:val"))
    return bool(num_id and num_id != "0")


def _insert_num_pr_in_order(properties, num_pr):
    """Insert w:numPr at a valid OOXML CT_PPr position."""
    preceding = {
        qn("w:pStyle"), qn("w:keepNext"), qn("w:keepLines"),
        qn("w:pageBreakBefore"), qn("w:framePr"), qn("w:widowControl"),
    }
    insert_at = 0
    for idx, child in enumerate(properties):
        if child.tag in preceding:
            insert_at = idx + 1
    properties.insert(insert_at, num_pr)


def _clone_archetype_title_paragraph(sample_node, title, title_properties, numbering_automatic, *, styles_root=None):
    """Clone a frozen archetype heading paragraph for a dynamic body chapter."""
    paragraph = text_paragraph(title, title_properties)
    source_properties = sample_node.find(qn("w:pPr"))
    if source_properties is not None:
        properties = copy.deepcopy(source_properties)
        for node in list(properties):
            if node.tag == qn("w:sectPr"):
                properties.remove(node)
            elif node.tag == qn("w:numPr") and not numbering_automatic:
                properties.remove(node)
        if not numbering_automatic and styles_root is not None:
            pstyle = properties.find(qn("w:pStyle"))
            style_id = pstyle.get(qn("w:val")) if pstyle is not None else None
            if _style_inherits_active_num_pr(styles_root, style_id):
                suppress = OxmlElement("w:numPr")
                num_id = OxmlElement("w:numId")
                num_id.set(qn("w:val"), "0")
                suppress.append(num_id)
                _insert_num_pr_in_order(properties, suppress)
        paragraph.remove(paragraph.find(qn("w:pPr")))
        paragraph.insert(0, properties)
        apply_properties(paragraph, title_properties)
    elif not numbering_automatic and _style_inherits_active_num_pr(styles_root, None):
        properties = paragraph.find(qn("w:pPr"))
        if properties is None:
            properties = OxmlElement("w:pPr")
            paragraph.insert(0, properties)
        suppress = OxmlElement("w:numPr")
        num_id = OxmlElement("w:numId")
        num_id.set(qn("w:val"), "0")
        suppress.append(num_id)
        _insert_num_pr_in_order(properties, suppress)
    return paragraph


def _merge_section_props_into_trailing(trailing_sect_pr, *, pg_num_attrib, header_rid, footer_rid):
    """Preserve the first body section's pgNumType and effective default header/footer refs."""
    if pg_num_attrib is not None and trailing_sect_pr.find(qn("w:pgNumType")) is None:
        pgnum = OxmlElement("w:pgNumType")
        for key, value in pg_num_attrib.items():
            pgnum.set(key, value)
        insert_at = len(trailing_sect_pr)
        for idx, child in enumerate(trailing_sect_pr):
            if child.tag in {qn("w:cols"), qn("w:formProt"), qn("w:vAlign"), qn("w:noEndnote"),
                             qn("w:titlePg"), qn("w:textDirection"), qn("w:bidi"),
                             qn("w:rtlGutter"), qn("w:docGrid"), qn("w:printerSettings"), qn("w:sectPrChange")}:
                insert_at = idx
                break
        trailing_sect_pr.insert(insert_at, pgnum)
    if header_rid and not any(ref.get(qn("w:type")) == "default" for ref in trailing_sect_pr.findall(qn("w:headerReference"))):
        href = OxmlElement("w:headerReference")
        href.set(qn("w:type"), "default")
        href.set(qn("r:id"), header_rid)
        trailing_sect_pr.insert(0, href)
    if footer_rid and not any(ref.get(qn("w:type")) == "default" for ref in trailing_sect_pr.findall(qn("w:footerReference"))):
        fref = OxmlElement("w:footerReference")
        fref.set(qn("w:type"), "default")
        fref.set(qn("r:id"), footer_rid)
        position = sum(1 for node in trailing_sect_pr if node.tag in {qn("w:headerReference"), qn("w:footerReference")})
        trailing_sect_pr.insert(position, fref)


def _set_page_break_before(paragraph):
    ppr = paragraph.find(qn("w:pPr"))
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        paragraph.insert(0, ppr)
    if ppr.find(qn("w:pageBreakBefore")) is None:
        ppr.append(OxmlElement("w:pageBreakBefore"))


def _place_dynamic_body_headings(body, profile, headings, *, pre_toc_body=None, source_archive=None):
    """Splice cloned archetype titles into place for an edited chapter structure.

    Removes the master's own sample body span (titles and example content)
    and inserts one cloned title paragraph per effective body heading, then
    assigns every heading's "index" in `headings` (relative to the live `body`
    after any earlier TOC replacement) so the unmodified per-heading loop below
    can run exactly as it does for a frozen profile.

    Homogeneous internal nextPage body section breaks are collapsed safely into
    the trailing body w:sectPr (preserving the first body section's pgNumType
    and effective default header/footer refs, while adding pageBreakBefore on
    subsequent dynamic H1 headings). Heterogeneous internal section breaks
    always fail closed.
    """
    from app.services.source_template_profile import analyze_body_span_sections, has_literal_heading_prefix

    styles_root = load_part(source_archive, "word/styles.xml") if source_archive is not None else None

    pre_body = list(body) if pre_toc_body is None else pre_toc_body
    fixed_headings = profile["headings"]
    body_entries = [h for h in fixed_headings if h["kind"] in _BODY_HEADING_KINDS]
    if not body_entries:
        return 0
    low = min(h["index"] for h in body_entries)
    high = max(h["index"] for h in body_entries)
    live_children = list(body)
    span_start_node = pre_body[low]
    span_end_node = pre_body[high]
    if span_start_node.getparent() is not body or span_end_node.getparent() is not body:
        raise ProfileError("动态章节边界已脱离正文主流程")
    live_low = live_children.index(span_start_node)
    live_high = live_children.index(span_end_node)
    if live_low > live_high:
        raise ProfileError("动态章节边界顺序异常")
    span = live_children[live_low:live_high + 1]
    policy = profile.get("chapter_policy") or {}
    has_internal_sect = any(
        node.tag == qn("w:sectPr") or node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") is not None
        for node in span
    )
    collapsed_section_count = 0
    collapse_meta: dict | None = None
    if has_internal_sect:
        if policy.get("body_section_break_mode") != "collapsed_homogeneous":
            raise ProfileError("动态章节范围内存在分节符，暂不支持编辑章节结构")
        if source_archive is not None:
            pristine_root = load_part(source_archive, "word/document.xml")
            analysis = analyze_body_span_sections(pristine_root, fixed_headings, archive=source_archive)
            if analysis["status"] != "homogeneous":
                raise ProfileError("动态章节范围内存在异构分节符，暂不支持编辑章节结构：" + analysis["reason"])
            collapse_meta = analysis
        else:
            # Defense-in-depth when caller only supplies the already-verified profile.
            actual_internal = [
                pre_body.index(node) for node in span
                if node in pre_body
                and (node.tag == qn("w:sectPr") or node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") is not None)
            ]
            if actual_internal != policy.get("internal_sect_indices"):
                raise ProfileError("动态章节范围内的分节符与已确认母版不一致")
            collapse_meta = {
                "collapsed_count": int(policy.get("collapsed_section_count", 0)),
                "insert_synthetic_boundary": bool(policy.get("insert_synthetic_boundary")),
                "internal_sect_indices": actual_internal,
                "trailing_sect_index": policy.get("trailing_sect_index"),
                "copy_pg_num_attrib": policy.get("copy_pg_num_attrib"),
                "copy_default_header_rid": policy.get("copy_default_header_rid"),
                "copy_default_footer_rid": policy.get("copy_default_footer_rid"),
            }
        collapsed_section_count = collapse_meta["collapsed_count"]
    archetypes = policy.get("archetypes", {})
    insert_at = body.index(span[0]) if span else live_low
    first_internal_sect_pr = None
    if collapse_meta is not None:
        for node in span:
            sp = node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
            if sp is not None:
                first_internal_sect_pr = copy.deepcopy(sp)
                break
        if not collapse_meta["insert_synthetic_boundary"]:
            trailing_idx = collapse_meta["trailing_sect_index"]
            if trailing_idx is None or not 0 <= trailing_idx < len(pre_body):
                raise ProfileError("正文结尾分节符已失效")
            trailing_node = pre_body[trailing_idx]
            trailing_sect_pr = trailing_node if trailing_node.tag == qn("w:sectPr") else trailing_node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
            if trailing_sect_pr is None:
                raise ProfileError("正文结尾分节符已失效")
            _merge_section_props_into_trailing(
                trailing_sect_pr,
                pg_num_attrib=collapse_meta["copy_pg_num_attrib"],
                header_rid=collapse_meta["copy_default_header_rid"],
                footer_rid=collapse_meta["copy_default_footer_rid"],
            )
    for node in span:
        body.remove(node)
    dynamic = [h for h in headings if h["kind"] in _BODY_HEADING_KINDS]
    seen_h1 = False
    for offset, heading in enumerate(dynamic):
        archetype = archetypes[heading["kind"]]
        sample_key = heading.get("numbering_source_key") or archetype["sample_key"]
        sample_heading = next(
            (h for h in fixed_headings if h["key"] == sample_key),
            next(h for h in fixed_headings if h["key"] == archetype["sample_key"]),
        )
        sample_node = pre_body[sample_heading["index"]]
        heading_numbering = heading.get("numbering")
        numbering_automatic = bool(
            (heading_numbering if heading_numbering is not None else archetype.get("numbering") or {}).get("automatic")
        )
        if has_literal_heading_prefix(heading["title"]):
            numbering_automatic = False
        paragraph = _clone_archetype_title_paragraph(
            sample_node, heading["title"], heading["title_properties"], numbering_automatic,
            styles_root=styles_root,
        )
        if collapse_meta is not None and heading["kind"] == "heading1":
            if seen_h1:
                _set_page_break_before(paragraph)
            seen_h1 = True
        body.insert(insert_at + offset, paragraph)
        heading["index"] = insert_at + offset
    inserted_count = len(dynamic)
    if collapse_meta is not None and collapse_meta["insert_synthetic_boundary"]:
        if first_internal_sect_pr is None:
            raise ProfileError("正文内部缺少可折叠的分节符")
        _merge_section_props_into_trailing(
            first_internal_sect_pr,
            pg_num_attrib=collapse_meta["copy_pg_num_attrib"],
            header_rid=collapse_meta["copy_default_header_rid"],
            footer_rid=collapse_meta["copy_default_footer_rid"],
        )
        boundary_p = OxmlElement("w:p")
        boundary_ppr = OxmlElement("w:pPr")
        boundary_ppr.append(first_internal_sect_pr)
        boundary_p.append(boundary_ppr)
        body.insert(insert_at + inserted_count, boundary_p)
        inserted_count += 1
    post_index_by_id = {id(node): idx for idx, node in enumerate(body)}
    for position, heading in enumerate(headings):
        if heading["kind"] in _BODY_HEADING_KINDS or heading["kind"] == "toc":
            continue
        old_idx = heading.get("index", -1)
        if 0 <= old_idx < len(pre_body):
            live_idx = post_index_by_id.get(id(pre_body[old_idx]))
            if live_idx is not None:
                headings[position] = {**heading, "index": live_idx}
    return collapsed_section_count


def _apply_semantic_cover_slots(root, ns, profile, meta):
    """Fill grounded ``semantic_cover_slots`` (word-master/7) alongside the
    existing rule-based ``fields``; a template with none behaves identically.
    """
    for slot in profile.get("semantic_cover_slots", []):
        matches = root.xpath(slot["location"], namespaces=ns)
        if len(matches) != 1:
            if slot.get("required"):
                raise ProfileError("语义封面字段映射已失效")
            continue
        node = matches[0]
        if slot["fill_mode"] == "cell_replace" and node.tag == qn("w:tc"):
            if node.xpath(".//w:sdt[starts-with(w:sdtPr/w:tag/@w:val,'pg-field:')]", namespaces=ns):
                continue
            paragraphs = node.findall(qn("w:p"))
            if not paragraphs:
                continue
            paragraph = paragraphs[0]
            for extra in paragraphs[1:]:
                node.remove(extra)
        elif node.tag == qn("w:p"):
            if node.xpath(".//w:sdt[starts-with(w:sdtPr/w:tag/@w:val,'pg-field:')]", namespaces=ns):
                continue
            paragraph = node
        else:
            continue
        for child in list(paragraph):
            if child.tag != qn("w:pPr"):
                paragraph.remove(child)
        value = "" if meta is None else str(meta.get(slot["field_key"], ""))
        content = text_paragraph(value, {})
        paragraph.append(control("pg-semantic-field:" + slot["field_key"], list(content)[1:]))


def prepare_source(root, profile, meta=None, *, effective_headings=None, structure_edited=False, source_archive=None):
    """Apply the approved editable boundaries; all other source nodes stay in order."""
    apply_page_layout(root, profile.get("policy_layout_overrides"))
    body = root.find(qn("w:body"))
    original = list(body)
    ns = {k: v for element in root.iter() for k, v in element.nsmap.items() if k}
    for override in profile.get("cover_table_overrides", []):
        matches = root.xpath(override["path"], namespaces=ns)
        if len(matches) != 1 or matches[0].tag != qn("w:p"):
            raise ProfileError("封面表格格式映射已失效")
        apply_properties(matches[0], override["properties"])
    targets = [(field, root.xpath(field["path"], namespaces=ns)) for field in profile["fields"]]
    removals = [node for path in profile["removals"] for node in root.xpath(path, namespaces=ns)]
    removals += [
        node for removal in profile.get("semantic_instruction_removals", [])
        if removal.get("part", "word/document.xml") == "word/document.xml"
        for node in root.xpath(removal["location"], namespaces=ns)
    ]
    toc_range = [node for path in profile.get("toc_range_paths", []) for node in root.xpath(path, namespaces=ns)]
    # Resolved against the pristine tree above; strip before any later
    # mutation (TOC rebuild, field fill, bookmarks) can shift positions.
    from app.services.sample_placeholders import strip_confirmed_sample_placeholders
    strip_confirmed_sample_placeholders(root, profile.get("sample_placeholder_removals") or [])
    toc_active = profile.get("toc_active", False)
    if toc_active and toc_range:
        parents = {node.getparent().getroottree().getpath(node.getparent()): node.getparent() for node in toc_range}
        if len(parents) != 1:
            raise ProfileError("母版目录区域分散，无法安全重建")
        toc_parent = next(iter(parents.values()))
        toc_first = min(toc_parent.index(node) for node in toc_range)
        # Word may start the index field in the directory title paragraph.
        # Keep that source title while replacing only the generated index.
        retained = []
        for node in toc_range:
            style = node.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
            if style is not None and style.get(qn("w:val")) in profile.get("toc_style_ids", []):
                continue
            title = copy.deepcopy(node)
            inside = False
            for item in list(title.iter()):
                if item.tag == qn("w:fldSimple"):
                    item.getparent().remove(item)
                elif item.tag == qn("w:fldChar"):
                    inside = item.get(qn("w:fldCharType")) != "end"
                    item.getparent().remove(item)
                elif item.tag == qn("w:instrText") or (inside and item.tag == qn("w:t")):
                    if item.getparent() is not None:item.getparent().remove(item)
            for section in title.findall(f"{qn('w:pPr')}/{qn('w:sectPr')}"):
                section.getparent().remove(section)
            if title.xpath('.//w:t[normalize-space(.)]', namespaces=ns):
                retained.append(title)
        boundaries = []
        for node in toc_range:
            section = node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
            if section is not None:
                paragraph = OxmlElement("w:p")
                properties = OxmlElement("w:pPr")
                properties.append(copy.deepcopy(section)); paragraph.append(properties)
                boundaries.append(paragraph)
        for node in toc_range:
            toc_parent.remove(node)
        for offset, node in enumerate(retained):
            toc_parent.insert(toc_first + offset, node)
        toc_first += len(retained)
        toc_anchor = OxmlElement("w:p")
        ppr = OxmlElement("w:pPr")
        pstyle = OxmlElement("w:pStyle")
        pstyle.set(qn("w:val"), profile.get("toc_style_by_level", {}).get(1, profile.get("toc_style_by_level", {}).get("1", "")))
        ppr.append(pstyle); toc_anchor.append(ppr)
        field = OxmlElement("w:fldSimple"); field.set(qn("w:instr"), 'TOC \\o "1-3" \\h \\z \\u')
        field_run = OxmlElement("w:r"); field_text = OxmlElement("w:t"); field_text.text = "目录将在发布时更新"
        field_run.append(field_text); field.append(field_run); toc_anchor.append(field)
        toc_parent.insert(toc_first, control("pg-toc:placeholder", [toc_anchor]))
        for offset, node in enumerate(boundaries):
            toc_parent.insert(toc_first + 1 + offset, node)
    for node in removals:
        floating = [p for p in node.iterancestors() if etree.QName(p).localname in {"AlternateContent", "drawing", "pict"}]
        if floating:
            target = floating[-1]
            if target.getparent() is not None:
                target.getparent().remove(target)
        else:
            for item in list(node):
                if item.tag != qn("w:pPr"):
                    node.remove(item)
            _clear_instructional_ppr_red(node)
    for field, found in targets:
        if len(found) != 1:
            raise ProfileError("封面字段映射已失效")
        paragraph = found[0]
        for node in list(paragraph):
            if node.tag != qn("w:pPr"):
                paragraph.remove(node)
        if field["prefix"]:
            prefix = text_paragraph(field["prefix"], field["properties"])
            paragraph.extend(list(prefix)[1:])
        value = "" if meta is None else str(meta.get(field["key"], ""))
        content = text_paragraph(value, field["properties"])
        paragraph.append(control("pg-field:" + field["key"], list(content)[1:]))
    _apply_semantic_cover_slots(root, ns, profile, meta)
    headings = profile["headings"] if effective_headings is None else effective_headings
    collapsed_section_count = 0
    if structure_edited:
        collapsed_section_count = _place_dynamic_body_headings(
            body, profile, headings, pre_toc_body=original, source_archive=source_archive,
        )
        original = list(body)
    if profile.get("toc_active"):
        toc_levels={entry["target_key"]:entry["level"] for entry in profile.get("toc_entries",[])}
        for heading in headings:
            inferred=re.fullmatch(r"heading([1-9])",heading.get("kind",""))
            level=toc_levels.get(heading["key"],int(inferred.group(1)) if inferred else None)
            if level is None or not 1 <= int(level) <= 9:
                continue
            paragraph=original[heading["index"]]
            ppr=paragraph.find(qn("w:pPr"))
            if ppr is None:
                ppr=OxmlElement("w:pPr")
                paragraph.insert(0,ppr)
            outline=ppr.find(qn("w:outlineLvl"))
            if outline is None:
                outline=OxmlElement("w:outlineLvl")
                ppr.append(outline)
            outline.set(qn("w:val"),str(int(level)-1))
    for offset, heading in enumerate(headings):
        index = heading["index"]
        end = headings[offset+1]["index"] if offset+1 < len(headings) else len(original)
        node = original[index]
        if heading.get("inline"):
            for old in list(node):
                if old.tag != qn("w:pPr"):
                    node.remove(old)
            apply_properties(node,heading["properties"])
            prefix=text_paragraph(heading.get("display_label", heading["title"]),heading["title_properties"])
            delimiter=text_paragraph(heading["separator"],heading.get("separator_properties", heading["properties"]))
            node.extend(prefix.findall(qn("w:r")));node.extend(delimiter.findall(qn("w:r")))
            node.append(control("pg-region:"+heading["key"],[]))
            continue
        if heading["kind"] == "toc":
            continue
        removal = heading.get("instruction_removal")
        if removal:
            observed = _heading_instruction(node)
            if not observed or any(removal.get(key) != value for key, value in observed.items()):
                raise ProfileError("模板标题说明与已确认母版不一致")
            remaining = len(removal["kept_text"])
            for text in node.findall(".//" + qn("w:t")):
                paragraphs = text.xpath("ancestor::w:p[1]", namespaces=ns)
                if not paragraphs or paragraphs[0] is not node:
                    continue
                value = text.text or ""
                text.text = value[:remaining]
                remaining = max(0, remaining - len(value))
        # A source heading whose explicit number corrected its level uses a
        # source-bound sample of that level, including Word's outline level.
        if heading.get("title_style_id"):
            ppr = node.find(qn("w:pPr"))
            if ppr is None:
                ppr = OxmlElement("w:pPr"); node.insert(0, ppr)
            style = ppr.find(qn("w:pStyle"))
            if style is None:
                style = OxmlElement("w:pStyle"); ppr.insert(0, style)
            style.set(qn("w:val"), heading["title_style_id"])
            outline = ppr.find(qn("w:outlineLvl"))
            if outline is None:
                outline = OxmlElement("w:outlineLvl"); ppr.append(outline)
            outline.set(qn("w:val"), str(int(heading["kind"][-1]) - 1))
        # Do not rewrite original heading formatting unless explicitly overridden.
        if heading.get("title_overridden"):
            apply_properties(node, heading["title_properties"])
        if heading["kind"] in HEADING_KINDS and profile.get("digit_font_rule"):
            apply_digit_font(node, profile["digit_font_rule"]["font"])
        for old in original[index+1:end]:
            if old.tag == qn("w:sectPr"):
                continue
            if old.getparent() is not body:
                continue
            section = old.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
            explicit_breaks = old.xpath(".//w:br[@w:type='page' or @w:type='column']",namespaces=NS)
            if section is not None or explicit_breaks:
                for item in list(old):
                    if item.tag != qn("w:pPr"):
                        old.remove(item)
                _clear_instructional_ppr_red(old)
                if explicit_breaks:
                    run=etree.SubElement(old,qn("w:r"))
                    run.extend(copy.deepcopy(item) for item in explicit_breaks)
            else:
                body.remove(old)
        body.insert(list(body).index(node)+1, control("pg-region:"+heading["key"], []))
    bookmark_ids = [int(n.get(qn("w:id"))) for n in root.findall(".//"+qn("w:bookmarkStart")) if (n.get(qn("w:id")) or "").isdigit()]
    next_bookmark_id = max(bookmark_ids + [-1]) + 1
    for heading in headings:
        if heading.get("kind")=="toc":
            continue
        paragraph = original[heading["index"]]
        bookmark_name = heading.get("bookmark_name","")
        if not bookmark_name or paragraph.xpath(".//w:bookmarkStart[@w:name=$name]",namespaces=NS,name=bookmark_name):
            raise ProfileError("章节跳转书签名称冲突")
        start = OxmlElement("w:bookmarkStart"); start.set(qn("w:id"),str(next_bookmark_id)); start.set(qn("w:name"),bookmark_name)
        end = OxmlElement("w:bookmarkEnd"); end.set(qn("w:id"),str(next_bookmark_id)); next_bookmark_id += 1
        ppr = paragraph.find(qn("w:pPr"))
        paragraph.insert(paragraph.index(ppr)+1 if ppr is not None else 0,start)
        paragraph.append(end)
    from app.services.page_number_policy import apply_page_number_sections
    apply_page_number_sections(
        root, profile.get("body_page_number_policy"),
        collapsed_section_count=collapsed_section_count,
    )
    return root


def page_box(root, source_index: int):
    body = root.find(qn("w:body"))
    width, height, left, right, top, bottom = 11906, 16838, 1440, 1440, 1440, 1440
    for block in list(body)[source_index:]:
        section = block if block.tag == qn("w:sectPr") else block.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
        if section is None:
            continue
        size, margins = section.find(qn("w:pgSz")), section.find(qn("w:pgMar"))
        if size is not None:
            width, height = int(size.get(qn("w:w"), width)), int(size.get(qn("w:h"), height))
        if margins is not None:
            left, right, top, bottom = [int(margins.get(qn("w:"+k), v)) for k,v in (("left",left),("right",right),("top",top),("bottom",bottom))]
        break
    return max(1, (width-left-right)/567), max(1, (height-top-bottom)/567 - 1.5)


def preserved_declaration_nodes(source_root, profile, heading, *, source_headings=None):
    """Clone non-instruction, non-placeholder body nodes from a fixed declaration region.

    Only consulted when the student has not written custom declaration content.
    Nodes flagged by ``removals``, ``semantic_instruction_removals``, or
    ``sample_placeholder_removals`` (or containing any such descendant) are
    always excluded. Section breaks, explicit page/column breaks, and source
    bookmarks are stripped from the clones because ``prepare_source`` owns
    document structure and bookmark uniqueness outside ``pg-region``.
    """
    if heading.get("kind") != "declaration" or heading.get("inline"):
        return []
    body = source_root.find(qn("w:body"))
    if body is None:
        return []
    original = list(body)
    fixed_headings = source_headings if source_headings is not None else profile.get("headings", [])
    source_entry = next((h for h in fixed_headings if h.get("key") == heading.get("key")), None)
    if source_entry is None:
        return []
    pos = fixed_headings.index(source_entry)
    start = source_entry["index"]
    end = fixed_headings[pos + 1]["index"] if pos + 1 < len(fixed_headings) else len(original)
    if not (0 <= start < end <= len(original)):
        return []
    ns = {k: v for element in source_root.iter() for k, v in element.nsmap.items() if k}
    excluded_ids = {
        id(node)
        for path in profile.get("removals", [])
        for node in source_root.xpath(path, namespaces=ns)
    }
    for removal in profile.get("semantic_instruction_removals", []):
        if removal.get("part", "word/document.xml") == "word/document.xml":
            excluded_ids.update(id(node) for node in source_root.xpath(removal["location"], namespaces=ns))
    if profile.get("sample_placeholder_removals"):
        from app.services.sample_placeholders import find_sample_placeholder_nodes
        excluded_ids.update(id(node) for _, node in find_sample_placeholder_nodes(source_root))
    kept = []
    for node in original[start + 1:end]:
        if node.tag == qn("w:sectPr") or any(id(item) in excluded_ids for item in node.iter()):
            continue
        if node.tag == qn("w:p"):
            text = "".join(t.text or "" for t in node.findall(".//" + qn("w:t"))).strip()
            has_media = bool(node.xpath(".//w:drawing | .//w:pict", namespaces=NS))
            if not text and not has_media:
                continue
        elif node.tag != qn("w:tbl"):
            continue
        cloned = copy.deepcopy(node)
        for sect in cloned.findall(f"{qn('w:pPr')}/{qn('w:sectPr')}"):
            sect.getparent().remove(sect)
        for br in cloned.xpath(".//w:br[@w:type='page' or @w:type='column']", namespaces=NS):
            br.getparent().remove(br)
        for marker in cloned.xpath(".//w:bookmarkStart | .//w:bookmarkEnd", namespaces=NS):
            marker.getparent().remove(marker)
        kept.append(cloned)
    return kept


def render_master_docx(project, template, out_path: str, *, source_path: str, skip_layout_refresh: bool = False):
    source = Path(source_path).read_bytes()
    profile = verify_profile(template, source)
    source = commentless_source(source)
    if digest(package_manifest(source)) != profile["prepared_source_manifest_sha256"]:
        raise ProfileError("批注清理后的母版与已确认版本不一致，请重新确认")
    headings, structure_edited = resolve_effective_headings(profile, project)
    sections = {s.key: s for s in project.sections}
    expected = [h["key"] for h in headings if h["kind"] != "toc"]
    if len(sections) != len(project.sections) or set(sections) != set(expected):
        raise ProfileError("项目章节与已确认母版不一致，请恢复冻结的章节结构")
    if any(sections[h["key"]].title!=h["title"] or sections[h["key"]].type!=h["kind"] for h in headings if h["kind"]!="toc"):
        raise ProfileError("项目的章节标题或类型与冻结母版不一致")
    if profile.get("manuscript_headings_sha256") and digest([(s.type, s.title) for s in project.sections
            if s.type in {"heading1", "heading2", "heading3"}]) != profile["manuscript_headings_sha256"]:
        raise ProfileError("项目章节顺序与导入论文不一致，请重新预览导入")
    with zipfile.ZipFile(io.BytesIO(source)) as zf:
        source_root = load_part(zf, "word/document.xml")
        boxes = {h["key"]: h["page_box_cm"] for h in headings}
        preserved_declarations = {
            heading["key"]: preserved_declaration_nodes(
                source_root, profile, heading, source_headings=profile.get("headings", []),
            )
            for heading in headings
            if heading["kind"] == "declaration" and not section_has_meaningful_content(sections[heading["key"]])
        }
        root = prepare_source(source_root, profile, project.meta,
                               effective_headings=headings, structure_edited=structure_edited,
                               source_archive=zf)
        parts = {name: zf.read(name) for name in zf.namelist()}
    # Character indents in Word use a paragraph style's base font size.
    # Use a source-default-derived style per frozen region size, and apply it
    # to every paragraph in that region so image/caption siblings cannot
    # change the effective character width.
    styles = etree.fromstring(parts["word/styles.xml"])
    defaults = [item for item in styles.findall(qn("w:style"))
                if item.get(qn("w:type")) == "paragraph"
                and item.get(qn("w:default"), "").lower() in {"1", "true", "on"}]
    baseline_styles = {}
    source_style_ids = {item.get(qn("w:styleId")) for item in styles.findall(qn("w:style"))}
    for heading in headings:
        properties = heading.get("properties", {})
        indents = (properties.get("paragraph.indent.first_line", {}),
                   properties.get("paragraph.indent.hanging", {}))
        if heading.get("inline") or not any(indent.get("unit") == "character" and indent.get("value")
                                            for indent in indents):
            continue
        size = heading["properties"].get("font.size", {})
        value = size.get("value") if size.get("unit") == "pt" else None
        if (len(defaults) != 1 or not defaults[0].get(qn("w:styleId"))
                or not isinstance(value, (int, float)) or isinstance(value, bool)
                or not math.isfinite(value) or value <= 0 or value * 2 != round(value * 2)):
            raise ProfileError("字符缩进缺少可验证的段落基准字号或默认样式")
        half_points = round(value * 2)
        style_id = "PGIndentBase" + str(half_points)
        if style_id in source_style_ids:
            raise ProfileError("母版中的段落基准样式名称冲突")
        already_added = style_id in baseline_styles.values()
        baseline_styles[heading["key"]] = style_id
        if not already_added:
            style = OxmlElement("w:style")
            style.set(qn("w:type"), "paragraph")
            style.set(qn("w:customStyle"), "1")
            style.set(qn("w:styleId"), style_id)
            child(style, "w:name", val=style_id)
            child(style, "w:basedOn", val=defaults[0].get(qn("w:styleId")))
            child(child(style, "w:rPr"), "w:sz", val=half_points)
            styles.append(style)
    if baseline_styles:
        parts["word/styles.xml"] = xml_bytes(styles)
    scratch = Document()
    rels = etree.fromstring(parts["word/_rels/document.xml.rels"])
    content_types = etree.fromstring(parts["[Content_Types].xml"])
    blocks = []
    chapter = figure = table_number = 0
    measured_headings = [h for h in headings if h["kind"] != "toc"]
    blank_keep_blocks = set()
    for index, item in enumerate(measured_headings):
        following = measured_headings[index + 1] if index + 1 < len(measured_headings) else None
        blank_keep_blocks.update(leading_blank_heading_blocks(item, sections[item["key"]], following))
    for heading in headings:
        if heading["kind"] == "toc":
            continue
        if heading["kind"] == "heading1":
            chapter += 1; figure = table_number = 0
        region = root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val=$tag]/w:sdtContent", namespaces=NS, tag="pg-region:"+heading["key"])[0]
        preserved = preserved_declarations.get(heading["key"], [])
        if preserved:
            region.extend(preserved)
            continue
        props = heading["properties"]
        width, height = boxes[heading["key"]]
        reference_number = 0
        for block in sections[heading["key"]].paragraphs:
            if heading.get("inline") and (block.type != BlockType.PARAGRAPH or len(sections[heading["key"]].paragraphs)!=1 or '\n' in block.text or block.inline_runs):
                raise ProfileError("关键词区域只接受一段关键词文字")
            nodes = []
            if block.type == BlockType.PARAGRAPH:
                is_reference = heading["kind"] == "references" and bool(reference_block_text(block).strip())
                if is_reference:
                    reference_number += 1
                text = reference_block_text(block, reference_number_for(block, reference_number) if is_reference else None)
                if is_reference and has_multi_entry_reference_break(text):
                    raise ProfileError("每条参考文献必须作为独立段落保存，不能在同一条内通过换行合并多条文献")
                if block.inline_runs and "".join(run.text for run in block.inline_runs) != block.text:
                    raise ProfileError("行内格式与段落文字不一致，无法保留原文")
                try:
                    inline_runs = reference_inline_runs(block, reference_number_for(block, reference_number)) if is_reference and block.inline_runs else block.inline_runs
                except ReferenceInlineMappingError as exc:
                    raise ProfileError(str(exc)) from exc
                if inline_runs:
                    p = OxmlElement("w:p")
                    for inline in inline_runs:
                        fragment = text_paragraph(inline.text, props)
                        for run in fragment.findall(qn("w:r")):
                            p.append(run)
                            apply_content_decoration(run, block, inline)
                    # Paragraph properties apply before the explicit inline emphasis.
                    ppr = text_paragraph("", props).find(qn("w:pPr")); p.insert(0,ppr)
                else:
                    p = text_paragraph(text, props)
                    for run in p.findall(qn("w:r")):
                        apply_content_decoration(run, block)
                if block.id in blank_keep_blocks:
                    apply_properties(p, {"paragraph.keep_next": True})
                if heading["kind"] in BODY_KINDS and profile.get("digit_font_rule"):
                    apply_digit_font(p, profile["digit_font_rule"]["font"])
                nodes = [p]
            elif block.type == BlockType.IMAGE and block.image:
                figure += 1
                paragraph = scratch.add_paragraph()
                requested_w, requested_h = block.image.width_cm, block.image.height_cm
                smartart = getattr(block.image, "smartart", None)
                if smartart:
                    if block.image.url or requested_w is None or requested_h is None:
                        raise ProfileError("SmartArt 缺少原始尺寸或与图片冲突")
                    scale = min(1, width/requested_w, height/requested_h)
                    drawing = append_inline_smartart(smartart, parts, rels, content_types, diagram_token(block.id),
                                                     requested_w * scale, requested_h * scale)
                    paragraph.add_run()._r.append(drawing)
                else:
                    path = resolve_document_image_path(project.id, block.image.url)
                    if path is None:
                        raise ProfileError("图片不属于当前项目或文件不存在")
                    shape = paragraph.add_run().add_picture(str(path))
                    # Preserve source aspect ratio inside requested bounds and the frozen page box.
                    final_w, final_h = fit_image_dimensions_cm(
                        float(shape.width), float(shape.height), requested_w, requested_h, width, height,
                    )
                    shape.width, shape.height = Cm(final_w), Cm(final_h)
                p = paragraph._p
                image_props = {k: v for k, v in props.items() if k != "paragraph.indent.hanging"}
                apply_properties(p, {**image_props, "paragraph.spacing.line": image_line_spacing(props),
                                     "paragraph.align": profile.get("image_alignment", "center"),
                                     "paragraph.indent.first_line": {"value":0,"unit":"character"},
                                     "paragraph.indent.left": {"value":0,"unit":"pt"},
                                     "paragraph.indent.right": {"value":0,"unit":"pt"}, "paragraph.keep_next": True})
                nodes.append(copy.deepcopy(p))
                from app.services.caption_numbering import format_figure_caption, resolve_caption_gap, strip_figure_caption_prefix
                caption = strip_figure_caption_prefix(block.image.caption)
                caption_gap = resolve_caption_gap(profile.get("caption_policy"), profile.get("caption_number_title_gap", {}).get("figure_caption"))
                caption_prefix = format_figure_caption(profile.get("caption_policy"), chapter, figure)
                nodes.append(caption_paragraph(caption_prefix, caption, {**{k:v for k,v in profile["object_properties"]["figure_caption"].items() if k != "paragraph.indent.hanging"},"paragraph.align":profile["object_properties"]["figure_caption"].get("paragraph.align", "center"),"paragraph.indent.first_line":{"value":0,"unit":"character"},"paragraph.indent.left":{"value":0,"unit":"pt"},"paragraph.indent.right":{"value":0,"unit":"pt"},"paragraph.keep_lines":True}, caption_gap))
            elif block.type == BlockType.TABLE and block.table:
                table_number += 1
                data = block.table
                if data.rows < 1 or data.cols < 1 or len(data.cells) != data.rows or any(len(row) != data.cols for row in data.cells):
                    raise ProfileError("表格行列与单元格数据不一致")
                from app.services.caption_numbering import format_table_caption, resolve_caption_gap, strip_table_caption_prefix
                caption = strip_table_caption_prefix(data.caption)
                caption_gap = resolve_caption_gap(profile.get("caption_policy"), profile.get("caption_number_title_gap", {}).get("table_caption"))
                caption_prefix = format_table_caption(profile.get("caption_policy"), chapter, table_number)
                nodes.append(caption_paragraph(caption_prefix, caption, {**{k:v for k,v in profile["object_properties"]["table_caption"].items() if k != "paragraph.indent.hanging"},"paragraph.align":profile["object_properties"]["table_caption"].get("paragraph.align", "center"),"paragraph.indent.first_line":{"value":0,"unit":"character"},"paragraph.indent.left":{"value":0,"unit":"pt"},"paragraph.indent.right":{"value":0,"unit":"pt"},"paragraph.keep_next":True,"paragraph.keep_lines":True}, caption_gap))
                table = scratch.add_table(rows=data.rows, cols=data.cols)
                table.autofit = False
                child(table._tbl.tblPr, "w:jc", val="center")
                from app.services.table_borders import EDGES, apply_three_line_table_borders, borderless_table_borders, default_table_borders
                edges = profile.get("table_borders") or (data.borders.model_dump() if data.borders else None) or default_table_borders()
                three_line = isinstance(edges, dict) and edges.get("policy") == "three_line"
                borders = child(table._tbl.tblPr, "w:tblBorders")
                for edge in EDGES:
                    rule = borderless_table_borders()[edge] if three_line else edges[edge]
                    child(borders, "w:" + edge, val=rule["style"], color=rule["color"], sz=rule["size"], space=rule["space"])
                total = round(width*567)
                child(table._tbl.tblPr, "w:tblW", w=total, type="dxa")
                for c, column in enumerate(table.columns):
                    column.width = Cm(width/data.cols)
                for row_index, row in enumerate(table.rows):
                    trpr = row._tr.get_or_add_trPr()
                    child(trpr, "w:cantSplit")
                    if row_index == 0:
                        child(trpr, "w:tblHeader", val=1)
                    for col, cell in enumerate(row.cells):
                        cell.text = data.cells[row_index][col]
                        child(cell._tc.get_or_add_tcPr(), "w:tcW", w=round(total/data.cols), type="dxa")
                        for p in cell._tc.findall(qn("w:p")):
                            apply_properties(p,{**profile["object_properties"]["table_text"],"paragraph.indent.first_line":{"value":0,"unit":"character"}})
                if three_line:
                    apply_three_line_table_borders(table, edges)
                nodes.append(copy.deepcopy(table._tbl))
            elif block.type == BlockType.EQUATION and block.equation:
                from app.services.docx_anchors import _safe_omml
                from app.domain.documents.schemas import ContentBlock
                p = text_paragraph("", props)
                math_element = _safe_omml(ContentBlock(id=block.id,kind="equation",data={"omml":block.equation.omml}))
                if math_element is None:
                    raise ProfileError("公式缺少有效 Office Math 数据")
                p.append(math_element)
                nodes.append(p)
            else:
                raise ProfileError("内容块类型或数据不受当前母版执行器支持")
            if heading["key"] in baseline_styles:
                for node in nodes:
                    for paragraph in node.iter(qn("w:p")):
                        ppr = paragraph.find(qn("w:pPr"))
                        if ppr is None:
                            ppr = OxmlElement("w:pPr"); paragraph.insert(0, ppr)
                        style = ppr.find(qn("w:pStyle"))
                        if style is None:
                            style = OxmlElement("w:pStyle"); ppr.insert(0, style)
                        style.set(qn("w:val"), baseline_styles[heading["key"]])
            if heading.get("inline"):
                nodes = nodes[0].findall(qn("w:r"))
            tagged = control("pg-block:"+block.id, nodes)
            region.append(tagged)
            blocks.extend(nodes)
    add_block_bookmarks(root, project, profile, headings)
    make_generated_content_visible(root)
    # The scratch document only supplies new images; existing source relationships remain untouched.
    buffer = io.BytesIO(); scratch.save(buffer)
    existing_ids = {n.get("Id") for n in rels}
    image_index = 0
    with zipfile.ZipFile(buffer) as extra:
        extra_rels = load_part(extra,"word/_rels/document.xml.rels")
        for rel in extra_rels:
            if not rel.get("Type", "").endswith("/image"):
                continue
            image_index += 1
            new_id = "rIdPGImage"+str(image_index)
            while new_id in existing_ids:
                new_id += "X"
            existing_ids.add(new_id)
            old_id = rel.get("Id")
            old_part = posixpath.normpath(posixpath.join("word",rel.get("Target")))
            payload = extra.read(old_part)
            new_part = f"word/media/pg-{hashlib.sha256(payload).hexdigest()}{Path(old_part).suffix}"
            parts[new_part] = payload
            etree.SubElement(rels, "{"+REL+"}Relationship", Id=new_id, Type=rel.get("Type"), Target=new_part.removeprefix("word/"))
            for node in blocks:
                for blip in node.iter("{"+A+"}blip"):
                    if blip.get(qn("r:embed")) == old_id:
                        blip.set(qn("r:embed"),new_id)
        for ext in etree.fromstring(extra.read("[Content_Types].xml")):
            if ext.tag == "{"+CT+"}Default" and ext.get("ContentType", "").startswith("image/") and not any(e.get("Extension")==ext.get("Extension") for e in content_types):
                content_types.append(copy.deepcopy(ext))
    maximum = max([0]+[int(n.get("id",0)) for n in root.iter("{"+WP+"}docPr") if n.get("id", "0").isdigit()])
    for node in blocks:
        for docpr in node.iter("{"+WP+"}docPr"):
            maximum += 1; docpr.set("id",str(maximum))
    policy = profile.get("body_page_number_policy")
    if policy:
        from app.services.page_number_policy import CONTENT_TYPE, PART, REL_ID, REL_TYPE, footer_bytes
        # A legacy signed profile may bind the old dirty PAGE field. Accept
        # that historical digest, but emit the canonical non-dirty field so a
        # newly generated document never asks Word to update external fields.
        footer = footer_bytes(policy["settings"])
        canonical_hash = hashlib.sha256(footer).hexdigest()
        legacy_hash = hashlib.sha256(footer_bytes(policy["settings"], dirty=True)).hexdigest()
        if (policy["part"] != PART or policy["relationship_id"] != REL_ID
                or policy.get("footer_sha256") not in {canonical_hash, legacy_hash}):
            raise ProfileError("正文页码配置与已确认规则不一致")
        parts[PART] = footer
        etree.SubElement(rels, "{"+REL+"}Relationship", Id=REL_ID, Type=REL_TYPE, Target=PART.removeprefix("word/"))
        etree.SubElement(content_types, "{"+CT+"}Override", PartName="/"+PART, ContentType=CONTENT_TYPE)
    parts["word/document.xml"] = xml_bytes(root)
    parts["word/_rels/document.xml.rels"] = xml_bytes(rels)
    parts["[Content_Types].xml"] = xml_bytes(content_types)
    # The isolated Office worker writes measured field results before delivery.
    if "word/settings.xml" in parts:
        settings = etree.fromstring(parts["word/settings.xml"])
        child(settings,"w:updateFields",val=0)
        parts["word/settings.xml"] = xml_bytes(settings)
    with zipfile.ZipFile(out_path,"w",zipfile.ZIP_DEFLATED) as output:
        for name, payload in parts.items():
            output.writestr(name,payload)
    if not skip_layout_refresh:
        from app.services.office_layout import refresh_master_layout
        refresh_master_layout(Path(out_path), project, profile)
