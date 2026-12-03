// The model of the panel (script#model of apps/panel/index.html): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'

const html = readFileSync(new URL('../apps/panel/index.html', import.meta.url), 'utf8')
const source = html.match(/<script id="model">([\s\S]*?)<\/script>/)[1]
const model = vm.createContext({})
vm.runInContext(`${source}\nthis.api = { actionsOf, boardOf }`, model)
const plain = (value) => JSON.parse(JSON.stringify(value))
const actionsOf = (task) => plain(model.api.actionsOf(task)).map((a) => a.label)
const boardOf = (state) => plain(model.api.boardOf(state))

test('a task offers to start the role of its phase, or to show its terminal while it runs', () => {
  assert.deepEqual(actionsOf({ phase: 'spec', roles: {} }), ['Start worker'])
  assert.deepEqual(actionsOf({ phase: 'working', roles: { worker: { state: 'working', terminal: 't1' } } }), ['Show worker'])
  assert.deepEqual(actionsOf({ phase: 'working', roles: { worker: { state: 'ended', terminal: null } } }), ['Start worker again'])
  assert.deepEqual(actionsOf({ phase: 'review', roles: { worker: { state: 'idle', terminal: 't1' } } }), ['Start reviewer', 'Show worker'])
  assert.deepEqual(actionsOf({ phase: 'done', roles: {} }), [])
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
