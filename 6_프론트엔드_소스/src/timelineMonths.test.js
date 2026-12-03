import assert from 'node:assert/strict'
import test from 'node:test'
import { revealTimelineMonth, timelineMonthRows } from './timelineMonths.js'

test('연속으로 비어 있는 달은 한 줄로 묶고 사건이 있는 달은 유지한다', () => {
  const february = { month: '2026-02', event_count: 1 }
  const may = { month: '2026-05', event_count: 2 }
  const july = { month: '2026-07', event_count: 1 }
  const september = { month: '2026-09', event_count: 1 }
  assert.deepEqual(timelineMonthRows([
    february,
    { month: '2026-03', event_count: 0 },
    { month: '2026-04', event_count: 0 },
    may,
    { month: '2026-06', event_count: 0 },
    july,
    september,
    { month: '2026-10', event_count: 0 },
    { month: '2026-11', event_count: 0 },
  ]), [
    { start: 2, end: 2, month: february },
    { start: 3, end: 4 },
    { start: 5, end: 5, month: may },
    { start: 6, end: 6 },
    { start: 7, end: 7, month: july },
    { start: 8, end: 8 },
    { start: 9, end: 9, month: september },
    { start: 10, end: 11 },
  ])
})

test('사건이 0개인 급증 월도 펼칠 수 있는 별도 행으로 유지한다', () => {
  const april = { month: '2026-04', event_count: 0, article_count: 11, article_spike: true }
  assert.deepEqual(timelineMonthRows([
    { month: '2026-01', event_count: 0, article_count: 2 },
    { month: '2026-03', event_count: 0, article_count: 0 },
    april,
    { month: '2026-05', event_count: 0, article_count: 0 },
  ]), [
    { start: 1, end: 3, hasArticles: true },
    { start: 4, end: 4, month: april },
    { start: 5, end: 5 },
  ])
})

test('급증 항목에서 이동하면 연도와 월을 먼저 열고 월로 초점과 스크롤을 옮긴다', () => {
  const year = { open: false }
  const interactions = []
  const row = {
    open: false,
    parentElement: { closest: () => year },
    querySelector: () => ({ focus: options => interactions.push(['focus', options]) }),
    scrollIntoView: options => {
      assert.equal(year.open && row.open, true)
      interactions.push(['scroll', options])
    },
  }
  revealTimelineMonth(row)
  assert.deepEqual(interactions, [['focus', { preventScroll: true }], ['scroll', { block: 'start' }]])
})
