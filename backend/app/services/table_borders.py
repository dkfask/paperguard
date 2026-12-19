"""Bounded Word table-border observations and serialization."""
from __future__ import annotations

from collections import Counter

from docx.oxml import OxmlElement

from app.core.extract.xml_utils import qn

EDGES = ('top', 'bottom', 'left', 'right', 'insideH', 'insideV')
STYLES = {'nil', 'none', 'single', 'double', 'dotted', 'dashed', 'dashSmallGap',
          'dotDash', 'dotDotDash', 'triple', 'thick', 'thinThickSmallGap',
          'thickThinSmallGap', 'thinThickThinSmallGap', 'thinThickMediumGap',
          'thickThinMediumGap', 'thinThickThinMediumGap', 'thinThickLargeGap',
          'thickThinLargeGap', 'thinThickThinLargeGap'}


def default_table_borders() -> dict:
    return {edge: {'style': 'single', 'color': '000000', 'size': 4, 'space': 0} for edge in EDGES}


def borderless_table_borders() -> dict:
    return {edge: {'style': 'nil', 'color': 'auto', 'size': 4, 'space': 0} for edge in EDGES}


_LOGICAL_EDGE_ALIASES = {'start': 'left', 'end': 'right'}


def _read_border_set(node):
    """Read table borders, normalizing logical start/end to physical left/right.

    Word's ``w:start``/``w:end`` are the logical (bidi-aware) equivalents of
    ``w:left``/``w:right``. A template may declare either pair; declaring
    both for the same physical edge is ambiguous and rejected.
    """
    result = {}
    if node is None:
        return result
    for edge in EDGES:
        values = node.findall(qn('w:' + edge))
        for alias, target in _LOGICAL_EDGE_ALIASES.items():
            if target == edge:
                values = values + node.findall(qn('w:' + alias))
        if len(values) > 1:
            raise ValueError('表格边框包含重复定义')
        if not values:
            continue
        item = values[0]
        style = item.get(qn('w:val'), 'single')
        color = item.get(qn('w:color'), 'auto')
        if style not in STYLES or any(item.get(qn('w:' + attr)) is not None for attr in ('themeColor', 'themeTint', 'themeShade', 'shadow', 'frame')):
            raise ValueError('表格边框样式超出当前可保真范围')
        try:
            size = int(item.get(qn('w:sz'), '4'))
            space = int(item.get(qn('w:space'), '0'))
        except ValueError as exc:
            raise ValueError('表格边框尺寸无效') from exc
        if not (0 <= size <= 96 and 0 <= space <= 31) or not (color == 'auto' or len(color) == 6 and all(c in '0123456789abcdefABCDEF' for c in color)):
            raise ValueError('表格边框属性无效')
        result[edge] = {'style': style, 'color': color.upper() if color != 'auto' else color,
                        'size': size, 'space': space}
    return result


def has_cell_border_overrides(table_element):
    """Treat only completely empty cell-border containers as having no override."""
    return any(len(node) or node.attrib or (node.text or '').strip()
               for node in table_element.iter(qn('w:tcBorders')))


def _tblstylepr_affects_borders(node) -> bool:
    """A conditional table style only threatens fidelity if it declares a border."""
    for tag in ('w:tcBorders', 'w:tblBorders'):
        for borders in node.iter(qn(tag)):
            if len(borders) or borders.attrib or (borders.text or '').strip():
                return True
    return False


def observe_table_borders(table):
    """Observe direct and base-style edges, or a recognized 三线表 cell pattern.

    Cell-level overrides are rejected unless they match the canonical
    three-line (三线表) layout, which is returned as its own policy dict
    instead of the flat uniform edge dict.
    """
    if has_cell_border_overrides(table._tbl):
        three_line = observe_three_line_pattern(table)
        if three_line is not None:
            return three_line
        raise ValueError('表格含单元格独立边框，当前无法完整保留')
    layers = []
    style = table.style
    visited = set()
    while style is not None and style.style_id not in visited:
        visited.add(style.style_id)
        node = style.element
        if any(_tblstylepr_affects_borders(pr) for pr in node.findall(qn('w:tblStylePr'))):
            raise ValueError('表格含条件边框样式，当前无法完整保留边框')
        pr = node.find(qn('w:tblPr'))
        layers.insert(0, _read_border_set(pr.find(qn('w:tblBorders')) if pr is not None else None))
        style = style.base_style
    pr = table._tbl.tblPr
    layers.append(_read_border_set(pr.find(qn('w:tblBorders')) if pr is not None else None))
    result = {}
    for layer in layers:
        result.update(layer)
    if not result:
        return None
    return {edge: result.get(edge, {'style': 'nil', 'color': 'auto', 'size': 4, 'space': 0}) for edge in EDGES}


def _tc_borders_from_element(tc):
    tc_pr = tc.find(qn('w:tcPr'))
    node = tc_pr.find(qn('w:tcBorders')) if tc_pr is not None else None
    return _read_border_set(node)


def _visible_edge(spec, edge):
    """A ``nil``/``none`` style edge is declared but not actually drawn."""
    rule = spec.get(edge)
    if rule is None or rule.get('style') in ('nil', 'none'):
        return None
    return rule


def observe_three_line_pattern_element(tbl):
    """Recognize a canonical three-line (三线表) cell-border layout on raw XML.

    The first row carries the thick outer rule on its top edge and the thin
    inner (header-separator) rule on its bottom edge. The last row carries
    the thick outer rule on its bottom edge. No other row declares a visible
    horizontal border and no cell anywhere declares a visible left/right
    border (an edge explicitly declared ``nil``/``none`` counts the same as
    an omitted one). A single-row table collapses the header-separator into
    the outer rule. Returns the resolved policy dict, or ``None`` if the
    pattern does not match (the caller falls back to rejecting the table).
    """
    rows = [tr.findall(qn('w:tc')) for tr in tbl.findall(qn('w:tr'))]
    if not rows:
        return None
    total = len(rows)
    outer = None
    inner = None
    for index, cells in enumerate(rows):
        is_first = index == 0
        is_last = index == total - 1
        for tc in cells:
            spec = _tc_borders_from_element(tc)
            if _visible_edge(spec, 'left') is not None or _visible_edge(spec, 'right') is not None:
                return None
            top = _visible_edge(spec, 'top')
            bottom = _visible_edge(spec, 'bottom')
            if is_first:
                if top is None:
                    return None
                if outer is None:
                    outer = top
                elif outer != top:
                    return None
            elif top is not None:
                return None
            if is_last:
                if bottom is None:
                    return None
                if outer is None:
                    outer = bottom
                elif outer != bottom:
                    return None
            elif is_first:
                if bottom is None:
                    return None
                if inner is None:
                    inner = bottom
                elif inner != bottom:
                    return None
            elif bottom is not None:
                return None
    if outer is None:
        return None
    if total == 1:
        return {'policy': 'three_line', 'outer': outer, 'inner': outer}
    if inner is None:
        return None
    return {'policy': 'three_line', 'outer': outer, 'inner': inner}


def observe_three_line_pattern(table):
    """``python-docx`` ``Table`` wrapper for :func:`observe_three_line_pattern_element`."""
    return observe_three_line_pattern_element(table._tbl)


def apply_three_line_table_borders(table, policy: dict) -> None:
    """Write canonical 三线表 cell borders onto an already-populated table.

    Thick outer rules on the first row's top edge and the last row's bottom
    edge; a thin rule under the first (header) row when there is a body
    below it; no left/right borders anywhere. Call after rows/cells exist.
    """
    outer, inner = policy['outer'], policy['inner']
    nil = {'style': 'nil', 'color': 'auto', 'size': outer.get('size', 4), 'space': 0}
    rows = table.rows
    total = len(rows)
    for index, row in enumerate(rows):
        is_first = index == 0
        is_last = index == total - 1
        top_rule = outer if is_first else nil
        bottom_rule = outer if is_last else (inner if is_first else nil)
        for cell in row.cells:
            tc_pr = cell._tc.get_or_add_tcPr()
            borders_el = tc_pr.find(qn('w:tcBorders'))
            if borders_el is None:
                borders_el = OxmlElement('w:tcBorders')
                tc_pr.append(borders_el)
            for edge, rule in (('top', top_rule), ('bottom', bottom_rule), ('left', nil), ('right', nil)):
                node = borders_el.find(qn('w:' + edge))
                if node is None:
                    node = OxmlElement('w:' + edge)
                    borders_el.append(node)
                node.set(qn('w:val'), rule['style'])
                node.set(qn('w:color'), rule['color'])
                node.set(qn('w:sz'), str(rule['size']))
                node.set(qn('w:space'), str(rule['space']))


def three_line_table_borders_match(table_element, policy: dict) -> bool:
    """Verify a rendered table's cell borders exactly match a 三线表 policy.

    Also rejects a table-level ``w:tblBorders`` that still declares a
    visible edge, since that could duplicate or contradict the cell rules.
    A rendered table may legitimately have a different row count than the
    template table the policy was observed from (e.g. a single-row student
    table rendered from a multi-row master example); ``observe_three_line_
    pattern_element`` always collapses a single-row table's header-separator
    into its outer rule, so the expected shape here is collapsed the same
    way before comparing, instead of literally against ``policy['inner']``.
    """
    tblprs = table_element.findall(qn('w:tblPr'))
    tblpr = tblprs[0] if len(tblprs) == 1 else None
    table_level = tblpr.find(qn('w:tblBorders')) if tblpr is not None else None
    if table_level is not None:
        for edge in EDGES:
            node = table_level.find(qn('w:' + edge))
            if node is not None and node.get(qn('w:val')) not in (None, 'nil', 'none'):
                return False
    observed = observe_three_line_pattern_element(table_element)
    row_count = len(table_element.findall(qn('w:tr')))
    expected_inner = policy['outer'] if row_count == 1 else policy['inner']
    return observed == {'policy': 'three_line', 'outer': policy['outer'], 'inner': expected_inner}


def template_table_borders(document):
    """Use only a table explicitly accompanied by a body table caption."""
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    import re

    body = document.element.body
    results = []
    previous = None
    for element in body:
        if element.tag == qn('w:tbl') and previous is not None:
            if re.match(r'^\s*表\s*\d+(?:[.．-]\d+)+', previous):
                borders = observe_table_borders(Table(element, document))
                results.append(borders if borders is not None else borderless_table_borders())
            previous = None
        elif element.tag == qn('w:p'):
            previous = Paragraph(element, document).text
        else:
            previous = None
    if not results:
        return None
    import json
    counts = Counter(json.dumps(item, sort_keys=True) for item in results)
    if len(counts) > 1:
        raise ValueError('母版正文表格的边框规则不一致')
    return results[0]
