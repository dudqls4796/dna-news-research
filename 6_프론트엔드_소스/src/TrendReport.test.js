import assert from 'node:assert/strict'
import test from 'node:test'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import { printReport } from './articlePrint.js'
import { monthLabel, spikeMonthStats } from './timelineMonths.js'

test('보고서 화면과 PDF에 급증 월 개요를 표시하고 해당 월이 없으면 생략한다', async context => {
  const vite = await createServer({
    configFile: false, envFile: false,
    optimizeDeps: { noDiscovery: true },
    server: { middlewareMode: true, hmr: false, watch: null },
  })
  context.after(() => vite.close())
  const { ReportSection } = await vite.ssrLoadModule('/src/TrendReport.jsx')
  const spike = { month: '2026-11', article_count: 3601, ratio: 12.27, text: '대책 관련 보도가 늘었습니다.' }
  const fallback = {
    month: '2025-12', article_count: 620, ratio: 2.11,
    article: { title: '연말 대책 공개', url: 'https://example.com/article' },
  }
  const flow = '2026년 후반에는 대책 관련 보도가 이어졌습니다.'
  const section = { type: 'timeline', sentences: [{ text: flow, citations: [] }] }
  const render = section => renderToStaticMarkup(React.createElement(ReportSection, { section, footnotes: [] }))
  const markup = render({ ...section, spike_months: [spike, fallback] })

  assert.doesNotMatch(render(section), /기사가 몰린 달/)
  assert.doesNotMatch(render({ ...section, spike_months: [] }), /기사가 몰린 달/)
  assert.ok(markup.indexOf('기사가 몰린 달') < markup.indexOf(flow))
  assert.ok(markup.includes(`${monthLabel(spike.month)}</strong> · ${spikeMonthStats(spike)}`))
  assert.match(markup, /2026년 11월<\/strong> · 기사 3,601건 · 평소 대비 12\.27배/)
  assert.match(markup, /대책 관련 보도가 늘었습니다\./)
  assert.match(markup, /href="https:\/\/example\.com\/article"[^>]*>연말 대책 공개<\/a>/)
  assert.equal((markup.match(/<li\b/g) || []).length, 2)

  const append = context.mock.fn()
  const document = {
    documentElement: {},
    fonts: { load: async () => {} },
    createElement: () => node(),
    importNode: context.mock.fn(source => ({ ...source, classList: new Set() })),
  }
  function node() {
    return {
      ownerDocument: document,
      append,
      createTHead: node, createTFoot: node, createTBody: node, insertRow: node, insertCell: node,
    }
  }
  document.head = node()
  document.body = node()
  const popup = { document, print: context.mock.fn() }
  const previousWindow = globalThis.window
  globalThis.window = { open: () => popup }
  context.after(() => { globalThis.window = previousWindow })
  const preview = { outerHTML: markup }
  assert.equal(await printReport(preview, { name: '보고서', heading: '보고서', details: [] }), true)
  assert.deepEqual(document.importNode.mock.calls[0].arguments, [preview, true])
  const printed = document.importNode.mock.calls[0].result
  assert.ok(printed.classList.has('report-print'))
  assert.equal(printed.outerHTML, markup)
  assert.ok(append.mock.calls.some(call => call.arguments[0] === printed))
  assert.equal(popup.print.mock.callCount(), 1)
})
