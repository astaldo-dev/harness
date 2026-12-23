// The model of the panel (script#model of apps/panel/index.html): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'

const html = readFileSync(new URL('../apps/panel/index.html', import.meta.url), 'utf8')
const source = html.match(/<script id="model">([\s\S]*?)<\/script>/)[1]
const model = vm.createContext({})
vm.runInContext(`${source}\nthis.api = { actionsOf, boardOf, agentChoice, removalOf, removalText, doneAgo, doneDaysOptions, deliveryOf, iterationLabel, iterationNote, noteOf, eventsOf, eventClock, cardOpens, leadLine }`, model)
const plain = (value) => JSON.parse(JSON.stringify(value))
const actionsOf = (task) => plain(model.api.actionsOf(task)).map((a) => a.label)
const boardOf = (state) => plain(model.api.boardOf(state))

test('a task offers nothing to press: workers and reviewers start by themselves', () => {
  assert.deepEqual(actionsOf({ phase: 'working', roles: { worker: { state: 'working', background: true } } }), [])
  assert.deepEqual(actionsOf({ phase: 'delivery', approved: false, roles: { reviewer: { state: 'working' } } }), [])
  assert.deepEqual(actionsOf({ phase: 'done', approved: true }), [])
})

test('an approved task in Delivery waits for the owner: Done or Another iteration', () => {
  const task = { phase: 'delivery', approved: true, needs_owner: true }
  assert.deepEqual(plain(model.api.actionsOf(task)), [{ kind: 'task_done', label: 'Done' }, { kind: 'iterate', label: 'Another iteration' }])
  assert.deepEqual(plain(model.api.deliveryOf(task)), { label: 'Approved · waits for you', waits: true })
  assert.deepEqual(plain(model.api.deliveryOf({ phase: 'delivery', roles: { reviewer: { state: 'working' } } })), { label: 'The reviewer checks it', waits: false })
  assert.deepEqual(plain(model.api.deliveryOf({ phase: 'delivery', roles: { reviewer: { state: 'ended' } } })), { label: 'Waits for its reviewer', waits: false })
  assert.equal(model.api.deliveryOf({ phase: 'working' }), null)
})

test('a card names its iteration from the second one on', () => {
  assert.equal(model.api.iterationLabel({ iteration: 1 }), null)
  assert.equal(model.api.iterationLabel({}), null)
  assert.equal(model.api.iterationLabel({ iteration: 3 }), 'iteration 3')
})

test('a card does not show what the reviewer found', () => {
  const approved = { phase: 'delivery', approved: true, needs_owner: true }
  assert.equal(model.api.noteOf({ ...approved, note: 'Reviewed: the tests pass.\nDone, or another iteration?' }), null)
  assert.equal(model.api.noteOf({ ...approved, note: 'Reviewed. Done, or another iteration?' }), null)
  assert.equal(model.api.noteOf({ phase: 'working', note_from: 'reviewer', needs_owner: false, note: 'the CHF test fails' }), null)
})

test('a card shows every other note, a question for the owner with its flag', () => {
  const noteOf = model.api.noteOf
  assert.equal(noteOf({ phase: 'working', note_from: 'reviewer', needs_owner: true, note: 'Which currency?' }), '⚑ Which currency?')
  assert.equal(noteOf({ phase: 'working', needs_owner: true, note: 'Which currency?' }), '⚑ Which currency?')
  assert.equal(noteOf({ phase: 'delivery', approved: true, needs_owner: true, note: 'Merge it now?' }), '⚑ Merge it now?')
  assert.equal(noteOf({ phase: 'working', note_from: 'owner', needs_owner: false, note: 'Log the retries' }), 'Log the retries')
  assert.equal(noteOf({ phase: 'delivery', note_from: 'reviewer', approved: false, note: 'The CHF test passes' }), 'The CHF test passes')
  assert.equal(noteOf({ phase: 'delivery', note_from: 'reviewer', approved: false, needs_owner: true, note: 'The work goes in circles.' }), '⚑ The work goes in circles.')
  assert.equal(noteOf({ phase: 'working', note: null }), null)
  assert.equal(noteOf(null), null)
})

test('another iteration needs what to do, at most 2000 characters', () => {
  assert.deepEqual(plain(model.api.iterationNote('  log the retries ')), { ok: true, note: 'log the retries' })
  assert.equal(model.api.iterationNote('   ').ok, false)
  assert.equal(model.api.iterationNote(null).ok, false)
  assert.equal(model.api.iterationNote('x'.repeat(2001)).ok, false)
  assert.equal(model.api.iterationNote('x'.repeat(2000)).ok, true)
})

test('the open tasks go into their columns, a question for the owner first', () => {
  const board = boardOf({ tasks: [
    { id: 'a', phase: 'working' }, { id: 'b', phase: 'working', needs_owner: true }, { id: 'c', phase: 'spec' },
    { id: 'd', phase: 'done' },
  ] })
  assert.deepEqual(board.columns.map((c) => [c.phase, c.tasks.map((t) => t.id)]), [['spec', ['c']], ['working', ['b', 'a']], ['delivery', []], ['done', ['d']]])
  assert.equal(board.columns[2].title, 'Delivery')
  assert.equal(board.done, 1)
  assert.equal(board.open, 3)
})

test('Done is the fourth column, the latest done first', () => {
  const board = boardOf({ tasks: [
    { id: 'early', phase: 'done', done_at: 1000 }, { id: 'late', phase: 'done', done_at: 5000 },
    { id: 'unknown', phase: 'done', done_at: null }, { id: 'open', phase: 'delivery' },
  ] })
  const done = board.columns[3]
  assert.deepEqual([done.phase, done.title], ['done', 'Done'])
  assert.deepEqual(done.tasks.map((t) => t.id), ['late', 'early', 'unknown'])
  assert.deepEqual([board.open, board.done], [1, 3])
})

test('a done task says how long ago it was done', () => {
  const now = 1_000_000_000_000
  const ago = model.api.doneAgo
  assert.equal(ago(now - 20 * 1000, now), 'done just now')
  assert.equal(ago(now - 12 * 60 * 1000, now), 'done 12 min ago')
  assert.equal(ago(now - 5 * 3600 * 1000, now), 'done 5 h ago')
  assert.equal(ago(now - 3 * 86400 * 1000 - 1000, now), 'done 3 d ago')
  assert.equal(ago(now + 5000, now), 'done just now')
  assert.equal(ago(null, now), 'done')
})

test('the window of done tasks offers 1, 7, 30, 90 days and all, and a value set elsewhere', () => {
  const options = (saved) => plain(model.api.doneDaysOptions(saved))
  assert.deepEqual(options(30), [
    { value: '1', label: '1 day' }, { value: '7', label: '7 days' }, { value: '30', label: '30 days' },
    { value: '90', label: '90 days' }, { value: 'all', label: 'All' },
  ])
  assert.deepEqual(options(null).map((o) => o.value), ['1', '7', '30', '90', 'all'])
  assert.deepEqual(options(14).map((o) => o.label), ['1 day', '7 days', '14 days', '30 days', '90 days', 'All'])
  assert.deepEqual(options(365).map((o) => o.value), ['1', '7', '30', '90', '365', 'all'])
})

test('removing a lead says how many tasks it has and how many are not done', () => {
  const state = { leads: [{ id: 'l1', name: 'Billing', tasks: 2, open: 1 }, { id: 'l2', name: 'Search', tasks: 0, open: 0 }],
    tasks: [{ id: 'a', lead: 'l1', phase: 'working' }, { id: 'b', lead: 'l1', phase: 'done' }] }
  const removal = plain(model.api.removalOf(state, 'l1'))
  assert.deepEqual(removal, { id: 'l1', name: 'Billing', tasks: 2, open: 1 })
  assert.equal(model.api.removalText(removal), '2 tasks, 1 not done')
  assert.equal(model.api.removalText(model.api.removalOf(state, 'l2')), 'no tasks')
  assert.equal(model.api.removalOf(state, 'gone'), null)
})

test('removing a lead counts its done tasks outside the window too', () => {
  // The lead's only task was done long ago: the board does not show it, but removing the lead with its tasks deletes it.
  const state = { leads: [{ id: 'l1', name: 'Billing', tasks: 1, open: 0 }], tasks: [] }
  const removal = plain(model.api.removalOf(state, 'l1'))
  assert.deepEqual(removal, { id: 'l1', name: 'Billing', tasks: 1, open: 0 })
  assert.equal(model.api.removalText(removal), '1 task, 0 not done')
})

test('the owner chooses the agent of a new lead only among more than one', () => {
  const choice = (agents) => plain(model.api.agentChoice({ agents }))
  assert.deepEqual(choice(undefined), { choose: false, agents: [] })
  assert.deepEqual(choice([{ id: 'codex', title: 'Codex CLI' }]), { choose: false, agents: [{ id: 'codex', title: 'Codex CLI' }] })
  assert.deepEqual(choice([{ id: 'claude', title: 'Claude Code' }, { id: 'codex' }, { title: 'no id' }]),
    { choose: true, agents: [{ id: 'claude', title: 'Claude Code' }, { id: 'codex', title: 'codex' }] })
})

test('the events come the latest first, each with its level, and what is no event is left out', () => {
  const state = { events: [
    { at: 2000, level: 'error', text: 'Open task: no task task-9' },
    { at: 1000, level: 'weird', text: 'Retry went to Working.', detail: '' },
    { at: 500, level: 'info', text: '' },
    { level: 'info', text: 'no time' },
    null,
  ] }
  assert.deepEqual(plain(model.api.eventsOf(state)), [
    { at: 2000, level: 'error', text: 'Open task: no task task-9', detail: null },
    { at: 1000, level: '', text: 'Retry went to Working.', detail: null },
  ])
  assert.deepEqual(plain(model.api.eventsOf({})), [])
  assert.equal(model.api.eventClock(new Date(2026, 11, 20, 9, 5).getTime()), '09:05')
})

test('a card shows the layout of its lead, and says when it has none', () => {
  assert.deepEqual(plain(model.api.cardOpens({ lead: 'lead-1', lead_name: 'Billing' })), { hint: 'Billing ↗', title: 'Show the layout of Billing' })
  assert.deepEqual(plain(model.api.cardOpens({ lead: 'lead-1' })), { hint: 'lead-1 ↗', title: 'Show the layout of lead-1' })
  assert.equal(model.api.cardOpens({ lead: null }).hint, 'no lead')
})

test('a lead in the menu of leads says its folder and how many tasks it has', () => {
  assert.equal(model.api.leadLine({ dir: '~/code/billing', tasks: 3 }), '~/code/billing · 3 tasks')
  assert.equal(model.api.leadLine({ dir: '~/code/site', tasks: 0 }), '~/code/site · no tasks')
  assert.equal(model.api.leadLine({ tasks: 1 }), '1 task')
})
