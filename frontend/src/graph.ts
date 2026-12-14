import type { Edge, Node } from '@xyflow/react'
import type { Dict, Translate } from './domain.ts'

export const nodeNames = {
  start: ['Старт', 'Start'],
  schedule: ['По таймеру', 'Schedule'],
  agent: ['Агент', 'Agent'],
  tool: ['Инструмент', 'Tool'],
  condition: ['Условие', 'Condition'],
  parallel: ['Параллельно', 'Parallel'],
  merge: ['Слияние', 'Merge'],
  review: ['Проверка', 'Review'],
  approval: ['Согласование', 'Approval'],
  retry: ['Повтор', 'Retry'],
  loop: ['Цикл', 'Loop'],
  wait: ['Ожидание', 'Wait'],
  save: ['Сохранить', 'Save'],
  end: ['Финиш', 'End'],
} as const
export type Kind = keyof typeof nodeNames
export const kinds = Object.keys(nodeNames) as Kind[]
export const nodeLabel = (k: Kind, t: Translate) => t(nodeNames[k][0], nodeNames[k][1])
export const agentKinds: Kind[] = ['agent', 'loop', 'review', 'retry']
export type NodeModel = {
  id: string
  type: Kind
  position?: { x: number; y: number }
  label?: string
  data?: Dict
}
export type ConnectionModel = {
  source: string
  target: string
  id?: string
  branch?: boolean | 'true' | 'false'
}
export type Graph = { nodes: NodeModel[]; edges: ConnectionModel[] }
export type Flow = {
  id: string
  name: string
  version: number
  graph: Graph
  created_at: string
  updated_at: string
}
export type Step = { state: string; task_id?: string; output?: unknown }
export type Run = Flow & {
  workflow_id: string
  state: string
  nodes: Record<string, Step>
  result: unknown
  reason?: string
  saved?: Dict
}
export type FlowNode = Node<{ kind: Kind; title: string; params: Dict; state?: string }, 'step'>
export type Schedule = { workflow_id: string; interval_seconds: number; enabled: boolean; next_at?: string }

export function fromGraph(graph: Graph) {
  const nodes: FlowNode[] = graph.nodes.map((n, i) => ({
    id: n.id,
    type: 'step',
    position:
      Number.isFinite(n.position?.x) && Number.isFinite(n.position?.y)
        ? n.position!
        : { x: i * 250, y: 20 },
    data: { kind: n.type, title: n.label || '', params: n.data || {} },
  }))
  const edges: Edge[] = graph.edges.map((e, i) => {
    const branch = e.branch == null ? undefined : String(e.branch)
    return { id: e.id || 'e_' + i, source: e.source, target: e.target, sourceHandle: branch, label: branch }
  })
  return { nodes, edges }
}
export function toGraph(nodes: FlowNode[], edges: Edge[]): Graph {
  return {
    nodes: nodes.map((n) => ({
      id: n.id,
      type: n.data.kind,
      position: n.position,
      ...(n.data.title.trim() ? { label: n.data.title.trim() } : {}),
      data: n.data.params,
    })),
    edges: edges.map((e) => ({
      id: e.id,
      source: e.source,
      target: e.target,
      ...(e.sourceHandle ? { branch: e.sourceHandle === 'true' } : {}),
    })),
  }
}
export function starter(t: Translate): Graph {
  return {
    nodes: [
      {
        id: 'start',
        type: 'start',
        position: { x: 0, y: 0 },
        data: { value: t('Тест процесса', 'Workflow test') },
      },
      { id: 'tool', type: 'tool', position: { x: 250, y: 0 }, data: { name: 'upper' } },
      { id: 'end', type: 'end', position: { x: 500, y: 0 }, data: {} },
    ],
    edges: [
      { id: 'e1', source: 'start', target: 'tool' },
      { id: 'e2', source: 'tool', target: 'end' },
    ],
  }
}
export function insertStep(nodes: FlowNode[], edges: Edge[], kind: Kind, id: string, selected?: string) {
  const prev = nodes.find((n) => n.id === selected && n.data.kind !== 'end')
  const links = prev ? edges.filter((e) => e.source === prev.id) : []
  const auto = prev && links.length === 1 && kind !== 'start' && kind !== 'schedule' && kind !== 'end'
  const position = auto
    ? { x: prev.position.x + 250, y: prev.position.y }
    : { x: prev ? prev.position.x + 235 : 0, y: Math.max(0, ...nodes.map((n) => n.position.y)) + 140 }
  const node: FlowNode = { id, type: 'step', position, data: { kind, title: '', params: {} } }
  const adjusted = nodes.map((n) =>
    auto && n.position.x > prev.position.x
      ? { ...n, position: { ...n.position, x: n.position.x + 250 } }
      : n,
  )
  adjusted.splice(auto ? nodes.indexOf(prev) + 1 : nodes.length, 0, node)
  return {
    nodes: adjusted,
    edges: auto
      ? [
          ...edges.map((e) => (e === links[0] ? { ...e, target: id } : e)),
          {
            id: 'edge_' + id,
            source: id,
            target: links[0].target,
            sourceHandle: kind === 'condition' ? 'true' : undefined,
            label: kind === 'condition' ? 'true' : undefined,
          },
        ]
      : edges,
  }
}
