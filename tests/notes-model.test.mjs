// The model of Notes (script#model of apps/notes/index.html): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'

const html = readFileSync(new URL('../apps/notes/index.html', import.meta.url), 'utf8')
const source = html.match(/<script id="model">([\s\S]*?)<\/script>/)[1]
const model = vm.createContext({})
vm.runInContext(`${source}\nthis.api = { visibleNotes, countText, statusOf, leadOptions, checkDraft, keyAction }`, model)
const plain = (value) => JSON.parse(JSON.stringify(value))
const api = model.api

const state = { notes: [
  { id: 'a', created: 1, state: 'draft' },
  { id: 'b', created: 3, state: 'resolved', lead: 'l1', lead_name: 'Billing' },
  { id: 'c', created: 2, state: 'waiting', lead: 'l2', lead_name: 'Search' },
], leads: [{ id: 'l1', name: 'Billing', running: true }, { id: 'l2', name: 'Search', running: false }] }

test('the board shows the newest note first and the resolved ones only when asked for', () => {
  assert.deepEqual(plain(api.visibleNotes(state, false)).map((n) => n.id), ['c', 'a'])
  assert.deepEqual(plain(api.visibleNotes(state, true)).map((n) => n.id), ['b', 'c', 'a'])
  assert.equal(api.countText(state), '2 open · 1 resolved')
  assert.deepEqual(plain(api.visibleNotes(null, true)), [])
})

test('the tag of a note says its state and its lead', () => {
  const label = (note) => plain(api.statusOf(note)).label
  assert.equal(label({ state: 'draft' }), 'Draft')
  assert.equal(label({ state: 'waiting', lead: 'l1', lead_name: 'Billing' }), 'Waiting for Billing')
  assert.equal(label({ state: 'delivered', lead: 'l1', lead_name: 'Billing' }), 'With Billing')
  assert.equal(label({ state: 'resolved', lead: 'l1', lead_name: null }), 'Resolved by l1')
})

test('a note goes to one of the leads, which says whether it runs; the one it went to is chosen', () => {
  const first = plain(api.leadOptions(state, { state: 'draft', lead: null }))
  assert.deepEqual(first.options.map((o) => o.label), ['Billing · running', 'Search · not running'])
  assert.equal(first.chosen, 'l1')
  assert.equal(plain(api.leadOptions(state, { lead: 'l2' })).chosen, 'l2')
  assert.deepEqual(plain(api.leadOptions({ leads: [] }, {})), { options: [], chosen: null })
})

test('a note has a title and a body that is not too long', () => {
  assert.equal(api.checkDraft('Idea', ''), null)
  assert.match(api.checkDraft('  ', 'x'), /title/)
  assert.match(api.checkDraft('x'.repeat(201), ''), /200/)
  assert.match(api.checkDraft('Idea', 'x'.repeat(20001)), /20000/)
})

test('Ctrl or Cmd with Enter saves, Escape cancels', () => {
  assert.equal(api.keyAction({ key: 'Enter', ctrlKey: true }), 'save')
  assert.equal(api.keyAction({ key: 'Enter', metaKey: true }), 'save')
  assert.equal(api.keyAction({ key: 'Enter' }), null)
  assert.equal(api.keyAction({ key: 'Escape' }), 'cancel')
})
