"""Three-line (三线表) cell-border recognition, rendering, and verification.

Covers P0 Phase P0-1 item 1: cell-level ``w:tcBorders`` three-line tables,
and heterogeneous admission (a non-captioned cover-style table with its own
cell borders must not block recognition of a captioned three-line body
table).
"""
from __future__ import annotations

import pytest
from docx import Document
from docx.oxml import OxmlElement

from app.core.extract.xml_utils import qn
from app.services.table_borders import (
    apply_three_line_table_borders,
    observe_table_borders,
    observe_three_line_pattern_element,
    template_table_borders,
    three_line_table_borders_match,
)

OUTER = {'style': 'single', 'color': '000000', 'size': 12, 'space': 0}
INNER = {'style': 'single', 'color': '000000', 'size': 4, 'space': 0}
NIL = {'style': 'nil', 'color': 'auto', 'size': 12, 'space': 0}


def _set_cell_border(cell, edge, rule):
    tc_pr = cell._tc.get_or_add_tcPr()
    borders_el = tc_pr.find(qn('w:tcBorders'))
    if borders_el is None:
        borders_el = OxmlElement('w:tcBorders')
        tc_pr.append(borders_el)
    node = OxmlElement('w:' + edge)
    node.set(qn('w:val'), rule['style'])
    node.set(qn('w:color'), rule['color'])
    node.set(qn('w:sz'), str(rule['size']))
    node.set(qn('w:space'), str(rule['space']))
    borders_el.append(node)


def _build_three_line_table(document, rows=3, cols=2):
    table = document.add_table(rows=rows, cols=cols)
    for r in range(rows):
        for c in range(cols):
            cell = table.cell(r, c)
            if r == 0:
                _set_cell_border(cell, 'top', OUTER)
                _set_cell_border(cell, 'bottom', INNER if rows > 1 else OUTER)
            if r == rows - 1 and r != 0:
                _set_cell_border(cell, 'bottom', OUTER)
    return table


def test_apply_and_observe_three_line_pattern_round_trips():
    document = Document()
    table = document.add_table(rows=3, cols=2)
    policy = {'policy': 'three_line', 'outer': OUTER, 'inner': INNER}

    apply_three_line_table_borders(table, policy)

    observed = observe_three_line_pattern_element(table._tbl)
    assert observed == policy
    assert three_line_table_borders_match(table._tbl, policy)


def test_apply_three_line_single_row_collapses_inner_into_outer():
    document = Document()
    table = document.add_table(rows=1, cols=2)
    policy = {'policy': 'three_line', 'outer': OUTER, 'inner': INNER}

    apply_three_line_table_borders(table, policy)

    observed = observe_three_line_pattern_element(table._tbl)
    assert observed == {'policy': 'three_line', 'outer': OUTER, 'inner': OUTER}
    # A single-row rendered table legitimately collapses the header
    # separator into the outer rule even though the policy it was rendered
    # from (observed off a multi-row master table) keeps inner != outer;
    # the strict re-verification must accept that collapse, not literally
    # compare against policy['inner'].
    assert three_line_table_borders_match(table._tbl, policy)


def test_observe_table_borders_recognizes_three_line_cell_pattern():
    document = Document()
    table = _build_three_line_table(document)

    result = observe_table_borders(table)

    assert result == {'policy': 'three_line', 'outer': OUTER, 'inner': INNER}


def test_three_line_pattern_rejects_any_vertical_border():
    document = Document()
    table = _build_three_line_table(document)
    _set_cell_border(table.cell(1, 0), 'left', OUTER)

    with pytest.raises(ValueError, match='单元格独立边框'):
        observe_table_borders(table)


def test_three_line_pattern_rejects_inconsistent_middle_row_border():
    document = Document()
    table = _build_three_line_table(document, rows=4)
    _set_cell_border(table.cell(1, 1), 'bottom', INNER)

    with pytest.raises(ValueError, match='单元格独立边框'):
        observe_table_borders(table)


def test_template_table_borders_recognizes_captioned_three_line_body_table():
    document = Document()
    document.add_paragraph('表1.1 正文表示例')
    _build_three_line_table(document)

    result = template_table_borders(document)

    assert result == {'policy': 'three_line', 'outer': OUTER, 'inner': INNER}


def test_heterogeneous_cover_table_does_not_block_three_line_body_table():
    """A non-captioned cover table with its own cell borders (e.g. per-field
    underlines) must not be swept into the captioned-body-table scan, so it
    cannot block or corrupt the resolved body table border policy."""
    document = Document()
    cover = document.add_table(rows=1, cols=2)
    _set_cell_border(cover.cell(0, 0), 'bottom', INNER)
    _set_cell_border(cover.cell(0, 1), 'bottom', INNER)
    document.add_paragraph('表1.1 正文表示例')
    _build_three_line_table(document)

    result = template_table_borders(document)

    assert result == {'policy': 'three_line', 'outer': OUTER, 'inner': INNER}


def test_tblstylepr_without_border_declarations_is_ignored():
    """A conditional table style that only sets shading/font is benign and
    must not block admission (only border-affecting conditions must)."""
    document = Document()
    table = document.add_table(rows=1, cols=1)
    from docx.enum.style import WD_STYLE_TYPE
    style = document.styles.add_style('BenignConditionalStyle', WD_STYLE_TYPE.TABLE)
    table.style = style
    conditional = OxmlElement('w:tblStylePr')
    conditional.set(qn('w:type'), 'firstRow')
    shading = OxmlElement('w:rPr')
    bold = OxmlElement('w:b')
    shading.append(bold)
    conditional.append(shading)
    style.element.append(conditional)

    assert observe_table_borders(table) is None


def test_tblstylepr_with_border_declaration_still_rejected():
    document = Document()
    table = document.add_table(rows=1, cols=1)
    from docx.enum.style import WD_STYLE_TYPE
    style = document.styles.add_style('BorderedConditionalStyle', WD_STYLE_TYPE.TABLE)
    table.style = style
    conditional = OxmlElement('w:tblStylePr')
    conditional.set(qn('w:type'), 'firstRow')
    tc_pr = OxmlElement('w:tcPr')
    tc_borders = OxmlElement('w:tcBorders')
    top = OxmlElement('w:top')
    top.set(qn('w:val'), 'single')
    tc_borders.append(top)
    tc_pr.append(tc_borders)
    conditional.append(tc_pr)
    style.element.append(conditional)

    with pytest.raises(ValueError, match='条件边框样式'):
        observe_table_borders(table)
