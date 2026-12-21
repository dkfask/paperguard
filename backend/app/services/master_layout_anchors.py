"""Stable Word bookmark names for generated manuscript content."""
from __future__ import annotations

import hashlib

from app.models.project import BlockType
from app.services.references import reference_block_text
from app.services.source_template_profile import resolve_effective_headings


def leading_blank_heading_blocks(heading, section, next_heading):
    """Empty paragraphs between a heading and its content must stay with both."""
    levels = {"heading1": 1, "heading2": 2, "heading3": 3}
    level = levels.get(heading.get("kind"))
    if level is None or heading.get("inline"):
        return set()
    blanks = []
    for block in section.paragraphs:
        if block.type != BlockType.PARAGRAPH or reference_block_text(block).strip():
            return set(blanks)
        blanks.append(block.id)
    next_level = levels.get((next_heading or {}).get("kind"))
    return set(blanks) if next_level is not None and next_level > level else set()


def block_bookmark_name(block_id: str, role: str) -> str:
    """Keep names deterministic, private, and within Word's 40-character limit."""
    prefixes = {"start": "PGB", "end": "PGE", "caption": "PGC"}
    return prefixes[role] + hashlib.sha256(block_id.encode("utf-8")).hexdigest()[:32]


def block_requires_layout_bookmark(block) -> bool:
    """Return True when a rendered block carries content that can be anchored.

    Empty/whitespace-only paragraphs (such as untouched default placeholder
    blocks like ``declaration-p1``) produce no visible run for PDF named
    destinations in Linux LibreOffice 7.3.7.2. Non-empty paragraphs and all
    image, table, and equation blocks always require strict layout bookmarks.
    """
    if block.type != BlockType.PARAGRAPH:
        return True
    return bool(reference_block_text(block).strip())


def section_has_meaningful_content(section) -> bool:
    """Return True when a section contains at least one anchorable content block."""
    return any(block_requires_layout_bookmark(block) for block in section.paragraphs)


def required_layout_bookmarks(project, profile) -> list[str]:
    """List every heading and generated content boundary requiring measurement.

    This follows the same section and block selection as the master renderer.
    Names, rather than manuscript text, are carried in the layout receipt.
    """
    effective_headings, _ = resolve_effective_headings(profile, project)
    headings = [heading for heading in effective_headings if heading.get("kind") != "toc"]
    by_key = {heading["key"]: heading for heading in headings}
    names = [heading.get("bookmark_name", "") for heading in headings]
    for section in project.sections:
        if section.key not in by_key:
            continue
        for block in section.paragraphs:
            if not block_requires_layout_bookmark(block):
                continue
            names.extend(block_bookmark_name(block.id, role) for role in ("start", "end"))
            if ((block.type == BlockType.IMAGE and block.image)
                    or (block.type == BlockType.TABLE and block.table)):
                names.append(block_bookmark_name(block.id, "caption"))
    return names


def required_table_row_targets(project, profile) -> list[dict]:
    """Identify generated tables whose row locations require Word measurement."""
    effective_headings, _ = resolve_effective_headings(profile, project)
    headings = {heading["key"] for heading in effective_headings
                if heading.get("kind") != "toc"}
    targets = []
    for section in project.sections:
        if section.key not in headings:
            continue
        for block in section.paragraphs:
            if block.type == BlockType.TABLE and block.table:
                targets.append({"bookmark": block_bookmark_name(block.id, "start"),
                                "end_bookmark": block_bookmark_name(block.id, "end"),
                                "row_count": block.table.rows})
    return targets
