import { useEffect, useState, type FormEvent } from 'react'
import { Bot, ExternalLink, LoaderCircle, Pause, Play, Plug } from 'lucide-react'
import { Failure, Field, Loading, Modal, PageHead, get, useApp, useSource } from './ui'
import {
  authorizationUrl,
  canRunPlan,
  connectionPath,
  efforts,
  modelRequest,
  selectable,
  usesPlan,
  type Account,
  type Connection,
  type Model,
} from './connection'

export function ManageUsage() {
  const { t } = useApp()
  return (
    <a href="https://chatgpt.com/settings/usage" target="_blank" rel="noopener noreferrer">
      <ExternalLink />
      {t('Лимиты и расходы ChatGPT', 'Manage usage')}
    </a>
  )
}

export function UsageNotice({ provider }: { provider?: string }) {
  const { t } = useApp()
  if (usesPlan(provider))
    return (
      <div className="row wrap full">
        <strong>{t('Используется тариф ChatGPT', 'Using ChatGPT plan')}</strong>
        <ManageUsage />
        <small>
          {t(
            'Запрос уйдёт в OpenAI и может израсходовать лимит тарифа или кредиты.',
            'Requests go to OpenAI and may consume plan usage or credits.',
          )}
        </small>
      </div>
    )
  if (provider === 'openai')
    return (
      <div className="full warn">
        {t(
          'Платный OpenAI API отключён в этой версии. Используйте другой профиль.',
          'Paid OpenAI API access is disabled in this release. Use another profile.',
        )}
      </div>
    )
  return null
}

export function useModels(enabled: boolean) {
  const { data, error } = useSource<{ models: Model[] }>(enabled ? connectionPath + '/models' : null)
  const models =
    enabled && !error && Array.isArray(data?.models)
      ? data.models.filter((m) => typeof m?.id === 'string' && m.id)
      : []
  return { models, error, loading: enabled && !error && !data }
}

export function ModelFields({
  catalog,
  initialModel,
  initialEffort,
  locked,
  disabled,
}: {
  catalog: ReturnType<typeof useModels>
  initialModel?: string
  initialEffort?: string
  locked?: boolean
  disabled?: boolean
}) {
  const { t } = useApp()
  const [id, select] = useState(initialModel || '')
  const { models, loading, error } = catalog
  const selected = models.find((m) => m.id === id)
  const levels = efforts(selected)
  const saved = initialModel === id && initialEffort && initialEffort !== 'auto' ? initialEffort : ''
  return (
    <>
      <Field label={t('Модель', 'Model')} full={false}>
        <select
          name="model"
          disabled={locked || disabled || !models.length}
          required
          value={selected || locked ? id : ''}
          onChange={(event) => select(event.target.value)}
        >
          <option value="">{t('Выберите модель', 'Select model')}</option>
          {locked && !selected && <option value={id}>{id}</option>}
          {models.map((model) => (
            <option key={model.id} value={model.id}>
              {model.display_name && model.display_name !== model.id
                ? model.display_name + ' · ' + model.id
                : model.id}
            </option>
          ))}
        </select>
      </Field>
      <Field label={t('Уровень рассуждения', 'Reasoning effort')} full={false}>
        <select
          key={id + ':' + levels.join(',')}
          name="reasoning"
          disabled={disabled || !levels.length}
          defaultValue={saved && levels.includes(saved) ? saved : ''}
        >
          <option value="">{t('По умолчанию', 'Default')}</option>
          {levels.map((level) => (
            <option key={level}>{level}</option>
          ))}
        </select>
      </Field>
      <div className="full">
        {loading ? (
          <Loading />
        ) : error ? (
          <Failure error={error} />
        ) : !models.length ? (
          <p>{t('Каталог моделей недоступен.', 'Model catalog unavailable.')}</p>
        ) : id && !selected ? (
          <p>{t('Этой модели больше нет в каталоге.', 'This model is no longer listed.')}</p>
        ) : selected?.context_window ? (
          <small>
            {t('Контекст, токенов: ', 'Context window, tokens: ')}
            {selected.context_window}
          </small>
        ) : null}
      </div>
    </>
  )
}

type ProbeResult = {
  provider: string
  model: string
  text: string
  usage_status: string
  usage?: { total_tokens?: number }
}

function Catalog({
  ready,
  generation,
  refresh,
}: {
  ready: boolean
  generation: string
  refresh: () => void
}) {
  const { t, api, go } = useApp()
  const catalog = useModels(true)
  const [result, show] = useState<ProbeResult>()
  const [error, fail] = useState('')
  const [busy, setBusy] = useState(false)
  async function probe(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!ready || busy) return
    const form = new FormData(event.currentTarget)
    fail('')
    show(undefined)
    try {
      const body = modelRequest(catalog.models, get(form, 'model'), get(form, 'reasoning'), t)
      if (
        !window.confirm(
          t(
            'Отправить один тестовый запрос в OpenAI? Он расходует лимит ChatGPT или кредиты.',
            'Send one test request to OpenAI? It consumes ChatGPT plan usage or credits.',
          ),
        )
      )
        return
      setBusy(true)
      const response = await api<ProbeResult>(connectionPath + '/probe', 'POST', {
        ...body,
        generation,
      })
      if (response?.provider !== 'chatgpt_plan' || !response.model || !response.text?.trim())
        throw new Error(t('Ответ модели не подтверждён.', 'Model response not confirmed.'))
      show(response)
    } catch (error) {
      fail((error as Error).message)
    } finally {
      refresh()
      setBusy(false)
    }
  }
  return (
    <section className="panel stack">
      <div className="line wrap">
        <h2>{t('Модели тарифа', 'Plan models')}</h2>
        <button disabled={!catalog.models.length} onClick={() => go('agents', undefined, 'new-plan')}>
          <Bot />
          {t('Создать агента', 'Create agent')}
        </button>
      </div>
      <form
        className="grid2"
        onSubmit={probe}
        onChange={() => {
          show(undefined)
          fail('')
        }}
      >
        <ModelFields catalog={catalog} disabled={busy} />
        <UsageNotice provider="chatgpt_plan" />
        <div className="row wrap full">
          <button className="primary" disabled={!ready || busy || !catalog.models.length}>
            {busy ? <LoaderCircle className="spin" /> : <Play />}
            {t('Проверить модель', 'Test model')}
          </button>
          {!ready && (
            <small>
              {t('Проверьте разрешение и лимиты Nexus.', 'Check permissions and Nexus limits.')}
            </small>
          )}
        </div>
      </form>
      <Failure error={error} />
      {result && (
        <div role="status">
          <h3>
            {t('Ответ модели', 'Model response')} · {result.model}
          </h3>
          <pre>{result.text}</pre>
          <small>
            {result.usage_status === 'exact' && Number.isFinite(result.usage?.total_tokens)
              ? t('Токенов: ', 'Tokens: ') + result.usage!.total_tokens
              : t('Расход токенов неизвестен.', 'Token usage unavailable.')}
          </small>
        </div>
      )}
    </section>
  )
}

const welcomeFlag = 'nexus:plan-welcome'

export function Connections() {
  const { t, api } = useApp()
  const [revision, bump] = useState(0)
  const refresh = () => bump((v) => v + 1)
  const [pending, setPending] = useState(false)
  const [fallback, setFallback] = useState('')
  const [error, fail] = useState('')
  const [busy, setBusy] = useState(false)
  const [welcome, show] = useState(false)
  const { data: status, error: statusError } = useSource<Connection>(
    connectionPath,
    pending ? 2200 : 15000,
    revision,
  )
  const [consent, approve] = useState<Connection>()
  const approved =
    !!consent &&
    !!status?.generation &&
    status.policy_revision != null &&
    status.policy_revision === consent.policy_revision &&
    status.generation === consent.generation
  const enabled = selectable('chatgpt_plan', status)
  const active = status?.accounts?.find((a) => a.id === status.active_id)
  const running = canRunPlan(status)
  const locked = busy || !!statusError
  const local =
    window.location.hostname === '127.0.0.1' &&
    window.location.protocol === 'http:' &&
    status?.redirect_uri === window.location.origin + '/auth/callback'
  const saved = status?.accounts || []
  const candidate = active || (saved.length === 1 ? saved[0] : undefined)
  const choose = saved.length > 1 && !active

  useEffect(() => {
    if (enabled && !localStorage.getItem(welcomeFlag)) {
      show(true)
      localStorage.setItem(welcomeFlag, '1')
    }
  }, [enabled])
  useEffect(() => {
    approve(undefined)
    setPending(false)
    setFallback('')
  }, [status?.active_id, status?.generation, status?.connected, enabled, running])
  useEffect(() => {
    if (!pending) return
    const timeout = window.setTimeout(() => {
      setPending(false)
      setFallback('')
    }, 600000)
    return () => window.clearTimeout(timeout)
  }, [pending])
  async function action(path: 'start' | 'arm' | 'disconnect' | 'select', account?: Account) {
    if (
      locked ||
      !status ||
      (path === 'start' && !local) ||
      (path === 'arm' && !running && (!enabled || !approved))
    )
      return
    if (
      path === 'disconnect' &&
      !window.confirm(
        t(
          'Отключить этот аккаунт от Nexus? Это не отменит уже отправленные запросы.',
          'Disconnect this account from Nexus? Requests already sent will not be cancelled.',
        ),
      )
    )
      return
    if (
      path === 'select' &&
      !window.confirm(
        t(
          'Сменить рабочий аккаунт ChatGPT для всех проектов?',
          'Switch the ChatGPT account for all projects?',
        ),
      )
    )
      return
    fail('')
    setBusy(true)
    setPending(false)
    setFallback('')
    // Open the tab on user activation. The owner token never enters the URL or new tab.
    let tab: Window | null = null
    try {
      if (path === 'start') {
        tab = window.open('about:blank', '_blank')
        if (tab) tab.opener = null
      }
      const result = await api<{ authorize_url?: string; revoked?: boolean }>(
        connectionPath + '/' + path,
        'POST',
        path === 'arm'
          ? running
            ? { confirmed: false }
            : {
                confirmed: true,
                generation: consent?.generation,
                policy_revision: consent?.policy_revision,
              }
          : account
            ? { account_id: account.id }
            : {},
      )
      if (path === 'start') {
        const url = authorizationUrl(result?.authorize_url, status.redirect_uri)
        if (!url) throw new Error(t('Некорректный адрес входа.', 'Invalid sign-in URL.'))
        if (tab && !tab.closed) tab.location.replace(url)
        else setFallback(url)
        setPending(true)
      } else {
        approve(undefined)
        if (path === 'disconnect' && result?.revoked === false)
          fail(
            t(
              'Отключено в Nexus. Отзыв доступа в OpenAI не подтверждён. Проверьте настройки ChatGPT.',
              'Disconnected in Nexus. OpenAI revocation is unconfirmed. Check ChatGPT settings.',
            ),
          )
      }
    } catch (err) {
      tab?.close()
      fail((err as Error).message)
    } finally {
      setBusy(false)
      refresh()
    }
  }
  const signIn = (account?: Account) => (
    <button
      data-oai-siwc-button=""
      className="sign-in"
      disabled={locked || !local}
      onClick={() => action('start', account)}
    >
      Continue with ChatGPT
    </button>
  )
  return (
    <>
      <PageHead
        title={t('Подключения', 'Connections')}
        subtitle={t(
          'Настройки аккаунта действуют для всех проектов.',
          'The active account applies to all projects.',
        )}
      >
        <ManageUsage />
      </PageHead>
      <Failure error={statusError} />
      {!status && !statusError && <Loading />}
      {status && (
        <div className="stack">
          <section className="panel stack">
            <div className="row wrap">
              <div className="symbol">
                <Plug />
              </div>
              <h2>ChatGPT{active ? ' · ' + active.label : ''}</h2>
              <span className={'tag ' + (enabled ? 's-done' : status.connected ? 's-paused' : '')}>
                {enabled
                  ? t('Тариф доступен', 'Plan access')
                  : status.connected
                    ? t('Только вход', 'Identity only')
                    : t('Не подключён', 'Not connected')}
              </span>
              {enabled && (
                <span className={'tag ' + (running ? 's-done' : 's-paused')}>
                  {running
                    ? t('Запросы разрешены', 'Requests enabled')
                    : t('Запросы на паузе', 'Requests paused')}
                </span>
              )}
            </div>
            {!enabled && (
              <>
                <p>
                  {status.connected
                    ? t(
                        'Вход выполнен, но разрешения на использование тарифа нет. Войдите ещё раз и предоставьте доступ.',
                        'Signed in without plan access. Sign in again and grant permission to use your plan.',
                      )
                    : t(
                        'Подключите тариф ChatGPT без ключа OpenAI API. Логин и пароль вводите только на странице OpenAI.',
                        'Connect your ChatGPT plan without an OpenAI API key. Enter credentials only on the OpenAI page.',
                      )}
                </p>
                <div className="row wrap">
                  {choose ? (
                    t(
                      'Выберите сохранённый аккаунт или добавьте новый.',
                      'Select a saved account or add a new one.',
                    )
                  ) : (
                    <>
                      {candidate && !active && <b>{candidate.label}</b>}
                      {signIn(candidate)}
                    </>
                  )}
                  {active?.connected && (
                    <button
                      className="danger"
                      disabled={locked}
                      onClick={() => action('disconnect', active)}
                    >
                      {t('Отключить', 'Disconnect')}
                    </button>
                  )}
                </div>
              </>
            )}
            {!local && (
              <div className="warn">
                {t(
                  'Для входа откройте Nexus на компьютере сервера по адресу ',
                  'For sign-in, open Nexus on the server computer at ',
                )}
                {status.redirect_uri?.replace('/auth/callback', '') || 'http://127.0.0.1'}
              </div>
            )}
            {pending && (
              <div className="row wrap" role="status">
                <LoaderCircle className="spin" />
                {t('Завершите вход в новой вкладке.', 'Complete sign-in in the new tab.')}
                {fallback && (
                  <a data-oai-siwc-button="" href={fallback} target="_blank" rel="noopener noreferrer">
                    Continue with ChatGPT
                  </a>
                )}
                <button className="text" onClick={refresh}>
                  {t('Обновить статус', 'Refresh status')}
                </button>
              </div>
            )}
            {status.accounts?.length > 0 && (
              <details open={choose}>
                <summary>
                  {t('Сохранённые аккаунты', 'Saved accounts')} · {status.accounts.length}
                </summary>
                <div className="stack">
                  {status.accounts.map((account) => (
                    <div className="line wrap" key={account.id}>
                      <b>{account.label}</b>
                      {account.id === active?.id ? (
                        <small>{t('Выбран', 'Active')}</small>
                      ) : account.connected ? (
                        <button disabled={locked} onClick={() => action('select', account)}>
                          {t('Выбрать', 'Use account')}
                        </button>
                      ) : (
                        signIn(account)
                      )}
                      {account.connected && account.id !== active?.id && (
                        <button
                          className="danger"
                          disabled={locked}
                          onClick={() => action('disconnect', account)}
                        >
                          {t('Отключить', 'Disconnect')}
                        </button>
                      )}
                    </div>
                  ))}
                  <div className="row wrap">
                    <small>{t('Добавить другой аккаунт', 'Add another account')}</small>
                    {signIn()}
                  </div>
                </div>
              </details>
            )}
            <Failure error={error} />
          </section>
          {enabled && (
            <div className="overview">
              <section className="panel stack">
                <h2>{t('Доступ к тарифу', 'Plan usage')}</h2>
                {status.daily_request_cap != null && status.requests_today != null && (
                  <div className="line wrap">
                    <span>{t('Запросы Nexus за сегодня (UTC)', 'Nexus requests today (UTC)')}</span>
                    <b>
                      {status.requests_today} / {status.daily_request_cap}
                    </b>
                  </div>
                )}
                <small>
                  {status.project_daily_request_cap != null &&
                    t('На проект в сутки: ', 'Per project daily: ') +
                      status.project_daily_request_cap +
                      '. '}
                  {status.active_attempts != null &&
                    status.local_concurrency != null &&
                    t('В работе: ', 'Running: ') +
                      status.active_attempts +
                      ' / ' +
                      status.local_concurrency +
                      '. '}
                  {t(
                    'Это лимиты Nexus, не остаток тарифа ChatGPT.',
                    'These are Nexus limits, not remaining ChatGPT usage.',
                  )}
                </small>
                <div className="row wrap">
                  <b>Codex</b>
                  <span className={'tag ' + (status.codex_available ? 's-done' : '')}>
                    {status.codex_available
                      ? t('Настроен', 'Configured')
                      : t('Недоступен', 'Unavailable')}
                  </span>
                  {!status.codex_available && <code>{status.codex_status}</code>}
                </div>
                <div className="warn">
                  {t(
                    'После исчерпания лимита ChatGPT может списывать кредиты. Проверьте настройки и автопополнение перед запуском. Nexus не контролирует списания в ChatGPT.',
                    'After plan limits are reached, ChatGPT may use credits. Check your settings and auto-recharge first. Nexus cannot control ChatGPT charges.',
                  )}
                </div>
                {status.pause_reason && (
                  <div className="stack">
                    <p>
                      {t('Причина паузы: ', 'Paused: ')}
                      <code>{status.pause_reason}</code>
                    </p>
                    <ManageUsage />
                  </div>
                )}
                {!running && (
                  <label className="check">
                    <input
                      type="checkbox"
                      checked={approved}
                      disabled={locked}
                      onChange={(event) => approve(event.target.checked ? status : undefined)}
                    />
                    {t(
                      'Я проверил лимиты и разрешаю расход тарифа и возможное списание кредитов для очереди и тестовых запросов.',
                      'I reviewed my limits and authorize plan use and possible credit consumption for queued work and test requests.',
                    )}
                  </label>
                )}
                <div className="row wrap">
                  <button
                    className={running ? '' : 'primary'}
                    disabled={locked || (!running && (!approved || !status.generation))}
                    onClick={() => action('arm')}
                  >
                    {running ? <Pause /> : <Play />}
                    {running
                      ? t('Приостановить запросы', 'Pause requests')
                      : t('Разрешить запросы', 'Enable requests')}
                  </button>
                  {active && (
                    <button
                      className="danger"
                      disabled={locked}
                      onClick={() => action('disconnect', active)}
                    >
                      {t('Отключить', 'Disconnect')}
                    </button>
                  )}
                </div>
                <small>
                  {t(
                    'Пауза не отменяет уже отправленные запросы. Платный API не используется как запасной вариант.',
                    'Pausing does not cancel requests already sent. No fallback to the paid API.',
                  )}
                </small>
              </section>
              <Catalog
                key={status.generation || status.active_id}
                generation={status.generation || ''}
                refresh={refresh}
                ready={
                  running &&
                  !!status.generation &&
                  !locked &&
                  (status.requests_today == null ||
                    status.daily_request_cap == null ||
                    status.requests_today < status.daily_request_cap)
                }
              />
            </div>
          )}
        </div>
      )}
      {welcome && (
        <Modal title={t('Тариф ChatGPT подключён', 'ChatGPT plan connected')} close={() => show(false)}>
          <div className="modal-body stack">
            <p>
              {t(
                'Запросы через это подключение используют лимит тарифа ChatGPT или кредиты. Управляйте расходами в настройках ChatGPT.',
                'Requests through this connection use your ChatGPT plan or credits. Manage usage in ChatGPT settings.',
              )}
            </p>
            <ManageUsage />
            <button className="primary" onClick={() => show(false)}>
              {t('Понятно', 'Got it')}
            </button>
          </div>
        </Modal>
      )}
    </>
  )
}
