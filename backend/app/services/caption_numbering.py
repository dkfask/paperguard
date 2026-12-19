"""Phase P1-2: configurable caption numbering policy for figures/tables.

``caption_policy`` governs how rendered figure/table captions are numbered.
Only whitelisted pattern templates are ever honored -- an unsupported or
arbitrary format string fails closed (``ProfileError``) instead of silently
producing an unverifiable caption, matching the strict-checking posture of
the rest of ``master_docx_check.py``.

Resolution precedence when compiling a profile (see
``source_template_profile.compile_profile``):
    1. an explicit teacher-confirmed ``ConfirmWritingProfile.caption_policy``
    2. the grounded ``semantic_ir.object_policies.caption_policy``
       (its ``figure_pattern``/``table_pattern`` only -- the IR's own
       ``separator`` field records the master's chapter-index punctuation
       for spec-vs-master conflict detection in ``template_dual_source.py``,
       a different concern from this module's number-title gap)
    3. a pattern auto-inferred from literal master caption examples
    4. the strict 1101 default (``图 {chapter}.{index}`` / ``表 {chapter}.{index}``,
       space gap)

A profile with no ``caption_policy`` key at all (frozen ``word-master/6``
profiles, predating this phase) degrades exactly to the pre-existing
hardcoded formatting: every helper here accepts ``policy=None`` and falls
back to the 1101 default pattern, and ``resolve_caption_gap`` still honors
the legacy per-style ``caption_number_title_gap`` override untouched.
"""
from __future__ import annotations

import re

FIGURE_PATTERNS: tuple[str, ...] = (
    "图 {chapter}.{index}", "图 {chapter}-{index}", "图 {index}",
    "Figure {chapter}.{index}", "Figure {chapter}-{index}", "Figure {index}",
)
TABLE_PATTERNS: tuple[str, ...] = (
    "表 {chapter}.{index}", "表 {chapter}-{index}", "表 {index}",
    "Table {chapter}.{index}", "Table {chapter}-{index}", "Table {index}",
)
DEFAULT_FIGURE_PATTERN = FIGURE_PATTERNS[0]
DEFAULT_TABLE_PATTERN = TABLE_PATTERNS[0]

# The gap between the rendered number prefix and the caption title text.
SEPARATOR_CHARACTERS: dict[str, str] = {"space": " ", "one_character": "　", "none": ""}
DEFAULT_SEPARATOR = "space"

FIGURE_PREFIX_STRIP_RE = re.compile(r"^\s*(?:图|Figure)\s*\d+(?:[.\-]\d+)*\s*", re.I)
TABLE_PREFIX_STRIP_RE = re.compile(r"^\s*(?:表|Table)\s*\d+(?:[.\-]\d+)*\s*", re.I)

_MASTER_CAPTION_RE = re.compile(
    r"^\s*(?P<label>图|表|Figure|Table)\s*(?:(?P<chapter>\d+)\s*(?P<sep>[.\-])\s*)?(?P<index>\d+)(?P<rest>.*)$"
)


def default_caption_policy() -> dict[str, str]:
    return {"figure_pattern": DEFAULT_FIGURE_PATTERN, "table_pattern": DEFAULT_TABLE_PATTERN,
            "separator": DEFAULT_SEPARATOR}


def validate_caption_policy(policy, *, source: str = "caption_policy") -> dict[str, str]:
    """Validate and normalize a raw caption policy mapping.

    Fails closed: an unrecognized pattern, separator, or any key besides
    ``figure_pattern``/``table_pattern``/``separator`` raises ``ProfileError``
    rather than being silently accepted or ignored.
    """
    from app.services.source_template_profile import ProfileError

    if not isinstance(policy, dict):
        raise ProfileError(f"{source} 格式无效")
    unknown = set(policy) - {"figure_pattern", "table_pattern", "separator"}
    if unknown:
        raise ProfileError(f"{source} 含未知字段：" + "、".join(sorted(unknown)))
    figure_pattern = policy.get("figure_pattern") or DEFAULT_FIGURE_PATTERN
    table_pattern = policy.get("table_pattern") or DEFAULT_TABLE_PATTERN
    separator = policy.get("separator") or DEFAULT_SEPARATOR
    if figure_pattern not in FIGURE_PATTERNS:
        raise ProfileError(f"{source} 图编号格式不受支持：{figure_pattern!r}")
    if table_pattern not in TABLE_PATTERNS:
        raise ProfileError(f"{source} 表编号格式不受支持：{table_pattern!r}")
    if separator not in SEPARATOR_CHARACTERS:
        raise ProfileError(f"{source} 编号与标题间距不受支持：{separator!r}")
    return {"figure_pattern": figure_pattern, "table_pattern": table_pattern, "separator": separator}


def resolve_caption_policy(explicit, semantic_figure_pattern, semantic_table_pattern, specimen_texts):
    """Resolve the effective caption_policy by Phase P1-2 precedence."""
    if explicit is not None:
        return validate_caption_policy(explicit, source="caption_policy")
    if semantic_figure_pattern or semantic_table_pattern:
        return validate_caption_policy(
            {"figure_pattern": semantic_figure_pattern, "table_pattern": semantic_table_pattern},
            source="semantic_ir.object_policies.caption_policy",
        )
    return infer_caption_policy_from_texts(specimen_texts)


def infer_caption_policy_from_texts(samples) -> dict[str, str]:
    """Infer a caption_policy from literal master caption examples.

    Heuristic only: the result always passes through strict validation, so an
    inference that cannot be expressed in the whitelist falls back to the
    1101 default instead of exporting an unverifiable pattern.
    """
    figure_pattern = table_pattern = None
    separator = None
    for raw in samples or ():
        text = (raw or "").strip()
        match = _MASTER_CAPTION_RE.match(text)
        if not match:
            continue
        label = match.group("label")
        has_chapter = match.group("chapter") is not None
        sep = match.group("sep") or "."
        gap_char = (match.group("rest") or "")[:1]
        inferred_sep = "one_character" if gap_char == "　" else ("none" if gap_char == "" else "space")
        pattern = f"{label} {{chapter}}{sep}{{index}}" if has_chapter else f"{label} {{index}}"
        if label in ("图", "Figure") and figure_pattern is None:
            figure_pattern = pattern
        elif label in ("表", "Table") and table_pattern is None:
            table_pattern = pattern
        if separator is None:
            separator = inferred_sep
    policy = {"figure_pattern": figure_pattern or DEFAULT_FIGURE_PATTERN,
              "table_pattern": table_pattern or DEFAULT_TABLE_PATTERN,
              "separator": separator or DEFAULT_SEPARATOR}
    try:
        return validate_caption_policy(policy, source="母版图表编号推断")
    except Exception:
        return default_caption_policy()


def resolve_caption_gap(policy, legacy_gap_value):
    """Resolve the number-title gap mode.

    The pre-P1-2 per-style ``caption_number_title_gap`` override (still
    produced by the student-facing requirement-override flow in
    ``policy_resolver.py``) takes precedence when present; otherwise the
    unified ``caption_policy.separator`` applies; otherwise the historical
    default.
    """
    if legacy_gap_value == "one_character":
        return "one_character"
    if policy is not None:
        return policy.get("separator", DEFAULT_SEPARATOR)
    return "space"


def gap_character(gap_mode: str) -> str:
    return SEPARATOR_CHARACTERS.get(gap_mode, " ")


def _format_pattern(pattern: str, chapter: int, index: int) -> str:
    if "{chapter}" in pattern:
        return pattern.format(chapter=chapter, index=index)
    return pattern.format(index=index)


def format_figure_caption(policy, chapter: int, index: int) -> str:
    """Return the formatted figure number prefix (e.g. ``"图 1.1"``)."""
    pattern = (policy or {}).get("figure_pattern") or DEFAULT_FIGURE_PATTERN
    return _format_pattern(pattern, chapter, index)


def format_table_caption(policy, chapter: int, index: int) -> str:
    """Return the formatted table number prefix (e.g. ``"表 1.1"``)."""
    pattern = (policy or {}).get("table_pattern") or DEFAULT_TABLE_PATTERN
    return _format_pattern(pattern, chapter, index)


def strip_figure_caption_prefix(text: str) -> str:
    return FIGURE_PREFIX_STRIP_RE.sub("", text or "", count=1).strip()


def strip_table_caption_prefix(text: str) -> str:
    return TABLE_PREFIX_STRIP_RE.sub("", text or "", count=1).strip()
