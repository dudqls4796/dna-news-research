export const monthLabel = month => `${month.slice(0, 4)}년 ${Number(month.slice(5))}월`

export function spikeMonthStats({ article_count, ratio }) {
  return `기사 ${article_count.toLocaleString('ko-KR')}건 · 평소 대비 ${ratio.toLocaleString('ko-KR')}배`
}

export function timelineMonthRows(months) {
  const rows = []
  for (const month of months) {
    const number = Number(month.month.slice(5))
    const previous = rows.at(-1)
    const start = previous ? previous.end + 1 : number
    const hasRow = month.event_count > 0 || month.article_spike
    const end = hasRow ? number - 1 : number
    if (start <= end) {
      if (previous && !previous.month) previous.end = end
      else rows.push({ start, end })
      if (!hasRow && month.article_count > 0) rows.at(-1).hasArticles = true
    }
    if (hasRow) rows.push({ start: number, end: number, month })
  }
  return rows
}

export function revealTimelineMonth(row) {
  if (!row) return
  const year = row.parentElement.closest('details')
  if (year) year.open = true
  row.open = true
  row.querySelector('summary')?.focus({ preventScroll: true })
  row.scrollIntoView({ block: 'start' })
}
