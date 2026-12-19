import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
vi.mock('../src/i18n', () => ({ useI18n: () => ({ lang: { value: 'zh' }, t: (key, params = {}) => (params && Object.keys(params).length ? `${key}:${JSON.stringify(params)}` : key) }) }))
vi.mock('../src/api', () => ({ proposeWritingProfile: vi.fn(), publishWritingProfile: vi.fn(), prepareCandidateWritingProfile: vi.fn() }))
import { proposeWritingProfile, publishWritingProfile, prepareCandidateWritingProfile } from '../src/api'
import WritingProfileConfirmation from '../src/components/WritingProfileConfirmation.vue'
const template = { id: 't1', source_docx: 'source.docx', writing_specification: { specification_sha256: 'spec-hash', rules: [] } }
const plan = { fields: [], headings: [], object_properties: {} }
const proposal = { proposal_id: 'proposal-1', template: { source_execution: plan }, trials: { normal: {status:'pass'}, long: {status:'pass'} } }
describe('writing profile publication', () => {
  beforeEach(() => { vi.clearAllMocks(); proposeWritingProfile.mockResolvedValue(proposal); publishWritingProfile.mockResolvedValue({template:{...template,version:'1+word.test'}}) })
  it('requires a server preview and all three acknowledgements before publication', async () => {
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    const publish = wrapper.get('button.primary')
    expect(publish.element.disabled).toBe(true)
    for (const checkbox of wrapper.get('[data-test="writing-profile-plan"]').findAll('input[type="checkbox"]')) await checkbox.setValue(true)
    expect(publish.element.disabled).toBe(false)
    await publish.trigger('click'); await flushPromises()
    expect(publishWritingProfile).toHaveBeenCalledWith('t1', expect.objectContaining({proposal_id:'proposal-1', expected_specification_sha256:'spec-hash', accept_recommended:true,remove_template_instructions:true,accept_new_object_defaults:true}))
    expect(wrapper.emitted('published')).toHaveLength(1)
  })
  it('shows the source-evidenced heading corrections for review', async () => {
    const correctedPlan = { ...plan, headings: [{ key: 'parent', title: '5.1 硬件实现', properties: {}, title_properties: {} }],
      heading_semantic_corrections: [{ key: 'child', title: '5.1.1 模块实现', parent_key: 'parent' }] }
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, template: { source_execution: correctedPlan } })
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    const corrections = wrapper.get('[data-test="heading-semantic-corrections"]')
    expect(corrections.text()).toContain('5.1.1 模块实现')
    expect(corrections.text()).toContain('二级调整为三级')
    expect(corrections.text()).toContain('5.1 硬件实现')
  })
  it('invalidates a preview when the template becomes dirty', async () => {
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    await wrapper.setProps({dirty:true})
    expect(wrapper.find('[data-test="writing-profile-plan"]').exists()).toBe(false)
    expect(wrapper.get('button').element.disabled).toBe(true)
    expect(publishWritingProfile).not.toHaveBeenCalled()
  })
  it('uses the same review path for generic and personal candidates', async () => {
    const candidate = {candidate_id:'candidate-1'}
    prepareCandidateWritingProfile.mockResolvedValue({...proposal,candidate})
    const wrapper = mount(WritingProfileConfirmation, { props: {template,candidate} })
    await wrapper.get('[data-test="writing-profile-prepare"]').trigger('click'); await flushPromises()
    expect(prepareCandidateWritingProfile).toHaveBeenCalledWith(candidate,expect.objectContaining({expected_specification_sha256:'spec-hash'}))
    for (const checkbox of wrapper.get('[data-test="writing-profile-plan"]').findAll('input[type="checkbox"]')) await checkbox.setValue(true)
    await wrapper.get('[data-test="writing-profile-publish"]').trigger('click'); await flushPromises()
    expect(prepareCandidateWritingProfile).toHaveBeenLastCalledWith(candidate,expect.objectContaining({accept_recommended:true}),false)
    expect(prepareCandidateWritingProfile.mock.invocationCallOrder[0]).toBeLessThan(prepareCandidateWritingProfile.mock.invocationCallOrder[1])
    expect(publishWritingProfile).not.toHaveBeenCalled()
  })
  it('shows readable labels instead of internal role and property keys', () => {
    const conflictTemplate = {
      ...template,
      writing_specification: {
        ...template.writing_specification,
        rules: [
          { id: 'keywords-font', confidence: 'conflict', property: 'font.eastAsia', scope: { region_title: '摘要', role: 'keywords' }, expected: '宋体', alternatives: [] },
          { id: 'english-keywords-font', confidence: 'conflict', property: 'font.ascii', scope: { region_title: 'Abstract', role: 'english_keywords' }, expected: 'Times New Roman', alternatives: [] },
        ],
      },
    }
    const wrapper = mount(WritingProfileConfirmation, { props: { template: conflictTemplate } })

    expect(wrapper.text()).toContain('摘要 · 中文关键词 · 中文字体')
    expect(wrapper.text()).toContain('Abstract · 英文关键词 · 西文字体')
    expect(wrapper.text()).not.toMatch(/english_abstract|english_keywords|\bkeywords\b/)
  })
  it('requires another server preview after changing the manuscript hierarchy policy', async () => {
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    await wrapper.get('[data-test="manuscript-structure-policy"]').setValue(true)
    expect(wrapper.find('[data-test="writing-profile-plan"]').exists()).toBe(false)
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(proposeWritingProfile).toHaveBeenLastCalledWith('t1', expect.objectContaining({preserve_manuscript_structure: true}))
  })
  it('previews confirmed body page-number settings and invalidates a changed preview', async () => {
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('[data-test="body-page-number-enabled"]').setValue(true)
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(proposeWritingProfile).toHaveBeenLastCalledWith('t1', expect.objectContaining({
      body_page_number: { font: 'Times New Roman', size_pt: 9 }
    }))
    expect(wrapper.find('[data-test="writing-profile-plan"]').exists()).toBe(true)
    await wrapper.get('[data-test="body-page-number-settings"] input[type="number"]').setValue(10)
    expect(wrapper.find('[data-test="writing-profile-plan"]').exists()).toBe(false)
  })
  it('binds the reference quality rule to a chosen cover field in a new preview', async () => {
    const qualityPlan = { ...plan, confirmed_content_rule_ids: [], defense_date_field_key: '', content_rule_review: {
      candidates: [{ rule_id: 'quality', target: 'references', source_text: '至少15篇近3年，其中5篇是英文', checker: 'references.recent_language_summary', requires_defense_date_field: true }], manual_items: []
    } }
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, template: { source_execution: qualityPlan } })
    const wrapper = mount(WritingProfileConfirmation, { props: { template: { ...template, meta_fields: [{ key: 'date', label: '日期' }] } } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    await wrapper.get('[data-test="content-rule-review"] input[type="checkbox"]').setValue(true)
    await wrapper.get('[data-test="defense-date-field"]').setValue('date')
    expect(wrapper.get('button.primary').element.disabled).toBe(true)
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, template: { source_execution: { ...qualityPlan, confirmed_content_rule_ids: ['quality'], defense_date_field_key: 'date' } } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(proposeWritingProfile).toHaveBeenLastCalledWith('t1', expect.objectContaining({ confirmed_content_rule_ids: ['quality'], defense_date_field_key: 'date' }))
  })
  it('separates only removed pure example placeholders in the teacher preview', async () => {
    const reviewPlan = { ...plan, removals: ['/p1', '/p2', '/p3'], content_rule_review: {
      candidates: [], manual_items: [
        { rule_id: 'one', source_text: '（以下略）', source_path: '/p1', region_title: '示例章节' },
        { rule_id: 'two', source_text: '（以下略）请说明硬件选型', source_path: '/p2' },
        { rule_id: 'three', source_text: '以下略', source_path: '/not-removed' },
        { rule_id: 'four', source_text: '以下略）', source_path: '/p3' },
      ]
    } }
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, template: { source_execution: reviewPlan } })
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    const examples = wrapper.get('[data-test="template-example-placeholders"]')
    const manual = wrapper.get('[data-test="manual-source-instructions"]')
    expect(examples.text()).toContain('示例章节')
    expect(examples.text()).toContain('/p1')
    expect(examples.findAll('li')).toHaveLength(2)
    expect(manual.text()).toContain('请说明硬件选型')
    expect(manual.text()).toContain('/not-removed')
    expect(manual.findAll('li')).toHaveLength(2)
    expect(reviewPlan.content_rule_review.manual_items).toHaveLength(4)
  })
  it('requires confirming the digit rule and previewing it before publication', async () => {
    const digitPlan = { ...plan, confirmed_digit_font_rule_ids: [], digit_font_review: { candidates: [
      { rule_id: 'digits', source_text: '标题、正文数字使用 Times New Roman', source_part: 'word/comments.xml', source_path: '/comment' }
    ] } }
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, trials: null, template: { source_execution: digitPlan } })
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    const review = wrapper.get('[data-test="digit-font-review"]')
    expect(review.text()).toContain('Times New Roman')
    for (const checkbox of wrapper.get('[data-test="writing-profile-plan"]').findAll('input[type="checkbox"]')) {
      if (!review.findAll('input').some((input) => input.element === checkbox.element)) await checkbox.setValue(true)
    }
    expect(wrapper.get('button.primary').element.disabled).toBe(true)
    await review.get('input').setValue(true)
    expect(wrapper.get('button.primary').element.disabled).toBe(true)
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, template: { source_execution: { ...digitPlan, confirmed_digit_font_rule_ids: ['digits'] } } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(proposeWritingProfile).toHaveBeenLastCalledWith('t1', expect.objectContaining({ confirmed_digit_font_rule_ids: ['digits'] }))
    for (const checkbox of wrapper.get('[data-test="writing-profile-plan"]').findAll('input[type="checkbox"]')) await checkbox.setValue(true)
    expect(wrapper.get('button.primary').element.disabled).toBe(false)
  })
  it('requires a fresh preview after a keyword label is changed', async () => {
    const heading = { key: 'english_keywords', title: 'Key Words', display_label: 'Key Words',
      inline: true, separator: ': ', properties: {}, title_properties: { 'font.bold': true } }
    const keywordPlan = { ...plan, headings: [heading], inline_label_overrides: {} }
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, template: { source_execution: keywordPlan } })
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    const editor = wrapper.get('[data-test="inline-label-english_keywords"]')
    await editor.get('input[maxlength]').setValue('Key words')
    expect(wrapper.get('button.primary').element.disabled).toBe(true)
    expect(wrapper.text()).toContain('关键词标签已修改')
    const labels = { english_keywords: { text: 'Key words', separator: ': ', bold: true } }
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, template: { source_execution: { ...keywordPlan, inline_label_overrides: labels } } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(proposeWritingProfile).toHaveBeenLastCalledWith('t1', expect.objectContaining({ inline_label_overrides: labels }))
    for (const checkbox of wrapper.get('[data-test="writing-profile-plan"]').findAll('input[type="checkbox"]')) await checkbox.setValue(true)
    expect(wrapper.get('button.primary').element.disabled).toBe(false)
    await wrapper.get('button.primary').trigger('click'); await flushPromises()
    expect(publishWritingProfile).toHaveBeenCalledWith('t1', expect.objectContaining({ inline_label_overrides: labels, proposal_id: 'proposal-1' }))
  })
  it('previews explicit cover pagination and invalidates changes', async () => {
    const wrapper = mount(WritingProfileConfirmation, { props: { template } })
    await wrapper.get('[data-test="cover-pagination-enabled"]').setValue(true)
    await wrapper.get('[data-test="cover-blank-offsets"]').setValue('1, 1')
    expect(wrapper.get('button').element.disabled).toBe(true)
    await wrapper.get('[data-test="cover-blank-offsets"]').setValue('2, 1')
    const pagination = { allowed_blank_offsets: [1, 2], require_boundary_new_page: true }
    proposeWritingProfile.mockResolvedValueOnce({ ...proposal, template: { source_execution: {
      ...plan, headings: [{ key: 'abstract', title: '摘要', properties: {}, title_properties: {} }],
      cover_pagination: { ...pagination, boundary_key: 'abstract' }
    } } })
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(proposeWritingProfile).toHaveBeenLastCalledWith('t1', expect.objectContaining({ cover_pagination: pagination }))
    expect(wrapper.get('[data-test="cover-pagination-preview"]').text()).toContain('摘要')
    await wrapper.get('[data-test="cover-boundary-new-page"]').setValue(false)
    expect(wrapper.find('[data-test="writing-profile-plan"]').exists()).toBe(false)
  })
  it('submits chapter policy, confirmed placeholders and edited semantic_ir for a candidate', async () => {
    const candidate = {
      candidate_id: 'candidate-1',
      definition: { extensions: {
        semantic_ir: { schema_version: 'template-semantic-ir/1', cover_slots: [], front_and_back_slots: [], chapter_policy: { mode: 'dynamic_archetype' }, instruction_removals: [], sample_placeholder_removals: [], object_policies: {}, toc_and_page_policy: {}, content_rules: [], conflicts_for_teacher: [], unsupported_gaps: [] },
        compiler_mode: 'llm', fallback_reason: null, grounding_errors: [], attempts: 1,
        conflicts_for_teacher: [], unsupported_gaps: [], fact_nodes_summary: [],
      } },
      admission_assessment: { sample_placeholder_candidates: [{ node_id: 'ph1', code: 'source_equation_omml', kind: 'equation_omml', part: 'word/document.xml', location: '/p1', paragraph_index: 1, preview: 'E=mc^2' }] },
    }
    const wrapper = mount(WritingProfileConfirmation, { props: { template, candidate } })
    await wrapper.get('[data-test="chapter-policy-selector"] input[value="fixed"]').setValue()
    await wrapper.get('[data-test="sample-placeholders"] input[type="checkbox"]').setValue(true)
    prepareCandidateWritingProfile.mockResolvedValueOnce({ ...proposal, candidate })
    await wrapper.get('[data-test="writing-profile-prepare"]').trigger('click'); await flushPromises()
    expect(prepareCandidateWritingProfile).toHaveBeenCalledWith(candidate, expect.objectContaining({
      chapter_policy_mode: 'fixed',
      confirmed_sample_placeholder_ids: ['ph1'],
      semantic_ir: expect.objectContaining({ chapter_policy: expect.objectContaining({ mode: 'fixed' }) }),
    }))
  })

  it('shows the spec_source badge when the candidate has an attached specification document', () => {
    const candidate = {
      candidate_id: 'candidate-spec',
      definition: { extensions: {
        semantic_ir: { schema_version: 'template-semantic-ir/1', cover_slots: [], front_and_back_slots: [], chapter_policy: { mode: 'dynamic_archetype' }, instruction_removals: [], sample_placeholder_removals: [], object_policies: {}, toc_and_page_policy: {}, content_rules: [], conflicts_for_teacher: [], unsupported_gaps: [] },
        compiler_mode: 'llm', attempts: 1, conflicts_for_teacher: [], unsupported_gaps: [], fact_nodes_summary: [],
        spec_source: { filename: 'spec.pdf', sha256: 'abc', ext: '.pdf', char_count: 3000, truncated: false },
      } },
      admission_assessment: { sample_placeholder_candidates: [] },
    }
    const wrapper = mount(WritingProfileConfirmation, { props: { template, candidate } })
    expect(wrapper.get('[data-test="writing-profile-spec-source-badge"]').text()).toContain('spec.pdf')
  })

  it('does not show the spec_source badge when the candidate has no attached specification', async () => {
    const candidate = {
      candidate_id: 'candidate-nospec',
      definition: { extensions: {
        semantic_ir: { schema_version: 'template-semantic-ir/1', cover_slots: [], front_and_back_slots: [], chapter_policy: { mode: 'dynamic_archetype' }, instruction_removals: [], sample_placeholder_removals: [], object_policies: {}, toc_and_page_policy: {}, content_rules: [], conflicts_for_teacher: [], unsupported_gaps: [] },
        compiler_mode: 'llm', attempts: 1, conflicts_for_teacher: [], unsupported_gaps: [], fact_nodes_summary: [],
      } },
      admission_assessment: { sample_placeholder_candidates: [] },
    }
    const wrapper = mount(WritingProfileConfirmation, { props: { template, candidate } })
    expect(wrapper.find('[data-test="writing-profile-spec-source-badge"]').exists()).toBe(false)
  })

  it('submits the caption policy chosen in the semantic import editor for a candidate', async () => {
    const candidate = {
      candidate_id: 'candidate-caption',
      definition: { extensions: {
        semantic_ir: { schema_version: 'template-semantic-ir/1', cover_slots: [], front_and_back_slots: [], chapter_policy: { mode: 'dynamic_archetype' }, instruction_removals: [], sample_placeholder_removals: [], object_policies: { caption_policy: { figure_pattern: '', table_pattern: '', separator: '' } }, toc_and_page_policy: {}, content_rules: [], conflicts_for_teacher: [], unsupported_gaps: [] },
        compiler_mode: 'llm', attempts: 1, conflicts_for_teacher: [], unsupported_gaps: [], fact_nodes_summary: [],
      } },
      admission_assessment: { sample_placeholder_candidates: [] },
    }
    const wrapper = mount(WritingProfileConfirmation, { props: { template, candidate } })
    await wrapper.get('[data-test="figure-pattern-select"]').setValue('Figure {chapter}.{index}')
    prepareCandidateWritingProfile.mockResolvedValueOnce({ ...proposal, candidate })
    await wrapper.get('[data-test="writing-profile-prepare"]').trigger('click'); await flushPromises()
    expect(prepareCandidateWritingProfile).toHaveBeenCalledWith(candidate, expect.objectContaining({
      caption_policy: { figure_pattern: 'Figure {chapter}.{index}', table_pattern: '表 {chapter}.{index}', separator: 'space' },
    }))
  })

  it('submits resolved_conflicts chosen in the semantic import editor for a candidate', async () => {
    const candidate = {
      candidate_id: 'candidate-conflict',
      definition: { extensions: {
        semantic_ir: { schema_version: 'template-semantic-ir/1', cover_slots: [], front_and_back_slots: [], chapter_policy: { mode: 'dynamic_archetype' }, instruction_removals: [], sample_placeholder_removals: [], object_policies: {}, toc_and_page_policy: {}, content_rules: [], conflicts_for_teacher: [], unsupported_gaps: [] },
        compiler_mode: 'llm', attempts: 1, fact_nodes_summary: [], unsupported_gaps: [],
        conflicts_for_teacher: [{ code: 'c1', title: '字体冲突', description: '规范书与母版字体不一致', node_ids: [], suggested_resolution: '', spec_evidence: '规范书：宋体', master_evidence: '母版：楷体' }],
      } },
      admission_assessment: { sample_placeholder_candidates: [] },
    }
    const wrapper = mount(WritingProfileConfirmation, { props: { template, candidate } })
    const resolution = wrapper.get('[data-test="conflict-resolution-c1"]')
    await resolution.findAll('input[type="radio"]')[0].setValue()
    prepareCandidateWritingProfile.mockResolvedValueOnce({ ...proposal, candidate })
    await wrapper.get('[data-test="writing-profile-prepare"]').trigger('click'); await flushPromises()
    expect(prepareCandidateWritingProfile).toHaveBeenCalledWith(candidate, expect.objectContaining({
      resolved_conflicts: { c1: 'use_spec' },
    }))
  })

})
