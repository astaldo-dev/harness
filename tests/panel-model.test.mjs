// The model of the panel (script#model of apps/panel/index.html): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'

const html = readFileSync(new URL('../apps/panel/index.html', import.meta.url), 'utf8')
const source = html.match(/<script id="model">([\s\S]*?)<\/script>/)[1]
const model = vm.createContext({})
vm.runInContext(`${source}\nthis.api = { actionsOf, boardOf, removalOf, removalText }`, model)
const plain = (value) => JSON.parse(JSON.stringify(value))
const actionsOf = (task) => plain(model.api.actionsOf(task)).map((a) => a.label)
const boardOf = (state) => plain(model.api.boardOf(state))

test('a task offers nothing to press: workers and reviewers start by themselves', () => {
  assert.deepEqual(actionsOf({ phase: 'working', roles: { worker: { state: 'working', background: true } } }), [])
})

test('the open tasks go into their columns, a question for the owner first', () => {
  const board = boardOf({ tasks: [
    { id: 'a', phase: 'working' }, { id: 'b', phase: 'working', needs_owner: true }, { id: 'c', phase: 'spec' },
    { id: 'd', phase: 'done' },
  ] })
  assert.deepEqual(board.columns.map((c) => [c.phase, c.tasks.map((t) => t.id)]), [['spec', ['c']], ['working', ['b', 'a']], ['review', []]])
  assert.deepEqual(board.done.map((t) => t.id), ['d'])
  assert.equal(board.open, 3)
})

test('removing a lead says how many tasks it has and how many are not done', () => {
  const state = { leads: [{ id: 'l1', name: 'Billing' }, { id: 'l2', name: 'Search' }], tasks: [
    { id: 'a', lead: 'l1', phase: 'working' }, { id: 'b', lead: 'l1', phase: 'done' }, { id: 'c', lead: 'l2', phase: 'spec' },
  ] }
  const removal = plain(model.api.removalOf(state, 'l1'))
  assert.deepEqual(removal, { id: 'l1', name: 'Billing', tasks: 2, open: 1 })
  assert.equal(model.api.removalText(removal), '2 tasks, 1 not done')
  assert.equal(model.api.removalText(model.api.removalOf({ leads: state.leads, tasks: [] }, 'l2')), 'no tasks')
  assert.equal(model.api.removalOf(state, 'gone'), null)
})
