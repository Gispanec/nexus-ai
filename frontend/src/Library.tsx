import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Download, ExternalLink, Pencil, Plus, Send, Upload } from 'lucide-react'
import { dateTime, externalURL, short, splitTags, type Entry, type Message } from './domain'
import {
  AgentOptions,
  Editor,
  Empty,
  Failure,
  Field,
  Loading,
  Modal,
  PageHead,
  get,
  useApp,
  useProjectAgents,
  useProjectSource,
} from './ui'

function NoteEditor({ item, entries, close }: { item?: Entry; entries: Entry[]; close: () => void }) {
  const { project, api, t } = useApp()
  return (
    <Editor
      title={item ? t('Редактировать запись', 'Edit entry') : t('Новая запись', 'New entry')}
      close={close}
      submit={async (f) => {
        const url = get(f, 'url')
        if (url && !externalURL(url))
          throw new Error(
            t('Нужна ссылка HTTP(S) без логина и пароля', 'Enter an HTTP(S) URL without credentials'),
          )
        await api(
          '/projects/' + project!.id + '/knowledge' + (item ? '/' + item.id : ''),
          item ? 'PATCH' : 'POST',
          {
            title: get(f, 'title'),
            body: get(f, 'body'),
            url,
            tags: splitTags(get(f, 'tags')),
            confidence: get(f, 'confidence'),
            links: f.getAll('links'),
          },
        )
      }}
    >
      <Field label={t('Заголовок', 'Title')}>
        <input name="title" maxLength={240} autoFocus required defaultValue={item?.title} />
      </Field>
      <Field label={t('Текст', 'Body')}>
        <textarea rows={9} maxLength={96000} name="body" defaultValue={item?.body} />
      </Field>
      <Field label={t('Источник', 'Source')}>
        <input name="url" type="url" placeholder="https://" defaultValue={item?.url} />
      </Field>
      <Field label={t('Теги через запятую', 'Tags, comma-separated')} full={false}>
        <input name="tags" defaultValue={item?.tags?.join(', ')} />
      </Field>
      <Field label={t('Достоверность', 'Confidence')} full={false}>
        <input
          name="confidence"
          list="confidence"
          maxLength={40}
          defaultValue={item?.confidence || 'unverified'}
        />
        <datalist id="confidence">
          <option value="unverified" />
          <option value="hypothesis" />
          <option value="verified" />
          <option value="disputed" />
        </datalist>
      </Field>
      {entries.length > (item ? 1 : 0) && (
        <details className="full">
          <summary>{t('Связанные записи', 'Linked entries')}</summary>
          <div className="checklist">
            {entries
              .filter((e) => e.id !== item?.id)
              .map((e) => (
                <label className="check" key={e.id}>
                  <input
                    type="checkbox"
                    name="links"
                    value={e.id}
                    defaultChecked={item?.links.includes(e.id)}
                  />
                  {e.title}
                </label>
              ))}
          </div>
        </details>
      )}
    </Editor>
  )
}

function EntryView({
  entry,
  entries,
  open,
  edit,
  close,
}: {
  entry: Entry
  entries: Entry[]
  open: (id: string) => void
  edit: () => void
  close: () => void
}) {
  const { t } = useApp()
  const { data, error } = useProjectSource<{ version: number; created_at: string; data: Entry }[]>(
    'knowledge/' + entry.id + '/versions',
  )
  const url = externalURL(entry.url)
  return (
    <Modal title={entry.title} close={close} wide>
      <div className="modal-body stack">
        <div className="line">
          <small>
            v{entry.version} · {dateTime(entry.updated_at, t, true)}
          </small>
          <button onClick={edit}>
            <Pencil />
            {t('Изменить', 'Edit')}
          </button>
        </div>
        <div className="pills">
          <span>{entry.confidence}</span>
          {entry.tags.map((x, i) => (
            <span key={i}>#{x}</span>
          ))}
        </div>
        <div className="prose">{entry.body}</div>
        {url && (
          <a href={url} target="_blank" rel="noopener noreferrer">
            <ExternalLink />
            {url}
          </a>
        )}
        {entry.links.map((id) => (
          <button className="text" key={id} onClick={() => open(id)}>
            {entries.find((e) => e.id === id)?.title || short(id)}
          </button>
        ))}
        <h3>{t('История версий', 'Version history')}</h3>
        <Failure error={error} />
        {data?.map((v) => (
          <details key={v.version}>
            <summary>
              v{v.version} · {dateTime(v.created_at, t, true)}
            </summary>
            <b>{v.data.title}</b>
            <p className="prose">{v.data.body}</p>
            <small>{v.data.url}</small>
          </details>
        ))}
      </div>
    </Modal>
  )
}

export function Knowledge() {
  const { t, project, api, focus, notice } = useApp()
  const { data, error } = useProjectSource<Entry[]>('knowledge')
  const [id, set] = useState(focus),
    [q, search] = useState(''),
    [edit, setEdit] = useState(false),
    [importing, showImport] = useState(false)
  const [downErr, setDownErr] = useState('')
  const selected = data?.find((e) => e.id === id)
  const visible = data?.filter((e) =>
    [e.title, e.body, e.url, ...e.tags].join(' ').toLowerCase().includes(q.toLowerCase()),
  )
  const base = '/projects/' + project!.id + '/knowledge/'
  async function download() {
    setDownErr('')
    try {
      const entries = await api(base + 'export')
      const link = document.createElement('a')
      link.href = URL.createObjectURL(
        new Blob([JSON.stringify(entries, null, 2)], { type: 'application/json' }),
      )
      link.download = 'knowledge-' + short(project?.id) + '.json'
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(link.href), 500)
    } catch (e) {
      setDownErr((e as Error).message)
    }
  }
  return (
    <>
      <PageHead title={t('База знаний', 'Knowledge')} subtitle={project?.name}>
        <button onClick={download}>
          <Download />
          {t('Экспорт', 'Export')}
        </button>
        <button onClick={() => showImport(true)}>
          <Upload />
          {t('Импорт', 'Import')}
        </button>
        <button
          className="primary"
          onClick={() => {
            set(undefined)
            setEdit(true)
          }}
        >
          <Plus />
          {t('Новая запись', 'New entry')}
        </button>
      </PageHead>
      <Failure error={error || downErr} />
      {!data && !error && <Loading />}
      {data && (
        <>
          <input
            type="search"
            className="filter"
            placeholder={t('Поиск по записям и тегам', 'Search entries and tags')}
            value={q}
            onChange={(e) => search(e.target.value)}
          />
          <div className="cards">
            {visible?.map((e) => (
              <button key={e.id} className="panel stack note" onClick={() => set(e.id)}>
                <div className="line">
                  <small>
                    v{e.version} · {dateTime(e.updated_at, t)}
                  </small>
                  <small>{e.confidence}</small>
                </div>
                <h2>{e.title}</h2>
                <p className="clamp">{e.body}</p>
                <div className="pills">
                  {e.tags.map((tag, i) => (
                    <span key={i}>#{tag}</span>
                  ))}
                </div>
              </button>
            ))}
          </div>
          {!visible?.length && (
            <Empty
              title={q ? t('Ничего не найдено', 'Nothing found') : t('Записей пока нет', 'No entries yet')}
            />
          )}
          {edit ? (
            <NoteEditor
              entries={data}
              item={selected}
              close={() => {
                set(undefined)
                setEdit(false)
              }}
            />
          ) : (
            selected && (
              <EntryView
                entry={selected}
                entries={data}
                open={set}
                edit={() => setEdit(true)}
                close={() => set(undefined)}
              />
            )
          )}
        </>
      )}
      {importing && (
        <Editor
          title={t('Импорт JSON', 'JSON import')}
          close={() => showImport(false)}
          submit={async (f) => {
            const file = f.get('file') as File
            const json = JSON.parse(await file.text())
            if (!Array.isArray(json?.entries))
              throw new Error(t('Ожидается массив entries', 'Expected an entries array'))
            await api(base + 'import', 'POST', { entries: json.entries })
            notice(t('Импорт завершён', 'Import complete'))
          }}
        >
          <Field
            label={t('Файл базы знаний', 'Knowledge file')}
            hint={t(
              'До 50 записей без связей, не более 1 МиБ. Повторная загрузка создаст дубликаты.',
              'Up to 50 unlinked entries and 1 MiB. Re-import creates duplicates.',
            )}
          >
            <input type="file" name="file" accept=".json" required />
          </Field>
        </Editor>
      )}
    </>
  )
}

export function Messages() {
  const { t, project, api, refresh, go } = useApp()
  const { data, error } = useProjectSource<Message[]>('messages', 9000)
  const agents = useProjectAgents()
  const [agent, setAgent] = useState(''),
    [create, setCreate] = useState(false),
    [busy, setBusy] = useState(false)
  const [err, setError] = useState(''),
    [task, setTask] = useState('')
  const scroll = useRef<HTMLDivElement>(null)
  const modelAgent = agents.find((a) => a.id === agent)
  const canRun = !!modelAgent && ['openai', 'ollama'].includes(modelAgent.provider) && modelAgent.enabled
  useEffect(() => {
    if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [data?.[0]?.id])
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const form = e.currentTarget
    const text = get(new FormData(form), 'text')
    if (!text || busy) return
    setError('')
    setBusy(true)
    try {
      const response = await api<{ task?: { id: string }; task_error?: string }>(
        '/projects/' + project!.id + '/messages',
        'POST',
        { text, agent_id: agent || null, create_task: create && canRun },
      )
      setTask(response.task?.id || '')
      if (response.task_error)
        setError(
          t('Сообщение сохранено, задача не создана: ', 'Message saved but task creation failed: ') +
            response.task_error,
        )
      form.reset()
      refresh()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <PageHead title={t('Чат проекта', 'Project chat')} subtitle={project?.name} />
      <section className="panel stack chat">
        <p>
          {t(
            'Здесь сохраняются ваши сообщения. Чтобы получить ответ, выберите агента с моделью и создайте задачу. Результат появится на доске задач.',
            'Your messages are saved here. For a response, select a model agent and create a task. Results appear on the task board.',
          )}
        </p>
        <div className="messages" ref={scroll}>
          {!data && !error && <Loading />}
          {data?.length === 0 && <Empty title={t('Начните с сообщения', 'Start with a message')} />}
          {data
            ?.slice()
            .reverse()
            .map((m) => (
              <article key={m.id}>
                <small>
                  {t('Вы', 'You')}
                  {m.agent_id &&
                    ' → ' + (agents.find((a) => a.id === m.agent_id)?.name || short(m.agent_id))}{' '}
                  · {dateTime(m.updated_at, t)}
                </small>
                <div className="prose">{m.text}</div>
              </article>
            ))}
        </div>
        <Failure error={err || error} />
        {task && (
          <button className="text" onClick={() => go('tasks', project?.id, task)}>
            {t('Открыть созданную задачу', 'Open created task')} · {short(task)}
          </button>
        )}
        <form className="stack" onSubmit={submit}>
          <textarea
            name="text"
            aria-label={t('Сообщение', 'Message')}
            disabled={busy}
            placeholder={t('Напишите сообщение…', 'Write a message…')}
            rows={3}
            required
            maxLength={18000}
          />
          {canRun && create && modelAgent?.provider === 'openai' && (
            <div className="warn">
              {t(
                'Задача может отправить текст в OpenAI и вызвать расходы.',
                'The task may send the text to OpenAI and incur charges.',
              )}
            </div>
          )}
          <div className="row wrap">
            <select
              aria-label={t('Адресат', 'Recipient')}
              disabled={busy}
              value={agent}
              onChange={(e) => {
                setAgent(e.target.value)
                setCreate(false)
              }}
            >
              <AgentOptions agents={agents} placeholder={t('Заметка проекта', 'Project note')} />
            </select>
            {canRun && (
              <label className="check">
                <input
                  type="checkbox"
                  checked={create}
                  disabled={busy}
                  onChange={(e) => setCreate(e.target.checked)}
                />
                {t('Создать задачу', 'Create task')}
              </label>
            )}
            <span className="grow" />
            <button className="primary" disabled={busy}>
              <Send />
              {t('Отправить', 'Send')}
            </button>
          </div>
        </form>
      </section>
    </>
  )
}
