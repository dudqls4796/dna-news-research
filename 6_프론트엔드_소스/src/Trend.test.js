import assert from 'node:assert/strict'
import test from 'node:test'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import { emptyFilters } from './search.js'

test('월별 주요 이슈 링크와 빈 칸, 동일 보도 집계 안내를 렌더링한다', async context => {
  const vite = await createServer({
    configFile: false, envFile: false,
    optimizeDeps: { noDiscovery: true },
    server: { middlewareMode: true, hmr: false, ws: false, watch: null },
  })
  context.after(() => vite.close())
  const { Trend, ArticleResults } = await vite.ssrLoadModule('/src/App.jsx')
  const article = { id: 1, title: '김도영 연봉 협상', url: 'https://example.com/article', published_date: '2026-11-01' }
  const monthly = [
    { month: '2026-10', count: 1, representative: null, top_keywords: [{ keyword: '이전 키워드' }] },
    { month: '2026-11', count: 562, representative: { article, publisher_count: 17, article_count: 41 } },
    { month: '2026-12', count: 0 },
  ]
  const markup = renderToStaticMarkup(React.createElement(Trend, { stats: { monthly }, selectedMonth: '2026-11' }))
  assert.match(markup, /월별 기사 수와 주요 이슈/)
  assert.match(markup, /<th>기사 수 <small[^>]*>\(동일 보도 포함\)<\/small><\/th><th>주요 이슈<\/th>/)
  assert.match(markup, /href="https:\/\/example\.com\/article"[^>]*>김도영 연봉 협상/)
  assert.match(markup, /언론사 17곳 · 41건/)
  assert.equal((markup.match(/<td>—<\/td>/g) || []).length, 2)
  assert.doesNotMatch(markup, /이전 키워드/)
  assert.match(markup, /aria-label="2026년 11월 기사 562건 \(동일 보도 포함\) 보기" aria-pressed="true"/)
  assert.match(markup, /title="2026년 11월 기사 562건 \(동일 보도 포함\)"/)

  const result = { events: [{ representative: article, articles: [article] }] }
  const monthView = { month: '2026-11', count: 562, basis: 'core' }
  const selectedArticles = renderToStaticMarkup(React.createElement(ArticleResults, {
    result, monthView, filters: emptyFilters, sort: 'latest', actions: { savedIds: new Set() },
  }))
  assert.match(selectedArticles, /2026년 11월 기사 <span>562<\/span> <small[^>]*>\(동일 보도 포함\)<\/small>/)
})
