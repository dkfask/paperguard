"""Unit tests for resolve_effective_headings (P0-2b chapter_policy resolver).

This is the single pure function master_docx_renderer.py and
master_docx_check.py must both call so they agree on the exact headings,
keys, styles, and bookmark names for a project under chapter_policy.
"""
import pytest

from app.models.project import ProjectSection, WritingProject
from app.services.source_template_profile import ProfileError, resolve_effective_headings


def _heading(key, kind, title, index):
    return {"key": key, "kind": kind, "title": title, "inline": False,
            "display_label": title, "properties": {}, "title_properties": {},
            "separator_properties": {}, "title_overridden": False,
            "title_style_id": "FrozenStyle:" + kind, "title_style_source_node_id": "",
            "separator": "：", "bookmark_name": "PGH" + key, "index": index}


FIXED_PROFILE_HEADINGS = [
    _heading("abstract", "abstract", "摘要", 2),
    _heading("ch1", "heading1", "第1章 绪论", 5),
    _heading("ch1-sec1", "heading2", "1.1 背景", 6),
    _heading("ch2", "heading1", "第2章 系统设计", 9),
    _heading("references", "references", "参考文献", 12),
]

CHAPTER_POLICY = {
    "mode": "dynamic_archetype",
    "archetypes": {
        "heading1": {"properties": {"font.bold": True}, "title_properties": {"font.size": {"value": 16, "unit": "pt"}},
                     "separator_properties": {}, "title_style_id": "H1Style", "numbering": {"automatic": False, "num_id": None}},
        "heading2": {"properties": {}, "title_properties": {"font.size": {"value": 14, "unit": "pt"}},
                     "separator_properties": {}, "title_style_id": "H2Style", "numbering": {"automatic": False, "num_id": None}},
    },
    "fixed_roles": ["abstract", "references"],
    "body_heading_keys": ["ch1", "ch1-sec1", "ch2"],
}


def _project(sections):
    return WritingProject(id="proj-1", template_id="tpl-1", meta={}, sections=sections)


def _section(key, kind, title):
    return ProjectSection(key=key, type=kind, title=title, paragraphs=[])


def test_legacy_profile_without_chapter_policy_is_byte_identical_fixed_path():
    profile = {"headings": FIXED_PROFILE_HEADINGS}
    project = _project([_section("abstract", "abstract", "摘要"),
                         _section("ch1", "heading1", "完全改过的标题"),
                         _section("ch1-sec1", "heading2", "1.1 背景"),
                         _section("ch2", "heading1", "第2章 系统设计"),
                         _section("references", "references", "参考文献")])
    headings, structure_edited = resolve_effective_headings(profile, project)
    assert headings is FIXED_PROFILE_HEADINGS
    assert structure_edited is False


def test_explicit_fixed_policy_ignores_renamed_project_title():
    profile = {"headings": FIXED_PROFILE_HEADINGS, "chapter_policy": {**CHAPTER_POLICY, "mode": "fixed"}}
    project = _project([_section("abstract", "abstract", "摘要"),
                         _section("ch1", "heading1", "改名了"),
                         _section("ch1-sec1", "heading2", "1.1 背景"),
                         _section("ch2", "heading1", "第2章 系统设计"),
                         _section("references", "references", "参考文献")])
    headings, structure_edited = resolve_effective_headings(profile, project)
    assert headings is FIXED_PROFILE_HEADINGS
    assert structure_edited is False


def test_dynamic_mode_unmodified_project_is_byte_identical_fixed_path():
    profile = {"headings": FIXED_PROFILE_HEADINGS, "chapter_policy": CHAPTER_POLICY}
    project = _project([_section("abstract", "abstract", "摘要"),
                         _section("ch1", "heading1", "第1章 绪论"),
                         _section("ch1-sec1", "heading2", "1.1 背景"),
                         _section("ch2", "heading1", "第2章 系统设计"),
                         _section("references", "references", "参考文献")])
    headings, structure_edited = resolve_effective_headings(profile, project)
    assert headings is FIXED_PROFILE_HEADINGS
    assert structure_edited is False


def test_dynamic_mode_renamed_and_added_chapter():
    profile = {"headings": FIXED_PROFILE_HEADINGS, "chapter_policy": CHAPTER_POLICY}
    project = _project([_section("abstract", "abstract", "摘要"),
                         _section("ch1", "heading1", "第1章 分布式架构设计与实现"),
                         _section("ch1-sec1", "heading2", "1.1 研究背景"),
                         _section("ch1-sec2", "heading2", "1.2 新增小节"),
                         _section("ch2", "heading1", "第2章 系统设计"),
                         _section("references", "references", "参考文献")])
    headings, structure_edited = resolve_effective_headings(profile, project)
    assert structure_edited is True
    assert [h["key"] for h in headings] == ["abstract", "ch1", "ch1-sec1", "ch1-sec2", "ch2", "references"]
    renamed = next(h for h in headings if h["key"] == "ch1")
    assert renamed["title"] == "第1章 分布式架构设计与实现"
    assert renamed["title_style_id"] == "H1Style"
    added = next(h for h in headings if h["key"] == "ch1-sec2")
    assert added["kind"] == "heading2"
    assert added["title_style_id"] == "H2Style"
    fixed = [h for h in headings if h["key"] in {"abstract", "references"}]
    assert fixed == [FIXED_PROFILE_HEADINGS[0], FIXED_PROFILE_HEADINGS[4]]


def test_dynamic_mode_removed_subsection():
    profile = {"headings": FIXED_PROFILE_HEADINGS, "chapter_policy": CHAPTER_POLICY}
    project = _project([_section("abstract", "abstract", "摘要"),
                         _section("ch1", "heading1", "第1章 绪论"),
                         _section("ch2", "heading1", "第2章 系统设计"),
                         _section("references", "references", "参考文献")])
    headings, structure_edited = resolve_effective_headings(profile, project)
    assert structure_edited is True
    assert [h["key"] for h in headings] == ["abstract", "ch1", "ch2", "references"]


def test_dynamic_mode_rejects_altered_fixed_region_title():
    profile = {"headings": FIXED_PROFILE_HEADINGS, "chapter_policy": CHAPTER_POLICY}
    project = _project([_section("abstract", "abstract", "改过的摘要标题"),
                         _section("ch1", "heading1", "第1章 绪论"),
                         _section("ch2", "heading1", "第2章 系统设计"),
                         _section("references", "references", "参考文献")])
    with pytest.raises(ProfileError):
        resolve_effective_headings(profile, project)


def test_dynamic_mode_missing_archetype_for_added_kind_raises():
    # chapter_policy only carries a heading1 archetype; a structural edit that
    # still needs heading2 (even the original subsection) must fail closed.
    profile = {"headings": FIXED_PROFILE_HEADINGS,
               "chapter_policy": {**CHAPTER_POLICY, "archetypes": {"heading1": CHAPTER_POLICY["archetypes"]["heading1"]}}}
    project = _project([_section("abstract", "abstract", "摘要"),
                         _section("ch1", "heading1", "第1章 绪论（修订版）"),
                         _section("ch1-sec1", "heading2", "1.1 背景"),
                         _section("ch2", "heading1", "第2章 系统设计"),
                         _section("references", "references", "参考文献")])
    with pytest.raises(ProfileError):
        resolve_effective_headings(profile, project)
