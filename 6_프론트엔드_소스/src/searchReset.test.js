import assert from 'node:assert/strict'
import test from 'node:test'
import { emptyConditions, resetSearchDraft } from './search.js'

test('상세 조건만 초기화하거나 질문과 함께 초기화한다', () => {
  const question = '삼성전자 주가'
  const filtersOnly = resetSearchDraft(question)
  const all = resetSearchDraft(question, true)
  assert.equal(filtersOnly.ask, question)
  assert.equal(all.ask, '')
  assert.deepEqual(filtersOnly.conditions, emptyConditions)
  assert.deepEqual(all.conditions, emptyConditions)
  assert.notEqual(filtersOnly.conditions, all.conditions)
})
