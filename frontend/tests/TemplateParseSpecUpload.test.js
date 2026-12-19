import { afterEach, describe, expect, it, vi } from 'vitest'
import { parseDocumentTemplate } from '../src/api.js'

afterEach(() => {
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
