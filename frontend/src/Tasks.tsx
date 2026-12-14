import { useState } from 'react'
import { CircleAlert, GitBranch, Plus, RotateCw, UserRound } from 'lucide-react'
import { actions, dateTime, lanes, short, statusLabel, type Task } from './domain'
import {
  AgentOptions,
  Check,
  Editor,
  Empty,
  Failure,
  Field,
  Json,
  Loading,
  Modal,
  PageHead,
  Tag,
  get,
  useApp,
  useProjectAgents,
  useProjectSource,
} from './ui'

function NewTask({ tasks, close }: { tasks: Task[]; close: () => void }) {
  const { t, project, api } = useApp()
  const agents = useProjectAgents().filter((a) => ['openai', 'ollama'].includes(a.provider))
  const [agent, setAgent] = useState('')
  const [op, setOp] = useState('stats')
  const [key] = useState(() => crypto.randomUUID())
  const external = agents.find((a) => a.id === agent)?.provider === 'openai'
  return (
    <Editor
      title={t('Новая задача', 'New task')}
      close={close}
      label={t('Создать задачу', 'Create task')}
      submit={async (f) => {
        const text = get(f, 'text')
        if (!text) throw new Error(t('Введите текст', 'Enter text'))
        await api('/projects/' + project!.id + '/tasks', 'POST', {
          title: get(f, 'title'),
          priority: Number(f.get('priority')),
          max_attempts: agent ? 1 : Number(f.get('attempts')),
          payload: agent
            ? { kind: 'agent', prompt: text }
            : {
                kind: 'text',
                text,
                operation: op,
                ...(op === 'extract' ? { query: get(f, 'query') } : {}),
              },
          agent_id: agent || null,
          depends_on: f.getAll('deps'),
          requires_review: f.has('review'),
          requires_approval: f.has('approval'),
          idempotency_key: key,
        })
      }}
    >
      <Field label={t('Название', 'Title')}>
        <input name="title" autoFocus required maxLength={160} />
      </Field>
      <Field
        label={t('Исполнитель', 'Assignee')}
        hint={t(
          'Задача остаётся в очереди, пока не подключится подходящий исполнитель.',
          'The task waits in the queue until a matching worker connects.',
        )}
      >
        <select value={agent} onChange={(e) => setAgent(e.target.value)}>
          <AgentOptions
            agents={agents}
            placeholder={t('Локальная обработка текста · без ИИ', 'Local text processing · no AI')}
          />
        </select>
      </Field>
      {!agent && (
        <Field label={t('Операция', 'Operation')}>
          <select value={op} onChange={(e) => setOp(e.target.value)}>
            <option value="stats">{t('Статистика текста', 'Text statistics')}</option>
            <option value="digest">SHA-256</option>
            <option value="echo">{t('Вернуть текст', 'Echo text')}</option>
            <option value="extract">{t('Найти строки', 'Extract lines')}</option>
          </select>
        </Field>
      )}
      {!agent && op === 'extract' && (
        <Field label={t('Искомый фрагмент', 'Search fragment')}>
          <input name="query" required />
        </Field>
      )}
      <Field label={agent ? t('Задание для модели', 'Model prompt') : t('Текст', 'Text')}>
        <textarea name="text" rows={5} required />
      </Field>
      <Field label={t('Приоритет · 100 высший', 'Priority · 100 highest')} full={false}>
        <input type="number" name="priority" min={0} max={100} defaultValue={50} required />
      </Field>
      <Field label={t('Максимум попыток', 'Attempt limit')} full={false}>
        <input
          type="number"
          name="attempts"
          key={agent}
          min={1}
          max={10}
          defaultValue={agent ? 1 : 3}
          disabled={!!agent}
          required
        />
      </Field>
      <Check
        key={agent}
        name="approval"
        label={t('Согласовать до запуска', 'Approve before execution')}
        checked={external}
      />
      <Check name="review" label={t('Проверить результат', 'Review result')} />
      {!!tasks.length && (
        <details className="full">
          <summary>{t('Зависимости', 'Prerequisites')}</summary>
          <div className="checklist">
            {tasks.map((task) => (
              <label key={task.id} className="check">
                <input
                  type="checkbox"
                  name="deps"
                  value={task.id}
                  disabled={['cancelled', 'failed'].includes(task.state)}
                />
                {task.title}
                <Tag state={task.state} />
              </label>
            ))}
          </div>
        </details>
      )}
      {external && (
        <div className="full warn">
          {t(
            'При выполнении данные уйдут в OpenAI. Возможны расходы на API.',
            'Execution sends data to OpenAI and may incur API charges.',
          )}
        </div>
      )}
    </Editor>
  )
}

function TaskDetails({
  task,
  all,
  open,
  close,
}: {
  task: Task
  all: Task[]
  open: (s: string) => void
  close: () => void
}) {
  const { t, api, refresh, agents } = useApp()
  const agent = agents.find((a) => a.id === task.agent_id)
  const [busy, setBusy] = useState(false),
    [err, setErr] = useState(''),
    [note, setNote] = useState('')
  async function act(action: string) {
    if (busy) return
    if (
      action === 'cancel' &&
      !window.confirm(t('Отменить задачу? Возобновить её будет нельзя.', 'Cancel task permanently?'))
    )
      return
    setBusy(true)
    setErr('')
    try {
      const review = ['accept', 'reject'].includes(action)
      await api(
        '/tasks/' + task.id + (review ? '/review' : '/actions'),
        'POST',
        review ? { approved: action === 'accept', note } : { action },
      )
      refresh()
      close()
    } catch (e) {
      setErr((e as Error).message)
      setBusy(false)
    }
  }
  return (
    <Modal
      title={task.title}
      wide
      close={() => {
        if (!busy) close()
      }}
    >
      <div className="modal-body stack">
        <div className="row wrap">
          <Tag state={task.state} />
          <small>{dateTime(task.updated_at, t, true)}</small>
          <span className="grow" />
          <code>{short(task.id)}</code>
        </div>
        <div className="line">
          <span>{agent?.name || task.agent_id || t('Локально', 'Local')}</span>
          <span>
            {t('Попытки', 'Attempts')}: {task.attempts}/{task.max_attempts}
          </span>
        </div>
        {task.worker_id && <code>{task.worker_id}</code>}
        {agent?.provider === 'openai' && (
          <div className="warn">
            {t(
              'При выполнении данные уйдут в OpenAI. Возможны расходы на API.',
              'Execution sends data to OpenAI and may incur API charges.',
            )}
          </div>
        )}
        {task.error != null && (
          <div>
            <h3>{t('Ошибка', 'Error')}</h3>
            <Json value={task.error} />
          </div>
        )}
        {task.result != null && (
          <div>
            <h3>{t('Результат', 'Result')}</h3>
            <Json value={task.result} />
          </div>
        )}
        {task.partial != null && (
          <div>
            <h3>{t('Промежуточные данные', 'Checkpoint')}</h3>
            <Json value={task.partial} />
          </div>
        )}
        {task.review_note && <p>{task.review_note}</p>}
        {task.depends_on?.length > 0 && (
          <div className="stack">
            <h3>{t('Зависимости', 'Prerequisites')}</h3>
            {task.depends_on.map((id) => (
              <button key={id} onClick={() => open(id)}>
                {task.blocked_by?.includes(id) && <CircleAlert />}
                {all.find((x) => x.id === id)?.title || id}
              </button>
            ))}
          </div>
        )}
        <details open>
          <summary>{t('Входные данные', 'Input')}</summary>
          <Json value={task.payload} />
        </details>
        {task.state === 'review' && (
          <>
            <Field
              label={t('Комментарий к проверке', 'Review note')}
              hint={t(
                'При отклонении возможен повторный запуск в пределах оставшихся попыток.',
                'Rejection can trigger another attempt if retries remain.',
              )}
            >
              <textarea value={note} onChange={(e) => setNote(e.target.value)} />
            </Field>
            <div className="row">
              <button disabled={busy} className="primary" onClick={() => act('accept')}>
                {t('Принять', 'Accept')}
              </button>
              <button disabled={busy} onClick={() => act('reject')}>
                {t('Отклонить', 'Reject')}
              </button>
            </div>
          </>
        )}
        <Failure error={err} />
      </div>
      {actions(task).length > 0 && (
        <div className="modal-foot">
          {actions(task).map((a) => (
            <button
              key={a}
              disabled={busy}
              className={a === 'cancel' ? 'danger' : 'primary'}
              onClick={() => act(a)}
            >
              {statusLabel(a, t)}
            </button>
          ))}
        </div>
      )}
    </Modal>
  )
}

export function Tasks() {
  const { t, project, agents, focus } = useApp()
  const { data, error } = useProjectSource<Task[]>('tasks', 4000)
  const [edit, set] = useState(focus),
    [q, search] = useState('')
  const selected = data?.find((task) => task.id === edit)
  const visible =
    data?.filter((task) => (task.title + ' ' + task.id).toLowerCase().includes(q.toLowerCase())) || []
  const labels = [
    t('Очередь', 'Queue'),
    t('В работе', 'In progress'),
    t('На проверке', 'Review'),
    t('Выполнено', 'Done'),
    t('Остановлено', 'Stopped'),
  ]
  return (
    <>
      <PageHead title={t('Задачи', 'Tasks')} subtitle={project?.name}>
        <button className="primary" onClick={() => set('new')}>
          <Plus />
          {t('Новая задача', 'New task')}
        </button>
      </PageHead>
      <Failure error={error} />
      {!data && !error && <Loading />}
      {data && (
        <>
          <div className="bar">
            <input
              type="search"
              value={q}
              onChange={(e) => search(e.target.value)}
              placeholder={t('Найти задачу', 'Find a task')}
            />
            <small>
              {t('Откройте карточку для управления задачей.', 'Open a card to manage its state.')}
            </small>
          </div>
          <div className="board">
            {lanes.map((states, i) => {
              const tasks = visible.filter((task) => states.includes(task.state))
              return (
                <section key={i} className={'lane lane-' + i}>
                  <div className="row">
                    <i />
                    <h3>{labels[i]}</h3>
                    <small>{tasks.length}</small>
                  </div>
                  {tasks.map((task) => (
                    <button className="task" key={task.id} onClick={() => set(task.id)}>
                      <div className="row">
                        <Tag state={task.state} />
                        <div className="grow" />
                        <code>P{task.priority}</code>
                      </div>
                      <b>{task.title}</b>
                      <div className="row">
                        <small>
                          <UserRound />
                          {agents.find((a) => a.id === task.agent_id)?.name ||
                            short(task.agent_id) ||
                            t('Локально', 'Local')}
                        </small>
                        <div className="grow" />
                        {!!task.blocked_by?.length && (
                          <small>
                            <GitBranch />
                            {task.blocked_by.length}
                          </small>
                        )}
                        <small>
                          <RotateCw />
                          {task.attempts}/{task.max_attempts}
                        </small>
                      </div>
                    </button>
                  ))}
                  {!tasks.length && <span className="quiet">—</span>}
                </section>
              )
            })}
          </div>
          {!data.length && (
            <Empty
              title={t('В проекте пока нет задач', 'No tasks in this project')}
              hint={t(
                'Для первого запуска выберите локальную статистику текста. Ключ модели не нужен.',
                'Start with local text statistics. No model key is needed.',
              )}
            />
          )}
          {edit === 'new' && <NewTask tasks={data} close={() => set(undefined)} />}
          {selected && (
            <TaskDetails
              key={selected.id}
              task={selected}
              all={data}
              open={set}
              close={() => set(undefined)}
            />
          )}
        </>
      )}
    </>
  )
}
