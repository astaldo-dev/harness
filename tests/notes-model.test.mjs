// The model of Notes (script#model of apps/notes/index.html): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'

const html = readFileSync(new URL('../apps/notes/index.html', import.meta.url), 'utf8')
const source = html.match(/<script id="model">([\s\S]*?)<\/script>/)[1]
const model = vm.createContext({})
vm.runInContext(`${source}\nthis.api = { visibleNotes, countText, statusOf, leadOptions, moveChoice, checkDraft, keyAction }`, model)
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
  assert.equal(label({ state: 'waiting', lead: 'l1', lead_name: 'Billing' }), 'Waiting for Billing lead')
  assert.equal(label({ state: 'delivered', lead: 'l1', lead_name: 'Billing' }), 'With Billing lead')
  assert.equal(label({ state: 'resolved', lead: 'l1', lead_name: null }), 'Resolved by l1 lead')
  // A name that says it already is not said twice; a lead that is gone has no name.
  assert.equal(label({ state: 'delivered', lead: 'l1', lead_name: 'API lead' }), 'With API lead')
  assert.equal(label({ state: 'delivered', lead: null, lead_name: null }), 'With a removed lead')
})

test('a note goes to one of the leads, which says whether it runs; the one it went to is chosen', () => {
  const first = plain(api.leadOptions(state, { state: 'draft', lead: null }))
  assert.deepEqual(first.options.map((o) => o.label), ['Billing · running', 'Search · not running'])
  assert.equal(first.chosen, 'l1')
  assert.equal(plain(api.leadOptions(state, { lead: 'l2' })).chosen, 'l2')
  assert.deepEqual(plain(api.leadOptions({ leads: [] }, {})), { options: [], chosen: null })
})

test('the leads of the form come from each new state: a new one shows, a gone one goes, running changes', () => {
  const later = { leads: [{ id: 'l2', name: 'Search', running: true }, { id: 'l3', name: 'Docs', running: false }] }
  const options = plain(api.leadOptions(later, { lead: null }, 'l2')).options
  assert.deepEqual(options.map((o) => o.id), ['l2', 'l3'])
  assert.deepEqual(options.map((o) => [o.name, o.running, o.status]), [['Search', true, 'running'], ['Docs', false, 'not running']])
  assert.equal(plain(api.leadOptions({ leads: [{ id: 'l4', running: false }] }, null)).options[0].name, 'l4')
})

test('the lead chosen in the form stays while it is there, even over the one the note went to', () => {
  assert.equal(plain(api.leadOptions(state, { lead: 'l1' }, 'l2')).chosen, 'l2')
  const more = { leads: [{ id: 'l0', name: 'New', running: false }, ...state.leads] }
  assert.equal(plain(api.leadOptions(more, { lead: null }, 'l2')).chosen, 'l2')
})

test('when the chosen lead is gone the first is chosen, and without any lead none', () => {
  const gone = { leads: [{ id: 'l2', name: 'Search', running: false }, { id: 'l3', name: 'Docs', running: true }] }
  assert.equal(plain(api.leadOptions(gone, { lead: 'l1' }, 'l1')).chosen, 'l2')
  assert.equal(plain(api.leadOptions(gone, { lead: 'l1' })).chosen, 'l2')
  assert.deepEqual(plain(api.leadOptions({ leads: [] }, { lead: 'l1' }, 'l1')), { options: [], chosen: null })
  assert.deepEqual(plain(api.leadOptions(null, null, null)), { options: [], chosen: null })
  // A form that had no lead to choose takes the first that comes.
  assert.equal(plain(api.leadOptions(gone, { lead: null }, null)).chosen, 'l2')
})

test('the arrows move the choice round the leads, Home and End to the ends', () => {
  const options = plain(api.leadOptions(state, null)).options.concat([{ id: 'l3' }])
  assert.equal(api.moveChoice(options, 'l1', 'ArrowDown'), 'l2')
  assert.equal(api.moveChoice(options, 'l1', 'ArrowRight'), 'l2')
  assert.equal(api.moveChoice(options, 'l3', 'ArrowDown'), 'l1')
  assert.equal(api.moveChoice(options, 'l1', 'ArrowUp'), 'l3')
  assert.equal(api.moveChoice(options, 'l2', 'ArrowLeft'), 'l1')
  assert.equal(api.moveChoice(options, 'l2', 'Home'), 'l1')
  assert.equal(api.moveChoice(options, 'l1', 'End'), 'l3')
  assert.equal(api.moveChoice(options, 'l1', 'Enter'), null)
  assert.equal(api.moveChoice([], null, 'ArrowDown'), null)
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
