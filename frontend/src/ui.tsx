import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
  type FormEvent,
} from 'react'
import { CircleAlert, Inbox, LoaderCircle, X } from 'lucide-react'
import { connectionPath, providerName } from './connection'
import { asText, statusLabel, type Agent, type Project, type Translate } from './domain'

export async function request<T>(
  token: string,
  path: string,
  method = 'GET',
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch('/api' + path, {
    method,
    signal,
    cache: 'no-store',
    redirect: 'error',
    // Only the loopback OAuth start sets an HTTP-only cookie scoped to /auth/callback.
    credentials: path === connectionPath + '/start' ? 'same-origin' : 'omit',
    headers: {
      Authorization: 'Bearer ' + token,
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const content = await response.text()
  let data
  try {
    data = content ? JSON.parse(content) : null
  } catch {
    throw new Error('HTTP ' + response.status + ' · API: invalid JSON')
  }
  if (!response.ok) {
    const error = new Error(
      asText(data?.detail || data?.error || data?.message || response.statusText).slice(0, 600),
    )
    error.name = String(response.status)
    throw error
  }
  return data
}
export type Page =
  | 'home'
  | 'projects'
  | 'tasks'
  | 'agents'
  | 'teams'
  | 'messages'
  | 'knowledge'
  | 'workflows'
  | 'connections'
  | 'events'
  | 'resources'
type Context = {
  t: Translate
  dark: boolean
  project?: Project
  projects: Project[]
  agents: Agent[]
  focus?: string
  api: <T = unknown>(path: string, method?: string, body?: unknown, signal?: AbortSignal) => Promise<T>
  go: (page: Page, projectId?: string, focus?: string) => void
  notice: (text: string) => void
  epoch: number
  refresh: () => void
}
export const Workspace = createContext<Context>(null!)
export const useApp = () => useContext(Workspace)
export function useSource<T>(path: string | null, poll = 0, revision = 0) {
  const { api, epoch } = useApp()
  const [load, set] = useState<{ path: string | null; data?: T; error?: string }>({ path: null })
  useEffect(() => {
    if (!path) {
      set({ path: null })
      return
    }
    const controller = new AbortController()
    let timer: number
    const get = async () => {
      try {
        const data = await api<T>(path, 'GET', undefined, controller.signal)
        if (!controller.signal.aborted) set({ path, data })
      } catch (e) {
        if (!controller.signal.aborted)
          set((prev) => ({
            path,
            data: prev.path === path ? prev.data : undefined,
            error: (e as Error).message,
          }))
      }
      if (poll && !controller.signal.aborted) timer = window.setTimeout(get, poll)
    }
    get()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [api, path, poll, epoch, revision])
  return load.path === path ? load : { data: undefined, error: undefined }
}
export function useProjectSource<T>(path: string, poll = 0) {
  const { project } = useApp()
  return useSource<T>(project ? '/projects/' + project.id + '/' + path : null, poll)
}
export function useProjectAgents() {
  const { agents, project } = useApp()
  return agents.filter((a) => !a.project_id || a.project_id === project?.id)
}
export function PageHead({
  title,
  subtitle,
  children,
}: {
  title: string
  subtitle?: string
  children?: ReactNode
}) {
  return (
    <div className="page-head">
      <div>
        <h1>{title}</h1>
        {subtitle && <p>{subtitle}</p>}
      </div>
      <div className="row wrap">{children}</div>
    </div>
  )
}
export function Empty({
  title,
  hint,
  children,
}: {
  title: string
  hint?: string
  children?: ReactNode
}) {
  return (
    <div className="empty">
      <Inbox size={30} />
      <h3>{title}</h3>
      {hint && <p>{hint}</p>}
      {children}
    </div>
  )
}
export function Failure({ error }: { error?: string }) {
  if (!error) return null
  return (
    <div className="failure" role="alert">
      <CircleAlert size={17} />
      {error}
    </div>
  )
}
export function Loading() {
  const { t } = useApp()
  return (
    <div className="loading" role="status">
      <LoaderCircle size={18} className="spin" />
      {t('Загрузка', 'Loading')}
    </div>
  )
}
export function Tag({ state }: { state: string }) {
  const { t } = useApp()
  return <span className={'tag s-' + state}>{statusLabel(state, t)}</span>
}
export function Modal({
  title,
  close,
  children,
  wide = false,
}: {
  title: string
  close: () => void
  children: ReactNode
  wide?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const { t } = useApp()
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return (
    <dialog
      className={wide ? 'wide' : ''}
      ref={ref}
      aria-label={title}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
    >
      <div className="modal-head">
        <h2>{title}</h2>
        <button aria-label={t('Закрыть', 'Close')} className="icon" onClick={close}>
          <X />
        </button>
      </div>
      {children}
    </dialog>
  )
}
export function Editor({
  title,
  children,
  close,
  submit,
  label,
  blocked = false,
  wide = true,
}: {
  title: string
  children: ReactNode
  close: () => void
  submit: (data: FormData) => Promise<void>
  label?: string
  blocked?: boolean
  wide?: boolean
}) {
  const { refresh, t } = useApp()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    if (busy || blocked) return
    setBusy(true)
    setError('')
    try {
      await submit(new FormData(e.currentTarget))
      refresh()
      close()
    } catch (e) {
      setError((e as Error).message)
      setBusy(false)
    }
  }
  return (
    <Modal
      title={title}
      close={() => {
        if (!busy) close()
      }}
      wide={wide}
    >
      <form onSubmit={save}>
        <div className="modal-body grid2">{children}</div>
        <Failure error={error} />
        <div className="modal-foot">
          <button type="button" disabled={busy} onClick={close}>
            {t('Отмена', 'Cancel')}
          </button>
          <button className="primary" disabled={busy || blocked}>
            {busy && <LoaderCircle className="spin" />}
            {label || t('Сохранить', 'Save')}
          </button>
        </div>
      </form>
    </Modal>
  )
}
export function Field({
  label,
  children,
  full = true,
  hint,
}: {
  label: string
  children: ReactNode
  full?: boolean
  hint?: string
}) {
  return (
    <label className={'field ' + (full ? 'full' : '')}>
      {label}
      {children}
      {hint && <small>{hint}</small>}
    </label>
  )
}
export function Check({
  label,
  name,
  checked = false,
}: {
  label: string
  name: string
  checked?: boolean
}) {
  return (
    <label className="check">
      <input type="checkbox" name={name} defaultChecked={checked} />
      {label}
    </label>
  )
}
export const get = (form: FormData, name: string) => String(form.get(name) ?? '').trim()
export function AgentOptions({ agents, placeholder }: { agents: Agent[]; placeholder?: string }) {
  const { t } = useApp()
  return (
    <>
      {placeholder && <option value="">{placeholder}</option>}
      {agents.map((a) => (
        <option key={a.id} disabled={!a.enabled} value={a.id}>
          {a.name} · {providerName(a.provider, t)}
          {a.model && '/' + a.model}
        </option>
      ))}
    </>
  )
}
export function Json({ value }: { value: unknown }) {
  return <pre>{asText(value)}</pre>
}
