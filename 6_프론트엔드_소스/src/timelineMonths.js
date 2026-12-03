export function timelineMonthRows(months) {
  const rows = []
  for (const month of months) {
    const number = Number(month.month.slice(5))
    const previous = rows.at(-1)
    const start = previous ? previous.end + 1 : number
    const end = month.event_count > 0 ? number - 1 : number
    if (start <= end) {
      if (previous && !previous.month) previous.end = end
      else rows.push({ start, end })
    }
    if (month.event_count > 0) rows.push({ start: number, end: number, month })
  }
  return rows
}
