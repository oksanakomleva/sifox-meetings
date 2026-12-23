import { useEffect, useState, useMemo, useRef, type ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import type { MeetingListFilters, MeetingListPage } from '../api/client'
import StatusBadge from './StatusBadge'
import ManualRecordingModal from './ManualRecordingModal'
import type { Meeting } from '../types'

// ── helpers ───────────────────────────────────────────────────────────────────

const fmtDateTime = (iso: string | null) => {
  if (!iso) return '—'
  const date = new Date(iso)
  return date.toLocaleString('ru-RU', {
    day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit',
    // An uploaded recording can be of any age.
    ...(date.getFullYear() !== new Date().getFullYear() && { year: 'numeric' }),
  })
}
const fmtTime = (iso: string | null) => {
  if (!iso) return ''
  return new Date(iso).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
}
const isoDay = (iso: string | null) => {
  if (!iso) return ''
  const date = new Date(iso)
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}

// ── Mini Calendar ─────────────────────────────────────────────────────────────

interface CalendarProps {
  meetings?: Meeting[]
  meetingDates?: string[]
  onSelectDay: (day: string | null) => void
  selectedDay: string | null
  onMonthChange?: (year: number, month: number) => void
}

const WEEKDAYS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']
const MONTHS_RU = [
  'Январь','Февраль','Март','Апрель','Май','Июнь',
  'Июль','Август','Сентябрь','Октябрь','Ноябрь','Декабрь',
]

function MiniCalendar({ meetings = [], meetingDates, onSelectDay, selectedDay, onMonthChange }: CalendarProps) {
  const today = new Date()
  const initialDay = selectedDay ? new Date(selectedDay + 'T12:00:00') : today
  const [year, setYear] = useState(initialDay.getFullYear())
  const [month, setMonth] = useState(initialDay.getMonth())

  useEffect(() => { onMonthChange?.(year, month) /* eslint-disable-line react-hooks/exhaustive-deps */ }, [year, month])

  const meetingDays = useMemo(() => {
    const days = new Set<string>()
    if (meetingDates) meetingDates.forEach(day => days.add(day))
    else meetings.forEach(m => { if (m.start_time) days.add(isoDay(m.start_time)) })
    return days
  }, [meetings, meetingDates])

  const prevMonth = () => {
    if (month === 0) { setYear(y => y - 1); setMonth(11) }
    else setMonth(m => m - 1)
  }
  const nextMonth = () => {
    if (month === 11) { setYear(y => y + 1); setMonth(0) }
    else setMonth(m => m + 1)
  }

  const firstDay = new Date(year, month, 1)
  const lastDay = new Date(year, month + 1, 0)
  const startOffset = (firstDay.getDay() + 6) % 7
  const totalDays = lastDay.getDate()

  const cells: (number | null)[] = [
    ...Array(startOffset).fill(null),
    ...Array.from({ length: totalDays }, (_, i) => i + 1),
  ]
  while (cells.length % 7 !== 0) cells.push(null)

  const todayStr = isoDay(today.toISOString())

  return (
    <div className="card" style={{ padding: 'var(--space-5)' }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 'var(--space-4)' }}>
        <button onClick={prevMonth} style={{ background: 'none', border: 'none', cursor: 'pointer', padding: 'var(--space-1)', color: 'var(--color-text-secondary)', lineHeight: 1 }}>‹</button>
        <span style={{ fontWeight: 'var(--font-weight-semibold)', fontSize: 'var(--font-size-base)' }}>
          {MONTHS_RU[month]} {year}
        </span>
        <button onClick={nextMonth} style={{ background: 'none', border: 'none', cursor: 'pointer', padding: 'var(--space-1)', color: 'var(--color-text-secondary)', lineHeight: 1 }}>›</button>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(7, 1fr)', gap: 2, marginBottom: 4 }}>
        {WEEKDAYS.map(d => (
          <div key={d} style={{ textAlign: 'center', fontSize: 'var(--font-size-xs)', color: 'var(--color-text-muted)', fontWeight: 600, padding: '2px 0' }}>{d}</div>
        ))}
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(7, 1fr)', gap: 2 }}>
        {cells.map((day, i) => {
          if (!day) return <div key={`e-${i}`} />
          const dayStr = `${year}-${String(month + 1).padStart(2, '0')}-${String(day).padStart(2, '0')}`
          const hasMeeting = meetingDays.has(dayStr)
          const isToday = dayStr === todayStr
          const isSelected = dayStr === selectedDay
          return (
            <button
              key={dayStr}
              onClick={() => onSelectDay(isSelected ? null : dayStr)}
              style={{
                position: 'relative', textAlign: 'center', padding: '6px 2px',
                borderRadius: 'var(--radius-sm)',
                border: isSelected ? '2px solid var(--color-accent)' : '2px solid transparent',
                background: isSelected ? 'var(--color-accent-6)' : isToday ? 'var(--color-surface-2)' : 'transparent',
                fontWeight: isToday ? 700 : 400,
                color: 'var(--color-text)',
                fontSize: 'var(--font-size-sm)',
                cursor: 'pointer',
                opacity: hasMeeting ? 1 : 0.6,
              }}
            >
              {day}
              {hasMeeting && (
                <span style={{
                  position: 'absolute', bottom: 2, left: '50%', transform: 'translateX(-50%)',
                  width: 4, height: 4, borderRadius: '50%',
                  background: isSelected ? 'var(--color-accent)' : 'var(--color-primary)',
                }} />
              )}
            </button>
          )
        })}
      </div>
    </div>
  )
}

// ── Meetings view (shared by "Мои встречи" and admin "Все встречи") ─────────────

interface Props {
  title: string
  subtitle: string
  fetchDone: (limit: number, offset: number, filters: MeetingListFilters) => Promise<MeetingListPage>
  fetchDoneDates: (startFrom: string, startTo: string) => Promise<string[]>
  fetchUpcoming: () => Promise<Meeting[]>
  admin?: boolean
  onSetAssistantEnabled?: (meetingId: string, enabled: boolean) => Promise<unknown>
  onSetPublicInfoEnabled?: (meetingId: string, enabled: boolean) => Promise<unknown>
  onReanalyze?: (meetingId: string) => Promise<unknown>
  onRetranscribe?: (meetingId: string) => Promise<unknown>
  headerAction?: ReactNode
  // Shown above the completed meetings.
  notice?: ReactNode
  // A new value reloads the lists without losing the search and filters.
  refreshToken?: number
}

export default function MeetingsView({
  title,
  subtitle,
  fetchDone,
  fetchDoneDates,
  fetchUpcoming,
  admin,
  onSetAssistantEnabled,
  onSetPublicInfoEnabled,
  onReanalyze,
  onRetranscribe,
  headerAction,
  notice,
  refreshToken = 0,
}: Props) {
  const [tab, setTab] = useState<'done' | 'upcoming'>('done')
  const [doneMeetings, setDoneMeetings] = useState<Meeting[]>([])
  const [doneHasMore, setDoneHasMore] = useState(false)
  const [doneLoading, setDoneLoading] = useState(true)
  const [doneMoreLoading, setDoneMoreLoading] = useState(false)
  const [doneDay, setDoneDay] = useState<string | null>(null)
  const [doneCalendarOpen, setDoneCalendarOpen] = useState(false)
  const [doneCalendarDates, setDoneCalendarDates] = useState<string[]>([])
  const [upcomingMeetings, setUpcomingMeetings] = useState<Meeting[]>([])
  const [upcomingLoading, setUpcomingLoading] = useState(true)
  const [search, setSearch] = useState('')
  const [selectedTags, setSelectedTags] = useState<string[]>([])
  const [tagFilterOpen, setTagFilterOpen] = useState(false)
  const [manualOpen, setManualOpen] = useState(false)
  const [selectedDay, setSelectedDay] = useState<string | null>(null)
  const [reloadVersion, setReloadVersion] = useState(0)
  const doneRequestId = useRef(0)
  const datesRequestId = useRef(0)
  const [error, setError] = useState('')
  const [assistantBusy, setAssistantBusy] = useState<string | null>(null)
  const navigate = useNavigate()

  const pageSize = admin ? 200 : 100
  const doneFilters = (): MeetingListFilters => {
    const filters: MeetingListFilters = { q: search.trim() }
    if (doneDay) {
      const [year, month, day] = doneDay.split('-').map(Number)
      filters.start_from = new Date(year, month - 1, day).toISOString()
      filters.start_to = new Date(year, month - 1, day + 1).toISOString()
    }
    return filters
  }

  const load = () => setReloadVersion(version => version + 1)

  useEffect(() => {
    const requestId = ++doneRequestId.current
    setDoneLoading(true)
    setDoneMoreLoading(false)
    setError('')
    const timer = window.setTimeout(() => {
      fetchDone(pageSize, 0, doneFilters())
        .then(page => {
          if (requestId !== doneRequestId.current) return
          setDoneMeetings(page.meetings)
          setDoneHasMore(page.has_more)
        })
        .catch(e => { if (requestId === doneRequestId.current) setError(e.message) })
        .finally(() => { if (requestId === doneRequestId.current) setDoneLoading(false) })
    }, search ? 300 : 0)
    return () => window.clearTimeout(timer)
    // fetchDone is supplied by the page; changes to filters/reload drive requests.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [search, doneDay, reloadVersion, refreshToken])

  useEffect(() => {
    setUpcomingLoading(true)
    fetchUpcoming().then(setUpcomingMeetings).catch(e => setError(e.message))
      .finally(() => setUpcomingLoading(false))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reloadVersion, refreshToken])

  const loadMoreDone = async () => {
    if (!doneHasMore || doneMoreLoading || doneLoading) return
    const requestId = doneRequestId.current
    setDoneMoreLoading(true)
    try {
      const page = await fetchDone(pageSize, doneMeetings.length, doneFilters())
      if (requestId !== doneRequestId.current) return
      setDoneMeetings(previous => [...previous, ...page.meetings])
      setDoneHasMore(page.has_more)
    } catch (e) {
      if (requestId === doneRequestId.current) setError(e instanceof Error ? e.message : 'Не удалось загрузить встречи')
    } finally {
      if (requestId === doneRequestId.current) setDoneMoreLoading(false)
    }
  }

  const loadDoneCalendarMonth = (year: number, month: number) => {
    const requestId = ++datesRequestId.current
    setDoneCalendarDates([])
    fetchDoneDates(new Date(year, month, 1).toISOString(), new Date(year, month + 1, 1).toISOString())
      .then(dates => { if (requestId === datesRequestId.current) setDoneCalendarDates(dates.map(isoDay)) })
      .catch(e => { if (requestId === datesRequestId.current) setError(e.message) })
  }

  const handleReanalyze = async (id: string) => {
    if (!onReanalyze) return
    await onReanalyze(id)
    setTimeout(load, 1500)
  }

  const handleRetranscribe = async (id: string) => {
    if (!onRetranscribe) return
    await onRetranscribe(id)
    setTimeout(load, 1500)
  }

  const handleAssistantToggle = async (meeting: Meeting, enabled: boolean) => {
    if (!onSetAssistantEnabled || meeting.status !== 'pending') return
    setAssistantBusy(meeting.id)
    setError('')
    try {
      await onSetAssistantEnabled(meeting.id, enabled)
      setUpcomingMeetings(prev => prev.map(m => (
        m.id === meeting.id
          ? {
              ...m,
              assistant_enabled: enabled,
              assistant_public_info_enabled: enabled
                ? m.assistant_public_info_enabled
                : false,
            }
          : m
      )))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Не удалось изменить настройку ассистента')
    } finally {
      setAssistantBusy(null)
    }
  }

  const handlePublicInfoToggle = async (meeting: Meeting, enabled: boolean) => {
    if (
      !onSetPublicInfoEnabled
      || meeting.status !== 'pending'
      || !meeting.assistant_enabled
    ) return
    setAssistantBusy(meeting.id)
    setError('')
    try {
      await onSetPublicInfoEnabled(meeting.id, enabled)
      setUpcomingMeetings(prev => prev.map(m => (
        m.id === meeting.id
          ? { ...m, assistant_public_info_enabled: enabled }
          : m
      )))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Не удалось изменить доступ к публичным данным')
    } finally {
      setAssistantBusy(null)
    }
  }

  const availableTags = useMemo(() => {
    const counts = new Map<string, number>()
    for (const m of doneMeetings) {
      for (const t of m.tags ?? []) counts.set(t, (counts.get(t) ?? 0) + 1)
    }
    return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(e => e[0])
  }, [doneMeetings])

  const toggleTag = (t: string) =>
    setSelectedTags(prev => (prev.includes(t) ? prev.filter(x => x !== t) : [...prev, t]))

  const filteredDone = useMemo(() => {
    return doneMeetings.filter(m => {
      const matchesTags = selectedTags.length === 0 || (m.tags ?? []).some(t => selectedTags.includes(t))
      return matchesTags
    })
  }, [doneMeetings, selectedTags])

  const filteredUpcoming = useMemo(() => {
    if (!selectedDay) return upcomingMeetings
    return upcomingMeetings.filter(m => isoDay(m.start_time) === selectedDay)
  }, [upcomingMeetings, selectedDay])

  return (
    <div className="main-content">
      <div className="page-header">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 'var(--space-4)', flexWrap: 'wrap' }}>
          <div>
            <h1 className="page-title">{title}</h1>
            <p className="page-subtitle">{subtitle}</p>
          </div>
          <div style={{ display: 'flex', gap: 'var(--space-2)', flexWrap: 'wrap' }}>
            <button type="button" className="btn btn-primary" onClick={() => setManualOpen(true)}>
              Отправить Протоколлер на встречу
            </button>
            {headerAction}
          </div>
        </div>
      </div>
      {manualOpen && (
        <ManualRecordingModal
          onClose={() => setManualOpen(false)}
          onStarted={() => { setTab('upcoming'); load() }}
        />
      )}

      <div className="page-body">
        {/* Tabs */}
        <div style={{ display: 'flex', gap: 0, marginBottom: 'var(--space-5)', borderBottom: '2px solid var(--color-border)' }}>
          {(['done', 'upcoming'] as const).map(t => (
            <button
              key={t}
              onClick={() => setTab(t)}
              style={{
                background: 'none', border: 'none', cursor: 'pointer',
                padding: 'var(--space-3) var(--space-5)', fontSize: 'var(--font-size-sm)',
                fontWeight: tab === t ? 'var(--font-weight-semibold)' : 400,
                color: tab === t ? 'var(--color-accent)' : 'var(--color-text-secondary)',
                borderBottom: tab === t ? '2px solid var(--color-accent)' : '2px solid transparent',
                marginBottom: -2, transition: 'all 0.15s',
              }}
            >
              {t === 'done' ? 'Завершённые' : 'Запланированные'}
              {t === 'upcoming' && upcomingMeetings.length > 0 && (
                <span style={{
                  marginLeft: 6, background: 'var(--color-accent)', color: '#fff',
                  borderRadius: 'var(--radius-full)', padding: '1px 6px',
                  fontSize: 'var(--font-size-xs)', fontWeight: 700,
                }}>{upcomingMeetings.length}</span>
              )}
            </button>
          ))}
        </div>

        {(tab === 'done' ? doneLoading : upcomingLoading) && (
          <div style={{ display: 'flex', justifyContent: 'center', paddingTop: 'var(--space-12)' }}>
            <span className="spinner" style={{ width: 32, height: 32, borderWidth: 3 }} />
          </div>
        )}
        {error && (
          <div style={{ color: 'var(--color-error)', fontSize: 'var(--font-size-sm)' }}>{error}</div>
        )}

        {/* Завершённые */}
        {tab === 'done' && (
          <>
            {notice}
            <div style={{ marginBottom: 'var(--space-4)', position: 'relative' }}>
              <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.6"
                style={{ width: 16, height: 16, position: 'absolute', left: 12, top: '50%', transform: 'translateY(-50%)', color: 'var(--color-text-muted)', pointerEvents: 'none' }}>
                <circle cx="8.5" cy="8.5" r="5.5"/><path d="M13.5 13.5l3 3"/>
              </svg>
              <input className="input" value={search} onChange={e => setSearch(e.target.value)}
                placeholder="Поиск по названию, тегам, содержанию…" style={{ paddingLeft: 36 }} />
            </div>

            <div style={{ marginBottom: 'var(--space-4)' }}>
              <button type="button" className="btn btn-secondary" aria-expanded={doneCalendarOpen}
                onClick={() => setDoneCalendarOpen(open => !open)}>
                По дате {doneDay ? `· ${new Date(doneDay + 'T12:00:00').toLocaleDateString('ru-RU')}` : ''} {doneCalendarOpen ? '▴' : '▾'}
              </button>
              {doneDay && (
                <button type="button" onClick={() => setDoneDay(null)}
                  style={{ marginLeft: 8, color: 'var(--color-accent)', background: 'none', border: 'none', cursor: 'pointer' }}>
                  Сбросить дату
                </button>
              )}
            </div>
            {doneCalendarOpen && (
              <div style={{ marginBottom: 'var(--space-4)' }}>
                <MiniCalendar meetingDates={doneCalendarDates} selectedDay={doneDay}
                  onSelectDay={setDoneDay} onMonthChange={loadDoneCalendarMonth} />
              </div>
            )}

            {availableTags.length > 0 && (
              <>
                <button
                  type="button"
                  className="tag-filter-toggle btn btn-secondary"
                  aria-expanded={tagFilterOpen}
                  aria-controls="meeting-tag-filters"
                  onClick={() => setTagFilterOpen(open => !open)}
                >
                  Теги{selectedTags.length > 0 ? ` (${selectedTags.length})` : ''} {tagFilterOpen ? '▴' : '▾'}
                </button>
                <div
                  id="meeting-tag-filters"
                  className={`meeting-tag-filters${tagFilterOpen ? ' is-open' : ''}`}
                >
                  {availableTags.map(t => {
                    const active = selectedTags.includes(t)
                    return (
                      <button key={t} type="button" onClick={() => toggleTag(t)} style={{
                        fontSize: 'var(--font-size-xs)', padding: '2px 10px', borderRadius: 'var(--radius-full)',
                        cursor: 'pointer', fontWeight: 500,
                        border: active ? '1px solid var(--color-accent)' : '1px solid var(--color-border)',
                        background: active ? 'var(--color-accent)' : 'transparent',
                        color: active ? '#fff' : 'var(--color-text-secondary)',
                      }}>#{t}</button>
                    )
                  })}
                  {selectedTags.length > 0 && (
                    <button type="button" onClick={() => setSelectedTags([])} style={{ fontSize: 'var(--font-size-xs)', background: 'none', border: 'none', color: 'var(--color-accent)', cursor: 'pointer' }}>сбросить</button>
                  )}
                </div>
              </>
            )}

            {!doneLoading && (filteredDone.length === 0 ? (
              <div className="empty-state">
                <div className="empty-state-icon">{search || doneDay ? '🔍' : '📅'}</div>
                <div className="empty-state-title">{search || doneDay ? 'Ничего не найдено' : 'Нет записей встреч'}</div>
                <p className="empty-state-text">
                  {search || doneDay ? 'Попробуйте другой запрос или дату' : 'Когда запись будет готова, она появится здесь автоматически.'}
                </p>
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
                {filteredDone.map(m => (
                  <MeetingCard
                    key={m.id} meeting={m}
                    onClick={() => navigate(`/meetings/${m.id}`)}
                    onReanalyze={admin && onReanalyze ? handleReanalyze : undefined}
                    onRetranscribe={admin && onRetranscribe ? handleRetranscribe : undefined}
                  />
                ))}
              </div>
            ))}
            {!doneLoading && doneHasMore && (
              <div style={{ textAlign: 'center', marginTop: 'var(--space-5)' }}>
                <button type="button" className="btn btn-secondary" onClick={loadMoreDone} disabled={doneMoreLoading}>
                  {doneMoreLoading ? 'Загрузка…' : 'Показать ещё'}
                </button>
              </div>
            )}
          </>
        )}

        {/* Запланированные */}
        {!upcomingLoading && tab === 'upcoming' && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-5)' }}>
            {admin && onSetAssistantEnabled && (
              <div className="card" style={{
                background: 'var(--color-accent-6)',
                borderColor: 'var(--color-accent-4)',
                padding: 'var(--space-4) var(--space-5)',
              }}>
                <div style={{ fontWeight: 600, marginBottom: 4 }}>Живой ассистент</div>
                <div style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)' }}>
                  Включайте только для нужных встреч до входа Протоколлера.
                  Во встрече обращайтесь: «Протоколлер, …». Команда
                  «Протоколлер, запиши…» добавит заметку в итоговый протокол.
                  Публичные данные включаются отдельным переключателем.
                </div>
              </div>
            )}
            <MiniCalendar meetings={upcomingMeetings} selectedDay={selectedDay} onSelectDay={setSelectedDay} />
            <div>
              {selectedDay && (
                <div style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)', marginBottom: 'var(--space-3)' }}>
                  {new Date(selectedDay + 'T12:00:00').toLocaleDateString('ru-RU', { weekday: 'long', day: 'numeric', month: 'long' })}
                  <button onClick={() => setSelectedDay(null)} style={{ marginLeft: 8, color: 'var(--color-accent)', background: 'none', border: 'none', cursor: 'pointer', fontSize: 'var(--font-size-xs)' }}>сбросить</button>
                </div>
              )}
              {filteredUpcoming.length === 0 ? (
                <div className="empty-state">
                  <div className="empty-state-icon">📆</div>
                  <div className="empty-state-title">{selectedDay ? 'Нет встреч в этот день' : 'Нет запланированных встреч'}</div>
                  <p className="empty-state-text">Встречи из Google Календаря появятся здесь автоматически.</p>
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
                  {filteredUpcoming.map(m => (
                    <div key={m.id} className="card card-hover" onClick={() => navigate(`/meetings/${m.id}`)}>
                      <div className="meeting-upcoming-layout" style={{ gap: 'var(--space-3)' }}>
                        <div style={{ flex: 1, minWidth: 0 }}>
                          <div style={{ fontWeight: 'var(--font-weight-semibold)', marginBottom: 'var(--space-1)' }}>
                            {m.title || m.topic || 'Без названия'}
                          </div>
                          <div style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)' }}>
                            {fmtDateTime(m.start_time)}{m.end_time && <> — {fmtTime(m.end_time)}</>}
                          </div>
                          {m.status === 'error' && m.error_message && (
                            <div style={{ color: 'var(--color-error)', fontSize: 'var(--font-size-xs)' }}>
                              {m.error_message}
                            </div>
                          )}
                        </div>
                        <div className="meeting-card-actions" style={{ gap: 10 }}>
                          <StatusBadge status={m.status} />
                          {admin && onSetAssistantEnabled && (
                            <div
                              onClick={e => e.stopPropagation()}
                              style={{ display: 'flex', alignItems: 'center', gap: 8 }}
                              title={!m.meeting_url
                                ? 'У встречи нет ссылки на Телемост'
                                : m.status === 'pending'
                                  ? 'Протоколлер будет слушать обращения и отвечать голосом'
                                  : 'Настройку можно изменить только до входа Протоколлера'}
                            >
                              <span style={{
                                fontSize: 'var(--font-size-xs)',
                                color: m.assistant_enabled
                                  ? 'var(--color-accent)'
                                  : 'var(--color-text-secondary)',
                                whiteSpace: 'nowrap',
                              }}>
                                {!m.meeting_url
                                  ? 'Нет ссылки на Телемост'
                                  : m.assistant_enabled
                                    ? 'Ассистент включён'
                                    : 'Ассистент выключен'}
                              </span>
                              <label className="toggle">
                                <input
                                  type="checkbox"
                                  aria-label={`Живой ассистент: ${m.title || m.topic || 'встреча'}`}
                                  checked={Boolean(m.assistant_enabled)}
                                  disabled={!m.meeting_url || m.status !== 'pending' || assistantBusy !== null}
                                  onChange={e => handleAssistantToggle(m, e.target.checked)}
                                />
                                <span className="toggle-slider" />
                              </label>
                            </div>
                          )}
                          {admin && onSetPublicInfoEnabled && m.assistant_enabled && (
                            <div
                              onClick={e => e.stopPropagation()}
                              style={{ display: 'flex', alignItems: 'center', gap: 8 }}
                              title="Разрешает отвечать на вопросы о погоде, курсах валют и других публичных данных"
                            >
                              <span style={{
                                fontSize: 'var(--font-size-xs)',
                                color: m.assistant_public_info_enabled
                                  ? 'var(--color-accent)'
                                  : 'var(--color-text-secondary)',
                                whiteSpace: 'nowrap',
                              }}>
                                Публичные данные
                              </span>
                              <label className="toggle">
                                <input
                                  type="checkbox"
                                  aria-label={`Публичные данные: ${m.title || m.topic || 'встреча'}`}
                                  checked={Boolean(m.assistant_public_info_enabled)}
                                  disabled={!m.meeting_url || m.status !== 'pending' || assistantBusy !== null}
                                  onChange={e => handlePublicInfoToggle(m, e.target.checked)}
                                />
                                <span className="toggle-slider" />
                              </label>
                            </div>
                          )}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}

// ── Meeting card ────────────────────────────────────────────────────────────────

function MeetingCard({ meeting: m, onClick, onReanalyze, onRetranscribe }: {
  meeting: Meeting
  onClick: () => void
  onReanalyze?: (id: string) => Promise<unknown>
  onRetranscribe?: (id: string) => Promise<unknown>
}) {
  const [busy, setBusy] = useState(false)
  return (
    <div className="card card-hover" onClick={onClick}>
      <div className="meeting-card-layout" style={{ gap: 'var(--space-4)' }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{
            fontWeight: 'var(--font-weight-semibold)', fontSize: 'var(--font-size-base)',
            marginBottom: 'var(--space-1)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis',
          }}>
            {m.title || m.topic || 'Без названия'}
          </div>
          <div style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)' }}>
            {fmtDateTime(m.start_time)}
            {m.end_time && <> — {fmtTime(m.end_time)}</>}
          </div>
          {m.status === 'error' && m.error_message && (
            <div style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-error)', marginTop: 4 }}>
              {m.error_message.slice(0, 80)}
            </div>
          )}
          {m.tags && m.tags.length > 0 && (
            <div className="meeting-card-tags">
              {m.tags.map(tag => (
                <span key={tag} style={{
                  fontSize: 'var(--font-size-xs)', background: 'var(--color-accent-6)', color: 'var(--color-accent)',
                  padding: '2px 8px', borderRadius: 'var(--radius-full)', fontWeight: 'var(--font-weight-medium)',
                }}>#{tag}</span>
              ))}
            </div>
          )}
        </div>
        <div className="meeting-card-actions" style={{ gap: 'var(--space-2)', flexShrink: 0 }}>
          <StatusBadge status={m.status} />
          {onReanalyze && m.status === 'error' && m.audio_path && (
            <button
              className="btn btn-secondary"
              style={{ fontSize: 'var(--font-size-xs)', padding: '4px 10px' }}
              disabled={busy}
              onClick={async (e) => { e.stopPropagation(); setBusy(true); await onReanalyze(m.id) }}
            >{busy ? '…' : 'Переанализировать'}</button>
          )}
          {/* No transcript yet (e.g. interrupted mid-transcription) — re-run the
              full pipeline from the audio still on the volume. */}
          {onRetranscribe && m.status === 'error' && !m.audio_path && (
            <button
              className="btn btn-secondary"
              style={{ fontSize: 'var(--font-size-xs)', padding: '4px 10px' }}
              disabled={busy}
              onClick={async (e) => { e.stopPropagation(); setBusy(true); await onRetranscribe(m.id) }}
            >{busy ? '…' : 'Перетранскрибировать'}</button>
          )}
        </div>
      </div>
    </div>
  )
}
