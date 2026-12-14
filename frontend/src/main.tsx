import { createRoot } from 'react-dom/client'
import { lazy, Suspense, useState, useEffect, useCallback, type ReactNode, type FormEvent } from 'react'
import {
  ArrowRight,
  BookOpen,
  Bot,
  CheckCheck,
  ChevronDown,
  FolderKanban,
  Globe2,
  History,
  KeyRound,
  LayoutDashboard,
  ListChecks,
  LockKeyhole,
  LogOut,
  Menu,
  MessageCircle,
  Moon,
  Plug,
  RefreshCw,
  Search,
  Sun,
  UsersRound,
  Workflow,
  Gauge,
  type LucideIcon,
} from 'lucide-react'
import '@fontsource-variable/manrope'
import '@fontsource-variable/jetbrains-mono'
import './styles.css'
import { Failure, Loading, Modal, Workspace, request, useApp, useSource, type Page } from './ui'
import type { Agent, Hit, Project, Translate } from './domain'
import { Dashboard, Events, Usage } from './Monitor'
import { Agents, Projects, Teams } from './Catalog'
import { Connections } from './Connections'
import { Tasks } from './Tasks'
import { Knowledge, Messages } from './Library'
const Workflows = lazy(() => import('./Workflows'))

const pages: Record<Page, [LucideIcon, string, string]> = {
  home: [LayoutDashboard, 'Обзор', 'Overview'],
  projects: [FolderKanban, 'Проекты', 'Projects'],
  agents: [Bot, 'Агенты', 'Agents'],
  tasks: [ListChecks, 'Задачи', 'Tasks'],
  workflows: [Workflow, 'Процессы', 'Workflows'],
  teams: [UsersRound, 'Команды', 'Teams'],
  messages: [MessageCircle, 'Чат проекта', 'Project chat'],
  knowledge: [BookOpen, 'База знаний', 'Knowledge'],
  connections: [Plug, 'Подключения', 'Connections'],
  events: [History, 'События', 'Events'],
  resources: [Gauge, 'Ресурсы', 'Resources'],
}
const localPages: Page[] = ['tasks', 'workflows', 'teams', 'messages', 'knowledge']
const titles = (p: Page, t: Translate) => t(pages[p][1], pages[p][2])

function Logo() {
  return (
    <div className="logo">
      <svg width="34" height="34" viewBox="0 0 36 36" aria-hidden="true">
        <rect width="36" height="36" rx="11" fill="#8bf0ca" />
        <path
          d="M9 26V10L27 26V10"
          fill="none"
          stroke="#102a2b"
          strokeWidth="4"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <circle cx="18" cy="18" r="3.6" fill="#fff" stroke="#102a2b" strokeWidth="2" />
      </svg>
      Nexus <span>AI</span>
    </div>
  )
}

function Login({
  t,
  signIn,
  options,
}: {
  t: Translate
  signIn: (token: string) => void
  options: ReactNode
}) {
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    if (busy) return
    const token = String(new FormData(e.currentTarget).get('token')).trim()
    if (!token) return
    setBusy(true)
    setError('')
    try {
      await request(token, '/dashboard')
      signIn(token)
    } catch (e) {
      const err = e as Error
      setError(
        ['401', '403'].includes(err.name)
          ? t('Токен не подошёл. Проверьте ключ владельца.', 'Check your owner token and try again.')
          : t('Не удалось подключиться: ', 'Connection failed: ') + err.message,
      )
      setBusy(false)
    }
  }
  return (
    <main className="login">
      <div className="login-tools row">{options}</div>
      <section className="login-card">
        <div className="cover">
          <Logo />
          <svg className="orbit" viewBox="0 0 400 300" aria-hidden="true">
            <defs>
              <radialGradient id="light">
                <stop stopColor="#79ffdf" stopOpacity=".2" />
                <stop offset="1" stopColor="#79ffdf" stopOpacity="0" />
              </radialGradient>
            </defs>
            <circle cx="200" cy="150" r="150" fill="url(#light)" />
            {[0, 60, 120].map((d) => (
              <g key={d} transform={'rotate(' + d + ' 200 150)'}>
                <ellipse
                  cx="200"
                  cy="150"
                  rx="146"
                  ry="67"
                  stroke="#72e3c3"
                  strokeWidth="1.2"
                  fill="none"
                />
                <circle cx="54" cy="150" r="8" fill="#9ffbd7" />
                <circle cx="346" cy="150" r="5" fill="#fff" />
              </g>
            ))}
            <circle cx="200" cy="150" r="22" fill="#9ffbd7" />
            <circle cx="200" cy="150" r="12" fill="#16373b" />
          </svg>
          <strong>{t('Управление ИИ-агентами', 'AI agent workspace')}</strong>
        </div>
        <form onSubmit={submit} className="stack login-form">
          <div className="symbol">
            <LockKeyhole />
          </div>
          <h1>{t('Вход в Nexus', 'Sign in to Nexus')}</h1>
          <p>
            {t(
              'Введите токен владельца из конфигурации сервера.',
              'Enter the owner token from the server configuration.',
            )}
          </p>
          <label className="field">
            {t('Токен владельца', 'Owner token')}
            <span className="credential">
              <KeyRound />
              <input
                autoFocus
                name="token"
                autoComplete="off"
                type="password"
                required
                placeholder="••••••••••••••••"
              />
            </span>
          </label>
          <Failure error={error} />
          <button className="primary" disabled={busy}>
            {busy ? t('Проверка…', 'Checking…') : t('Войти', 'Sign in')}
            <ArrowRight />
          </button>
          <small>
            {t(
              'Токен хранится только в памяти страницы. После обновления потребуется повторный вход.',
              'The token stays in memory. Reloading the page signs you out.',
            )}
          </small>
        </form>
      </section>
    </main>
  )
}

function Finder({ close }: { close: () => void }) {
  const { go, t } = useApp()
  const [q, setQ] = useState(''),
    [term, setTerm] = useState('')
  useEffect(() => {
    const id = window.setTimeout(() => setTerm(q.trim()), 220)
    return () => clearTimeout(id)
  }, [q])
  const { data, error } = useSource<Hit[]>(term ? '/search?q=' + encodeURIComponent(term) : null)
  const kinds: Record<string, Page> = {
    project: 'projects',
    agent: 'agents',
    task: 'tasks',
    workflow: 'workflows',
    knowledge: 'knowledge',
    teams: 'teams',
    team: 'teams',
    message: 'messages',
  }
  return (
    <Modal close={close} title={t('Глобальный поиск', 'Global search')}>
      <div className="modal-body stack">
        <input
          aria-label={t('Поиск', 'Search')}
          autoFocus
          maxLength={160}
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder={t('Название, текст или тег', 'Name, text or tag')}
        />
        <Failure error={error} />
        {term &&
          term === q.trim() &&
          (!data && !error ? (
            <Loading />
          ) : data?.length === 0 ? (
            <p>{t('Ничего не найдено', 'Nothing found')}</p>
          ) : (
            data?.map((r) => {
              const page = kinds[r.kind] || 'projects'
              return (
                <button
                  key={r.kind + r.id}
                  className="result"
                  onClick={() => {
                    go(page, r.project_id, r.id)
                    close()
                  }}
                >
                  <small>{titles(page, t)}</small>
                  <b>{r.title}</b>
                  <p>{r.summary}</p>
                </button>
              )
            })
          ))}
      </div>
    </Modal>
  )
}

function Desk({
  token,
  t,
  dark,
  signOut,
  options,
}: {
  token: string
  t: Translate
  dark: boolean
  signOut: () => void
  options: ReactNode
}) {
  const [route, setRoute] = useState<{ page: Page; projectId?: string; focus?: string; seq: number }>({
    page: 'home',
    seq: 0,
  })
  const [epoch, update] = useState(0),
    [mobile, setMobile] = useState(false),
    [search, setSearch] = useState(false)
  const [toast, notice] = useState('')
  const { page, projectId, focus } = route
  const api = useCallback(
    async <T,>(path: string, method?: string, body?: unknown, signal?: AbortSignal) => {
      try {
        return await request<T>(token, path, method, body, signal)
      } catch (e) {
        // Provider 401s are not a Nexus session expiry.
        if ((e as Error).name === '401' && !path.startsWith('/connections/chatgpt/')) signOut()
        throw e
      }
    },
    [signOut, token],
  )
  const refresh = () => update((s) => s + 1)
  const go = (page: Page, id?: string, focus?: string) => {
    if (
      document.querySelector('[data-unsaved="true"]') &&
      !window.confirm(t('Выйти без сохранения процесса?', 'Discard unsaved workflow changes?'))
    )
      return
    setRoute((prev) => ({ page, projectId: id || prev.projectId, focus, seq: prev.seq + 1 }))
    setMobile(false)
    window.scrollTo({ top: 0 })
  }
  useEffect(() => {
    if (!toast) return
    const id = window.setTimeout(() => notice(''), 4200)
    return () => clearTimeout(id)
  }, [toast])
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (
        (e.ctrlKey || e.metaKey) &&
        e.key.toLowerCase() === 'k' &&
        !document.querySelector('dialog[open]')
      ) {
        e.preventDefault()
        setSearch(true)
      }
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [])
  return (
    <Workspace.Provider
      value={{ api, t, dark, go, refresh, epoch, focus, projects: [], agents: [], notice }}
    >
      <DataDesk
        page={page}
        projectId={projectId}
        routeKey={route.seq}
        mobile={mobile}
        setMobile={setMobile}
        signOut={signOut}
        options={options}
        setSearch={setSearch}
      />
      {search && <Finder close={() => setSearch(false)} />}
      {toast && (
        <div className="toast" role="status">
          <CheckCheck />
          {toast}
        </div>
      )}
    </Workspace.Provider>
  )
}

function DataDesk({
  page,
  projectId,
  routeKey,
  mobile,
  setMobile,
  signOut,
  options,
  setSearch,
}: {
  page: Page
  projectId?: string
  routeKey: number
  mobile: boolean
  setMobile: (v: boolean) => void
  signOut: () => void
  options: ReactNode
  setSearch: (v: boolean) => void
}) {
  const ctx = useApp()
  const { t, go, refresh } = ctx
  const p = useSource<Project[]>('/projects', 30000),
    a = useSource<Agent[]>('/agents', 30000)
  const projects = p.data || [],
    agents = a.data || []
  const [initialId, remember] = useState<string>()
  const wanted = projectId || initialId
  const project = wanted
    ? projects.find((r) => r.id === wanted)
    : projects.find((r) => r.status === 'active') || projects.at(0)
  useEffect(() => {
    if (!initialId && project) remember(project.id)
  }, [initialId, project])
  const nav = (names: Page[]) =>
    names.map((name) => {
      const Icon = pages[name][0]
      return (
        <button
          key={name}
          className={page === name ? 'selected' : ''}
          aria-current={page === name ? 'page' : undefined}
          onClick={() => go(name)}
        >
          <Icon />
          {titles(name, t)}
        </button>
      )
    })
  const side = (
    <nav>
      {nav(['home', 'projects', 'agents'])}
      <div className="caption">{t('Рабочий проект', 'Project')}</div>
      <div className="switcher">
        <select
          aria-label={t('Рабочий проект', 'Project')}
          disabled={!project}
          value={project?.id || ''}
          onChange={(e) => go(localPages.includes(page) ? page : 'tasks', e.target.value)}
        >
          {!project && <option value="">{t('Нет проектов', 'No projects')}</option>}
          {projects.map((r) => (
            <option key={r.id} value={r.id}>
              {r.name}
            </option>
          ))}
        </select>
        <ChevronDown />
      </div>
      {nav(localPages)}
      <div className="caption">{t('Система', 'System')}</div>
      {nav(['connections', 'events', 'resources'])}
      <div className="grow" />
      <button onClick={signOut}>
        <LogOut />
        {t('Выйти', 'Sign out')}
      </button>
    </nav>
  )
  const PageComponent = {
    home: Dashboard,
    projects: Projects,
    tasks: Tasks,
    agents: Agents,
    teams: Teams,
    knowledge: Knowledge,
    messages: Messages,
    workflows: Workflows,
    connections: Connections,
    events: Events,
    resources: Usage,
  }[page]
  return (
    <Workspace.Provider value={{ ...ctx, projects, agents, project }}>
      <aside className="sidebar">
        <Logo />
        {side}
      </aside>
      {mobile && (
        <Modal close={() => setMobile(false)} title="Nexus AI">
          {side}
        </Modal>
      )}
      <div className="workspace">
        <header>
          <button className="icon menu" aria-label={t('Меню', 'Menu')} onClick={() => setMobile(true)}>
            <Menu />
          </button>
          <button className="search" onClick={() => setSearch(true)}>
            <Search />
            <span>{t('Поиск по всем проектам', 'Search all projects')}</span>
            <kbd>Ctrl K</kbd>
          </button>
          <div className="grow" />
          <button
            className="icon"
            aria-label={t('Обновить', 'Refresh')}
            title={t('Обновить', 'Refresh')}
            onClick={refresh}
          >
            <RefreshCw />
          </button>
          {options}
        </header>
        <main className="content">
          <Failure error={p.error || a.error} />
          {(!p.data || (wanted && !project && localPages.includes(page))) && !p.error ? (
            <Loading />
          ) : localPages.includes(page) && !project ? (
            <div className="panel stack">
              <h2>{t('Сначала создайте проект', 'Start with a project')}</h2>
              <button className="primary fit" onClick={() => go('projects', undefined, 'new')}>
                {t('Новый проект', 'New project')}
              </button>
            </div>
          ) : (
            <Suspense fallback={<Loading />}>
              <PageComponent key={routeKey} />
            </Suspense>
          )}
        </main>
      </div>
    </Workspace.Provider>
  )
}

function App() {
  const [token, login] = useState('')
  const [callback, finish] = useState(() =>
    new URLSearchParams(window.location.search).get('connection'),
  )
  const signOut = useCallback(() => login(''), [])
  const [en, setEn] = useState(localStorage.getItem('nexus:lang') === 'en')
  const [dark, setDark] = useState(localStorage.getItem('nexus:theme') === 'dark')
  const t: Translate = useCallback((ru, enLabel) => (en ? enLabel : ru), [en])
  useEffect(() => {
    document.documentElement.lang = en ? 'en' : 'ru'
    document.documentElement.dataset.theme = dark ? 'dark' : 'light'
    localStorage.setItem('nexus:lang', en ? 'en' : 'ru')
    localStorage.setItem('nexus:theme', dark ? 'dark' : 'light')
  }, [en, dark])
  const options = (
    <>
      <button
        className="icon"
        aria-label={t('Сменить тему', 'Switch theme')}
        onClick={() => setDark(!dark)}
      >
        {dark ? <Sun /> : <Moon />}
      </button>
      <button className="language" aria-label={en ? 'Русский' : 'English'} onClick={() => setEn(!en)}>
        <Globe2 />
        {en ? 'EN' : 'RU'}
      </button>
    </>
  )
  if (callback === 'updated' || callback === 'error')
    return (
      <main className="login">
        <section className="panel stack">
          <h2>
            {callback === 'updated'
              ? t('Вход через ChatGPT завершён', 'ChatGPT sign-in finished')
              : t('Вход отменён или не удался', 'Sign-in cancelled or unsuccessful')}
          </h2>
          <p>
            {t(
              'Закройте эту вкладку и проверьте статус в разделе «Подключения» в исходной вкладке Nexus.',
              'Close this tab and check Connections in the original Nexus tab.',
            )}
          </p>
          <button
            className="fit"
            onClick={() => {
              window.history.replaceState(null, '', '/')
              finish(null)
            }}
          >
            {t('Открыть Nexus здесь', 'Open Nexus here')}
          </button>
        </section>
      </main>
    )
  return token ? (
    <Desk t={t} token={token} dark={dark} signOut={signOut} options={options} />
  ) : (
    <Login t={t} signIn={login} options={options} />
  )
}
createRoot(document.getElementById('root')!).render(<App />)
