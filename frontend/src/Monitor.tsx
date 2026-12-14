import { useState } from 'react'
import {
  Activity,
  ArrowRight,
  Bot,
  Boxes,
  CircleAlert,
  FolderOpen,
  HardDrive,
  ListChecks,
  Plus,
  ShieldCheck,
  type LucideIcon,
} from 'lucide-react'
import {
  nextCursors,
  dateTime,
  short,
  statusLabel,
  type LogEvent,
  type Resources,
  type Stats,
} from './domain'
import { Empty, Failure, Json, Loading, PageHead, Tag, useApp, useSource } from './ui'
import { ManageUsage } from './Connections'
import { ProjectEditor } from './Catalog'

function EventList({ events, details = false }: { events: LogEvent[]; details?: boolean }) {
  const { projects, t } = useApp()
  const labels: Record<string, [string, string]> = {
    project_created: ['Проект создан', 'Project created'],
    project_updated: ['Проект изменён', 'Project updated'],
    agent_created: ['Добавлен агент', 'Agent added'],
    agent_updated: ['Агент изменён', 'Agent updated'],
    teams_created: ['Создана команда', 'Team created'],
    teams_updated: ['Команда изменена', 'Team updated'],
    knowledge_created: ['Добавлена запись', 'Entry added'],
    knowledge_updated: ['Запись изменена', 'Entry updated'],
    messages_created: ['Новое сообщение', 'New message'],
    snapshot_verified: ['Копия проверена', 'Backup verified'],
    workflow_timer_changed: ['Таймер процесса изменён', 'Workflow timer changed'],
    workflow_versioned: ['Новая версия процесса', 'Workflow version saved'],
    workflow_started: ['Процесс запущен', 'Workflow started'],
    workflow_scheduled: ['Запуск по расписанию', 'Scheduled run'],
    workflow_done: ['Процесс завершён', 'Workflow completed'],
    workflow_failed: ['Ошибка процесса', 'Workflow failed'],
    workflow_waiting: ['Процесс ожидает', 'Workflow waiting'],
    knowledge_imported: ['Записи импортированы', 'Entries imported'],
    submitted: ['Задача создана', 'Task submitted'],
    approved: ['Запуск разрешён', 'Task approved'],
    paused: ['Задача приостановлена', 'Task paused'],
    resumed: ['Задача возобновлена', 'Task resumed'],
    cancelled: ['Задача отменена', 'Task cancelled'],
    retried: ['Задача перезапущена', 'Task retried'],
    claimed: ['Исполнитель принял задачу', 'Task claimed'],
    completed: ['Результат получен', 'Result received'],
    partial: ['Промежуточный результат', 'Partial result'],
    heartbeat: ['Исполнитель на связи', 'Worker heartbeat'],
    expired: ['Истёк срок попытки', 'Lease expired'],
    failed: ['Ошибка выполнения', 'Execution failed'],
    review_approved: ['Результат принят', 'Result accepted'],
    review_rejected: ['Результат отклонён', 'Result rejected'],
    task_created: ['Создана задача', 'Task created'],
    workflow_created: ['Создан процесс', 'Workflow created'],
  }
  if (!events.length) return <Empty title={t('Событий пока нет', 'No events yet')} />
  return (
    <div className="timeline">
      {events.map((e, index) => {
        const type = e.type || e.kind || e.event_type || ''
        const label = Object.hasOwn(labels, type)
          ? t(...labels[type])
          : e.message || type.replaceAll('_', ' ')
        const project =
          projects.find((p) => p.id === e.project_id)?.name || short(e.project_id) || 'Nexus AI'
        const body = (
          <>
            <i />
            <div>
              <b>{label}</b>
              <small>{project}</small>
            </div>
            <time>{dateTime(e.created_at, t)}</time>
          </>
        )
        return details ? (
          <details key={e.stream + ':' + (e.id || index)}>
            <summary>{body}</summary>
            <Json value={e} />
          </details>
        ) : (
          <div key={e.stream + ':' + (e.id || index)}>{body}</div>
        )
      })}
    </div>
  )
}

function Metric({
  name,
  value,
  icon: Icon,
  tone = '',
}: {
  name: string
  value: number | null
  icon: LucideIcon
  tone?: string
}) {
  const { t } = useApp()
  return (
    <article className="panel metric">
      <div className="row">
        <div className={'symbol ' + tone}>
          <Icon />
        </div>
        <span>{name}</span>
      </div>
      <strong>
        {value == null ? (
          <small>{t('Нет данных', 'No data')}</small>
        ) : (
          value.toLocaleString(t('ru-RU', 'en-US'), { maximumFractionDigits: 8 })
        )}
      </strong>
    </article>
  )
}

function Distribution({ resources }: { resources?: Resources }) {
  const { t } = useApp()
  const rows = Object.entries(resources?.task_states || {})
    .filter(([, value]) => value > 0)
    .sort((a, b) => b[1] - a[1])
  const total = rows.reduce((n, [, value]) => n + value, 0)
  return (
    <section className="panel stack">
      <h2>{t('Состояния задач', 'Task states')}</h2>
      {!rows.length ? (
        <p>{t('Данных о задачах ещё нет.', 'No task data yet.')}</p>
      ) : (
        <>
          <div className="meter">
            {rows.map(([k, n]) => (
              <i key={k} className={'s-' + k} style={{ width: (n / total) * 100 + '%' }} />
            ))}
          </div>
          <div className="row wrap">
            {rows.map(([k, n]) => (
              <div className="row" key={k}>
                <i className={'dot s-' + k} />
                <span>{statusLabel(k, t)}</span>
                <b>{n}</b>
              </div>
            ))}
          </div>
        </>
      )}
    </section>
  )
}

export function Dashboard() {
  const { data: d, error } = useSource<Stats>('/dashboard', 6000)
  const { t, go, projects, project } = useApp()
  const [newProject, setNew] = useState(false)
  return (
    <>
      <PageHead
        title={t('Обзор', 'Overview')}
        subtitle={t('Все проекты и исполнители', 'All projects and workers')}
      >
        <button onClick={() => setNew(true)}>
          <Plus />
          {t('Новый проект', 'New project')}
        </button>
        {project && (
          <button className="primary" onClick={() => go('tasks', project.id, 'new')}>
            <Plus />
            {t('Новая задача', 'New task')}
          </button>
        )}
      </PageHead>
      <Failure error={error} />
      {!d && !error && <Loading />}
      {d && (
        <div className="stack">
          <div className="metrics">
            <Metric
              value={d.projects}
              name={t('Активные проекты', 'Active projects')}
              icon={FolderOpen}
            />
            <Metric
              value={d.agents}
              name={t('Активные агенты', 'Enabled agents')}
              icon={Bot}
              tone="purple"
            />
            <Metric value={d.tasks} name={t('Задачи', 'Tasks')} icon={ListChecks} tone="amber" />
            <Metric value={d.running} name={t('В работе', 'Running')} icon={Activity} tone="blue" />
          </div>
          <div className="overview">
            <div className="stack">
              <section className="panel projects-list">
                <div className="line">
                  <h2>{t('Проекты', 'Projects')}</h2>
                  <button className="text" onClick={() => go('projects')}>
                    {t('Все', 'View all')}
                    <ArrowRight />
                  </button>
                </div>
                {projects.slice(0, 5).map((p) => (
                  <button className="project-line" key={p.id} onClick={() => go('tasks', p.id)}>
                    <div className="symbol">
                      <FolderOpen />
                    </div>
                    <div>
                      <b>{p.name}</b>
                      <small>{p.stage || p.goal || dateTime(p.updated_at, t)}</small>
                    </div>
                    <Tag state={p.status} />
                    <ArrowRight />
                  </button>
                ))}
                {!projects.length && (
                  <Empty
                    title={t('Начните с проекта', 'Start with a project')}
                    hint={t(
                      'В нём можно ставить задачи, собирать команды и запускать процессы.',
                      'Organize tasks, assemble teams and run workflows.',
                    )}
                  >
                    <button className="primary" onClick={() => setNew(true)}>
                      <Plus />
                      {t('Создать проект', 'Create project')}
                    </button>
                  </Empty>
                )}
              </section>
              <Distribution resources={d.resources} />
              <div className="panel line">
                <span>
                  {t('Исполнители за последние 3 мин', 'Workers seen in the last 3 min')}:{' '}
                  <b>{d.workers ?? '—'}</b>
                </span>
                <button className="text" onClick={() => go('resources')}>
                  {t('Ресурсы', 'Resources')}
                  <ArrowRight />
                </button>
              </div>
              <div className="panel row wrap counts">
                <span>
                  <ShieldCheck />
                  {t('Ожидают решения', 'Awaiting decisions')}: <b>{d.approvals ?? '—'}</b>
                </span>
                <span>
                  <CircleAlert />
                  {t('Ошибки', 'Errors')}: <b>{d.errors ?? '—'}</b>
                </span>
              </div>
            </div>
            <section className="panel">
              <div className="line">
                <h2>{t('Последние события', 'Recent events')}</h2>
                <button
                  className="icon"
                  aria-label={t('Все события', 'All events')}
                  onClick={() => go('events')}
                >
                  <ArrowRight />
                </button>
              </div>
              <EventList
                events={[...(d.events || [])]
                  .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
                  .slice(0, 7)}
              />
            </section>
          </div>
        </div>
      )}
      {newProject && <ProjectEditor close={() => setNew(false)} />}
    </>
  )
}

export function Events() {
  const { t, projects } = useApp()
  const [id, setId] = useState('')
  const [pages, setPages] = useState([{ queue: 0, owner: 0 }])
  const after = pages[pages.length - 1]
  const { data, error } = useSource<LogEvent[]>(
    '/events?owner_after=' +
      after.owner +
      '&queue_after=' +
      after.queue +
      '&limit=50' +
      (id ? '&project_id=' + encodeURIComponent(id) : ''),
    7000,
  )
  return (
    <>
      <PageHead
        title={t('Журнал событий', 'Event log')}
        subtitle={t('Аудит действий · по порядку записи', 'Audit trail · in recording order')}
      >
        <select
          aria-label={t('Фильтр по проекту', 'Filter by project')}
          value={id}
          onChange={(e) => {
            setId(e.target.value)
            setPages([{ queue: 0, owner: 0 }])
          }}
        >
          <option value="">{t('Все проекты', 'All projects')}</option>
          {projects.map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
        </select>
      </PageHead>
      <Failure error={error} />
      {!error && !data && <Loading />}
      {data && (
        <section className="panel">
          <div className="line">
            <button disabled={pages.length === 1} onClick={() => setPages(pages.slice(0, -1))}>
              {t('Назад', 'Back')}
            </button>
            <small>
              {t('Страница', 'Page')} {pages.length}
            </small>
            <button
              disabled={data.length < 50}
              onClick={() => setPages([...pages, nextCursors(after, data)])}
            >
              {t('Дальше', 'Next')}
            </button>
          </div>
          <EventList events={data} details />
        </section>
      )}
    </>
  )
}

interface Backup {
  id: string
  name: string
  size: number
  sha256: string
  created_at: string
}
export function Usage() {
  const { t, api, refresh, notice } = useApp()
  const stats = useSource<Stats>('/dashboard', 9000)
  const workers = useSource<{ id: string; agent_id?: string; last_seen: number }[]>('/workers', 9000)
  const snapshots = useSource<Backup[]>('/backups')
  const [busy, setBusy] = useState(false),
    [error, setError] = useState('')
  const r = stats.data?.resources
  async function backup() {
    setBusy(true)
    setError('')
    try {
      await api('/backups', 'POST', {})
      refresh()
      notice(t('Резервная копия создана', 'Backup created'))
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <PageHead
        title={t('Ресурсы', 'Resources')}
        subtitle={t(
          'Только учтённые значения. Отсутствие данных не означает нулевые затраты.',
          'Recorded usage only. Missing data does not mean zero cost.',
        )}
      >
        <ManageUsage />
      </PageHead>
      <div className="stack">
        <Failure error={stats.error} />
        {r && (
          <div className="metrics">
            <Metric
              name={t('Задачи с учётом', 'Recorded tasks')}
              value={r.recorded_tasks}
              icon={ListChecks}
            />
            <Metric name={t('Токены', 'Tokens')} value={r.tokens} icon={Boxes} tone="purple" />
            <Metric
              name={t('Оценка затрат', 'Estimated cost')}
              value={r.estimated_cost}
              icon={Activity}
              tone="blue"
            />
            <Metric
              name={t('Фактические затраты', 'Actual cost')}
              value={r.actual_cost}
              icon={Activity}
              tone="amber"
            />
          </div>
        )}
        <Distribution resources={r} />
        <div className="panel stack">
          <h2>{t('Исполнители за последние 3 минуты', 'Workers seen in the last 3 minutes')}</h2>
          <Failure error={workers.error} />
          {workers.data?.length === 0 && (
            <p>{t('Недавних запросов от исполнителей нет.', 'No recent worker activity.')}</p>
          )}
          {workers.data?.map((w) => (
            <div className="line wrap" key={w.id}>
              <code>{w.id}</code>
              <small>
                {w.agent_id || 'builtin'} ·{' '}
                {dateTime(new Date(w.last_seen * 1000).toISOString(), t, true)}
              </small>
            </div>
          ))}
          {r?.limits && (
            <details>
              <summary>{t('Лимиты', 'Limits')}</summary>
              <Json value={r.limits} />
            </details>
          )}
        </div>
        <section className="panel stack">
          <div className="line wrap">
            <h2>{t('Резервные копии', 'Backups')}</h2>
            <button className="primary" disabled={busy} onClick={backup}>
              <HardDrive />
              {t('Создать копию', 'Create backup')}
            </button>
          </div>
          <p>
            {t(
              'Снимки хранятся на сервере. Для защиты от потери диска нужна отдельная копия.',
              'Snapshots are stored on the server. Keep an off-site copy to protect against disk loss.',
            )}
          </p>
          <Failure error={error || snapshots.error} />
          {snapshots.data?.length === 0 && <Empty title={t('Копий пока нет', 'No backups yet')} />}
          {snapshots.data?.map((b) => (
            <details key={b.id}>
              <summary>
                {dateTime(b.created_at, t, true)} · {(b.size / 1024).toFixed(1)} KiB
              </summary>
              <p>{b.name}</p>
              <code>SHA-256: {b.sha256}</code>
            </details>
          ))}
        </section>
      </div>
    </>
  )
}
