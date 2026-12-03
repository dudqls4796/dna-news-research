import assert from 'node:assert/strict'
import test from 'node:test'
import { timelineMonthRows } from './timelineMonths.js'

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
