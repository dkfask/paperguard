import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const api = vi.hoisted(() => ({
  fetchTemplates: vi.fn(),
  deleteTemplateApi: vi.fn(),
  parseDocumentTemplate: vi.fn(),
  createTemplateImportJob: vi.fn(),
  fetchTemplateImportJob: vi.fn(),
  retryTemplateImportJob: vi.fn(),
  fetchTemplateCapabilityGaps: vi.fn(),
  confirmDocumentTemplateCandidate: vi.fn(),
  publishPaperTemplateFromCandidate: vi.fn(),
  stripTemplateComments: vi.fn(),
}))
const router = vi.hoisted(() => ({ push: vi.fn() }))

vi.mock('../src/api.js', () => api)
vi.mock('../src/auth.js', () => ({
  auth: { user: { role: 'admin' } },
}))
vi.mock('../src/i18n', () => ({
  useI18n: () => ({
    lang: { value: 'zh' },
    t: (key, params = {}) => params.name ? `${key}:${params.name}` : key,
    formatDate: () => '2026/09/16',
  }),
}))
vi.mock('vue-router', () => ({ useRouter: () => router }))

import Templates from '../src/views/Templates.vue'

const template = {
  id: 'custom-template',
  name: '自定义模板',
  description: '用于删除回归测试',
  updated_at: '2026-09-16T00:00:00Z',
  section_count: 3,
}

const profileConfirmationStub = {
  props: ['template', 'candidate', 'dirty'],
  emits: ['published'],
  template: '<button type="button" data-test="profile-publish" :disabled="dirty" @click="$emit(\'published\', { candidate: candidate.prepared_candidate || candidate })">publish profile</button>',
}

function mountTemplates() {
  return mount(Templates, {
    global: {
      stubs: {
        teleport: true,
        AsyncState: true,
        RouterLink: { template: '<a><slot /></a>' },
        WritingProfileConfirmation: profileConfirmationStub,
      },
    },
  })
}

function templateCandidate(overrides = {}) {
  return {
    candidate_id: 'candidate-1',
    template_id: 'paper-template-1',
    filename: 'abstract-keywords.docx',
    version: '1',
    status: 'needs_confirmation',
    definition: {
      source_docx: 'template-source.docx',
      sections: [{ key: 'ch1', title: '第1章 绪论', kind: 'heading1', children: [] }],
      fields: [],
      styles: Object.fromEntries(['heading3', 'english_abstract', 'keywords', 'english_keywords', 'heading1', 'heading2'].map(key => [key, { font_en: 'Times New Roman', size_pt: 12 }])),
      extensions: { writing_specification: null, writing_specification_markdown: '' },
    },
    admission_assessment: {
      status: 'office_review_required',
      assessment_hash: 'candidate-assessment',
      auto_verifiable_constraints: [],
      blockers: [],
      manual_checks: [],
    },
    issues: [],
    ...overrides,
  }
}

describe('Templates', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.fetchTemplates.mockResolvedValue([template])
    api.deleteTemplateApi.mockResolvedValue(undefined)
    api.parseDocumentTemplate.mockResolvedValue(templateCandidate())
    // Simulate backend without /import-jobs so existing sync-parse regression tests exercise the fallback path.
    const unavailable = new Error('not found')
    unavailable.status = 404
    api.createTemplateImportJob.mockRejectedValue(unavailable)
    api.fetchTemplateImportJob.mockResolvedValue({ status: 'succeeded', stage: 'succeeded', progress_pct: 100 })
    api.retryTemplateImportJob.mockResolvedValue({ status: 'queued', stage: 'queued', progress_pct: 0 })
    api.fetchTemplateCapabilityGaps.mockResolvedValue({
      scope: { org_id: '', operating_unit_id: null, days: 30 },
      summary: { total_imports_analyzed: 0, imports_with_blockers: 0, total_gap_occurrences: 0, unique_gap_codes: 0, blocker_gap_codes: 0 },
      items: [],
    })
    api.confirmDocumentTemplateCandidate.mockImplementation(async candidate => ({ ...candidate, status: 'confirmed' }))
    api.publishPaperTemplateFromCandidate.mockResolvedValue({ template: { id: 'published-template' } })
  })

  it('opens the delete confirmation without throwing a page-level error', async () => {
    const wrapper = mountTemplates()
    await flushPromises()

    await expect(wrapper.get('button.icon-action.danger').trigger('click')).resolves.toBeUndefined()
    expect(wrapper.text()).toContain('templates.deleteTitle:自定义模板')
  })

  it('deletes the selected template and refreshes the available list', async () => {
    const wrapper = mountTemplates()
    await flushPromises()

    await wrapper.get('button.icon-action.danger').trigger('click')
    await wrapper.get('.confirm-dialog button.danger').trigger('click')
    await flushPromises()

    expect(api.deleteTemplateApi).toHaveBeenCalledWith('custom-template')
    expect(api.fetchTemplates).toHaveBeenCalledTimes(2)
  })

  it('ignores a delayed poll response after a newer import job is selected', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const deferredPoll = {}
    api.createTemplateImportJob
      .mockResolvedValueOnce({ job_id: 'job-old', status: 'queued' })
      .mockResolvedValueOnce({ job_id: 'job-new', status: 'queued' })
    api.fetchTemplateImportJob.mockImplementationOnce(jobId => {
      expect(jobId).toBe('job-old')
      return new Promise(resolve => { deferredPoll.resolve = resolve })
    })
    const wrapper = mountTemplates()
    await flushPromises()
    const input = wrapper.get('[data-test="template-import-file"]')
    const oldFile = new File(['old'], 'old.docx')
    Object.defineProperty(input.element, 'files', { value: [oldFile], configurable: true })
    await input.trigger('change')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1200)
    expect(api.fetchTemplateImportJob).toHaveBeenCalledWith('job-old')

    const newFile = new File(['new'], 'new.docx')
    Object.defineProperty(input.element, 'files', { value: [newFile], configurable: true })
    await input.trigger('change')
    await flushPromises()

    deferredPoll.resolve({
      job_id: 'job-old', status: 'succeeded', stage: 'succeeded', progress_pct: 100,
      parse_result: templateCandidate({ candidate_id: 'stale-candidate', filename: 'old.docx' }),
    })
    await flushPromises()

    expect(wrapper.get('[data-test="import-job-banner"]').classes()).toContain('queued')
    expect(wrapper.get('[data-test="import-job-stage"]').text()).toBe('templates.importJob.stageQueued')
    expect(wrapper.find('[data-test="import-job-open-preview"]').exists()).toBe(false)
    expect(api.fetchTemplateImportJob).toHaveBeenCalledTimes(1)
    wrapper.unmount()
    vi.useRealTimers()
  })

  async function importPreview(candidate = templateCandidate()) {
    api.parseDocumentTemplate.mockResolvedValue(candidate)
    const wrapper = mountTemplates()
    await flushPromises()
    const input = wrapper.get('input[type="file"]')
    const file = new File(['fixture'], candidate.filename)
    Object.defineProperty(input.element, 'files', { value: [file] })
    await input.trigger('change')
    await flushPromises()
    return { wrapper, candidate, file }
  }

  it('parses an uploaded Word file as a candidate and previews its recognized styles', async () => {
    const { wrapper, candidate, file } = await importPreview()
    const names = wrapper.findAll('.style-preview-item summary').map(el => el.text())

    expect(api.parseDocumentTemplate).toHaveBeenCalledWith(file)
    expect(names).toContain('section.englishAbstract')
    expect(names).toContain('section.keywords')
    expect(names).toContain('section.englishKeywords')
    expect(names).not.toContain('english_abstract')
    expect(wrapper.get('[data-test="import-template-admission"]').text()).toContain('templateAdmission.officeReview')
    expect(wrapper.get('[data-test="profile-publish"]').exists()).toBe(true)
    expect(wrapper.text()).toContain(candidate.filename)
    wrapper.unmount()
  })

  it('provides metadata fields for confirming the defense date rule', async () => {
    const candidate = templateCandidate()
    candidate.definition.fields = [
      { key: 'defense_date', label: '答辩日期', location: 'metadata' },
      { key: 'body_field', label: '正文标记', location: 'content' },
    ]
    const { wrapper } = await importPreview(candidate)
    const confirmation = wrapper.findComponent(profileConfirmationStub)
    expect(confirmation.props('template').meta_fields).toEqual([
      { key: 'defense_date', label: '答辩日期', location: 'metadata' },
    ])
    wrapper.unmount()
  })

  it('confirms the reviewed candidate and publishes it before opening the editor', async () => {
    const { wrapper, candidate } = await importPreview()
    await wrapper.get('[data-test="profile-publish"]').trigger('click')
    await flushPromises()

    expect(api.confirmDocumentTemplateCandidate).toHaveBeenCalledWith(expect.objectContaining({
      candidate_id: candidate.candidate_id,
      template_id: candidate.template_id,
    }))
    expect(api.publishPaperTemplateFromCandidate).toHaveBeenCalledWith(candidate.candidate_id)
    expect(api.confirmDocumentTemplateCandidate.mock.invocationCallOrder[0]).toBeLessThan(api.publishPaperTemplateFromCandidate.mock.invocationCallOrder[0])
    expect(api.fetchTemplates).toHaveBeenCalledTimes(2)
    expect(router.push).toHaveBeenCalledWith('/templates/published-template/edit')
    wrapper.unmount()
  })

  it('allows diagnosis of an initially blocked candidate but does not confirm or publish it', async () => {
    const blocked = templateCandidate({
      admission_assessment: {
        status: 'blocked', assessment_hash: 'blocked-assessment', auto_verifiable_constraints: [],
        blockers: [{ code: 'unknown_structure', path: 'definition.anchors', message: '结构尚未支持' }],
        manual_checks: [],
      },
    })
    const { wrapper } = await importPreview(blocked)

    expect(wrapper.get('[data-test="import-template-admission"]').text()).toContain('结构尚未支持')
    expect(wrapper.get('[data-test="candidate-admission-diagnostic"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="profile-publish"]').exists()).toBe(true)
    await wrapper.get('[data-test="profile-publish"]').trigger('click')
    await flushPromises()
    expect(api.confirmDocumentTemplateCandidate).not.toHaveBeenCalled()
    expect(api.publishPaperTemplateFromCandidate).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows blockers returned by the formal trial and stops before candidate confirmation', async () => {
    const prepared = templateCandidate({
      admission_assessment: {
        status: 'blocked', assessment_hash: 'trial-assessment', auto_verifiable_constraints: [],
        blockers: [{ code: 'source_layout', path: 'definition.sections', message: '试排后仍有版式阻断' }],
        manual_checks: [],
      },
    })
    const initial = templateCandidate({ prepared_candidate: prepared })
    const { wrapper } = await importPreview(initial)

    await wrapper.get('[data-test="profile-publish"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-test="import-template-admission"]').text()).toContain('试排后仍有版式阻断')
    expect(api.confirmDocumentTemplateCandidate).not.toHaveBeenCalled()
    expect(api.publishPaperTemplateFromCandidate).not.toHaveBeenCalled()
    expect(router.push).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('keeps the candidate open and does not navigate when confirmation is rejected', async () => {
    const { wrapper } = await importPreview()
    api.confirmDocumentTemplateCandidate.mockRejectedValueOnce(new Error('候选确认被拒绝'))

    await wrapper.get('[data-test="profile-publish"]').trigger('click')
    await flushPromises()

    expect(api.publishPaperTemplateFromCandidate).not.toHaveBeenCalled()
    expect(router.push).not.toHaveBeenCalled()
    expect(wrapper.get('[role="alert"]').text()).toContain('候选确认被拒绝')
    wrapper.unmount()
  })

  it('keeps the candidate open and does not navigate when publication fails', async () => {
    const { wrapper } = await importPreview()
    api.publishPaperTemplateFromCandidate.mockRejectedValueOnce(new Error('模板发布门禁未通过'))

    await wrapper.get('[data-test="profile-publish"]').trigger('click')
    await flushPromises()

    expect(api.confirmDocumentTemplateCandidate).toHaveBeenCalledTimes(1)
    expect(router.push).not.toHaveBeenCalled()
    expect(wrapper.get('[role="alert"]').text()).toContain('模板发布门禁未通过')
    wrapper.unmount()
  })

  it('attaches an optional specification file to the parse request and displays the spec_source badge', async () => {
    const base = templateCandidate()
    const specCandidate = templateCandidate({
      definition: { ...base.definition, extensions: { ...base.definition.extensions, spec_source: { filename: 'spec.pdf', sha256: 'abc', ext: '.pdf', char_count: 4200, truncated: false } } },
    })
    api.parseDocumentTemplate.mockResolvedValue(specCandidate)
    const wrapper = mountTemplates()
    await flushPromises()

    const specInput = wrapper.get('[data-test="template-import-spec-file"]')
    const specFile = new File(['spec'], 'spec.pdf')
    Object.defineProperty(specInput.element, 'files', { value: [specFile] })
    await specInput.trigger('change')
    expect(wrapper.get('[data-test="template-spec-pick"]').text()).toContain('templates.specFileSelected')

    const input = wrapper.get('[data-test="template-import-file"]')
    const file = new File(['fixture'], specCandidate.filename)
    Object.defineProperty(input.element, 'files', { value: [file] })
    await input.trigger('change')
    await flushPromises()

    expect(api.parseDocumentTemplate).toHaveBeenCalledWith(file, specFile)
    expect(wrapper.get('[data-test="spec-source-badge"]').text()).toContain('semanticImport.specSourceBadge')
    wrapper.unmount()
  })

  it('removes the attached specification when cleared and omits it from the next parse request', async () => {
    const wrapper = mountTemplates()
    await flushPromises()
    const specInput = wrapper.get('[data-test="template-import-spec-file"]')
    const specFile = new File(['spec'], 'spec.pdf')
    Object.defineProperty(specInput.element, 'files', { value: [specFile] })
    await specInput.trigger('change')
    expect(wrapper.find('[data-test="template-spec-file-clear"]').exists()).toBe(true)

    await wrapper.get('[data-test="template-spec-file-clear"]').trigger('click')
    expect(wrapper.find('[data-test="template-spec-file-clear"]').exists()).toBe(false)

    const input = wrapper.get('[data-test="template-import-file"]')
    const file = new File(['fixture'], 'master.docx')
    Object.defineProperty(input.element, 'files', { value: [file] })
    await input.trigger('change')
    await flushPromises()

    expect(api.parseDocumentTemplate).toHaveBeenCalledWith(file)
    wrapper.unmount()
  })
})
