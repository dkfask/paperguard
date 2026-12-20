"""Deterministic binding of a grounded ``TemplateSemanticIR`` onto its source bundle.

Every entry emitted here points at a ``node_id`` already present in
``bundle.node_index``; grounding itself is validated by the caller via
``template_llm_compiler.validate_ir_grounding`` before this module ever runs,
so this layer only resolves addresses — it makes no judgement calls.
"""
from __future__ import annotations

from typing import Any

from app.services.template_fact_bundle import TemplateFactBundle
from app.services.template_llm_compiler import TemplateSemanticIR


def resolve_semantic_cover_slots(ir: TemplateSemanticIR, bundle: TemplateFactBundle) -> list[dict[str, Any]]:
    """Turn grounded ``ir.cover_slots`` into deterministic render/check bindings."""
    index = bundle.node_index
    slots: list[dict[str, Any]] = []
    for slot in ir.cover_slots:
        node = index.get(slot.target_node_id)
        if node is None:
            continue  # pragma: no cover - grounding already checked by the caller
        entry: dict[str, Any] = {
            "field_key": slot.field_key, "label": slot.label, "required": slot.required,
            "fill_mode": slot.fill_mode, "target_node_id": slot.target_node_id,
            "location": node.location,
        }
        if slot.fill_mode == "cell_replace":
            entry.update(table_index=node.table_index, row_index=node.row_index, col_index=node.col_index)
        else:
            entry.update(paragraph_index=node.paragraph_index)
        slots.append(entry)
    return slots


def resolve_semantic_instruction_removals(
    ir: TemplateSemanticIR,
    bundle: TemplateFactBundle,
    *,
    excluded_locations: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Turn grounded ``ir.instruction_removals`` into deterministic strip bindings.

    Callers may pass ``excluded_locations`` (``(part, location)`` pairs already
    managed by heading-instruction stripping) to prevent double-removal collisions.
    """
    index = bundle.node_index
    excluded = excluded_locations or set()
    removals: list[dict[str, Any]] = []
    for removal in ir.instruction_removals:
        node = index.get(removal.node_id)
        if node is None:
            continue  # pragma: no cover - grounding already checked by the caller
        if (node.part, node.location) in excluded:
            continue
        removals.append({
            "node_id": removal.node_id, "part": node.part, "location": node.location,
            "kind": removal.kind, "reason": removal.reason,
        })
    return removals
