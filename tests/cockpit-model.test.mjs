// The model of the agents graph (script#model of apps/cockpit/index.html): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'

const html = readFileSync(new URL('../apps/cockpit/index.html', import.meta.url), 'utf8')
const source = html.match(/<script id="model">([\s\S]*?)<\/script>/)[1]
const model = vm.createContext({})
vm.runInContext(`${source}\nthis.api = { harnessGraph, blockLayout, nodeLines, nodeBox }`, model)
const { harnessGraph: graphOf, blockLayout, nodeLines, nodeBox } = model.api
// Values of the vm context have its prototypes: through JSON they compare as plain values here.
const plain = (value) => JSON.parse(JSON.stringify(value))
const harnessGraph = (state) => plain(graphOf(state))
const measure = (text) => text.length * 7

const session = (id, role, state, agents = [], more = {}) => ({ id, role, state, waiting: null, terminal: `t-${id}`, cwd: `/w/${id}`, agents, ...more })
const task = (id, phase, sessions = [], more = {}) => ({ id, title: `Title of ${id}`, phase, note: null, needs_owner: false, sessions, ...more })
const lead = { id: 'lead-1', name: 'Billing', dir: '/w' }

test("the lead's lane shows its running agents, the ended ones as +N finished", () => {
  const graph = harnessGraph({ lead, session: session('L', 'lead', 'working', [
    { id: 's1', kind: 'subagent', label: 'find', parent: 'L', state: 'running' },
    { id: 's2', kind: 'subagent', label: 'old', parent: 'L', state: 'ended' },
    { id: 'c1', kind: 'subagent', label: 'child', parent: 's1', state: 'running' },
    { id: 'run:r', kind: 'workflow', label: 'check', parent: 'L', state: 'running' },
    { id: 'w1', kind: 'subagent', label: 'checker', parent: 'run:r', state: 'ended' },
  ]), tasks: [] })
  const [block] = graph.blocks
  assert.equal(block.kind, 'lead')
  assert.deepEqual(block.nodes.map((n) => [n.kind, n.shape, n.label]), [
    ['session', 'session', 'Billing'], ['subagent', 'subagent', 'find'], ['subagent', 'detail', 'child'],
    ['workflow', 'workflow', 'check'], ['subagent', 'arc', 'checker'], ['group', 'group', '+1 finished'],
  ])
  assert.equal(graph.live, true)
  assert.deepEqual(graph.totals, { tasks: 0, done: 0, sessions: 1, running: 2 })
})

test('every open task is a box with the sessions of its roles inside it and their running subagents', () => {
  const graph = harnessGraph({ lead, session: null, tasks: [
    task('retry', 'working', [session('W', 'worker', 'working', [
      { id: 'a', kind: 'subagent', label: 'tests', parent: 'W', state: 'running' },
      { id: 'b', kind: 'subagent', label: 'old', parent: 'W', state: 'ended' },
    ])]),
    task('audit', 'spec'),
  ] })
  assert.deepEqual(graph.blocks.map((b) => b.id), ['task:retry', 'task:audit'])
  const [retry, audit] = graph.blocks
  assert.deepEqual(retry.nodes.map((n) => [n.kind, n.label, n.state]), [
    ['task', 'Title of retry', 'running'], ['session', 'Title of retry', 'running'], ['subagent', 'tests', 'running'],
  ])
  assert.equal(retry.nodes[1].role, 'worker')
  assert.equal(retry.nodes[1].inTask, true, 'the worker is inside the box of its task')
  assert.equal(retry.nodes[1].finished, 1)
  assert.deepEqual(retry.edges.map((e) => [e.from, e.to]), [['s:W', 'a:W:a']], 'no edge from the box to what is inside it')
  assert.deepEqual(audit.nodes.map((n) => [n.kind, n.stateLabel, n.state]), [['task', 'spec', 'idle']])
  assert.deepEqual(plain(nodeLines(graphOf({ lead, session: null, tasks: [task('retry', 'working', [session('W', 'worker', 'working')])] }).nodes[1])),
    { above: [{ text: 'worker', font: { size: 12, weight: 600, mono: false }, color: 'text' }], below: [{ text: 'working', font: { size: 10, weight: 400, mono: true }, color: 'tone' }], right: [] })
})

test('a question for the owner flags the task and the graph', () => {
  const graph = harnessGraph({ lead, session: null, tasks: [task('pick', 'working', [], { needs_owner: true, note: 'Which currency?' })] })
  const [node] = graph.blocks[0].nodes
  assert.equal(node.state, 'waiting')
  assert.equal(node.stateLabel, 'working · ⚑')
  assert.equal(node.note, 'Which currency?')
  assert.equal(graph.flag, true)
  assert.equal(graph.blocked, true, 'the work stands on the answer')
})

test('a task in delivery says so, its iteration, and flags the owner when it is approved: it is not blocked', () => {
  const graph = harnessGraph({ lead, session: null, tasks: [
    task('a', 'delivery', [], { iteration: 2, approved: true, needs_owner: true, note: 'Reviewed. Done, or another iteration?' }),
    task('b', 'delivery', [], { iteration: 1, approved: false }),
  ] })
  const [approved, checked] = graph.blocks.map((b) => b.nodes[0])
  assert.equal(approved.stateLabel, 'delivery · iteration 2 · approved · ⚑')
  assert.equal(approved.state, 'approved')
  assert.equal(checked.stateLabel, 'delivery')
  assert.equal(checked.state, 'idle')
  assert.equal(graph.flag, true)
  assert.equal(graph.blocked, false, 'an approved task only waits for Done')
  const rows = (state) => plain(nodeLines(graphOf({ lead, session: null, tasks: [state] }).nodes[0]).rows.map((r) => r.color))
  assert.deepEqual(rows(task('a', 'delivery', [], { approved: true, needs_owner: true, note: 'Reviewed.' })), ['text', 'tone', 'tone'], 'its note in the green of its box')
  assert.deepEqual(rows(task('q', 'working', [], { needs_owner: true, note: 'Which one?' })), ['text', 'tone', 'blocked'], 'a question in red')
})

test('a session waiting for a permission says so; an ended one is only its node', () => {
  const waiting = harnessGraph({ lead, session: null, tasks: [task('t', 'delivery', [session('R', 'reviewer', 'waiting', [], { waiting: 'Bash' })])] })
  assert.equal(waiting.blocks[0].nodes[1].stateLabel, '⚑ waiting: Bash')
  assert.equal(waiting.flag, true)
  assert.equal(waiting.blocked, true)
  assert.equal(waiting.blocks[0].nodes[1].state, 'waiting')
  const idle = harnessGraph({ lead, session: session('L', 'lead', 'idle'), tasks: [] })
  assert.equal(idle.blocks[0].nodes[0].state, 'idle', 'a lead that waits for input is not blocked')
  assert.deepEqual([idle.flag, idle.blocked], [false, false])
  const ended = harnessGraph({ lead, session: session('L', 'lead', 'ended', [{ id: 's', kind: 'subagent', parent: 'L', state: 'ended' }]), tasks: [] })
  assert.deepEqual(ended.blocks[0].nodes.map((n) => n.kind), ['session'])
  assert.equal(ended.live, false)
})

test('the layout stacks the blocks and wraps the clusters at the width', () => {
  const agents = Array.from({ length: 6 }, (_, i) => ({ id: `s${i}`, kind: 'subagent', label: `agent ${i}`, parent: 'L', state: 'running' }))
  const graph = graphOf({ lead, session: session('L', 'lead', 'working', agents), tasks: [task('t', 'working')] })
  const wide = blockLayout(graph, measure, 5000)
  const narrow = blockLayout(graph, measure, 300)
  const y = (layout, id) => layout.nodes.get(id).y
  assert.equal(new Set(agents.map((a) => y(wide, `a:L:${a.id}`))).size, 1)
  assert.ok(new Set(agents.map((a) => y(narrow, `a:L:${a.id}`))).size > 1)
  assert.ok(y(wide, 't:t') > y(wide, 's:L'))
  assert.ok(y(narrow, 't:t') > Math.max(...agents.map((a) => y(narrow, `a:L:${a.id}`))))
})

test('the head of a task is rows: its title, its phase and branch, its note', () => {
  const graph = harnessGraph({ lead, session: null, tasks: [task('pick', 'working', [], { needs_owner: true, note: 'Which currency?', branch: 'harness/pick' })] })
  const tile = graphOf({ lead, session: null, tasks: [task('pick', 'working', [], { needs_owner: true, note: 'Which currency?', branch: 'harness/pick' })] }).nodes[0]
  assert.deepEqual(plain(nodeLines(tile).rows.map((r) => r.text)), ['Title of pick', 'working · ⚑ · harness/pick', 'Which currency?'])
  const box = plain(nodeBox(tile, (text) => text.length * 6))
  assert.equal(box.l, box.r)
  assert.ok(box.l * 2 >= 140, 'a head is at least its least width')
  assert.equal(graph.nodes[0].kind, 'task')
})

test('the tasks stand side by side, each a box with its head on top and the sessions of its roles inside it', () => {
  const graph = graphOf({ lead, session: null, tasks: [
    task('a', 'delivery', [session('W', 'worker', 'ended'), session('R', 'reviewer', 'working', [{ id: 'x', kind: 'subagent', label: 'rules', parent: 'R', state: 'running' }])]),
    task('b', 'spec'), task('c', 'spec'),
  ] })
  const wide = blockLayout(graph, measure, 5000)
  const at = (layout, id) => layout.nodes.get(id)
  const top = (layout, id) => at(layout, id).y - at(layout, id).box.u
  assert.equal(new Set(['t:a', 't:b', 't:c'].map((id) => top(wide, id))).size, 1, 'one row of boxes')
  assert.ok(at(wide, 't:b').x > at(wide, 't:a').x)
  const box = at(wide, 't:a')
  for (const id of ['s:W', 's:R', 'a:R:x']) {
    const inside = at(wide, id)
    assert.ok(inside.x - inside.box.l >= box.x - box.box.l && inside.x + inside.box.r <= box.x + box.box.r, `${id} between the sides of its box`)
    assert.ok(inside.y - inside.box.u >= box.y - box.box.u && inside.y + inside.box.d <= box.y + box.box.d, `${id} between its top and bottom`)
  }
  const head = plain(nodeBox(graph.nodes[0], measure))
  assert.ok(at(wide, 's:W').y - at(wide, 's:W').box.u >= top(wide, 't:a') + head.u + head.d, 'under the head of the box')
  assert.equal(at(wide, 's:W').y, at(wide, 's:R').y, 'the roles in a row')
  assert.ok(at(wide, 's:W').x < at(wide, 's:R').x, 'the worker, then the reviewer')
  assert.deepEqual(plain(graph.edges.map((e) => [e.from, e.to, e.type])), [['s:W', 's:R', 'handover'], ['s:R', 'a:R:x', 'child']])
  assert.ok(at(wide, 't:b').box.u < box.box.u, 'a task with no session is its head only')
  const narrow = blockLayout(graph, measure, 200)
  assert.ok(at(narrow, 't:b').y > at(narrow, 't:a').y, 'the boxes wrap at the width')
})

test('a done task is its box only, after the open ones, the latest done first', () => {
  const graph = harnessGraph({ lead, session: null, tasks: [
    task('old', 'done', [], { done_at: 1000 }),
    task('new', 'done', [session('W', 'worker', 'ended')], { done_at: 9000, needs_owner: true }),
    task('open', 'spec'),
  ] })
  assert.deepEqual(graph.blocks.map((b) => b.id), ['task:open', 'task:new', 'task:old'])
  const [, fresh] = graph.blocks
  assert.deepEqual(fresh.nodes.map((n) => [n.kind, n.stateLabel, n.state, n.done, n.doneAt, n.needsOwner]), [['task', 'done', 'done', true, 9000, false]])
  assert.equal(graph.flag, false)
  assert.deepEqual(graph.totals, { tasks: 1, done: 2, sessions: 0, running: 0 })
})
