import { useState } from 'react'
import { ArrowRight, Bot, Copy, FolderOpen, Pencil, Plus, Users } from 'lucide-react'
import {
  asText,
  dateInput,
  dateTime,
  parseObject,
  short,
  type Agent,
  type Dict,
  type Project,
  type Team,
} from './domain'
import {
  Check,
  Editor,
  Empty,
  Failure,
  Field,
  Loading,
  PageHead,
  Tag,
  get,
  useApp,
  useProjectAgents,
  useProjectSource,
  useSource,
} from './ui'
import {
  connectionPath,
  modelRequest,
  providerName,
  selectable,
  usesPlan,
  type Connection,
} from './connection'
import { ModelFields, UsageNotice, useModels } from './Connections'

export function ProjectEditor({ p, close }: { p?: Project; close: () => void }) {
  const { t, api, go } = useApp()
  return (
    <Editor
      title={p ? t('Настройки проекта', 'Project settings') : t('Новый проект', 'New project')}
      close={close}
      submit={async (f) => {
        const due = get(f, 'due_at')
        const saved = await api<Project>(p ? '/projects/' + p.id : '/projects', p ? 'PATCH' : 'POST', {
          ...Object.fromEntries(f),
          budget: get(f, 'budget') ? Number(f.get('budget')) : null,
          due_at:
            due === dateInput(p?.due_at) ? p?.due_at || '' : due ? new Date(due).toISOString() : '',
        })
        if (!p) go('tasks', saved.id)
      }}
    >
      <Field label={t('Название', 'Name')}>
        <input name="name" required maxLength={160} autoFocus defaultValue={p?.name} />
      </Field>
      <Field label={t('Описание', 'Description')}>
        <textarea name="description" defaultValue={p?.description} />
      </Field>
      <Field label={t('Цель', 'Goal')} full={false}>
        <textarea name="goal" defaultValue={p?.goal} />
      </Field>
      <Field label={t('Требования', 'Requirements')} full={false}>
        <textarea name="requirements" defaultValue={p?.requirements} />
      </Field>
      <Field label={t('Этап', 'Stage')} full={false}>
        <input name="stage" defaultValue={p?.stage} />
      </Field>
      <Field label={t('Статус', 'Status')} full={false}>
        <select name="status" defaultValue={p?.status || 'active'}>
          <option value="active">{t('Активен', 'Active')}</option>
          <option value="paused">{t('Пауза', 'Paused')}</option>
          <option value="archived">{t('В архиве', 'Archived')}</option>
        </select>
      </Field>
      <Field label={t('Приоритет', 'Priority')} full={false}>
        <input name="priority" defaultValue={p?.priority || 'normal'} list="priorities" />
        <datalist id="priorities">
          <option value="high" />
          <option value="normal" />
          <option value="low" />
        </datalist>
      </Field>
      <Field label={t('Срок, местное время', 'Due, local time')} full={false}>
        <input type="datetime-local" name="due_at" defaultValue={dateInput(p?.due_at)} />
      </Field>
      <Field label={t('Бюджет', 'Budget')} full={false}>
        <input type="number" name="budget" min="0" step="any" defaultValue={p?.budget ?? ''} />
      </Field>
      <Field label={t('Уровень автономности', 'Autonomy')} full={false}>
        <input name="autonomy" defaultValue={p?.autonomy || 'manual'} />
      </Field>
      <Field
        label={t('Ограничения', 'Limits')}
        hint={t(
          'Поля планирования не заменяют настройки доступа, лимиты исполнителя и управление очередью.',
          'Planning fields do not replace access controls, worker limits or queue actions.',
        )}
      >
        <textarea name="limits" defaultValue={p?.limits} />
      </Field>
    </Editor>
  )
}

export function Projects() {
  const { projects, t, focus, go } = useApp()
  const [edit, setEdit] = useState(focus)
  const [query, setQuery] = useState('')
  const visible = projects.filter((p) =>
    (p.name + ' ' + p.description + ' ' + p.goal).toLowerCase().includes(query.toLowerCase()),
  )
  return (
    <>
      <PageHead
        title={t('Проекты', 'Projects')}
        subtitle={t('Цели, сроки и ограничения', 'Goals, deadlines and constraints')}
      >
        <button className="primary" onClick={() => setEdit('new')}>
          <Plus />
          {t('Новый проект', 'New project')}
        </button>
      </PageHead>
      {!!projects.length && (
        <input
          type="search"
          className="filter"
          placeholder={t('Найти проект', 'Find a project')}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
      )}
      <div className="cards">
        {visible.map((p) => (
          <article className="panel stack" key={p.id}>
            <div className="row">
              <div className="symbol">
                <FolderOpen />
              </div>
              <Tag state={p.status} />
              <div className="grow" />
              <button className="icon" aria-label={t('Изменить', 'Edit')} onClick={() => setEdit(p.id)}>
                <Pencil />
              </button>
            </div>
            <h2>{p.name}</h2>
            <p className="clamp">{p.goal || p.description || '—'}</p>
            <div className="grow" />
            <div className="pills">
              <span>{p.priority}</span>
              {p.stage && <span>{p.stage}</span>}
              {p.due_at && <span>{dateTime(p.due_at, t, true)}</span>}
            </div>
            <button onClick={() => go('tasks', p.id)}>
              {t('Открыть проект', 'Open project')}
              <ArrowRight />
            </button>
          </article>
        ))}
      </div>
      {!visible.length && (
        <Empty
          title={
            query ? t('Ничего не найдено', 'Nothing found') : t('Пока нет проектов', 'No projects yet')
          }
        />
      )}
      {edit && (
        <ProjectEditor p={projects.find((p) => p.id === edit)} close={() => setEdit(undefined)} />
      )}
    </>
  )
}

function ToolAccess({ config }: { config: Dict }) {
  const { t } = useApp()
  const { data, error } = useSource<{ tools: { name: string; description: string }[] }>('/tools')
  const [delegate, enable] = useState(config.can_delegate === true)
  const labels: Record<string, string> = {
    project_status: 'Состояние проекта',
    task_status: 'Состояние задачи',
    checkpoint: 'Сохранение промежуточного результата',
    delegate: 'Постановка подзадач',
  }
  return (
    <details className="full">
      <summary>{t('Доступ к инструментам Nexus', 'Nexus tool permissions')}</summary>
      <Failure error={error} />
      {!data && !error && <Loading />}
      {data && (
        <>
          <input type="hidden" name="tool_config" value="1" />
          {data.tools.map((tool) => (
            <label className="check" key={tool.name}>
              <input
                type="checkbox"
                name="tools"
                value={tool.name}
                defaultChecked={Array.isArray(config.tools) && config.tools.includes(tool.name)}
                onChange={(event) => {
                  if (tool.name === 'delegate') enable(event.target.checked)
                }}
              />
              {t(labels[tool.name] || tool.description, tool.description)} · {tool.name}
            </label>
          ))}
          {delegate && (
            <div className="grid2">
              <small className="full">
                {t(
                  'Делегировать можно только прямым подчинённым в команде с тем же провайдером. Каждая подзадача требует согласования и проверки.',
                  'Only direct reports on the same provider are eligible. Each subtask requires owner approval and review.',
                )}
              </small>
              <Field label={t('Глубина делегирования', 'Delegation depth')} full={false}>
                <input
                  type="number"
                  name="max_delegation_depth"
                  min={1}
                  max={3}
                  required
                  defaultValue={Number(config.max_delegation_depth) || 1}
                />
              </Field>
              <Field label={t('Максимум подзадач', 'Maximum subtasks')} full={false}>
                <input
                  type="number"
                  name="max_children"
                  min={1}
                  max={8}
                  required
                  defaultValue={Number(config.max_children) || 1}
                />
              </Field>
            </div>
          )}
        </>
      )}
    </details>
  )
}

function AgentEditor({
  agent: a,
  clone,
  close,
  plan,
}: {
  agent?: Agent
  clone: boolean
  close: () => void
  plan: boolean
}) {
  const { t, api, projects, project } = useApp()
  const patch = a && !clone
  const [provider, set] = useState(a?.provider || (plan ? 'chatgpt_plan' : 'none'))
  const model = ['openai', 'ollama'].includes(provider)
  const status = useSource<Connection>(connectionPath)
  const connected = status.error ? undefined : status.data
  const byPlan = usesPlan(provider)
  const catalog = useModels(byPlan && selectable(provider, connected))
  const available =
    catalog.models.length > 0 && (!patch || catalog.models.some((m) => m.id === a.model))
  const config = a?.provider === provider ? a.config : {}
  const tools = provider === 'chatgpt_plan'
  const advanced = Object.fromEntries(
    Object.entries(config).filter(
      ([key]) =>
        !tools || !['tools', 'can_delegate', 'max_delegation_depth', 'max_children'].includes(key),
    ),
  )
  return (
    <Editor
      blocked={!patch && (provider === 'openai' || (byPlan && !available))}
      title={patch ? t('Настройки агента', 'Agent settings') : t('Новый агент', 'New agent')}
      close={close}
      submit={async (f) => {
        const options = byPlan ? { ...advanced } : parseObject(get(f, 'config'), t)
        if (tools && f.has('tool_config')) {
          const requested = f.getAll('tools').map(String)
          options.tools = requested
          options.can_delegate = requested.includes('delegate')
          if (options.can_delegate) {
            options.max_delegation_depth = Number(f.get('max_delegation_depth'))
            options.max_children = Number(f.get('max_children'))
          }
        } else if (tools && Array.isArray(config.tools)) {
          for (const key of ['tools', 'can_delegate', 'max_delegation_depth', 'max_children'])
            if (key in config) options[key] = config[key]
        }
        const id = patch ? a.model : get(f, 'model')
        const effort = get(f, 'reasoning')
        if (byPlan && (available || !patch)) modelRequest(catalog.models, id, effort, t)
        if (byPlan && !available && f.has('enabled'))
          throw new Error(
            t(
              'Модель недоступна. Проверьте подключение или отключите профиль.',
              'Model unavailable. Check the connection or disable this profile.',
            ),
          )
        await api(patch ? '/agents/' + a.id : '/agents', patch ? 'PATCH' : 'POST', {
          name: get(f, 'name'),
          role: get(f, 'role'),
          description: get(f, 'description'),
          instructions: get(f, 'instructions'),
          provider,
          config: options,
          enabled: f.has('enabled'),
          project_id: patch ? a.project_id : get(f, 'project_id') || null,
          model: provider === 'none' ? '' : id,
          reasoning:
            patch && (provider === 'openai' || (byPlan && !available))
              ? a.reasoning
              : byPlan
                ? effort
                : '',
        })
      }}
    >
      <Field label={t('Имя', 'Name')} full={false}>
        <input
          name="name"
          maxLength={160}
          required
          autoFocus
          defaultValue={clone ? a?.name + t(' (копия)', ' (copy)') : a?.name}
        />
      </Field>
      <Field label={t('Роль', 'Role')} full={false}>
        <input name="role" defaultValue={a?.role || 'worker'} />
      </Field>
      <Field label={t('Доступен в', 'Available in')}>
        <select
          name="project_id"
          disabled={!!patch}
          defaultValue={a ? a.project_id || '' : project?.id || ''}
        >
          <option value="">{t('Все проекты', 'All projects')}</option>
          {projects.map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
        </select>
      </Field>
      <Field label={t('Описание', 'Description')}>
        <textarea name="description" defaultValue={a?.description} />
      </Field>
      <Field label={t('Провайдер', 'Provider')} full={false}>
        <select
          name="provider"
          disabled={!!patch}
          value={provider}
          onChange={(e) => set(e.target.value)}
        >
          <option value="none">{t('Без модели', 'No model')}</option>
          <option value="builtin">{t('Встроенный', 'Built-in')}</option>
          <option value="ollama">Ollama</option>
          <option value="chatgpt_plan" disabled={!selectable('chatgpt_plan', connected)}>
            {providerName('chatgpt_plan', t)}
          </option>
          <option value="codex" disabled={!selectable('codex', connected)}>
            Codex
          </option>
          {provider === 'openai' && (
            <option disabled value="openai">
              {t('OpenAI API · отключён', 'OpenAI API · disabled')}
            </option>
          )}
        </select>
      </Field>
      {byPlan && (
        <>
          <ModelFields
            key={provider}
            catalog={catalog}
            locked={!!patch}
            initialModel={provider === a?.provider ? a.model : undefined}
            initialEffort={provider === a?.provider ? a.reasoning : undefined}
          />
          <UsageNotice provider={provider} />
        </>
      )}
      {(!selectable('chatgpt_plan', connected) || !connected?.codex_available) && (
        <small className="full">
          {!selectable('chatgpt_plan', connected)
            ? t(
                'Для доступа к тарифу ChatGPT откройте «Подключения».',
                'Open Connections to enable your ChatGPT plan.',
              )
            : t('Исполнитель Codex не настроен.', 'Codex worker not configured.')}
        </small>
      )}
      {provider === 'openai' && <UsageNotice provider={provider} />}
      {provider === 'builtin' && (
        <Field label={t('Операция', 'Operation')} full={false}>
          <select name="model" disabled={!!patch} defaultValue={a?.model || 'digest'}>
            {['digest', 'stats', 'echo', 'extract'].map((k) => (
              <option key={k}>{k}</option>
            ))}
          </select>
        </Field>
      )}
      {model && (
        <Field label={t('Модель исполнителя', 'Worker model')} full={false}>
          <input
            key={provider}
            required
            name="model"
            disabled={!!patch}
            defaultValue={a?.provider === provider ? a.model : ''}
          />
        </Field>
      )}
      {patch && (
        <small className="full">
          {t(
            'Чтобы изменить проект, провайдера или модель, создайте нового агента или копию.',
            'To change the project, provider or model, create a new agent or duplicate this one.',
          )}
        </small>
      )}
      <Field label={t('Инструкции', 'Instructions')}>
        <textarea rows={4} name="instructions" defaultValue={a?.instructions} />
      </Field>
      {tools && <ToolAccess key={provider} config={config} />}
      {!byPlan && (
        <Field
          label={t('Параметры (JSON)', 'Configuration (JSON)')}
          hint={t(
            'Например, {"max_output_tokens":500}. Не вводите ключи API. Подключение провайдера и модель настраиваются отдельно на исполнителе.',
            'Example: {"max_output_tokens":500}. Do not enter API keys. Configure provider access and model separately on the worker.',
          )}
        >
          <textarea
            key={provider}
            className="mono"
            rows={3}
            name="config"
            defaultValue={asText(advanced)}
          />
        </Field>
      )}
      <Check
        label={t('Включён', 'Enabled')}
        name="enabled"
        checked={clone ? false : (a?.enabled ?? true)}
      />
    </Editor>
  )
}

export function Agents() {
  const { agents, t, projects, focus, go } = useApp()
  const [edit, setEdit] = useState(focus),
    [clone, setClone] = useState(false)
  function open(id: string, copy = false) {
    setEdit(id)
    setClone(copy)
  }
  return (
    <>
      <PageHead
        title={t('Агенты', 'Agents')}
        subtitle={t(
          'Профили и настройки. Включённый профиль не означает, что исполнитель подключён.',
          'Enabled profiles do not imply a connected worker.',
        )}
      >
        <button onClick={() => go('connections')}>{t('Подключения', 'Connections')}</button>
        <button className="primary" onClick={() => open('new')}>
          <Plus />
          {t('Новый агент', 'New agent')}
        </button>
      </PageHead>
      <div className="cards">
        {agents.map((a) => (
          <article className="panel stack" key={a.id}>
            <div className="row">
              <div className="symbol purple">
                <Bot />
              </div>
              <Tag state={a.enabled ? 'enabled' : 'disabled'} />
              <div className="grow" />
              <button
                className="icon"
                title={t('Создать копию', 'Duplicate')}
                aria-label={t('Создать копию', 'Duplicate')}
                onClick={() => open(a.id, true)}
              >
                <Copy />
              </button>
              <button className="icon" aria-label={t('Изменить', 'Edit')} onClick={() => open(a.id)}>
                <Pencil />
              </button>
            </div>
            <div>
              <h2>{a.name}</h2>
              <small>
                {a.role} ·{' '}
                {a.project_id
                  ? projects.find((p) => p.id === a.project_id)?.name || short(a.project_id)
                  : t('Все проекты', 'All projects')}
              </small>
            </div>
            <p className="clamp">{a.description || a.instructions || '—'}</p>
            <div className="grow" />
            <div className="pills">
              {[providerName(a.provider, t), a.model, a.reasoning].filter(Boolean).map((x, i) => (
                <span key={i}>{x}</span>
              ))}
            </div>
            <code className="subtle">{a.id}</code>
          </article>
        ))}
      </div>
      {!agents.length && <Empty title={t('Пока нет агентов', 'No agents yet')} />}
      {edit && (edit === 'new' || edit === 'new-plan' || agents.some((a) => a.id === edit)) && (
        <AgentEditor
          plan={edit === 'new-plan'}
          agent={agents.find((a) => a.id === edit)}
          clone={clone}
          close={() => setEdit(undefined)}
        />
      )}
    </>
  )
}

function TeamEditor({ team, clone, close }: { team?: Team; clone: boolean; close: () => void }) {
  const { t, api, project } = useApp()
  const agents = useProjectAgents()
  const [members, setMembers] = useState(team?.members || [])
  const patch = team && !clone
  const labels: Record<string, string> = {
    leader: 'Руководитель',
    backup: 'Резерв',
    worker: 'Исполнитель',
    auditor: 'Проверяющий',
    specialist: 'Специалист',
  }
  return (
    <Editor
      title={patch ? t('Состав команды', 'Team members') : t('Новая команда', 'New team')}
      close={close}
      submit={async (f) => {
        await api(
          '/projects/' + project!.id + '/teams' + (patch ? '/' + team.id : ''),
          patch ? 'PATCH' : 'POST',
          {
            name: get(f, 'name'),
            description: get(f, 'description'),
            members,
            template: f.has('template'),
          },
        )
      }}
    >
      <Field label={t('Название', 'Team name')}>
        <input name="name" required autoFocus defaultValue={clone ? '' : team?.name} />
      </Field>
      <Field label={t('Описание', 'Description')}>
        <textarea name="description" defaultValue={team?.description} />
      </Field>
      <Check name="template" checked={!!(team?.template && !clone)} label={t('Шаблон', 'Template')} />
      <div className="full stack">
        <h3>{t('Участники и подчинение', 'Members and reporting lines')}</h3>
        {!agents.length && (
          <p>{t('Сначала создайте агентов для проекта.', 'Add agents to your project first.')}</p>
        )}
        {agents.map((a) => {
          const item = members.find((m) => m.agent_id === a.id)
          const update = (v: Partial<Team['members'][number]>) =>
            setMembers(members.map((m) => (m === item ? { ...m, ...v } : m)))
          return (
            <div className="team-line" key={a.id}>
              <label className="check">
                <input
                  type="checkbox"
                  checked={!!item}
                  onChange={(e) =>
                    setMembers(
                      e.target.checked
                        ? [...members, { agent_id: a.id, role: 'worker' }]
                        : members
                            .filter((m) => m !== item)
                            .map((m) => (m.parent_id === a.id ? { ...m, parent_id: null } : m)),
                    )
                  }
                />
                {a.name}
              </label>
              {item && (
                <>
                  <select
                    aria-label={t('Роль', 'Role')}
                    value={item.role}
                    onChange={(e) => update({ role: e.target.value })}
                  >
                    {Object.keys(labels).map((k) => (
                      <option key={k} value={k}>
                        {t(labels[k], k)}
                      </option>
                    ))}
                  </select>
                  <select
                    aria-label={t('Руководитель', 'Reports to')}
                    value={item.parent_id || ''}
                    onChange={(e) => update({ parent_id: e.target.value || null })}
                  >
                    <option value="">{t('Без руководителя', 'No manager')}</option>
                    {members
                      .filter((m) => m !== item)
                      .map((m) => (
                        <option key={m.agent_id} value={m.agent_id}>
                          {agents.find((a) => a.id === m.agent_id)?.name || short(m.agent_id)}
                        </option>
                      ))}
                  </select>
                </>
              )}
            </div>
          )
        })}
      </div>
    </Editor>
  )
}

export function Teams() {
  const { t, agents, project, focus } = useApp()
  const { data, error } = useProjectSource<Team[]>('teams')
  const [edit, set] = useState(focus),
    [clone, setClone] = useState(false)
  function open(id: string, copy = false) {
    setClone(copy)
    set(id)
  }
  const name = (id: string) => agents.find((a) => a.id === id)?.name || short(id)
  return (
    <>
      <PageHead title={t('Команды', 'Teams')} subtitle={project?.name}>
        <button className="primary" onClick={() => open('new')}>
          <Plus />
          {t('Новая команда', 'New team')}
        </button>
      </PageHead>
      <Failure error={error} />
      {!data && !error && <Loading />}
      {!data?.length && data && (
        <Empty title={t('В проекте пока нет команд', 'No teams in this project')} />
      )}
      <div className="cards">
        {data?.map((team) => (
          <article className="panel stack" key={team.id}>
            <div className="row">
              <div className="symbol">
                <Users />
              </div>
              {team.template && <small>{t('Шаблон', 'Template')}</small>}
              <div className="grow" />
              <button
                className="icon"
                aria-label={t('Создать копию', 'Duplicate')}
                onClick={() => open(team.id, true)}
              >
                <Copy />
              </button>
              <button className="icon" aria-label={t('Изменить', 'Edit')} onClick={() => open(team.id)}>
                <Pencil />
              </button>
            </div>
            <h2>{team.name}</h2>
            <p>{team.description}</p>
            {team.members.map((m) => (
              <div className="line" key={m.agent_id}>
                <b>{name(m.agent_id)}</b>
                <small>
                  {m.role}
                  {m.parent_id && ' → ' + name(m.parent_id)}
                </small>
              </div>
            ))}
          </article>
        ))}
      </div>
      {edit && data && (
        <TeamEditor
          team={data.find((team) => team.id === edit)}
          clone={clone}
          close={() => set(undefined)}
        />
      )}
    </>
  )
}
