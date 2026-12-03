import { articleUrl } from './search.js'

const fontUrl = new URL('./assets/fonts/PretendardVariable.woff2', import.meta.url).href
const printStyles = `
  @font-face { font-family: Pretendard; src: url("${fontUrl}") format("woff2"); font-weight: 45 920; }
  @page { size: A4; margin: 14mm; }
  body { margin: 0; color: #222; font: 10pt/1.5 Pretendard, "Malgun Gothic", "Apple SD Gothic Neo", sans-serif; }
  @media screen { body { padding: 24px; } }
  header { margin-bottom: 12pt; break-after: avoid; overflow-wrap: anywhere; }
  h1 { margin: 0 0 6pt; font-size: 17pt; }
  p { margin: 2pt 0; }
  table { width: 100%; table-layout: fixed; border-collapse: collapse; }
  thead { display: table-header-group; }
  tr { break-inside: avoid; }
  th, td { padding: 5pt; border: 1px solid #bbb; text-align: left; vertical-align: top; overflow-wrap: anywhere; }
  .article-print th:nth-child(1) { width: 7%; }
  .article-print th:nth-child(2) { width: 38%; }
  .article-print th:nth-child(3), .article-print th:nth-child(4) { width: 14%; }
  .article-print td:last-child { font-size: 9pt; }
  .report-print h3 { break-after: avoid; }
  .report-print .report-spikes h4 { margin: 0; break-after: avoid; }
  .report-print .report-spikes ul { padding: 0; margin: 2pt 0 6pt; list-style: none; }
  .report-print .report-spikes li { margin: 0 0 4pt; }
  .report-print .report-monthly th:nth-child(1) { width: 13%; }
  .report-print .report-monthly th:nth-child(2) { width: 14%; }
  .report-print .report-representative-meta { color: #666; font-size: 8pt; white-space: nowrap; }
  .report-print .report-prose { overflow-wrap: anywhere; orphans: 2; widows: 2; }
  .report-print .report-prose sup { margin-left: 1pt; }
  .report-print li { break-inside: avoid; overflow-wrap: anywhere; }
  a { color: #0645ad; text-decoration: underline; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
`

function append(parent, tag, text) {
  const node = parent.ownerDocument.createElement(tag)
  node.textContent = text
  parent.append(node)
  return node
}

function renderArticleTable(doc, articles) {
  const table = append(doc.body, 'table', '')
  table.className = 'article-print'
  const columns = table.createTHead().insertRow()
  for (const title of ['번호', '제목', '언론사', '발행일', '원문 URL']) append(columns, 'th', title).scope = 'col'

  const body = table.createTBody()
  articles.forEach((article, index) => {
    const row = body.insertRow()
    row.insertCell().textContent = String(index + 1)
    const title = row.insertCell()
    const url = articleUrl(article.url)
    if (url) {
      const link = append(title, 'a', article.title)
      link.href = url
      link.target = '_blank'
      link.rel = 'noopener noreferrer'
    } else {
      title.textContent = article.title
    }
    row.insertCell().textContent = article.publisher || '—'
    row.insertCell().textContent = article.published_date || '—'
    row.insertCell().textContent = url || article.url || '—'
  })
}

async function printDocument({ name, heading, details, count }, renderContent, report = false) {
  const popup = window.open('about:blank', '_blank')
  if (!popup) return false
  popup.opener = null
  const doc = popup.document
  const now = new Date()
  const date = [now.getFullYear(), now.getMonth() + 1, now.getDate()]
    .map(part => String(part).padStart(2, '0')).join('')
  const label = name.replace(/[<>:"/\\|?*\u0000-\u001f]+/g, ' ')
    .trim().replace(/\s+/g, '_').slice(0, 80) || '기사'
  doc.documentElement.lang = 'ko'
  doc.title = `DNA_${label}_${date}`
  append(doc.head, 'style', printStyles)
  let container = doc.body
  if (report) {
    append(doc.head, 'style', `
      @page { size: A4; margin: 0; }
      @media print { body { padding: 0 15mm; } }
      .report-page > thead { display: table-header-group; }
      .report-page > tfoot { display: table-footer-group; }
      .report-page > tbody > tr { break-inside: auto; }
      .report-page > thead > tr > td, .report-page > tbody > tr > td,
      .report-page > tfoot > tr > td { padding: 0; border: 0; }
      .report-page-spacer { height: 15mm; }
    `)
    const page = append(doc.body, 'table', '')
    page.className = 'report-page'
    append(page.createTHead().insertRow().insertCell(), 'div', '').className = 'report-page-spacer'
    append(page.createTFoot().insertRow().insertCell(), 'div', '').className = 'report-page-spacer'
    container = page.createTBody().insertRow().insertCell()
  }
  const header = append(container, 'header', '')
  append(header, 'h1', heading)
  for (const detail of details.filter(Boolean)) append(header, 'p', detail)
  const generatedAt = `생성 시각 · ${now.toLocaleString('ko-KR')}`
  append(header, 'p', count === undefined ? generatedAt : `${generatedAt} / 기사 ${count.toLocaleString('ko-KR')}건`)
  renderContent(doc, container)
  await doc.fonts.load('10pt Pretendard').catch(() => {})
  if (!popup.closed) popup.print()
  return true
}

export function printArticles(articles, options) {
  return printDocument({ ...options, count: articles.length }, doc => renderArticleTable(doc, articles))
}

export function printReport(content, options) {
  return printDocument(options, (doc, container) => {
    const report = doc.importNode(content, true)
    report.classList.add('report-print')
    container.append(report)
  }, true)
}
