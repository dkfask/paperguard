import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

vi.mock('../src/i18n', () => ({
  useI18n: () => ({
    t: (key, params = {}) => (params && Object.keys(params).length ? `${key}:${JSON.stringify(params)}` : key),
    formatDate: (value) => String(value).slice(0, 10),
  }),
}))

vi.mock('../src/api', () => ({
  fetchTemplateCapabilityGaps: vi.fn(),
}))

import { fetchTemplateCapabilityGaps } from '../src/api'
import TemplateGapRadar from '../src/components/TemplateGapRadar.vue'

describe('TemplateGapRadar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders KPI summary and ranked gap items from API', async () => {
    fetchTemplateCapabilityGaps.mockResolvedValue({
      scope: { org_id: 'org-a', operating_unit_id: null, days: 30 },
      summary: {
        total_imports_analyzed: 5,
        imports_with_blockers: 2,
        total_gap_occurrences: 9,
        unique_gap_codes: 2,
        blocker_gap_codes: 1,
      },
      items: [
        {
          gap_code: 'source_equation_omml',
          category: 'object',
          severity: 'blocker',
          affected_templates: 2,
          total_occurrences: 6,
          last_seen_at: '2026-12-21T00:00:00+00:00',
          remediation_hint: 'Confirm sample placeholders for removal.',
          sources: ['fact_bundle', 'admission'],
        },
        {
          gap_code: 'toc_field_missing',
          category: 'toc',
          severity: 'info',
          affected_templates: 3,
          total_occurrences: 3,
          last_seen_at: '2026-12-20T00:00:00+00:00',
          remediation_hint: 'Add a Word TOC field.',
          sources: ['fact_bundle'],
        },
      ],
    })

    const wrapper = mount(TemplateGapRadar)
    await flushPromises()

    const kpis = wrapper.get('[data-test="gap-radar-kpis"]').text()
    expect(kpis).toContain('5')
    expect(kpis).toContain('2')
    expect(kpis).toContain('1')

    const items = wrapper.findAll('.gap-item')
    expect(items).toHaveLength(2)
    expect(items[0].text()).toContain('source_equation_omml')
    expect(items[0].text()).toContain('Confirm sample placeholders for removal.')
    expect(items[1].text()).toContain('toc_field_missing')
  })

  it('re-queries when severity or days filter changes', async () => {
    fetchTemplateCapabilityGaps.mockResolvedValue({
      scope: { org_id: 'org-a', operating_unit_id: null, days: 30 },
      summary: { total_imports_analyzed: 0, imports_with_blockers: 0, total_gap_occurrences: 0, unique_gap_codes: 0, blocker_gap_codes: 0 },
      items: [],
    })

    const wrapper = mount(TemplateGapRadar)
    await flushPromises()
    expect(fetchTemplateCapabilityGaps).toHaveBeenCalledTimes(1)

    await wrapper.get('[data-test="gap-radar-severity"]').setValue('blocker')
    await flushPromises()
    expect(fetchTemplateCapabilityGaps).toHaveBeenLastCalledWith(expect.objectContaining({ severity: 'blocker', days: 30 }))

    await wrapper.get('[data-test="gap-radar-days"]').setValue('90')
    await flushPromises()
    expect(fetchTemplateCapabilityGaps).toHaveBeenLastCalledWith(expect.objectContaining({ severity: 'blocker', days: 90 }))
  })

  it('renders empty state cleanly when no items match', async () => {
    fetchTemplateCapabilityGaps.mockResolvedValue({
      scope: { org_id: 'org-a', operating_unit_id: null, days: 30 },
      summary: { total_imports_analyzed: 2, imports_with_blockers: 0, total_gap_occurrences: 0, unique_gap_codes: 0, blocker_gap_codes: 0 },
      items: [],
    })

    const wrapper = mount(TemplateGapRadar)
    await flushPromises()

    expect(wrapper.find('[data-test="gap-radar-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="gap-radar-list"]').exists()).toBe(false)
  })

  it('renders forbidden state on 403 and error state on server failure', async () => {
    const err403 = new Error('forbidden')
    err403.status = 403
    fetchTemplateCapabilityGaps.mockRejectedValueOnce(err403)

    const wrapper = mount(TemplateGapRadar)
    await flushPromises()
    expect(wrapper.find('[data-test="gap-radar-forbidden"]').exists()).toBe(true)

    fetchTemplateCapabilityGaps.mockRejectedValueOnce(new Error('network down'))
    await wrapper.get('[data-test="gap-radar-refresh"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="gap-radar-error"]').text()).toContain('network down')
  })
})
