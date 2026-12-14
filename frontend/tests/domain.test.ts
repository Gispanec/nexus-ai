import assert from 'node:assert/strict'
import test from 'node:test'
import { actions, externalURL, nextCursors, parseObject, splitTags } from '../src/domain.ts'
import { fromGraph, insertStep, starter, toGraph, type Graph } from '../src/graph.ts'

const t = (ru: string) => ru

test('queue: respect attempt limits, owner approval and terminal states', () => {
  const allowed = (state: string, attempts = 1) => actions({ state, attempts, max_attempts: 2 })
  assert.deepEqual(allowed('failed', 2), [])
  assert.deepEqual(allowed('failed'), ['retry'])
  assert.deepEqual(allowed('running', 2), ['cancel'])
  assert.deepEqual(allowed('running'), ['pause', 'cancel'])
  assert.deepEqual(allowed('approval'), ['approve', 'cancel'])
  assert.deepEqual(allowed('done'), [])
  assert.deepEqual(allowed('cancelled'), [])
})

test('knowledge: only HTTP(S) sources without embedded credentials are links', () => {
  assert.equal(externalURL('https://example.org/doc'), 'https://example.org/doc')
  for (const bad of [
    'javascript:alert(1)',
    'file:///etc/hosts',
    'data:text/plain,test',
    'https://name:secret@example.org',
    'bad url',
  ]) {
    assert.equal(externalURL(bad), undefined)
  }
  assert.deepEqual(splitTags(' one, два ,one , ,'), ['one', 'два'])
})

test('configuration expects an object, not JSON primitives or an array', () => {
  assert.deepEqual(parseObject('{"budget":1}', t), { budget: 1 })
  for (const value of ['null', 'false', '5', '[]', '{a}']) assert.throws(() => parseObject(value, t))
})

test('event paging advances the two independent cursors only for received rows', () => {
  const first = { owner: 8, queue: 70 }
  const next = nextCursors(first, [
    { stream: 'owner', id: 9 },
    { stream: 'owner', id: 10 },
  ])
  assert.deepEqual(next, { owner: 10, queue: 70 })
  assert.deepEqual(nextCursors(next, [{ stream: 'queue', id: 71 }]), { owner: 10, queue: 71 })
})

test('workflow: conditional false must survive an editor round-trip', () => {
  const graph: Graph = {
    nodes: [
      { id: 'a', type: 'condition', data: { op: 'gt', value: 3 }, position: { x: 123, y: 5 } },
      { id: 'b', type: 'end', data: {}, position: { x: 500, y: 5 } },
      { id: 'c', type: 'end', data: {}, position: { x: 500, y: 240 } },
    ],
    edges: [
      { id: 'a1', source: 'a', target: 'b', branch: true },
      { id: 'a2', source: 'a', target: 'c', branch: false },
    ],
  }
  const { nodes, edges } = fromGraph(graph)
  assert.deepEqual(toGraph(nodes, edges), graph)
})

test('workflow: inserting a node keeps both paths and leaves the input intact', () => {
  const original = starter(t)
  const state = fromGraph(original)
  const added = insertStep(state.nodes, state.edges, 'save', 'saved', 'tool')
  assert.deepEqual(
    added.edges.map((e) => [e.source, e.target]),
    [
      ['start', 'tool'],
      ['tool', 'saved'],
      ['saved', 'end'],
    ],
  )
  assert.deepEqual(toGraph(state.nodes, state.edges), original)
})
