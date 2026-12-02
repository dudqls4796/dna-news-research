import React, { useEffect, useRef, useState } from 'react'
import { printReport } from './articlePrint.js'
import { articleUrl, queryString, readApi } from './search.js'

const defaultOutline = ['개요', '월별 보도 추이', '주요 사건 타임라인', '쟁점', '후속 취재 아이디어']
const outlineLimit = 12
const reportTitle = '트렌드 분석 보고서'
const secondary = 'button outline rounded-lg px-4 py-2 text-sm font-bold disabled:opacity-40'
const primary = 'button dark rounded-lg px-4 py-2 text-sm font-bold disabled:opacity-40'
const emptyMessage = 'text-sm text-[#666]'
const sentenceMessages = {
  configuration_required: 'OpenAI 설정 후 작성합니다.',
  failed: 'OpenAI 설정 후 작성합니다.',
}
const countFormat = new Intl.NumberFormat('ko-KR')

function Source({ article, showMeta = true }) {
  const link = articleUrl(article.url)
  const meta = [article.publisher, article.published_date].filter(Boolean).join(' · ')
  return <>
    {link ? <a href={link} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2">{article.title}</a> : article.title}
    {showMeta && meta && <span className="text-[#666]"> ({meta})</span>}
  </>
}

function MonthlyCounts({ months, basis, representativeBasis }) {
  if (!months.length) return <p className={emptyMessage}>표시할 월별 기사 수가 없습니다.</p>
  return <>
    {basis === 'related' && <p className={emptyMessage}>연관 결과 기준</p>}
    <p className={emptyMessage}>{representativeBasis}</p>
    <table className="report-monthly mt-2 w-full border-collapse text-left text-sm">
      <thead><tr className="border-b border-[#ccc]">
        <th scope="col" className="py-2 pr-3 whitespace-nowrap">월</th>
        <th scope="col" className="pr-3 whitespace-nowrap">기사 수</th>
        <th scope="col" className="w-full">대표 기사</th>
      </tr></thead>
      <tbody>{months.map(({ month, count, representative }) => <tr key={month} className="border-b border-[#eee] align-top">
        <th scope="row" className="py-2 pr-3 font-normal whitespace-nowrap">{month}</th>
        <td className="py-2 pr-3">{countFormat.format(count)}</td>
        <td className="py-2 [overflow-wrap:anywhere]">{representative ? <>
          <Source article={representative.article} showMeta={false} />{' '}
          <span className="report-representative-meta whitespace-nowrap text-xs text-[#666]">언론사 {countFormat.format(representative.publisher_count)}곳 · {countFormat.format(representative.article_count)}건</span>
        </> : '—'}</td>
      </tr>)}</tbody>
    </table>
  </>
}

function Citations({ numbers, footnotes }) {
  return numbers.map(number => {
    const article = footnotes[number - 1]
    const link = articleUrl(article.url)
    const marker = `[${number}]`
    return <sup key={number} className="ml-0.5">{link
      ? <a href={link} target="_blank" rel="noopener noreferrer" aria-label={`${marker} ${article.title}`} className="underline">{marker}</a>
      : marker}</sup>
  })
}

function ReportSection({ section, status, footnotes }) {
  if (section.type === 'monthly') return <MonthlyCounts months={section.months} basis={section.basis} representativeBasis={section.representative_basis} />
  if (!section.sentences.length) {
    const message = section.type === 'timeline' ? '표시할 주요 사건이 없습니다.'
      : sentenceMessages[status] || '근거가 확인된 문장이 없습니다.'
    return <p className={emptyMessage}>{message}</p>
  }
  if (section.type === 'timeline') return section.sentences.map(({ month, text, citations }, index) => {
    const [year, number] = (month || '').split('-')
    const label = month ? `${year}년 ${Number(number)}월` : ''
    const body = text.startsWith(label) ? text.slice(label.length) : ` ${text}`
    return <p key={month || index} className="report-prose report-timeline-row text-sm leading-relaxed">
      {label && <strong className="report-timeline-month whitespace-nowrap font-bold">{label}</strong>}{body}
      <Citations numbers={citations} footnotes={footnotes} />
    </p>
  })
  return <p className="report-prose text-sm leading-relaxed">{section.sentences.map((sentence, index) =>
    <React.Fragment key={index}>{index > 0 && ' '}{sentence.text}
      <Citations numbers={sentence.citations} footnotes={footnotes} />
    </React.Fragment>,
  )}</p>
}

export default function TrendReport({ criteria, queryLabel, authorization, onAuthRequired }) {
  const [open, setOpen] = useState(false)
  const [outline, setOutline] = useState(() => defaultOutline.map(title => ({ title, enabled: true })))
  const [customTitle, setCustomTitle] = useState('')
  const [busy, setBusy] = useState(false)
  const [report, setReport] = useState(null)
  const [error, setError] = useState('')
  const [printNote, setPrintNote] = useState('')
  const request = useRef(null)
  const preview = useRef(null)
  const selected = outline.filter(item => item.enabled).map(item => item.title)
  const newTitle = customTitle.trim()
  const duplicate = Boolean(newTitle && outline.some(item => item.title === newTitle))
  const details = [queryLabel, [criteria.date_from, criteria.date_to].filter(Boolean).join(' ~ '),
    criteria.publisher === '__others__' ? '기타 언론사' : criteria.publisher].filter(Boolean)

  useEffect(() => () => request.current?.abort(), [])

  function addItem(event) {
    event.preventDefault()
    if (!newTitle || duplicate || outline.length >= outlineLimit || busy) return
    setOutline(items => [...items, { title: newTitle, enabled: true }])
    setCustomTitle('')
  }

  async function generate() {
    if (!selected.length || request.current) return
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    setReport(null)
    setPrintNote('')
    try {
      const cleanedCriteria = Object.fromEntries(new URLSearchParams(queryString(criteria)))
      const data = await readApi('report', authorization, controller.signal, { criteria: cleanedCriteria, outline: selected })
      if (!controller.signal.aborted) setReport(data)
    } catch (failure) {
      if (controller.signal.aborted) return
      if (failure.status === 401) onAuthRequired(failure)
      else setError(failure.message)
    } finally {
      request.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  async function savePdf() {
    try {
      const opened = await printReport(preview.current, { name: reportTitle, heading: reportTitle, details })
      setPrintNote(opened ? '인쇄 창의 대상에서 ‘PDF로 저장’을 선택하세요.' : '팝업을 허용하고 PDF 저장을 다시 시도하세요.')
    } catch {
      setPrintNote('PDF 인쇄 창을 열지 못했습니다.')
    }
  }

  return <section className="mt-6 rounded-xl border border-[#e5e5e5] bg-white p-4 sm:p-6" aria-label={reportTitle}>
    <button type="button" className={secondary} aria-expanded={open} aria-controls="report-editor" onClick={() => setOpen(value => !value)}>
      보고서 만들기
    </button>
    <div id="report-editor" hidden={!open} className="mt-4">
      <fieldset disabled={busy}>
        <legend className="font-bold">보고서 목차</legend>
        <ul className="mt-3 space-y-2">
          {outline.map(({ title, enabled }) => <li key={title} className="flex items-center gap-3 text-sm">
            <label className="flex items-center gap-2"><input type="checkbox" checked={enabled} onChange={event => {
              const checked = event.target.checked
              setOutline(items => items.map(item => item.title === title ? { ...item, enabled: checked } : item))
            }} />{title}</label>
            {!defaultOutline.includes(title) && <button type="button" className="text-[#666] underline"
              aria-label={`${title} 삭제`} onClick={() => setOutline(items => items.filter(item => item.title !== title))}>삭제</button>}
          </li>)}
        </ul>
        <form onSubmit={addItem} className="mt-4 flex flex-wrap items-end gap-2">
          <label className="text-sm font-semibold">새 항목 이름
            <input className="mt-1 block w-full rounded-md border border-[#ddd] px-3 py-2 font-normal" value={customTitle}
              maxLength={80} onChange={event => setCustomTitle(event.target.value)} />
          </label>
          <button type="submit" className={secondary} disabled={!newTitle || duplicate || outline.length >= outlineLimit}>추가</button>
        </form>
        {duplicate && <p className={`mt-2 ${emptyMessage}`}>목차에 같은 이름의 항목이 있습니다.</p>}
        {outline.length >= outlineLimit && <p className={`mt-2 ${emptyMessage}`}>목차는 최대 {outlineLimit}개입니다.</p>}
      </fieldset>
      <button type="button" className={`mt-4 ${primary}`} onClick={generate} disabled={busy || !selected.length}>생성</button>
      {busy && <p role="status" className={`mt-2 ${emptyMessage}`}>보고서를 생성하고 있습니다.</p>}
      {error && <p role="alert" className="mt-2 text-sm text-[#b3261e]">{error}</p>}
      {report && <div className="mt-6 border-t border-[#e5e5e5] pt-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2 className="text-xl font-bold">{reportTitle}</h2>
          <button type="button" className={secondary} onClick={savePdf}>PDF 저장</button>
        </div>
        {details.length > 0 && <p className={`mt-1 ${emptyMessage}`}>{details.join(' · ')}</p>}
        {printNote && <p role="status" className={`mt-2 ${emptyMessage}`}>{printNote}</p>}
        <div ref={preview} className="mt-4 space-y-4">
          <p className={emptyMessage}>{report.coverage_note}</p>
          {report.notice && <p className={emptyMessage}>{report.notice}</p>}
          {report.sections.map(section => <section key={section.title} className="space-y-2">
            <h3 className="font-bold">{section.title}</h3>
            <ReportSection section={section} status={report.generation_status} footnotes={report.footnotes} />
          </section>)}
          {report.footnotes.length > 0 && <section className="space-y-2">
            <h3 className="font-bold">근거 기사</h3>
            <ol role="list" className="report-footnotes space-y-1 text-sm">
              {report.footnotes.map(article => <li key={article.number}>[{article.number}] <Source article={article} /></li>)}
            </ol>
          </section>}
        </div>
      </div>}
    </div>
  </section>
}
