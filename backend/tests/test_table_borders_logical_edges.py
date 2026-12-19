"""Logical (start/end) table border normalization — P0 Part 1 item 2.

Word templates may declare horizontal table borders with the logical,
bidi-aware ``w:start``/``w:end`` elements instead of the physical
``w:left``/``w:right``. Historically ``_read_border_set`` rejected any
template using ``start``/``end`` outright. This normalizes them onto the
same physical edge keys the renderer/checker already understand, instead
of blocking template admission.
"""
from __future__ import annotations

import pytest
from docx import Document
from docx.oxml import OxmlElement

from app.core.extract.xml_utils import qn
from app.services.table_borders import observe_table_borders


def _append_edge(borders_el, tag, **attrs):
    node = OxmlElement("w:" + tag)
    for key, value in attrs.items():
        node.set(qn("w:" + key), str(value))
    borders_el.append(node)
    return node


def _table_with_borders(*edge_specs):
    document = Document()
    table = document.add_table(rows=2, cols=2)
    tbl_pr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for tag, attrs in edge_specs:
        _append_edge(borders, tag, **attrs)
    tbl_pr.append(borders)
    return table


def test_logical_start_end_borders_normalize_to_left_right():
    table = _table_with_borders(
        ("top", dict(val="single", sz="8", color="000000")),
        ("bottom", dict(val="single", sz="8", color="000000")),
        ("start", dict(val="single", sz="4", color="000000")),
        ("end", dict(val="single", sz="4", color="000000")),
    )

    result = observe_table_borders(table)

    assert result is not None
    assert result["left"] == {"style": "single", "color": "000000", "size": 4, "space": 0}
    assert result["right"] == {"style": "single", "color": "000000", "size": 4, "space": 0}
    assert result["top"]["size"] == 8
    assert result["bottom"]["size"] == 8
    assert "start" not in result and "end" not in result


def test_start_only_is_equivalent_to_left_only():
    start_table = _table_with_borders(("start", dict(val="double", sz="6", color="112233")))
    left_table = _table_with_borders(("left", dict(val="double", sz="6", color="112233")))

    assert observe_table_borders(start_table) == observe_table_borders(left_table)


def test_conflicting_logical_and_physical_edge_raises():
    table = _table_with_borders(
        ("left", dict(val="single", sz="4", color="000000")),
        ("start", dict(val="double", sz="8", color="000000")),
    )

    with pytest.raises(ValueError, match="重复定义"):
        observe_table_borders(table)


def test_duplicate_end_borders_still_raise():
    table = _table_with_borders(
        ("end", dict(val="single", sz="4", color="000000")),
        ("end", dict(val="single", sz="4", color="000000")),
    )

    with pytest.raises(ValueError, match="重复定义"):
        observe_table_borders(table)
