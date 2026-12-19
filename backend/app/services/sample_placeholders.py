"""Deterministic detection, confirmation, and stripping of sample placeholder
objects (OMML equations, native charts) inside a master DOCX's
word/document.xml body. Scope is that one part's body only; a match in any
other part (header, footer, ...) is covered by unrelated admission blockers
and is never produced here, so it can never be confirmed away this way.
"""
from __future__ import annotations

import hashlib
import io
import zipfile
from typing import Any

from lxml import etree

from app.core.extract.xml_utils import qn, safe_xml_parser

CODE_EQUATION_OMML = "source_equation_omml"
CODE_CHART_NOT_MAPPED = "source_chart_not_mapped"

_NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}
_KINDS = {CODE_EQUATION_OMML: "equation_omml", CODE_CHART_NOT_MAPPED: "native_chart"}
_DETECTORS = (
    (CODE_EQUATION_OMML, ".//m:oMathPara | .//m:oMath[not(ancestor::m:oMathPara)]"),
    (CODE_CHART_NOT_MAPPED, ".//a:graphicData[contains(@uri, '/chart')]"),
)


def find_sample_placeholder_nodes(root) -> list[tuple[str, Any]]:
    """Return (code, node) pairs for every matching object under `root`."""
    return [(code, node) for code, expr in _DETECTORS for node in root.xpath(expr, namespaces=_NS)]


def _node_id(part: str, location: str) -> str:
    return hashlib.sha256(f"{part}::{location}".encode()).hexdigest()[:24]


def _paragraph_index(body, node) -> int | None:
    p_tag = qn("w:p")
    paragraph = node if node.tag == p_tag else next((a for a in node.iterancestors() if a.tag == p_tag), None)
    if paragraph is None or body is None or paragraph.getparent() is not body:
        return None
    return list(body).index(paragraph)


def _preview(node) -> str:
    return " ".join("".join(node.itertext()).split())[:80]


def detect_sample_placeholder_candidates(source_data: bytes, *, part: str = "word/document.xml") -> list[dict[str, Any]]:
    """Return deterministic sample placeholder candidates found in `part`'s body."""
    try:
        with zipfile.ZipFile(io.BytesIO(source_data)) as archive:
            if part not in archive.namelist():
                return []
            root = etree.fromstring(archive.read(part), safe_xml_parser())
    except Exception:
        return []
    body = root.find(qn("w:body"))
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for code, node in find_sample_placeholder_nodes(root):
        location = node.getroottree().getpath(node)
        node_id = _node_id(part, location)
        if node_id in seen:
            continue
        seen.add(node_id)
        candidates.append({
            "node_id": node_id, "code": code, "kind": _KINDS[code], "part": part,
            "location": location, "paragraph_index": _paragraph_index(body, node),
            "preview": _preview(node),
        })
    candidates.sort(key=lambda item: item["location"])
    return candidates


def validate_sample_placeholder_removals(candidates: list[dict[str, Any]], requested_ids: list[str]) -> list[dict[str, Any]]:
    """Fail-closed: every requested node_id must exist among detected candidates."""
    from app.services.source_template_profile import ProfileError
    by_id = {item["node_id"]: item for item in candidates}
    unknown = sorted({node_id for node_id in requested_ids if node_id not in by_id})
    if unknown:
        raise ProfileError("未知或已过期的示例占位符确认项：" + "、".join(unknown))
    seen: set[str] = set()
    result = []
    for node_id in requested_ids:
        if node_id not in seen:
            seen.add(node_id)
            result.append(by_id[node_id])
    return result


def strip_confirmed_sample_placeholders(root, confirmed_items: list[dict[str, Any]]) -> None:
    """Remove only the explicitly confirmed placeholder nodes from a working copy.

    `root` must be a working XML copy; this never touches the uploaded
    master's original bytes.
    """
    if not confirmed_items:
        return
    from app.services.source_template_profile import ProfileError
    ns = {k: v for element in root.iter() for k, v in element.nsmap.items() if k}
    # Resolve every location against the pristine tree first: removing one
    # confirmed node shifts the sibling positions any later XPath here
    # would rely on, so no lookup may happen after an earlier removal.
    resolved = []
    for item in confirmed_items:
        matches = root.xpath(item["location"], namespaces=ns)
        if len(matches) != 1:
            raise ProfileError("已确认的示例占位符位置已失效，请重新确认")
        resolved.append(matches[0])
    for node in resolved:
        _remove_placeholder_node(node)


def _remove_placeholder_node(node) -> None:
    container = node
    for ancestor in node.iterancestors():
        local = etree.QName(ancestor).localname
        if local in {"drawing", "pict", "AlternateContent"}:
            container = ancestor
            break
        if local == "p":
            break
    paragraph = container
    while paragraph is not None and etree.QName(paragraph).localname != "p":
        paragraph = paragraph.getparent()
    parent = container.getparent()
    if parent is None:
        return
    parent.remove(container)
    if paragraph is not None and paragraph.getparent() is not None:
        remaining = paragraph.xpath(
            ".//w:t[normalize-space(.)] | .//m:oMath | .//m:oMathPara | .//w:drawing | .//w:pict",
            namespaces=_NS,
        )
        if not remaining:
            paragraph.getparent().remove(paragraph)
