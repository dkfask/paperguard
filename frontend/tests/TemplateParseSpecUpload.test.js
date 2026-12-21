import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { parseDocumentTemplate } from '../src/api.js'

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('template parse optional specification upload', () => {
  it('appends spec_file to the multipart form when a specification document is provided', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ candidate_id: 'c1' }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }))
    vi.stubGlobal('fetch', fetchMock)
    const masterFile = new File(['master'], 'master.docx')
    const specFile = new File(['spec'], 'spec.pdf')

    await expect(parseDocumentTemplate(masterFile, specFile)).resolves.toEqual({ candidate_id: 'c1' })

    const [url, options] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/templates/parse')
    expect(options.method).toBe('POST')
    expect(options.body.get('file')).toStrictEqual(masterFile)
    expect(options.body.get('spec_file')).toStrictEqual(specFile)
  })

  it('omits spec_file from the multipart form when no specification document is provided', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ candidate_id: 'c1' }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }))
    vi.stubGlobal('fetch', fetchMock)
    const masterFile = new File(['master'], 'master.docx')

    await parseDocumentTemplate(masterFile)

    const [, options] = fetchMock.mock.calls[0]
    expect(options.body.get('file')).toStrictEqual(masterFile)
    expect(options.body.get('spec_file')).toBeNull()
  })
})

describe('Templates.vue async import jobs flow', () => {
  function mountTemplatesView() {
    const stubs = {
      BaseModal: { props: ['open', 'title'], template: '<div v-if="open" data-test="base-modal"><slot /></div>' },
      WritingSpecificationPreview: true,
      WritingProfileConfirmation: {
        props: ['template', 'candidate', 'sandboxReport', 'gapEntries', 'pageVisualAssist', 'recommendedSamplePlaceholderIds', 'requiresTeacherConfirmation'],
        template: '<div data-test="wpc-stub">{{ candidate?.candidate_id }}|{{ sandboxReport?.repair_status }}</div>',
      },
      TemplateGapRadar: { template: '<div data-test="gap-radar-stub" />' },
      ScreenDeck: { template: '<div><slot /></div>' },
      ScreenCollection: { props: ['items'], template: '<div><slot :items="items" /></div>' },
      ConfirmDialog: true,
      AsyncState: true,
      RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' },
    }
    return import('../src/views/Templates.vue').then(async ({ default: TemplatesView }) => {
      const { auth } = await import('../src/auth')
      auth.user = { id: 'u-admin', role: 'admin', status: 'active' }
      return mount(TemplatesView, { global: { stubs } })
    })
  }

  it('enqueues async import job with optional spec_file, polls progress to succeeded, and opens confirmation modal', async () => {
    vi.useFakeTimers()
    const queuedResp = { job_id: 'tpljob-123456', status: 'queued', stage: 'queued', progress_pct: 0, poll_url: '/api/templates/import-jobs/tpljob-123456', created_at: '2026-12-21T00:00:00Z' }
    const runningResp = { ...queuedResp, status: 'running', stage: 'sandbox_trial', stage_label: '正在执行多场景沙盒试填', progress_pct: 65 }
    const succeededResp = {
      ...queuedResp,
      status: 'succeeded',
      stage: 'succeeded',
      stage_label: '已完成，等待教师确认',
      progress_pct: 100,
      candidate_id: 'tplcand-1',
      parse_result: { candidate_id: 'tplcand-1', template_id: 'tpl-1', name: 'T', version: '1', definition: { sections: [], fields: [], styles: {}, extensions: {} }, admission_assessment: { status: 'office_review_required', blockers: [] } },
      sandbox_report: { repair_status: 'clean_initial', rounds_executed: 0, max_rounds: 2, layout_verification: 'skipped_no_runner', final_scenarios: [], rounds: [] },
      gap_entries: [],
      page_visual_assist: { enabled: false, status: 'disabled', pages_inspected: 0, hints: [] },
      recommended_sample_placeholder_ids: [],
      requires_teacher_confirmation: false,
      error: null,
      retryable: false,
    }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify([]), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify(queuedResp), { status: 202, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify(runningResp), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify(succeededResp), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = await mountTemplatesView()
    await flushPromises()

    const masterFile = new File(['master'], 'master.docx')
    const specFile = new File(['spec'], 'spec.pdf')
    const specInput = wrapper.get('[data-test="template-import-spec-file"]')
    Object.defineProperty(specInput.element, 'files', { value: [specFile], configurable: true })
    await specInput.trigger('change')

    const fileInput = wrapper.get('[data-test="template-import-file"]')
    Object.defineProperty(fileInput.element, 'files', { value: [masterFile], configurable: true })
    await fileInput.trigger('change')
    await flushPromises()

    expect(fetchMock.mock.calls[1][0]).toBe('/api/templates/import-jobs')
    expect(fetchMock.mock.calls[1][1].body.get('spec_file')).toStrictEqual(specFile)
    expect(wrapper.find('[data-test="import-job-banner"]').exists()).toBe(true)

    await vi.advanceTimersByTimeAsync(1200)
    await flushPromises()
    expect(wrapper.get('[data-test="import-job-stage"]').text()).toContain('正在执行多场景沙盒试填')

    await vi.advanceTimersByTimeAsync(1200)
    await flushPromises()
    expect(wrapper.get('[data-test="wpc-stub"]').text()).toBe('tplcand-1|clean_initial')
    wrapper.unmount()
  })

  it('handles failed retryable job, retries cleanly, and stops timers on unmount', async () => {
    vi.useFakeTimers()
    const queuedResp = { job_id: 'tpljob-retry1', status: 'queued', stage: 'queued', progress_pct: 0, poll_url: '/api/templates/import-jobs/tpljob-retry1', created_at: '2026-12-21T00:00:00Z' }
    const failedResp = { ...queuedResp, status: 'failed', stage: 'failed', stage_label: '处理失败', progress_pct: 40, error: { code: 'WORKER_EXECUTION_ERROR', message: '后台处理遇到异常' }, retryable: true }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify([]), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify(queuedResp), { status: 202, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify(failedResp), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify(queuedResp), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = await mountTemplatesView()
    await flushPromises()

    const masterFile = new File(['master'], 'master.docx')
    const fileInput = wrapper.get('[data-test="template-import-file"]')
    Object.defineProperty(fileInput.element, 'files', { value: [masterFile], configurable: true })
    await fileInput.trigger('change')
    await flushPromises()

    await vi.advanceTimersByTimeAsync(1200)
    await flushPromises()
    expect(wrapper.get('[data-test="import-job-error"]').text()).toContain('后台处理遇到异常')
    await wrapper.get('[data-test="import-job-retry"]').trigger('click')
    await flushPromises()
    expect(fetchMock.mock.calls[3][0]).toBe('/api/templates/import-jobs/tpljob-retry1/retry')

    // Unmount MUST clear active polling timer so no extra fetch fires.
    const callsBeforeUnmount = fetchMock.mock.calls.length
    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(5000)
    expect(fetchMock.mock.calls.length).toBe(callsBeforeUnmount)
  })
})
