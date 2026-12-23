import { useEffect, useState } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import { api } from '../api/client'
import StatusBadge from '../components/StatusBadge'
import AudioPlayer from '../components/AudioPlayer'
import ChatWidget from '../components/ChatWidget'
import TagEditor from '../components/TagEditor'
import SendProtocolModal from '../components/SendProtocolModal'
import ShareAccessModal from '../components/ShareAccessModal'
import MarkdownRenderer from '../components/MarkdownRenderer'
import { useAuth } from '../hooks/useAuth'
import type { Meeting, ChatMessage, LiveQaItem, LiveQaSourceDetail } from '../types'

type Tab = 'protocol' | 'transcript' | 'audio' | 'chat' | 'assistant'

function LiveQaSourceGroup({
  title,
  sources,
  formatTimestamp,
}: {
  title: string
  sources: LiveQaSourceDetail[]
  formatTimestamp: (value: string | null) => string
}) {
  if (sources.length === 0) return null

  return (
    <div style={{ marginTop: 'var(--space-4)' }}>
      <div style={{
        fontSize: 'var(--font-size-xs)',
        fontWeight: 700,
        textTransform: 'uppercase',
        letterSpacing: '0.05em',
        color: 'var(--color-text-secondary)',
        marginBottom: 'var(--space-2)',
      }}>
        {title}
      </div>
      <div style={{ display: 'grid', gap: 'var(--space-2)' }}>
        {sources.map((source, sourceIndex) => (
          <div key={`${source.source}-${source.label}-${sourceIndex}`} style={{
            border: '1px solid var(--color-border)',
            borderRadius: 'var(--radius-md)',
            padding: 'var(--space-3)',
            background: 'var(--color-surface-2)',
          }}>
            <div style={{
              display: 'flex',
              justifyContent: 'space-between',
              gap: 'var(--space-2)',
              flexWrap: 'wrap',
              fontSize: 'var(--font-size-xs)',
              fontWeight: 600,
            }}>
              <span>{source.label}</span>
              {source.timestamp && (
                <span style={{ color: 'var(--color-text-muted)', fontWeight: 400 }}>
                  {formatTimestamp(source.timestamp)}
                </span>
              )}
            </div>
            <p style={{
              marginTop: 'var(--space-2)',
              whiteSpace: 'pre-wrap',
              fontSize: 'var(--font-size-xs)',
              lineHeight: 'var(--line-height-relaxed)',
              color: 'var(--color-text-secondary)',
            }}>
              {source.snippet}
            </p>
          </div>
        ))}
      </div>
    </div>
  )
}

export default function MeetingDetail() {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const [meeting, setMeeting] = useState<Meeting | null>(null)
  const [transcript, setTranscript] = useState<string | null>(null)
  const [chatHistory, setChatHistory] = useState<ChatMessage[]>([])
  const [liveQa, setLiveQa] = useState<LiveQaItem[]>([])
  const [liveQaLoading, setLiveQaLoading] = useState(false)
  const [loading, setLoading] = useState(true)
  const [tab, setTab] = useState<Tab>('protocol')
  const [error, setError] = useState('')
  const [showSend, setShowSend] = useState(false)
  const [showShare, setShowShare] = useState(false)
  const { user } = useAuth()

  useEffect(() => {
    if (!id) return
    api.meetings.get(id)
      .then(m => {
        setMeeting(m)
        setLoading(false)
      })
      .catch(e => {
        setError(e.message)
        setLoading(false)
      })

    api.chat.history(id).then(r => setChatHistory(r.messages)).catch(() => {})
  }, [id])

  useEffect(() => {
    if (!id || !['pending', 'joining'].includes(meeting?.status ?? '')) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout>
    const refresh = async () => {
      try {
        const current = await api.meetings.get(id)
        if (!cancelled) setMeeting(current)
      } catch { /* a temporary network error does not invalidate the open card */ }
      if (!cancelled) timer = setTimeout(refresh, 10000)
    }
    timer = setTimeout(refresh, 10000)
    return () => { cancelled = true; clearTimeout(timer) }
  }, [id, meeting?.status])

  useEffect(() => {
    if (!id || !user?.is_admin) return
    setLiveQaLoading(true)
    api.admin.liveQa(id)
      .then(r => setLiveQa(r.items))
      .catch(() => setLiveQa([]))
      .finally(() => setLiveQaLoading(false))
  }, [id, user?.is_admin])

  const loadTranscript = async () => {
    if (!id || transcript !== null) return
    try {
      const r = await api.meetings.transcript(id)
      setTranscript(r.transcript)
    } catch (e: any) {
      setTranscript('Транскрипция недоступна')
    }
  }

  const handleTabChange = (t: Tab) => {
    setTab(t)
    if (t === 'transcript') loadTranscript()
  }

  const fmt = (iso: string | null) => {
    if (!iso) return '—'
    return new Date(iso).toLocaleString('ru-RU', {
      day: 'numeric', month: 'long', year: 'numeric',
      hour: '2-digit', minute: '2-digit',
    })
  }

  if (loading) {
    return (
      <div className="main-content">
        <div style={{ display: 'flex', justifyContent: 'center', paddingTop: 80 }}>
          <span className="spinner" style={{ width: 32, height: 32, borderWidth: 3 }} />
        </div>
      </div>
    )
  }

  if (error || !meeting) {
    return (
      <div className="main-content">
        <div className="page-body">
          <p style={{ color: 'var(--color-error)' }}>{error || 'Встреча не найдена'}</p>
          <button className="btn btn-secondary" style={{ marginTop: 16 }} onClick={() => navigate(-1)}>
            ← Назад
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="main-content">
      {/* Header */}
      <div className="page-header">
        <button
          className="btn btn-ghost"
          onClick={() => navigate(-1)}
          style={{ marginBottom: 'var(--space-3)', padding: 0, height: 'auto', gap: 6 }}
        >
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8">
            <path d="M10 3L5 8l5 5"/>
          </svg>
          Назад
        </button>
        <div className="mobile-stack" style={{ display: 'flex', alignItems: 'flex-start', gap: 'var(--space-4)', flexWrap: 'wrap' }}>
          <div style={{ flex: 1 }}>
            <h1 className="page-title">{meeting.title || meeting.topic || 'Встреча'}</h1>
            <p className="page-subtitle">
              {fmt(meeting.start_time)}
              {meeting.end_time && (
                <> — {new Date(meeting.end_time).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })}</>
              )}
            </p>
          </div>
          <div className="form-row" style={{ alignItems: 'center', gap: 'var(--space-2)' }}>
            {user && !user.is_preview && (user.is_admin || meeting.status === 'done' || meeting.recorder_user_id === user.id) && (
              <button className="btn btn-secondary" onClick={() => setShowShare(true)}>
                🔗 Доступ и публикация
              </button>
            )}
            <StatusBadge status={meeting.status} />
          </div>
        </div>

        {meeting.status === 'error' && meeting.error_message?.startsWith('Подключение: ') && (
          <p role="status" style={{ color: 'var(--color-error)' }}>{meeting.error_message}</p>
        )}

        {/* Meta row */}
        <div style={{ marginTop: 'var(--space-3)', display: 'flex', flexWrap: 'wrap', gap: 'var(--space-4)', alignItems: 'center' }}>
          {meeting.meeting_type && (
            <span style={{
              fontSize: 'var(--font-size-xs)', fontWeight: 600,
              color: 'var(--color-text-secondary)',
              textTransform: 'uppercase', letterSpacing: '0.06em',
            }}>
              {meeting.meeting_type}
            </span>
          )}
          {meeting.participants?.filter(p => p.name !== 'Protocaller').map(p => (
            <span key={p.name} style={{
              fontSize: 'var(--font-size-xs)', color: 'var(--color-text-secondary)',
              display: 'flex', alignItems: 'center', gap: 4,
            }}>
              <svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.6">
                <circle cx="6" cy="4" r="2.5"/>
                <path d="M1 11c0-2.2 2.24-4 5-4s5 1.8 5 4"/>
              </svg>
              {p.name}
            </span>
          ))}
        </div>

        {/* Tags (editable) */}
        <div style={{ marginTop: 'var(--space-3)', display: 'flex', alignItems: 'center', gap: 'var(--space-2)', flexWrap: 'wrap' }}>
          <span style={{
            fontSize: 'var(--font-size-xs)', fontWeight: 600,
            color: 'var(--color-text-secondary)',
            textTransform: 'uppercase', letterSpacing: '0.06em',
          }}>Теги</span>
          {id && (
            <TagEditor
              meetingId={id}
              tags={meeting.tags ?? []}
              onChange={tags => setMeeting(m => (m ? { ...m, tags } : m))}
            />
          )}
        </div>
      </div>

      <div className="page-body" style={{ paddingTop: 'var(--space-6)' }}>
        {/* Tabs */}
        <div className="tabs">
          {([
            'protocol',
            'transcript',
            'audio',
            'chat',
            ...(user?.is_admin ? ['assistant' as Tab] : []),
          ] as Tab[]).map(t => {
            const labels: Record<Tab, string> = {
              protocol: '📋 Протокол',
              transcript: '📝 Транскрипт',
              audio: '🎵 Аудио',
              chat: '💬 AI-чат',
              assistant: '🤖 Ассистент',
            }
            // Gate tabs on DATA, not status — a meeting that errored at the
            // analysis step still has a usable transcript/audio/chat.
            const disabled: Record<Tab, boolean> = {
              protocol: !meeting.summary,
              transcript: !meeting.transcript,
              audio: !meeting.audio_path,
              chat: !meeting.transcript,
              assistant: false,
            }
            return (
              <button
                key={t}
                className={`tab ${tab === t ? 'active' : ''}`}
                onClick={() => !disabled[t] && handleTabChange(t)}
                disabled={disabled[t]}
                style={{ opacity: disabled[t] ? 0.4 : 1 }}
              >
                {labels[t]}
              </button>
            )
          })}
        </div>

        {/* Content */}
        {tab === 'protocol' && (
          <div style={{ maxWidth: 760 }}>
            {meeting.summary ? (
              <>
                <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)', marginBottom: 'var(--space-4)', flexWrap: 'wrap' }}>
                  <button className="btn btn-primary" onClick={() => setShowSend(true)}>
                    📧 Отправить участникам
                  </button>
                  {meeting.protocol_sent_at && (
                    <span style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-muted)' }}>
                      Отправлено {new Date(meeting.protocol_sent_at).toLocaleDateString('ru-RU', { day: 'numeric', month: 'long' })}
                    </span>
                  )}
                </div>
                <div style={{
                  fontSize: 'var(--font-size-sm)',
                  lineHeight: 'var(--line-height-relaxed)',
                  color: 'var(--color-text)',
                  whiteSpace: 'pre-wrap',
                }}>
                  <MarkdownRenderer text={meeting.summary} />
                </div>
              </>
            ) : (
              <div className="empty-state">
                <div className="empty-state-icon">⏳</div>
                <div className="empty-state-title">Протокол ещё не готов</div>
              </div>
            )}
          </div>
        )}

        {tab === 'transcript' && (
          <div style={{ maxWidth: 760 }}>
            {transcript === null ? (
              <div style={{ display: 'flex', justifyContent: 'center', paddingTop: 40 }}>
                <span className="spinner" style={{ width: 24, height: 24 }} />
              </div>
            ) : (
              <pre style={{
                fontFamily: 'var(--font-family)',
                fontSize: 'var(--font-size-sm)',
                lineHeight: 'var(--line-height-relaxed)',
                whiteSpace: 'pre-wrap',
                color: 'var(--color-text)',
              }}>
                {transcript}
              </pre>
            )}
          </div>
        )}

        {tab === 'audio' && meeting.audio_path && (
          <div style={{ maxWidth: 560 }}>
            <AudioPlayer
              src={api.meetings.audioUrl(meeting.id)}
              downloadHref={api.meetings.audioDownloadUrl(meeting.id)}
              title={meeting.title || meeting.topic || undefined}
            />
            {meeting.audio_size && (
              <p style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-muted)', marginTop: 8 }}>
                Размер: {(meeting.audio_size / 1_000_000).toFixed(1)} МБ
              </p>
            )}
          </div>
        )}

        {tab === 'chat' && (
          <div className="card" style={{ maxWidth: 760, padding: 0, overflow: 'hidden' }}>
            <ChatWidget meetingId={id} initialHistory={chatHistory} />
          </div>
        )}

        {tab === 'assistant' && user?.is_admin && (
          <div style={{ maxWidth: 820 }}>
            {liveQaLoading ? (
              <div style={{ display: 'flex', justifyContent: 'center', paddingTop: 40 }}>
                <span className="spinner" style={{ width: 24, height: 24 }} />
              </div>
            ) : liveQa.length === 0 ? (
              <div className="empty-state">
                <div className="empty-state-icon">🤖</div>
                <div className="empty-state-title">Вопросов ассистенту пока не было</div>
              </div>
            ) : (
              <div style={{ display: 'grid', gap: 'var(--space-4)' }}>
                {liveQa.map((item, index) => (
                  <div className="card" key={`${item.asked_at}-${index}`} style={{ padding: 'var(--space-5)' }}>
                    <div style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      gap: 'var(--space-3)',
                      flexWrap: 'wrap',
                    }}>
                      <strong style={{ fontSize: 'var(--font-size-sm)' }}>
                        «{item.question}»
                      </strong>
                      <span style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-muted)' }}>
                        {fmt(item.asked_at)}
                      </span>
                    </div>

                    <p style={{
                      marginTop: 'var(--space-3)',
                      fontSize: 'var(--font-size-sm)',
                      lineHeight: 'var(--line-height-relaxed)',
                    }}>
                      {item.answer || 'Ответ не сформирован'}
                    </p>

                    <div style={{
                      display: 'flex',
                      gap: 'var(--space-2)',
                      flexWrap: 'wrap',
                      marginTop: 'var(--space-3)',
                    }}>
                      <span className="badge">
                        {{
                          full: 'Корпоративные источники',
                          meeting_only: 'Только эта встреча',
                          public: 'Публичные источники',
                          note: 'Заметка в протокол',
                          ambiguous: 'Нужно уточнение',
                        }[item.scope] || item.scope}
                      </span>
                      <span className="badge">
                        {item.spoken ? 'Ответ озвучен' : 'Ответ не озвучен'}
                      </span>
                      {item.latency_ms != null && (
                        <span className="badge">{(item.latency_ms / 1000).toFixed(1)} сек.</span>
                      )}
                    </div>

                    {item.search_query && (
                      <p style={{
                        marginTop: 'var(--space-3)',
                        fontSize: 'var(--font-size-xs)',
                        color: 'var(--color-text-secondary)',
                      }}>
                        Поисковый запрос: <code>{item.search_query}</code>
                      </p>
                    )}

                    {item.source_details?.length > 0 ? (
                      <>
                        <LiveQaSourceGroup
                          title="Передано модели"
                          sources={item.source_details.filter(source => source.used === true)}
                          formatTimestamp={fmt}
                        />
                        <LiveQaSourceGroup
                          title="Найдено, но не передано модели"
                          sources={item.source_details.filter(source => source.used === false)}
                          formatTimestamp={fmt}
                        />
                        <LiveQaSourceGroup
                          title="Найденные источники (старые записи)"
                          sources={item.source_details.filter(source => source.used == null)}
                          formatTimestamp={fmt}
                        />
                      </>
                    ) : (
                      <p style={{
                        marginTop: 'var(--space-3)',
                        fontSize: 'var(--font-size-xs)',
                        color: 'var(--color-text-muted)',
                      }}>
                        Для старого вопроса фрагменты источников не сохранялись.
                      </p>
                    )}

                    {item.error && (
                      <p style={{
                        marginTop: 'var(--space-3)',
                        fontSize: 'var(--font-size-xs)',
                        color: 'var(--color-error)',
                      }}>
                        Ошибка: {item.error}
                      </p>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {showSend && id && meeting.summary && (
        <SendProtocolModal
          meetingId={id}
          title={meeting.title}
          summary={meeting.summary}
          onClose={() => setShowSend(false)}
          onSent={() => setMeeting(m => (m ? { ...m, protocol_sent_at: new Date().toISOString() } : m))}
        />
      )}

      {showShare && id && (
        <ShareAccessModal
          meetingId={id}
          initialVisibleToAll={!!meeting.visible_to_all}
          onVisibilityChange={visible => setMeeting(m => m ? { ...m, visible_to_all: visible } : m)}
          onClose={() => setShowShare(false)}
        />
      )}
    </div>
  )
}
