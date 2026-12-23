import { useEffect, useState, type FormEvent } from 'react'
import { api } from '../../api/client'
import type { McpConnection } from '../../types'

const cardStyle = { padding: 'var(--space-4)', marginBottom: 'var(--space-4)' }
const titleStyle = { margin: '0 0 var(--space-3)', fontWeight: 700 }
const hintStyle = { margin: '0 0 var(--space-3)', color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-sm)' }

function CopyRow({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  const copy = () => navigator.clipboard.writeText(text).then(() => {
    setCopied(true)
    setTimeout(() => setCopied(false), 1800)
  }).catch(() => {})
  return (
    <div style={{ display: 'flex', gap: 'var(--space-2)', alignItems: 'center', flexWrap: 'wrap' }}>
      <code style={{
        padding: '8px 12px', borderRadius: 6, background: 'var(--color-surface-2)',
        border: '1px solid var(--color-border)', overflowWrap: 'anywhere', minWidth: 0,
      }}>{text}</code>
      <button type="button" className="btn btn-secondary" onClick={copy}>
        {copied ? 'Скопировано' : 'Скопировать'}
      </button>
    </div>
  )
}

const day = (value: string) => new Date(value).toLocaleDateString('ru-RU')

export default function Agents() {
  const [url, setUrl] = useState('')
  const [items, setItems] = useState<McpConnection[] | null>(null)
  const [name, setName] = useState('')
  const [days, setDays] = useState(90)
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    api.mcp.connections()
      .then(r => { setUrl(r.url); setItems(r.connections) })
      .catch(e => setError(e.message || 'Не удалось загрузить подключения'))
  }, [])

  const create = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const r = await api.mcp.createToken(name.trim(), days)
      setToken(r.token)
      setItems(list => [r.connection, ...(list ?? [])])
      setName('')
    } catch (e: any) {
      setError(e.message || 'Не удалось создать токен')
    } finally {
      setBusy(false)
    }
  }

  const revoke = async (item: McpConnection) => {
    if (!window.confirm(`Отключить «${item.name}»? Агент сразу потеряет доступ к вашим встречам.`)) return
    setError('')
    try {
      await api.mcp.revoke(item.id)
      setItems(list => (list ?? []).filter(i => i.id !== item.id))
    } catch (e: any) {
      setError(e.message || 'Не удалось отключить')
    }
  }

  return (
    <div className="main-content">
      <div className="page-header">
        <div>
          <h1 className="page-title">MCP</h1>
          <p className="page-subtitle">
            Поиск по вашим встречам из ChatGPT, Claude, Cursor и других агентов с поддержкой MCP
          </p>
        </div>
      </div>

      <div className="page-body" style={{ maxWidth: 760 }}>
        {error && <p role="alert" style={{ color: 'var(--color-error)' }}>{error}</p>}

        <div className="card" style={cardStyle}>
          <div style={titleStyle}>Подключить через вход в Протоколлер</div>
          <p style={hintStyle}>
            Добавьте этот адрес в агенте как MCP-сервер (Streamable HTTP). Агент откроет браузер,
            где вы подтвердите доступ. Он увидит только ваши завершённые встречи и ничего не сможет изменить.
            Доступ продлевается сам, пока агентом пользуются, и отключается после 90 дней простоя.
          </p>
          {url && <CopyRow text={url} />}
        </div>

        <div className="card" style={cardStyle}>
          <div style={titleStyle}>Подключить по токену</div>
          <p style={hintStyle}>
            Для агентов без входа через браузер. Укажите тот же адрес и заголовок{' '}
            <code>Authorization: Bearer &lt;токен&gt;</code>. Токен открывает ваши встречи любому,
            у кого он есть, поэтому не передавайте его другим.
            Токен продлевается сам, пока им пользуются, и отключается после выбранного срока простоя.
          </p>
          <form onSubmit={create} style={{ display: 'flex', gap: 'var(--space-2)', flexWrap: 'wrap' }}>
            <input className="input" style={{ flex: '1 1 220px', width: 'auto' }} value={name} maxLength={80}
              required aria-label="Название токена" placeholder="Название, например n8n"
              onChange={e => setName(e.target.value)} />
            <select className="input" style={{ width: 'auto' }} value={days} aria-label="Срок простоя до отключения"
              onChange={e => setDays(Number(e.target.value))}>
              <option value={30}>30 дней простоя</option>
              <option value={90}>90 дней простоя</option>
              <option value={365}>1 год простоя</option>
            </select>
            <button className="btn btn-primary" style={{ height: 40 }} disabled={busy || !name.trim()}>
              {busy ? 'Создаём…' : 'Создать токен'}
            </button>
          </form>
          {token && (
            <div style={{ marginTop: 'var(--space-4)' }}>
              <p style={{ margin: '0 0 var(--space-2)', fontWeight: 600 }}>
                Скопируйте токен сейчас: больше мы его не покажем.
              </p>
              <CopyRow text={token} />
            </div>
          )}
        </div>

        <div className="card" style={cardStyle}>
          <div style={titleStyle}>Подключённые агенты</div>
          {items === null && !error && <span className="spinner" />}
          {items?.length === 0 && <p style={{ ...hintStyle, margin: 0 }}>Пока ничего не подключено.</p>}
          {items?.map(item => (
            <div key={item.id} style={{
              display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 'var(--space-3)',
              padding: 'var(--space-3) 0', borderTop: '1px solid var(--color-border)',
            }}>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontWeight: 600, overflowWrap: 'anywhere' }}>{item.name}</div>
                <div style={{ ...hintStyle, margin: 0 }}>
                  {item.kind === 'token' ? 'Токен' : 'Вход через браузер'}
                  {' · '}{item.last_used_at ? `использован ${day(item.last_used_at)}` : 'ещё не использован'}
                  {' · '}продлевается при использовании, без него отключится {day(item.expires_at)}
                </div>
              </div>
              <button type="button" className="btn btn-secondary" onClick={() => revoke(item)}>Отключить</button>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
