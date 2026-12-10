import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { api } from '../api/client'
import { useAuth } from '../hooks/useAuth'
import ChatWidget from '../components/ChatWidget'
import type { Calendar, ChatMessage } from '../types'

export default function Dashboard() {
  const { user } = useAuth()
  const [searchParams, setSearchParams] = useSearchParams()
  const [summary, setSummary] = useState<string | null>(null)
  const [meetingCount, setMeetingCount] = useState(0)
  const [chatHistory, setChatHistory] = useState<ChatMessage[]>([])
  const [loadingSummary, setLoadingSummary] = useState(true)
  const [loadingChat, setLoadingChat] = useState(true)
  const [calStatus, setCalStatus] = useState<{ connected: boolean; has_enabled_calendar: boolean; google_account_email: string | null } | null>(null)
  const [calendarJustConnected, setCalendarJustConnected] = useState(false)
  const [calendarNeedsSelection, setCalendarNeedsSelection] = useState(false)
  const [calendarError, setCalendarError] = useState<string | null>(null)
  const [myCalendars, setMyCalendars] = useState<Calendar[]>([])
  const [calendarSavingId, setCalendarSavingId] = useState<number | null>(null)
  const [gitlabNotice, setGitlabNotice] = useState<{ ok: boolean; text: string } | null>(null)
  const [gitlabStatus, setGitlabStatus] = useState<{ enabled: boolean; direct_login: boolean; all_users: boolean; can_link: boolean; linked: boolean } | null>(null)
  const [gitlabEmailCheck, setGitlabEmailCheck] = useState<{
    present: boolean; verification: 'verified' | 'unverified' | 'not_provided';
    matches_account: boolean | null;
  } | null>(null)
  useEffect(() => {
    // Check if redirected back after connecting calendar
    if (searchParams.get('calendar_connected') === '1') {
      setCalendarJustConnected(true)
      setCalendarNeedsSelection(searchParams.get('calendar_requires_selection') === '1')
      setSearchParams({}, { replace: true })
    }
    if (searchParams.has('calendar_error')) {
      const code = searchParams.get('calendar_error')
      setCalendarError(code === 'account_conflict'
        ? 'Уже подключён другой Google-аккаунт календаря. Его нельзя заменить незаметно; обратитесь к администратору.'
        : code === 'account_not_allowed'
          ? 'В тестовой среде выбран не тот календарный аккаунт. Используйте отдельный тестовый Google-аккаунт, указанный в настройках staging.'
        : code === 'email_unverified'
          ? 'Google не подтвердил адрес выбранного календарного аккаунта. Выберите другой аккаунт.'
          : 'Сессия истекла. Войдите в приложение и повторите подключение календаря.')
      setSearchParams({}, { replace: true })
    }
    if (searchParams.get('gitlab_linked') === '1') {
      setGitlabNotice({ ok: true, text: 'GitLab подключён к вашей учётной записи Sifox. Теперь можно проверить вход через GitLab в отдельном окне браузера.' })
      setSearchParams({}, { replace: true })
    } else if (searchParams.has('gitlab_error')) {
      const conflict = searchParams.get('gitlab_error') === 'gitlab_link_conflict'
      setGitlabNotice({
        ok: false,
        text: conflict
          ? 'Этот аккаунт GitLab уже привязан к другой учётной записи Sifox.'
          : 'Не удалось связать аккаунты. Вы остаётесь в Sifox через Google; попробуйте ещё раз или обратитесь к администратору.',
      })
      setSearchParams({}, { replace: true })
    }

    api.meetings.weekSummary()
      .then(r => { setSummary(r.summary); setMeetingCount(r.count) })
      .catch(() => setSummary(null))
      .finally(() => setLoadingSummary(false))
    api.chat.history(undefined)
      .then(r => setChatHistory(r.messages))
      .catch(() => {})
      .finally(() => setLoadingChat(false))

    api.meetings.calendarStatus()
      .then(s => {
        setCalStatus(s)
        if (s.connected) {
          api.meetings.myCalendars()
            .then(r => setMyCalendars(r.calendars))
            .catch(() => setCalendarError('Не удалось загрузить список календарей. Обновите страницу.'))
        }
      })
      .catch(() => {})
    api.auth.gitlabStatus()
      .then(status => {
        setGitlabStatus(status)
        if (status.direct_login) {
          api.auth.gitlabEmailCheck()
            .then(check => {
              if (check.available && check.present !== undefined && check.verification) {
                setGitlabEmailCheck({
                  present: check.present,
                  verification: check.verification,
                  matches_account: check.matches_account ?? null,
                })
              }
            })
            .catch(() => {})
        }
      })
      .catch(() => {})
  }, [])

  return (
    <div className="main-content">
      <div className="page-header">
        <h1 className="page-title">Главная</h1>
        <p className="page-subtitle">Сводка за неделю и AI-ассистент</p>
      </div>

      <div className="page-body" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-8)' }}>

        {calendarError && <div role="alert" style={{ color: 'var(--color-error)' }}>{calendarError}</div>}

        {calStatus?.connected && calStatus.google_account_email && (
          <div role="status" style={{ color: 'var(--color-text-secondary)' }}>
            Google Calendar подключён: {calStatus.google_account_email}. Этот адрес не меняет вашу учётную запись Sifox.
          </div>
        )}

        {calStatus?.connected && !user?.is_admin && (
          <div className="card" style={{ padding: 'var(--space-5)' }}>
            <h2 style={{ marginTop: 0 }}>Мои календари</h2>
            <p style={{ color: 'var(--color-text-secondary)' }}>
              Выберите, из каких календарей добавлять встречи. Бот записывает только встречи из включённых календарей.
            </p>
            {myCalendars.length === 0 && <p>Календари пока не найдены. Обновите страницу чуть позже.</p>}
            {myCalendars.map(cal => (
              <label key={cal.id} style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)', marginBottom: 'var(--space-3)' }}>
                <input
                  type="checkbox"
                  checked={cal.record_enabled}
                  disabled={calendarSavingId !== null}
                  onChange={async e => {
                    const enabled = e.target.checked
                    setCalendarSavingId(cal.id)
                    setCalendarError(null)
                    try {
                      await api.meetings.setMyCalendarEnabled(cal.id, enabled)
                      setMyCalendars(previous => previous.map(item => item.id === cal.id ? { ...item, record_enabled: enabled } : item))
                      const status = await api.meetings.calendarStatus()
                      setCalStatus(status)
                    } catch {
                      setCalendarError('Не удалось изменить календарь. Попробуйте ещё раз.')
                    } finally {
                      setCalendarSavingId(null)
                    }
                  }}
                />
                {cal.name}{cal.is_primary ? ' (основной)' : ''}
              </label>
            ))}
          </div>
        )}

        {gitlabNotice && (
          <div role="status" style={{
            borderRadius: 'var(--radius-lg)', padding: 'var(--space-5)',
            background: gitlabNotice.ok ? 'var(--color-success-bg)' : 'var(--color-error-bg)',
            color: gitlabNotice.ok ? 'var(--color-success)' : 'var(--color-error)',
          }}>
            {gitlabNotice.text}
          </div>
        )}

        {gitlabEmailCheck && (
          <div role="status" style={{
            borderRadius: 'var(--radius-lg)', padding: 'var(--space-5)',
            border: '1px solid var(--color-border)', background: 'var(--color-surface)',
          }}>
            <div style={{ fontWeight: 'var(--font-weight-semibold)', marginBottom: 'var(--space-2)' }}>
              Проверка GitLab email (только staging)
            </div>
            <div>Адрес передан: {gitlabEmailCheck.present ? 'да' : 'нет'}</div>
            <div>Подтверждение адреса: {{
              verified: 'да', unverified: 'нет', not_provided: 'не передано',
            }[gitlabEmailCheck.verification]}</div>
            <div>Совпадает с адресом аккаунта Sifox: {
              gitlabEmailCheck.matches_account === null ? 'нельзя проверить' :
              gitlabEmailCheck.matches_account ? 'да' : 'нет'
            }</div>
            <p style={{ color: 'var(--color-text-secondary)', marginTop: 'var(--space-2)' }}>
              Показаны только результаты проверки, без адреса и токена. После обновления страницы эта отметка исчезнет.
            </p>
          </div>
        )}

        {gitlabStatus?.can_link && !gitlabStatus.direct_login && (
          <div style={{
            borderRadius: 'var(--radius-lg)', padding: 'var(--space-5)',
            border: '1px solid var(--color-border)', background: 'var(--color-surface)',
          }}>
            <div style={{ fontWeight: 'var(--font-weight-semibold)', marginBottom: 'var(--space-2)' }}>
              Подключить GitLab
            </div>
            <p style={{ color: 'var(--color-text-secondary)', marginBottom: 'var(--space-4)' }}>
              Свяжите корпоративный GitLab с этой учётной записью. Встречи и права доступа останутся на ней же.
            </p>
            <a className="btn btn-secondary" href={api.auth.gitlabLinkUrl()}>
              Связать с GitLab
            </a>
          </div>
        )}
        {gitlabStatus?.linked && !gitlabStatus.direct_login && !gitlabNotice && (
          <div role="status" style={{ color: 'var(--color-text-secondary)' }}>
            GitLab подключён. Для проверки входа выйдите из приложения или откройте его в отдельном окне браузера.
          </div>
        )}

        {/* ── Success: calendar just connected ── */}
        {calendarJustConnected && (
          <div style={{
            display: 'flex', alignItems: 'flex-start', gap: 'var(--space-4)',
            background: 'var(--color-success-bg)', border: '1px solid #bbf7d0',
            borderRadius: 'var(--radius-lg)', padding: 'var(--space-5)',
          }}>
            <span style={{ fontSize: 24, lineHeight: 1 }}>✅</span>
            <div style={{ flex: 1 }}>
              <div style={{ fontWeight: 'var(--font-weight-semibold)', color: 'var(--color-success)', marginBottom: 4 }}>
                Google Calendar подключён!
              </div>
              <div style={{ fontSize: 'var(--font-size-sm)', color: '#166534', lineHeight: 'var(--line-height-relaxed)' }}>
                {calendarNeedsSelection
                  ? 'Подключён другой Google-аккаунт. Его календари пока не включены для записи — выберите нужный в блоке «Мои календари» выше.'
                  : 'Ваш основной календарь включён для записи. Бот автоматически присоединится к встречам и после каждой встречи подготовит транскрипт и протокол.'}
              </div>
            </div>
            <button
              onClick={() => setCalendarJustConnected(false)}
              style={{ background: 'none', border: 'none', cursor: 'pointer', color: '#166534', fontSize: 18, lineHeight: 1, padding: 0 }}
            >×</button>
          </div>
        )}

        {/* ── Onboarding: connect calendar (non-admins who haven't connected yet) ── */}
        {!user?.is_admin && calStatus !== null && !calStatus.connected && !calendarJustConnected && (
          <div style={{
            display: 'flex', alignItems: 'flex-start', gap: 'var(--space-4)',
            background: 'var(--color-accent-6)', border: '1px solid var(--color-accent-4)',
            borderRadius: 'var(--radius-lg)', padding: 'var(--space-5)',
          }}>
            <span style={{ fontSize: 24, lineHeight: 1 }}>📅</span>
            <div style={{ flex: 1 }}>
              <div style={{ fontWeight: 'var(--font-weight-semibold)', marginBottom: 4 }}>
                Подключите Google Calendar
              </div>
              <div style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)', marginBottom: 'var(--space-4)', lineHeight: 'var(--line-height-relaxed)' }}>
                Чтобы бот автоматически записывал ваши встречи в Яндекс Телемост, нужно дать доступ к вашему Google Calendar.
                Мы будем видеть только названия и время встреч.
              </div>
              <a href="/api/auth/connect-calendar">
                <button className="btn btn-primary">Подключить Google Calendar</button>
              </a>
            </div>
          </div>
        )}

        {/* ── Weekly AI summary ── */}
        <section>
          <div style={{ display: 'flex', alignItems: 'baseline', gap: 'var(--space-3)', marginBottom: 'var(--space-4)' }}>
            <h2 style={{
              fontSize: 'var(--font-size-lg)',
              fontWeight: 'var(--font-weight-semibold)',
              color: 'var(--color-text)',
              margin: 0,
            }}>
              Итоги недели
            </h2>
            {!loadingSummary && meetingCount > 0 && (
              <span style={{
                fontSize: 'var(--font-size-xs)',
                color: 'var(--color-text-muted)',
                fontWeight: 400,
              }}>
                {meetingCount} {meetingCount === 1 ? 'встреча' : meetingCount < 5 ? 'встречи' : 'встреч'}
              </span>
            )}
          </div>

          <div className="card">
            {loadingSummary ? (
              <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)', color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-sm)' }}>
                <span className="spinner" style={{ width: 18, height: 18, flexShrink: 0 }} />
                Генерирую сводку…
              </div>
            ) : summary ? (
              <p style={{
                fontSize: 'var(--font-size-base)',
                lineHeight: 'var(--line-height-relaxed)',
                color: 'var(--color-text)',
                margin: 0,
                whiteSpace: 'pre-wrap',
              }}>
                {summary}
              </p>
            ) : (
              <p style={{
                fontSize: 'var(--font-size-sm)',
                color: 'var(--color-text-muted)',
                margin: 0,
                textAlign: 'center',
                padding: 'var(--space-6) 0',
              }}>
                Нет завершённых встреч за последние 7 дней
              </p>
            )}
          </div>
        </section>

        {/* ── Global AI chat ── */}
        <section>
          <h2 style={{
            fontSize: 'var(--font-size-lg)',
            fontWeight: 'var(--font-weight-semibold)',
            marginBottom: 'var(--space-1)',
            color: 'var(--color-text)',
          }}>
            AI-ассистент
          </h2>
          <p style={{
            fontSize: 'var(--font-size-sm)',
            color: 'var(--color-text-secondary)',
            marginBottom: 'var(--space-4)',
          }}>
            Задайте вопрос по всем доступным вам встречам
          </p>
          <div className="card" style={{ padding: 0, overflow: 'hidden' }}>
            {loadingChat ? (
              <div style={{ display: 'flex', justifyContent: 'center', padding: 'var(--space-8)' }}>
                <span className="spinner" style={{ width: 24, height: 24 }} />
              </div>
            ) : (
              <ChatWidget
                initialHistory={chatHistory}
                emptyPlaceholder="Спросите о любой встрече, решениях, задачах или участниках…"
              />
            )}
          </div>
        </section>

      </div>
    </div>
  )
}
