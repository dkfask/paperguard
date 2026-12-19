import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'

vi.mock('../src/i18n', () => ({
  useI18n: () => ({
    t: (key, params = {}) => (params && Object.keys(params).length ? `${key}:${JSON.stringify(params)}` : key),
  }),
}))

import SemanticImportEditor from '../src/components/SemanticImportEditor.vue'

const factNodes = [
  { node_id: 'n1', kind: 'paragraph', paragraph_index: 2, table_index: null, row_index: null, col_index: null, style_name: 'Heading1', run_colors: [], text: '姓名：' },
  { node_id: 'n2', kind: 'paragraph', paragraph_index: 5, table_index: null, row_index: null, col_index: null, style_name: 'Normal', run_colors: [], text: '说明：请填写XX' },
]

function baseIr(overrides = {}) {
  return {
    schema_version: 'template-semantic-ir/1',
    cover_slots: [
      { field_key: 'student_name', label: '姓名', required: true, target_node_id: 'n1', fill_mode: 'after_colon', evidence: '' },
    ],
    front_and_back_slots: [],
    chapter_policy: { mode: 'dynamic_archetype', heading1_node_id: null, heading2_node_id: null, heading3_node_id: null, body_style_node_id: null, rationale: '' },
    instruction_removals: [
      { node_id: 'n2', kind: 'filling_hint', reason: '示例填写说明' },
    ],
    sample_placeholder_removals: [],
    object_policies: {
      caption_policy: { figure_pattern: '', table_pattern: '', separator: '' },
      table_border_policy: 'unspecified',
      digit_latin_font_rule: { enabled: false, target_font: null, scope_roles: [], evidence_node_id: null, evidence_text: '' },
    },
    toc_and_page_policy: { toc_mode: 'word_field', notes: '' },
    content_rules: [],
    conflicts_for_teacher: [],
    unsupported_gaps: [],
    ...overrides,
  }
}

function baseCandidate({ ir = baseIr(), extra = {}, placeholders = [] } = {}) {
  return {
    definition: {
      extensions: {
        semantic_ir: ir,
        compiler_mode: 'llm',
        fallback_reason: null,
        grounding_errors: [],
        attempts: 1,
        conflicts_for_teacher: [],
        unsupported_gaps: [],
        fact_nodes_summary: factNodes,
        ...extra,
      },
    },
    admission_assessment: { sample_placeholder_candidates: placeholders },
  }
}

function lastEmitted(wrapper, event) {
  const calls = wrapper.emitted(event)
  return calls ? calls[calls.length - 1][0] : undefined
}

describe('SemanticImportEditor', () => {
  it('shows the AI compile badge when compiler_mode is llm', () => {
    const wrapper = mount(SemanticImportEditor, { props: { candidate: baseCandidate() } })
    expect(wrapper.get('[data-test="compiler-mode-badge"]').text()).toContain('semanticImport.modeLlm')
    expect(wrapper.find('.fallback-explanation').exists()).toBe(false)
  })

  it('shows the fallback badge and a readable explanation when compiler_mode falls back', () => {
    const candidate = baseCandidate({ extra: { compiler_mode: 'deterministic_fallback', fallback_reason: 'ai_not_configured' } })
    const wrapper = mount(SemanticImportEditor, { props: { candidate } })
    const badge = wrapper.get('[data-test="compiler-mode-badge"]')
    expect(badge.text()).toContain('semanticImport.modeFallback')
    expect(badge.text()).toContain('semanticImport.fallbackAiNotConfigured')
  })

  it('renders conflicts and unsupported gaps in separate sections', () => {
    const candidate = baseCandidate({
      extra: {
        conflicts_for_teacher: [{ code: 'c1', title: '冲突标题', description: '冲突描述', node_ids: [], suggested_resolution: '建议处理' }],
        unsupported_gaps: [{ code: 'g1', title: '缺口标题', description: '缺口描述', node_ids: [], blocking: true }],
      },
    })
    const wrapper = mount(SemanticImportEditor, { props: { candidate } })
    const conflicts = wrapper.get('[data-test="semantic-conflicts"]')
    const gaps = wrapper.get('[data-test="semantic-gaps"]')
    expect(conflicts.text()).toContain('冲突标题')
    expect(conflicts.text()).toContain('建议处理')
    expect(gaps.text()).toContain('缺口标题')
    expect(gaps.text()).toContain('semanticImport.blocking')
  })

  it('toggles the chapter policy mode and emits the update on both channels', async () => {
    const wrapper = mount(SemanticImportEditor, { props: { candidate: baseCandidate() } })
    const radios = wrapper.get('[data-test="chapter-policy-selector"]').findAll('input[type="radio"]')
    await radios[1].setValue()
    expect(lastEmitted(wrapper, 'update:chapterPolicyMode')).toBe('fixed')
    expect(lastEmitted(wrapper, 'update:semanticIr').chapter_policy.mode).toBe('fixed')
  })

  it('edits a cover slot label, fill mode and target node', async () => {
    const wrapper = mount(SemanticImportEditor, { props: { candidate: baseCandidate() } })
    const row = wrapper.get('[data-test="cover-slot-row"]')
    await row.get('input[type="text"], input:not([type])').setValue('学生姓名')
    await row.get('select[data-test="cover-slot-target"]').setValue('n2')
    await row.findAll('select')[0].setValue('cell_replace')
    const slot = lastEmitted(wrapper, 'update:semanticIr').cover_slots[0]
    expect(slot.label).toBe('学生姓名')
    expect(slot.target_node_id).toBe('n2')
    expect(slot.fill_mode).toBe('cell_replace')
  })

  it('adds and removes cover slot rows', async () => {
    const wrapper = mount(SemanticImportEditor, { props: { candidate: baseCandidate() } })
    await wrapper.get('[data-test="add-cover-slot"]').trigger('click')
    expect(wrapper.findAll('[data-test="cover-slot-row"]')).toHaveLength(2)
    expect(lastEmitted(wrapper, 'update:semanticIr').cover_slots).toHaveLength(2)
    const removeButtons = wrapper.findAll('[data-test="remove-cover-slot"]')
    await removeButtons[0].trigger('click')
    expect(wrapper.findAll('[data-test="cover-slot-row"]')).toHaveLength(1)
    expect(lastEmitted(wrapper, 'update:semanticIr').cover_slots).toHaveLength(1)
  })

  it('excludes an unchecked instruction removal from the emitted semantic_ir', async () => {
    const wrapper = mount(SemanticImportEditor, { props: { candidate: baseCandidate() } })
    const checkbox = wrapper.get('[data-test="instruction-removals"] input[type="checkbox"]')
    expect(checkbox.element.checked).toBe(true)
    await checkbox.setValue(false)
    expect(lastEmitted(wrapper, 'update:semanticIr').instruction_removals).toHaveLength(0)
    await checkbox.setValue(true)
    expect(lastEmitted(wrapper, 'update:semanticIr').instruction_removals).toHaveLength(1)
  })

  it('confirms a sample placeholder candidate', async () => {
    const candidate = baseCandidate({
      placeholders: [{ node_id: 'ph1', code: 'source_equation_omml', kind: 'equation_omml', part: 'word/document.xml', location: '/p1/m:oMath', paragraph_index: 3, preview: 'E=mc^2' }],
    })
    const wrapper = mount(SemanticImportEditor, { props: { candidate, confirmedSamplePlaceholderIds: [] } })
    const section = wrapper.get('[data-test="sample-placeholders"]')
    expect(section.text()).toContain('E=mc^2')
    await section.get('input[type="checkbox"]').setValue(true)
    expect(lastEmitted(wrapper, 'update:confirmedSamplePlaceholderIds')).toEqual(['ph1'])
  })

  it('submits a combined payload after chapter policy, cover slot and removal edits', async () => {
    const wrapper = mount(SemanticImportEditor, { props: { candidate: baseCandidate() } })
    const radios = wrapper.get('[data-test="chapter-policy-selector"]').findAll('input[type="radio"]')
    await radios[1].setValue()
    const row = wrapper.get('[data-test="cover-slot-row"]')
    await row.get('input[type="text"], input:not([type])').setValue('学生姓名')
    const removalCheckbox = wrapper.get('[data-test="instruction-removals"] input[type="checkbox"]')
    await removalCheckbox.setValue(false)
    const payload = lastEmitted(wrapper, 'update:semanticIr')
    expect(payload.chapter_policy.mode).toBe('fixed')
    expect(payload.cover_slots[0].label).toBe('学生姓名')
    expect(payload.instruction_removals).toHaveLength(0)
  })
})
