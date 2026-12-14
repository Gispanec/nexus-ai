import { useEffect, useState } from 'react'
import {
  ArrowLeft,
  Bot,
  Clock,
  GitBranch,
  Play,
  Plus,
  Save,
  Trash2,
  Workflow,
  Wrench,
} from 'lucide-react'
import {
  Background,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useEdgesState,
  useNodesState,
  useReactFlow,
  type NodeProps,
  type Edge,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import './flow.css'
import { isModel, usesPlan } from './connection'
import { UsageNotice } from './Connections'
import { asText, dateTime, short, type Dict } from './domain'
import {
  agentKinds,
  fromGraph,
  insertStep,
  kinds,
  nodeLabel,
  peerReview,
  starter,
  toGraph,
  type Flow,
  type FlowNode,
  type Graph,
  type Kind,
  type Run,
  type Schedule,
} from './graph'
import {
  AgentOptions,
  Check,
  Editor,
  Empty,
  Failure,
  Field,
  Json,
  Loading,
  PageHead,
  Tag,
  get,
  useApp,
  useProjectAgents,
  useProjectSource,
  useSource,
} from './ui'

function StepNode({ data, selected }: NodeProps<FlowNode>) {
  const { t } = useApp()
  const { kind, title, state } = data
  const Icon = agentKinds.includes(kind)
    ? Bot
    : kind === 'tool'
      ? Wrench
      : kind === 'condition'
        ? GitBranch
        : kind === 'wait' || kind === 'schedule'
          ? Clock
          : kind === 'start'
            ? Play
            : Workflow
  return (
    <div className={'flow-step ' + (selected ? 'highlight ' : '') + (state ? 's-' + state : '')}>
      {!['start', 'schedule'].includes(kind) && <Handle type="target" position={Position.Left} />}
      <div className="row">
        <Icon />
        <div>
          <small>{kind}</small>
          <b>{title || nodeLabel(kind, t)}</b>
        </div>
      </div>
      {state && <Tag state={state} />}
      {kind === 'condition' ? (
        <>
          <Handle
            type="source"
            position={Position.Right}
            id="true"
            style={{ top: '26%', background: '#0e9d6c' }}
            title="true"
          />
          <Handle
            type="source"
            position={Position.Right}
            id="false"
            style={{ top: '74%', background: '#c6533c' }}
            title="false"
          />
        </>
      ) : (
        kind !== 'end' && <Handle type="source" position={Position.Right} />
      )}
    </div>
  )
}
const nodeTypes = { step: StepNode }
const edgeOptions = {
  markerEnd: { type: MarkerType.ArrowClosed },
  type: 'smoothstep',
  interactionWidth: 24,
}

function Parameters({ node, update }: { node: FlowNode; update: (node: FlowNode) => void }) {
  const { t } = useApp()
  const agents = useProjectAgents().filter((a) => !['none', 'openai'].includes(a.provider))
  const { kind, title, params: p } = node.data
  const text = (key: string, fallback = '') => String(p[key] ?? fallback)
  function change(values: Dict) {
    const params = { ...p, ...values }
    for (const key in params) if (params[key] === undefined || params[key] === '') delete params[key]
    update({ ...node, data: { ...node.data, params } })
  }
  function number(key: string, label: string, def: number, min: number, max: number) {
    return (
      <Field label={label}>
        <input
          type="number"
          value={text(key, String(def))}
          min={min}
          max={max}
          onChange={(e) => change({ [key]: Number(e.target.value) })}
        />
      </Field>
    )
  }
  return (
    <>
      <Field label={t('Подпись узла', 'Node label')}>
        <input
          value={title}
          maxLength={160}
          placeholder={nodeLabel(kind, t)}
          onChange={(e) => update({ ...node, data: { ...node.data, title: e.target.value } })}
        />
      </Field>
      {['start', 'schedule'].includes(kind) && (
        <>
          <Field label={t('Начальный текст', 'Initial text')}>
            <textarea value={asText(p.value)} onChange={(e) => change({ value: e.target.value })} />
          </Field>
          {kind === 'schedule' && (
            <small>
              {t('Настройте интервал после сохранения.', 'Configure the interval after saving.')}
            </small>
          )}
        </>
      )}
      {agentKinds.includes(kind) && (
        <>
          <Field label={t('Агент', 'Agent')}>
            <select value={text('agent_id')} onChange={(e) => change({ agent_id: e.target.value })}>
              <AgentOptions agents={agents} placeholder={t('Выберите агента', 'Select agent')} />
            </select>
          </Field>
          <UsageNotice provider={agents.find((a) => a.id === text('agent_id'))?.provider} />
          <Field label={t('Инструкция или строка поиска', 'Prompt or search fragment')}>
            <textarea value={text('prompt')} onChange={(e) => change({ prompt: e.target.value })} />
          </Field>
          {number('priority', t('Приоритет', 'Priority'), 50, 0, 100)}
          {usesPlan(agents.find((a) => a.id === text('agent_id'))?.provider) ? (
            <small>
              {t('Одна попытка, только после согласования.', 'One attempt, only after approval.')}
            </small>
          ) : (
            number(
              'max_attempts',
              t('Попытки', 'Attempts'),
              kind === 'retry' ? 3 : 1,
              kind === 'retry' ? 2 : 1,
              10,
            )
          )}
          {kind === 'loop' && number('count', t('Итерации', 'Iterations'), 2, 1, 20)}
        </>
      )}
      {kind === 'tool' && (
        <Field label={t('Операция', 'Operation')}>
          <select value={text('name', 'upper')} onChange={(e) => change({ name: e.target.value })}>
            {['upper', 'lower', 'length', 'sha256'].map((op) => (
              <option key={op}>{op}</option>
            ))}
          </select>
        </Field>
      )}
      {kind === 'condition' && (
        <>
          <Field label={t('Путь к значению', 'Value path')}>
            <input
              placeholder="stats.words"
              value={text('path')}
              onChange={(e) => change({ path: e.target.value })}
            />
          </Field>
          <Field label={t('Сравнение', 'Operation')}>
            <select
              value={text('op', 'truthy')}
              onChange={(e) =>
                change({ op: e.target.value, value: e.target.value === 'gt' ? 0 : undefined })
              }
            >
              {['truthy', 'equals', 'contains', 'gt'].map((op) => (
                <option key={op}>{op}</option>
              ))}
            </select>
          </Field>
          {text('op', 'truthy') !== 'truthy' && (
            <Field label={t('Значение', 'Operand')}>
              <input
                type={p.op === 'gt' ? 'number' : 'text'}
                value={text('value')}
                onChange={(e) =>
                  change({ value: p.op === 'gt' ? Number(e.target.value) : e.target.value })
                }
              />
            </Field>
          )}
          <small>
            {t(
              'Зелёный выход: да. Красный: нет. Нужны обе ветви.',
              'Green: true. Red: false. Both branches are required.',
            )}
          </small>
        </>
      )}
      {kind === 'wait' && number('seconds', t('Ожидание, с', 'Wait, sec'), 1, 0, 86400)}
      {kind === 'save' && (
        <Field label={t('Ключ результата', 'Output key')}>
          <input
            value={text('key')}
            maxLength={64}
            placeholder={node.id}
            onChange={(e) => change({ key: e.target.value })}
          />
        </Field>
      )}
      {kind === 'parallel' && (
        <small>
          {t('Нужны минимум два выходных соединения.', 'Connect at least two outgoing paths.')}
        </small>
      )}
    </>
  )
}

function Canvas({
  initial,
  flow,
  back,
  restore,
}: {
  initial: Graph
  flow?: Flow
  back: () => void
  restore: boolean
}) {
  const { project, api, t, dark, refresh, notice } = useApp()
  const [initialState] = useState(() => fromGraph(initial))
  const [nodes, setNodes, onNodesChange] = useNodesState<FlowNode>(initialState.nodes)
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>(initialState.edges)
  const [kind, setKind] = useState<Kind>('agent')
  const [selected, select] = useState<string | undefined>(nodes[0]?.id)
  const [name, setName] = useState(flow?.name || '')
  const [dirty, mark] = useState(restore),
    [busy, setBusy] = useState(false),
    [error, setError] = useState('')
  const [branch, setBranch] = useState('true')
  const { fitView } = useReactFlow()
  const current = nodes.find((n) => n.id === selected)
  const title = (id: string) => {
    const n = nodes.find((x) => x.id === id)
    return n ? n.data.title || nodeLabel(n.data.kind, t) : id
  }
  useEffect(() => {
    if (!dirty) return
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ''
    }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])
  function add() {
    const id = 'n_' + crypto.randomUUID().slice(0, 8)
    const next = insertStep(nodes, edges, kind, id, selected)
    setNodes(next.nodes)
    setEdges(next.edges)
    select(id)
    mark(true)
    window.requestAnimationFrame(() => fitView({ padding: 0.2, duration: 300 }))
  }
  function connect(source: string, target: string, handle?: string | null) {
    if (
      !source ||
      !target ||
      source === target ||
      edges.some((e) => e.source === source && e.target === target)
    )
      return
    setEdges([
      ...edges,
      { source, target, id: 'e_' + crypto.randomUUID(), sourceHandle: handle, label: handle },
    ])
    mark(true)
  }
  async function save() {
    if (busy) return
    setError('')
    setBusy(true)
    try {
      const graph = toGraph(nodes, edges)
      if (flow) await api('/workflows/' + flow.id + '/versions', 'POST', { graph })
      else await api('/projects/' + project!.id + '/workflows', 'POST', { name, graph })
      notice(t('Процесс сохранён', 'Workflow saved'))
      refresh()
      back()
    } catch (e) {
      setError((e as Error).message)
      setBusy(false)
    }
  }
  return (
    <div className="stack" data-unsaved={dirty}>
      <div className="row wrap">
        <button
          className="icon"
          aria-label={t('Назад', 'Back')}
          onClick={() => {
            if (!dirty || window.confirm(t('Не сохранять изменения?', 'Discard changes?'))) back()
          }}
        >
          <ArrowLeft />
        </button>
        <input
          className="grow"
          aria-label={t('Название процесса', 'Workflow name')}
          placeholder={t('Название процесса', 'Workflow name')}
          maxLength={160}
          disabled={!!flow}
          value={name}
          onChange={(e) => {
            setName(e.target.value)
            mark(true)
          }}
        />
        <button
          className="primary"
          disabled={busy || !name.trim() || (!!flow && !dirty)}
          onClick={save}
        >
          <Save />
          {flow ? t('Сохранить версию', 'Save version') : t('Сохранить', 'Save')}
        </button>
      </div>
      {flow && (
        <small>
          {t(
            'Сохранение новой версии отключит текущее расписание.',
            'Saving a new version disables the current schedule.',
          )}
        </small>
      )}
      <Failure error={error} />
      <div className="designer">
        <div className="canvas">
          <ReactFlow<FlowNode>
            fitView
            fitViewOptions={{ padding: 0.18, maxZoom: 1.2 }}
            colorMode={dark ? 'dark' : 'light'}
            nodes={nodes.map((n) => ({ ...n, selected: n.id === selected }))}
            edges={edges}
            nodeTypes={nodeTypes}
            onNodesChange={(changes) => {
              if (changes.some((c) => c.type === 'position' || c.type === 'remove')) mark(true)
              if (changes.some((c) => c.type === 'remove'))
                setEdges((old) =>
                  old.filter(
                    (e) =>
                      !changes.some(
                        (c) => c.type === 'remove' && (c.id === e.source || c.id === e.target),
                      ),
                  ),
                )
              onNodesChange(changes)
            }}
            onEdgesChange={(changes) => {
              if (changes.some((c) => c.type === 'remove')) mark(true)
              onEdgesChange(changes)
            }}
            onConnect={(c) => connect(c.source, c.target, c.sourceHandle)}
            onNodeClick={(_, n) => select(n.id)}
            onPaneClick={() => select(undefined)}
            defaultEdgeOptions={edgeOptions}
          >
            <Background gap={20} />
            <Controls showInteractive={false} />
          </ReactFlow>
        </div>
        <aside className="inspector stack">
          <div className="row">
            <select
              aria-label={t('Тип узла', 'Node type')}
              value={kind}
              onChange={(e) => setKind(e.target.value as Kind)}
            >
              {kinds.map((k) => (
                <option key={k} value={k}>
                  {nodeLabel(k, t)}
                </option>
              ))}
            </select>
            <button className="primary" onClick={add} aria-label={t('Добавить узел', 'Add node')}>
              <Plus />
            </button>
          </div>
          <small>
            {t(
              '«+» вставляет шаг после выбранного узла с одним выходом. Соединяйте точки мышью или через меню узла.',
              '“+” inserts after a selected node with one outgoing path. Connect handles by dragging or use the node menu.',
            )}
          </small>
          {current && (
            <>
              <div className="line">
                <h3>{nodeLabel(current.data.kind, t)}</h3>
                <button
                  aria-label={t('Удалить узел', 'Remove node')}
                  className="icon danger"
                  onClick={() => {
                    setNodes(nodes.filter((n) => n !== current))
                    setEdges(edges.filter((e) => e.target !== current.id && e.source !== current.id))
                    mark(true)
                    select(undefined)
                  }}
                >
                  <Trash2 />
                </button>
              </div>
              <Parameters
                key={current.id}
                node={current}
                update={(node) => {
                  setNodes(nodes.map((n) => (n === current ? node : n)))
                  mark(true)
                }}
              />
              {current.data.kind !== 'end' && (
                <>
                  {current.data.kind === 'condition' && (
                    <select
                      aria-label={t('Ветка', 'Branch')}
                      value={branch}
                      onChange={(e) => setBranch(e.target.value)}
                    >
                      <option>true</option>
                      <option>false</option>
                    </select>
                  )}
                  <select
                    aria-label={t('Соединить с', 'Connect to')}
                    value=""
                    onChange={(e) =>
                      connect(
                        current.id,
                        e.target.value,
                        current.data.kind === 'condition' ? branch : null,
                      )
                    }
                  >
                    <option value="">{t('Соединить с…', 'Connect to…')}</option>
                    {nodes
                      .filter(
                        (n) =>
                          n !== current &&
                          !['start', 'schedule'].includes(n.data.kind) &&
                          !edges.some((e) => e.source === current.id && e.target === n.id),
                      )
                      .map((n) => (
                        <option key={n.id} value={n.id}>
                          {title(n.id)} · {short(n.id)}
                        </option>
                      ))}
                  </select>
                  {edges
                    .filter((e) => e.source === current.id)
                    .map((e) => (
                      <div className="line" key={e.id}>
                        <small>
                          {e.sourceHandle} → {title(e.target)}
                        </small>
                        <button
                          className="icon danger"
                          aria-label={t('Удалить связь', 'Remove connection')}
                          onClick={() => {
                            setEdges(edges.filter((x) => x !== e))
                            mark(true)
                          }}
                        >
                          <Trash2 />
                        </button>
                      </div>
                    ))}
                </>
              )}
            </>
          )}
        </aside>
      </div>
    </div>
  )
}

function RunView({ id, back }: { id: string; back: () => void }) {
  const { t, dark, go, project } = useApp()
  const { data: r, error } = useSource<Run>('/runs/' + id, 2500)
  const [selected, select] = useState('')
  const graph = r && fromGraph(r.graph)
  const step = r?.nodes[selected]
  return (
    <div className="stack">
      <div className="row wrap">
        <button className="icon" onClick={back} aria-label={t('Назад', 'Back')}>
          <ArrowLeft />
        </button>
        <h2>{r?.name}</h2>
        {r && (
          <>
            <small>
              v{r.version} · {dateTime(r.created_at, t, true)}
            </small>
            <Tag state={r.state} />
          </>
        )}
      </div>
      <Failure error={error || (r?.state === 'failed' ? r.reason : undefined)} />
      {!r && !error && <Loading />}
      {r && graph && (
        <>
          <div className="canvas run">
            <ReactFlow<FlowNode>
              fitView
              fitViewOptions={{ padding: 0.16, maxZoom: 1.2 }}
              colorMode={dark ? 'dark' : 'light'}
              nodes={graph.nodes.map((n) => ({
                ...n,
                selected: n.id === selected,
                data: { ...n.data, state: r.nodes[n.id]?.state },
              }))}
              edges={graph.edges}
              nodeTypes={nodeTypes}
              nodesDraggable={false}
              nodesConnectable={false}
              deleteKeyCode={null}
              onNodeClick={(_, n) => select(n.id)}
              defaultEdgeOptions={edgeOptions}
            >
              <Background />
              <Controls showInteractive={false} />
            </ReactFlow>
          </div>
          <section className="panel stack">
            <h3>{t('Шаги', 'Steps')}</h3>
            <div className="row wrap">
              {r.graph.nodes.map((n) => (
                <button key={n.id} onClick={() => select(n.id)}>
                  {n.label || nodeLabel(n.type, t)}
                  <Tag state={r.nodes[n.id]?.state} />
                </button>
              ))}
            </div>
            {step && (
              <>
                {step.task_id && (
                  <button className="fit" onClick={() => go('tasks', project?.id, step.task_id)}>
                    {t('Открыть задачу', 'Open task')} · {short(step.task_id)}
                  </button>
                )}
                <Json value={step} />
              </>
            )}
            {r.state === 'done' && (
              <>
                <h3>{t('Результат', 'Result')}</h3>
                <Json value={r.result} />
              </>
            )}
            {r.saved && Object.keys(r.saved).length > 0 && (
              <>
                <h3>{t('Сохранённые значения', 'Saved values')}</h3>
                <Json value={r.saved} />
              </>
            )}
          </section>
        </>
      )}
    </div>
  )
}

function VersionList({ flow, restore }: { flow: Flow; restore: (g: Graph) => void }) {
  const { t } = useApp()
  const { data, error } = useSource<Flow[]>('/workflows/' + flow.id + '/versions')
  return (
    <div className="stack">
      <Failure error={error} />
      {data?.map((v) => (
        <div className="line" key={v.version}>
          <small>
            v{v.version} · {dateTime(v.created_at, t, true)}
          </small>
          <button onClick={() => restore(v.graph)}>{t('В редактор', 'Edit as draft')}</button>
        </div>
      ))}
    </div>
  )
}

function PeerReviewTemplate({ close }: { close: () => void }) {
  const { t, project, api, notice } = useApp()
  const agents = useProjectAgents().filter((a) => a.enabled && isModel(a.provider) && a.model)
  const labels = [
    t('Исполнитель A', 'Worker A'),
    t('Исполнитель B', 'Worker B'),
    t('Проверяющий', 'Auditor'),
  ]
  const [ids, select] = useState(['', '', ''])
  const online = ids.some((id) => usesPlan(agents.find((a) => a.id === id)?.provider))
  return (
    <Editor
      title={t('Два решения и аудит', 'Two solutions and an audit')}
      label={t('Сохранить без запуска', 'Save without running')}
      blocked={agents.length < 3}
      close={close}
      submit={async (form) => {
        const graph = peerReview(t, get(form, 'brief'), ids)
        await api('/projects/' + project!.id + '/workflows', 'POST', { name: get(form, 'name'), graph })
        notice(t('Процесс сохранён', 'Workflow saved'))
      }}
    >
      <p className="full">
        {t(
          'После вашего согласования два агента независимо решают одну задачу. Третий сопоставляет оба ответа с заданием. Итог принимаете вы.',
          'After your approval, two agents work independently. A third checks both answers against the brief. You review the result.',
        )}
      </p>
      {agents.length < 3 ? (
        <div className="full warn">
          {t(
            'Сначала включите три профиля с моделью для этого проекта в разделе «Агенты».',
            'First enable three model profiles for this project under Agents.',
          )}
        </div>
      ) : (
        <>
          <Field label={t('Название процесса', 'Workflow name')}>
            <input
              name="name"
              required
              maxLength={160}
              defaultValue={t('Два решения и аудит', 'Two solutions and an audit')}
            />
          </Field>
          <Field label={t('Общее задание', 'Shared brief')}>
            <textarea name="brief" required maxLength={4000} rows={4} autoFocus />
          </Field>
          {labels.map((label, index) => (
            <Field key={index} label={label}>
              <select
                value={ids[index]}
                required
                onChange={(e) => select(ids.map((id, i) => (i === index ? e.target.value : id)))}
              >
                <AgentOptions
                  agents={agents.filter((a) => a.id === ids[index] || !ids.includes(a.id))}
                  placeholder={t('Выберите агента', 'Select agent')}
                />
              </select>
            </Field>
          ))}
          {online && <UsageNotice provider="chatgpt_plan" />}
          <small className="full">
            {t(
              'Три задания для моделей. Аудитор получит исходный текст и оба ответа. Для каждого обращения через тариф ChatGPT нужно отдельное разрешение.',
              'Three model tasks. The auditor receives the original brief and both answers. Each ChatGPT plan request requires separate approval.',
            )}
          </small>
        </>
      )}
    </Editor>
  )
}

export default function Workflows() {
  const { t, project, api, focus, refresh } = useApp()
  const { data, error } = useProjectSource<Flow[]>('workflows')
  const runs = useProjectSource<Run[]>('runs', 5000)
  const schedules = useProjectSource<Schedule[]>('schedules', 15000)
  const [template, showTemplate] = useState(false)
  const [draft, setDraft] = useState<{ flow?: Flow; graph: Graph; restore: boolean }>()
  const [run, view] = useState('')
  const [version, setVersion] = useState<string>()
  const [schedule, configure] = useState<Flow>()
  const [localErr, fail] = useState('')
  const [busy, setBusy] = useState(false)
  const timer = schedules.data?.find((s) => s.workflow_id === schedule?.id)
  const agents = useProjectAgents()
  const providers = (flow: Flow) =>
    new Set(flow.graph.nodes.map((node) => agents.find((a) => a.id === node.data?.agent_id)?.provider))
  const warning = (flow: Flow) => {
    const selected = providers(flow)
    const plan = [...selected].some(usesPlan)
    const paid = selected.has('openai')
    return [
      plan &&
        t(
          'Запросы могут израсходовать лимит ChatGPT или кредиты.',
          'Requests may consume ChatGPT plan usage or credits.',
        ),
      paid &&
        t(
          'Платный API отключён. Замените старый профиль.',
          'Paid API disabled. Replace the legacy profile.',
        ),
    ]
      .filter(Boolean)
      .join(' ')
  }
  async function start(flow: Flow) {
    if (
      busy ||
      (warning(flow) &&
        !window.confirm(
          warning(flow) +
            ' ' +
            t(
              'Отправить данные в OpenAI и запустить процесс?',
              'Send data to OpenAI and start the workflow?',
            ),
        ))
    )
      return
    fail('')
    setBusy(true)
    try {
      const r = await api<Run>('/workflows/' + flow.id + '/start', 'POST', { version: flow.version })
      view(r.id)
      refresh()
    } catch (e) {
      fail((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  if (run) return <RunView id={run} back={() => view('')} />
  if (draft)
    return (
      <ReactFlowProvider>
        <Canvas
          initial={draft.graph}
          flow={draft.flow}
          back={() => setDraft(undefined)}
          restore={draft.restore}
        />
      </ReactFlowProvider>
    )
  return (
    <>
      <PageHead title={t('Процессы', 'Workflows')} subtitle={project?.name}>
        <button onClick={() => showTemplate(true)}>
          <GitBranch />
          {t('Два решения и аудит', 'Two solutions and an audit')}
        </button>
        <button className="primary" onClick={() => setDraft({ graph: starter(t), restore: false })}>
          <Plus />
          {t('Новый процесс', 'New workflow')}
        </button>
      </PageHead>
      <div className="stack">
        <Failure error={error || localErr || schedules.error || runs.error} />
        {!data && !error && <Loading />}
        {data?.length === 0 && (
          <Empty
            title={t('Нет сохранённых процессов', 'No workflows yet')}
            hint={t(
              'Откройте новый процесс, чтобы изменить стартовую схему и сохранить первую версию.',
              'Create a workflow to edit the starter graph and save its first version.',
            )}
          />
        )}
        {data
          ?.slice()
          .sort((a, b) => Number(b.id === focus) - Number(a.id === focus))
          .map((flow) => {
            const s = schedules.data?.find((s) => s.workflow_id === flow.id)
            return (
              <section className="panel stack" key={flow.id}>
                <div className="line wrap">
                  <div>
                    <h2>{flow.name}</h2>
                    <small>
                      v{flow.version} · {flow.graph.nodes.length} {t('шагов', 'steps')} ·{' '}
                      {dateTime(flow.updated_at, t)}
                    </small>
                  </div>
                  <div className="row wrap">
                    <button onClick={() => setVersion(version === flow.id ? undefined : flow.id)}>
                      {t('Версии', 'Versions')}
                    </button>
                    <button onClick={() => setDraft({ flow, graph: flow.graph, restore: false })}>
                      {t('Изменить', 'Edit')}
                    </button>
                    <button onClick={() => configure(flow)}>
                      <Clock />
                      {t('Таймер', 'Schedule')}
                    </button>
                    <button className="primary" disabled={busy} onClick={() => start(flow)}>
                      <Play />
                      {t('Запустить', 'Run')}
                    </button>
                  </div>
                </div>
                {s && (
                  <small>
                    {s.enabled
                      ? t('Следующий запуск: ', 'Next run: ') + dateTime(s.next_at, t, true)
                      : t('Таймер выключен', 'Schedule off')}
                  </small>
                )}
                {version === flow.id && (
                  <VersionList
                    flow={flow}
                    restore={(graph) => setDraft({ flow, graph, restore: true })}
                  />
                )}
              </section>
            )
          })}
        <section className="panel stack">
          <h2>{t('История запусков', 'Run history')}</h2>
          {runs.data?.length === 0 && <p>{t('Запусков ещё нет.', 'No runs yet.')}</p>}
          {runs.data?.map((r) => (
            <button className="line wrap" key={r.id} onClick={() => view(r.id)}>
              <b>
                {r.name} · v{r.version}
              </b>
              <small>{dateTime(r.created_at, t, true)}</small>
              <Tag state={r.state} />
            </button>
          ))}
        </section>
      </div>
      {template && <PeerReviewTemplate close={() => showTemplate(false)} />}
      {schedule && (
        <Editor
          title={t('Периодический запуск', 'Periodic run')}
          close={() => configure(undefined)}
          submit={async (f) => {
            await api('/workflows/' + schedule.id + '/schedules', 'POST', {
              version: schedule.version,
              interval_seconds: Number(get(f, 'interval')),
              enabled: f.has('enabled'),
            })
          }}
        >
          <Field label={t('Интервал, сек.', 'Interval, sec')}>
            <input
              required
              type="number"
              name="interval"
              min={60}
              max={31536000}
              defaultValue={timer?.interval_seconds || 3600}
            />
          </Field>
          <Check
            name="enabled"
            label={t('Включить таймер', 'Enable schedule')}
            checked={!!timer?.enabled}
          />
          {warning(schedule) && (
            <div className="full warn">
              {t(
                'При каждом запуске данные могут уйти в OpenAI. ',
                'Each run may send data to OpenAI. ',
              )}
              {warning(schedule)}
            </div>
          )}
        </Editor>
      )}
    </>
  )
}
