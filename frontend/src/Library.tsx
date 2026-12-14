import { Fragment, useEffect, useRef, useState, type FormEvent } from 'react'
import { Download, ExternalLink, Pencil, Plus, Send, Upload } from 'lucide-react'
import { isModel, usesPlan } from './connection'
import { UsageNotice } from './Connections'
import { asText, dateTime, externalURL, short, splitTags, type Entry, type Message } from './domain'
import {
  AgentOptions,
  Editor,
  Empty,
  Failure,
  Field,
  Loading,
  Modal,
  PageHead,
  Tag,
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
              title={
                q ? t('Ничего не найдено', 'Nothing found') : t('Записей пока нет', 'No entries yet')
              }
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
  const { t, project, api, refresh, go, focus } = useApp()
  const { data, error } = useProjectSource<Message[]>('messages', 3500)
  const [selection, select] = useState<string>()
  const [newDialog, show] = useState(false)
  const dialog = selection || data?.find((message) => message.id === focus)?.dialog || 'general'
  const dialogs = new Set([
    'general',
    dialog,
    ...(data || []).map((message) => message.dialog || 'general'),
  ])
  const messages = data?.filter((message) => (message.dialog || 'general') === dialog)
  const composer = useRef<HTMLFormElement>(null)
  const [filename, attach] = useState('')
  const upload = useRef<HTMLInputElement>(null)
  const agents = useProjectAgents()
  const [agent, setAgent] = useState(''),
    [create, setCreate] = useState(false),
    [busy, setBusy] = useState(false)
  const [err, setError] = useState('')
  const scroll = useRef<HTMLDivElement>(null)
  const modelAgent = agents.find((a) => a.id === agent)
  const canRun = !!modelAgent && isModel(modelAgent.provider) && modelAgent.enabled
  useEffect(() => {
    if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [dialog, messages?.[0]?.id, messages?.[0]?.task?.state])
  function switchDialog(name: string) {
    if (dialog === name) return
    const draft = composer.current && new FormData(composer.current)
    const file = draft?.get('attachment')
    if (
      draft &&
      (get(draft, 'text') || (file instanceof File && file.name)) &&
      !window.confirm(t('Сменить диалог и удалить черновик?', 'Switch dialog and discard this draft?'))
    )
      return
    composer.current?.reset()
    attach('')
    select(name)
    setCreate(false)
    setAgent('')
    setError('')
  }
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const form = e.currentTarget
    const fields = new FormData(form)
    const text = get(fields, 'text')
    if (!text || busy) return
    setError('')
    setBusy(true)
    try {
      const file = fields.get('attachment')
      let attachment
      if (file instanceof File && file.name) {
        if (!/\.(txt|md|csv|json)$/i.test(file.name) || file.name.length > 128 || file.size > 12288)
          throw new Error(
            t('Выберите TXT, MD, CSV или JSON до 12 КиБ.', 'Choose TXT, MD, CSV or JSON up to 12 KiB.'),
          )
        let content
        try {
          content = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
        } catch {
          throw new Error(t('Нужен файл в UTF-8.', 'A UTF-8 file is required.'))
        }
        if (!content.trim() || content.includes('\0') || [...content].length > 12000)
          throw new Error(
            t('Нужен непустой текст до 12 000 знаков.', 'Enter nonempty text up to 12,000 characters.'),
          )
        attachment = { name: file.name, text: content }
      }
      const response = await api<{ task_error?: string }>(
        '/projects/' + project!.id + '/messages',
        'POST',
        {
          text,
          dialog,
          attachment,
          agent_id: agent || null,
          create_task: create && canRun,
        },
      )
      if (response.task_error)
        setError(
          t('Сообщение сохранено, задача не создана: ', 'Message saved but task creation failed: ') +
            response.task_error,
        )
      form.reset()
      attach('')
      refresh()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <PageHead title={t('Чат проекта', 'Project chat')} subtitle={project?.name}>
        <select
          aria-label={t('Диалог', 'Dialog')}
          value={dialog}
          disabled={busy}
          onChange={(event) => switchDialog(event.target.value)}
        >
          {[...dialogs].map((name) => (
            <option key={name} value={name}>
              {name === 'general' ? t('Общий', 'General') : name}
            </option>
          ))}
        </select>
        <button disabled={busy} onClick={() => show(true)}>
          <Plus />
          {t('Новый диалог', 'New dialog')}
        </button>
      </PageHead>
      {newDialog && (
        <Editor
          title={t('Новый диалог', 'New dialog')}
          label={t('Открыть', 'Open')}
          wide={false}
          close={() => show(false)}
          submit={async (form) => {
            const name = get(form, 'dialog')
            if (dialogs.has(name)) throw new Error(t('Этот диалог уже есть.', 'Dialog already exists.'))
            switchDialog(name)
          }}
        >
          <Field
            label={t('Название диалога', 'Dialog name')}
            hint={t(
              'Латинские буквы, цифры, дефис или _. Диалог появится в списке после первого сообщения.',
              'Letters A–Z, digits, hyphens or _. The dialog is saved with your first message.',
            )}
          >
            <input name="dialog" required autoFocus maxLength={48} pattern="[a-zA-Z0-9_\-]{1,48}" />
          </Field>
        </Editor>
      )}
      <section className="panel stack chat">
        <p>
          {t(
            'Выберите агента и отметьте «Создать задачу», чтобы получить ответ. Вложение отправится с заданием. Без задачи сообщение останется заметкой.',
            'Select a model agent and check Create task to get a reply. Attachments go with the request. Otherwise the message stays a note.',
          )}
        </p>
        <div className="messages" ref={scroll}>
          {!data && !error && <Loading />}
          {messages?.length === 0 && <Empty title={t('Начните с сообщения', 'Start with a message')} />}
          {messages
            ?.slice()
            .reverse()
            .map((m) => {
              const recipient = agents.find((a) => a.id === m.agent_id)?.name || short(m.agent_id)
              const task = m.task
              const result = task?.result || task?.partial
              const reply =
                result &&
                typeof result === 'object' &&
                'text' in result &&
                typeof result.text === 'string'
                  ? result.text
                  : ''
              return (
                <Fragment key={m.id}>
                  <article>
                    <small>
                      {t('Вы', 'You')}
                      {recipient && ' → ' + recipient} · {dateTime(m.updated_at, t)}
                    </small>
                    <div className="prose">{m.text}</div>
                    {m.attachment && (
                      <details>
                        <summary>{m.attachment.name}</summary>
                        <pre>{m.attachment.text}</pre>
                      </details>
                    )}
                  </article>
                  {task && (
                    <article className="reply">
                      <div className="row wrap">
                        <b>{recipient}</b>
                        <Tag state={task.state} />
                        <button className="text" onClick={() => go('tasks', project?.id, task.id)}>
                          {task.state === 'approval'
                            ? t('К согласованию', 'Review request')
                            : t('Открыть задачу', 'Open task')}
                          {' · '}
                          {short(task.id)}
                        </button>
                      </div>
                      {reply && !task.result && (
                        <small>{t('Часть ответа · не итог', 'Partial response · not final')}</small>
                      )}
                      {reply && <div className="prose">{reply}</div>}
                      {task.error != null && <Failure error={asText(task.error)} />}
                    </article>
                  )}
                </Fragment>
              )
            })}
        </div>
        <Failure error={err || error} />
        <form ref={composer} className="stack" onSubmit={submit}>
          <textarea
            name="text"
            aria-label={t('Сообщение', 'Message')}
            disabled={busy}
            placeholder={t('Напишите сообщение…', 'Write a message…')}
            rows={3}
            required
            maxLength={18000}
          />
          <details>
            <summary>{t('Прикрепить текстовый файл', 'Attach text file')}</summary>
            <Field
              label={t(
                'TXT, MD, CSV или JSON до 12 КиБ, UTF-8',
                'TXT, MD, CSV or JSON up to 12 KiB, UTF-8',
              )}
            >
              <input
                ref={upload}
                type="file"
                name="attachment"
                accept=".txt,.md,.csv,.json"
                disabled={busy}
                onChange={(event) => attach(event.target.files?.[0]?.name || '')}
              />
            </Field>
          </details>
          {filename && (
            <div className="row wrap">
              <b>{filename}</b>
              <button
                type="button"
                className="text"
                disabled={busy}
                onClick={() => {
                  if (upload.current) upload.current.value = ''
                  attach('')
                }}
              >
                {t('Убрать файл', 'Remove file')}
              </button>
            </div>
          )}
          {canRun && create && modelAgent.provider === 'chatgpt_plan' && (
            <small>
              {t(
                'В ChatGPT также уйдёт часть предыдущей переписки с этим агентом в этом диалоге.',
                'ChatGPT will also receive part of your previous exchanges with this agent in this dialog.',
              )}
            </small>
          )}
          {canRun && create && <UsageNotice provider={modelAgent.provider} />}
          {canRun && create && usesPlan(modelAgent.provider) && (
            <small>
              {t(
                'Подтвердите обращение к модели в созданной задаче.',
                'Approve the model request in the created task.',
              )}
            </small>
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
