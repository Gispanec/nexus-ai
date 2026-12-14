export type Translate = (ru: string, en: string) => string
export type Dict = Record<string, unknown>
export interface Project {
  id: string
  name: string
  description: string
  goal: string
  requirements: string
  stage: string
  budget: number | null
  autonomy: string
  limits: string
  status: string
  priority: string
  due_at: string | null
  updated_at: string
}
export interface Agent {
  id: string
  project_id?: string | null
  name: string
  description: string
  role: string
  provider: string
  model: string
  reasoning: string
  instructions: string
  enabled: boolean
  config: Dict
}
export interface Task {
  id: string
  title: string
  payload: Dict
  priority: number
  state: string
  depends_on: string[]
  blocked_by: string[]
  requires_approval: boolean
  requires_review: boolean
  attempts: number
  max_attempts: number
  agent_id?: string
  created_at: string
  updated_at: string
  result: unknown
  error: unknown
  partial: unknown
  parent_id?: string | null
  review_note?: string
  worker_id?: string
}
export interface LogEvent {
  id: number
  stream: 'owner' | 'queue'
  kind?: string
  project_id?: string
  created_at: string
  type?: string
  actor?: string
  payload?: Dict
  message?: string
  event_type?: string
}
export interface Resources {
  tokens: number | null
  estimated_cost: number | null
  actual_cost: number | null
  recorded_tasks: number
  task_states: Record<string, number>
  attempts: number
  limits?: Record<string, number>
}
export interface Stats {
  projects: number
  agents: number
  tasks: number
  running: number
  errors: number
  approvals: number
  events: LogEvent[]
  resources: Resources
  backup: Dict | null
  workers: number
}
export interface Team {
  id: string
  name: string
  description: string
  template: boolean
  members: { agent_id: string; role: string; parent_id?: string | null }[]
}
export interface Entry {
  id: string
  title: string
  body: string
  url?: string
  confidence: string
  tags: string[]
  links: string[]
  version: number
  updated_at: string
}
export interface Message {
  dialog?: string
  attachment?: { name: string; text: string }
  task?: Pick<Task, 'id' | 'state' | 'result' | 'partial' | 'error'> | null
  id: string
  text: string
  agent_id?: string
  updated_at: string
  task_id?: string
  author?: string
}
export interface Hit {
  id: string
  project_id?: string
  kind: string
  title: string
  summary: string
}
export const asText = (value: unknown) =>
  typeof value === 'string' ? value : (JSON.stringify(value, null, 2) ?? '')
export const splitTags = (value: string) =>
  Array.from(
    new Set(
      value
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean),
    ),
  )
export function parseObject(raw: string, t: Translate): Dict {
  let value: unknown
  try {
    value = JSON.parse(raw.trim() || '{}')
  } catch {
    throw new Error(t('Проверьте синтаксис JSON', 'Check JSON syntax'))
  }
  if (!value || typeof value !== 'object' || Array.isArray(value))
    throw new Error(t('Ожидается объект JSON', 'Expected a JSON object'))
  return value as Dict
}
export function externalURL(url?: string) {
  if (!url) return
  try {
    const u = new URL(url)
    if (['http:', 'https:'].includes(u.protocol) && !u.username && !u.password) return u.href
  } catch {
    return
  }
}
export const short = (id?: string) => id?.slice(0, 8) ?? ''
export const lanes = [
  ['queued', 'paused', 'blocked'],
  ['running', 'waiting'],
  ['approval', 'review'],
  ['done'],
  ['failed', 'cancelled'],
]
export function actions(task: Pick<Task, 'state' | 'attempts' | 'max_attempts'>) {
  const retry = task.attempts < task.max_attempts
  switch (task.state) {
    case 'approval':
      return ['approve', 'cancel']
    case 'paused':
      return ['resume', 'cancel']
    case 'queued':
      return ['pause', 'cancel']
    case 'running':
      return retry ? ['pause', 'cancel'] : ['cancel']
    case 'failed':
      return retry ? ['retry'] : []
    case 'review':
      return ['cancel']
    default:
      return []
  }
}
export function statusLabel(state: string, t: Translate): string {
  const key = state?.toLowerCase()
  const labels: Record<string, string> = {
    active: 'Активен',
    draft: 'Черновик',
    archived: 'В архиве',
    paused: 'Пауза',
    cancelled: 'Отменено',
    queued: 'В очереди',
    running: 'В работе',
    waiting: 'Ожидание',
    done: 'Готово',
    failed: 'Ошибка',
    skipped: 'Пропущено',
    blocked: 'Заблокировано',
    pending: 'Ожидает',
    review: 'Проверка',
    approval: 'Согласование',
    disabled: 'Отключён',
    enabled: 'Включён',
    approve: 'Разрешить',
    cancel: 'Отменить',
    retry: 'Повторить',
    pause: 'Приостановить',
    resume: 'Продолжить',
    completed: 'Завершён',
  }
  return t(
    Object.hasOwn(labels, key) ? labels[key] : state,
    state ? state[0].toUpperCase() + state.slice(1) : '—',
  )
}
export function dateTime(s: string | undefined, t: Translate, year = false) {
  if (!s || isNaN(Date.parse(s))) return '—'
  return new Intl.DateTimeFormat(t('ru-RU', 'en-GB'), {
    day: '2-digit',
    month: 'short',
    year: year ? 'numeric' : undefined,
    hour: '2-digit',
    minute: '2-digit',
  }).format(new Date(s))
}
export function dateInput(s?: string | null) {
  if (!s || isNaN(Date.parse(s))) return ''
  const time = new Date(s)
  return new Date(time.getTime() - time.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

export function nextCursors(
  previous: Record<'queue' | 'owner', number>,
  rows: Pick<LogEvent, 'id' | 'stream'>[],
) {
  const next = { ...previous }
  for (const row of rows) next[row.stream] = Math.max(next[row.stream], row.id)
  return next
}
