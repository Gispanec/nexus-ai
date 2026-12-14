import assert from 'node:assert/strict'
import test from 'node:test'
import {
  authorizationUrl,
  canRunPlan,
  efforts,
  isModel,
  modelRequest,
  selectable,
} from '../src/connection.ts'
import { peerReview, fromGraph, toGraph } from '../src/graph.ts'

const t = (ru: string) => ru
const connection = {
  connected: true,
  active_id: 'active',
  accounts: [],
  plan_enabled: true,
  codex_available: false,
  generation: 'current',
  armed: false,
  paused: false,
}

test('oauth: exact OpenAI endpoint plus one loopback callback, no arbitrary redirects', () => {
  const start = 'https://auth.openai.com/api/accounts/authorize'
  const callback = 'http://127.0.0.1:8080/auth/callback'
  const url = start + '?redirect_uri=' + encodeURIComponent(callback)
  assert.equal(authorizationUrl(url, callback), url)
  for (const invalid of [
    url.replace('https:', 'http:'),
    url.replace('.com', '.com.example'),
    url.replace('auth.openai.com', 'token@auth.openai.com'),
    url.replace('/authorize', '/other'),
    url + '&redirect_uri=' + callback,
    url + '#fragment',
    url.replace('127.0.0.1', 'localhost'),
    url.replace('8080', '9000'),
    'not a URL',
    null,
  ])
    assert.equal(authorizationUrl(invalid, callback), undefined)
})

test('plan: identity, scope, account, arming, provider and pause are separate gates', () => {
  assert.equal(selectable('chatgpt_plan', undefined), false)
  assert.equal(selectable('chatgpt_plan', { ...connection, plan_enabled: false }), false)
  assert.equal(selectable('chatgpt_plan', connection), true)
  assert.equal(selectable('codex', connection), false)
  assert.equal(selectable('codex', { ...connection, codex_available: true }), true)
  assert.equal(canRunPlan(connection), false)
  assert.equal(canRunPlan({ ...connection, armed: true }), true)
  assert.equal(canRunPlan({ ...connection, armed: true, paused: true }), false)
  assert.equal(isModel('openai'), false)
})

test('no invented model or reasoning settings; omit unspecified effort', () => {
  const models = [
    { id: 'a', reasoning_efforts: ['test', 'test'] },
    { id: 'b', reasoning_efforts: null },
  ]
  assert.deepEqual(efforts(models[0]), ['test'])
  assert.deepEqual(modelRequest(models, 'b', '', t), { model: 'b' })
  assert.deepEqual(modelRequest(models, 'a', 'test', t), { model: 'a', reasoning: 'test' })
  assert.throws(() => modelRequest(models, 'c', '', t))
  assert.throws(() => modelRequest(models, 'b', 'test', t))
})

test('workflow: brief approved before both jobs, independent results and brief visible to reviewer', () => {
  assert.throws(() => peerReview(t, 'brief', ['one', 'two', 'one']))
  const graph = peerReview(t, 'brief', ['one', 'two', 'three'])
  const inputs = (id: string) =>
    graph.edges.filter((edge) => edge.target === id).map((edge) => edge.source)
  assert.deepEqual(inputs('brief'), ['approval'])
  assert.deepEqual(inputs('first'), ['brief'])
  assert.deepEqual(inputs('second'), ['brief'])
  assert.deepEqual(inputs('audit'), ['brief', 'first', 'second'])
  assert.equal(graph.nodes.find((node) => node.id === 'audit')?.type, 'review')
  assert.deepEqual(
    graph.nodes.flatMap((node) => node.data?.agent_id || []),
    ['one', 'two', 'three'],
  )
  const { nodes, edges } = fromGraph(graph)
  assert.deepEqual(toGraph(nodes, edges), graph)
})
