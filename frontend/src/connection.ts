import type { Translate } from './domain.ts'

export const connectionPath = '/connections/chatgpt'

export interface Account {
  id: string
  label: string
  connected: boolean
  plan_enabled: boolean
}

export interface Connection {
  connected: boolean
  plan_enabled: boolean
  active_id: string | null
  accounts: Account[]
  redirect_uri?: string
  armed: boolean
  paused: boolean
  pause_reason?: string | null
  codex_available: boolean
  codex_status?: string
  generation?: string | null
  policy_revision?: number
  requests_today?: number
  daily_request_cap?: number
  project_daily_request_cap?: number
  active_attempts?: number
  local_concurrency?: number
}

export interface Model {
  id: string
  display_name?: string
  reasoning_efforts?: string[] | null
  context_window?: number | null
}

export function providerName(provider: string, t: Translate) {
  switch (provider) {
    case 'chatgpt_plan':
      return t('Тариф ChatGPT', 'ChatGPT plan')
    case 'codex':
      return 'Codex'
    case 'openai':
      return 'OpenAI API'
    case 'ollama':
      return 'Ollama'
    case 'builtin':
      return t('Встроенный', 'Built-in')
    case 'none':
      return t('Без модели', 'No model')
    default:
      return provider
  }
}

export function usesPlan(provider?: string) {
  return provider === 'chatgpt_plan' || provider === 'codex'
}

export function isModel(provider: string) {
  return usesPlan(provider) || provider === 'ollama'
}

// Only the owner API starts sign-in. Never navigate to a general server-supplied URL.
export function authorizationUrl(value: unknown, callback?: string) {
  if (typeof value !== 'string') return
  try {
    const url = new URL(value)
    const redirect = url.searchParams.getAll('redirect_uri')
    if (
      url.origin !== 'https://auth.openai.com' ||
      url.pathname !== '/api/accounts/authorize' ||
      url.username ||
      url.password ||
      url.hash ||
      redirect.length !== 1 ||
      (callback && callback !== redirect[0])
    )
      return
    const callbackUrl = new URL(redirect[0])
    if (
      callbackUrl.protocol !== 'http:' ||
      callbackUrl.hostname !== '127.0.0.1' ||
      callbackUrl.pathname !== '/auth/callback' ||
      callbackUrl.username ||
      callbackUrl.password ||
      callbackUrl.search ||
      callbackUrl.hash
    )
      return
    return url.href
  } catch {
    return
  }
}

export function efforts(model?: Model) {
  if (!Array.isArray(model?.reasoning_efforts)) return []
  return Array.from(
    new Set(
      model.reasoning_efforts.filter(
        (value) => typeof value === 'string' && value.trim() && value !== 'auto',
      ),
    ),
  )
}

export function modelRequest(models: Model[], id: string, reasoning: string, t: Translate) {
  const model = models.find((item) => item.id === id)
  if (!model) throw new Error(t('Выберите модель из каталога.', 'Select a model from the catalog.'))
  if (!reasoning || reasoning === 'auto') return { model: id }
  if (!efforts(model).includes(reasoning))
    throw new Error(t('Выберите уровень из списка.', 'Choose a supported reasoning effort.'))
  return { model: id, reasoning }
}

export function selectable(provider: string, connection?: Connection) {
  if (!usesPlan(provider)) return true
  return (
    connection?.connected === true &&
    connection.plan_enabled === true &&
    (provider !== 'codex' || connection.codex_available === true)
  )
}

export function canRunPlan(connection?: Connection) {
  return (
    selectable('chatgpt_plan', connection) && connection?.armed === true && connection.paused === false
  )
}
