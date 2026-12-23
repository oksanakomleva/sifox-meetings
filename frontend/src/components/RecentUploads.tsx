import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { recentUploads, type RecentUpload } from '../api/uploads'

interface Props {
  // Changes after a new upload, to show it immediately.
  refreshToken: number
  onProcessed: () => void
}

/** The user's own uploaded files that are still being processed or have failed. */
export default function RecentUploads({ refreshToken, onProcessed }: Props) {
  const [uploads, setUploads] = useState<RecentUpload[]>([])
  const processing = useRef(new Set<string>())
  const navigate = useNavigate()

  useEffect(() => {
    let stopped = false
    let timer = 0
    const check = async () => {
      let again = processing.current.size > 0
      try {
        const next = await recentUploads()
        if (stopped) return
        const active = new Set(next.filter(upload => upload.processing).map(upload => upload.id))
        const listed = new Set(next.map(upload => upload.id))
        // A successfully processed file leaves this list and becomes a meeting.
        if ([...processing.current].some(id => !listed.has(id))) onProcessed()
        processing.current = active
        setUploads(next)
        again = active.size > 0
      } catch { /* a temporary failure: keep the last known state */ }
      if (!stopped && again) timer = window.setTimeout(() => { void check() }, 10_000)
    }
    void check()
    return () => { stopped = true; window.clearTimeout(timer) }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshToken])

  if (uploads.length === 0) return null
  return (
    <div className="card" style={{ marginBottom: 'var(--space-4)', padding: 'var(--space-4) var(--space-5)' }}>
      <div style={{ fontWeight: 600, marginBottom: 'var(--space-2)' }}>Загруженные записи</div>
      <ul style={{ listStyle: 'none', margin: 0, padding: 0, display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
        {uploads.map(upload => (
          <li key={upload.id} style={{ fontSize: 'var(--font-size-sm)', overflowWrap: 'anywhere' }}>
            <a href={`/meetings/${upload.id}`} onClick={event => { event.preventDefault(); navigate(`/meetings/${upload.id}`) }}>
              {upload.title || 'Без названия'}
            </a>
            <div style={{ color: upload.error ? 'var(--color-error)' : 'var(--color-text-secondary)' }}>
              {upload.error ?? 'Готовим расшифровку и протокол. Длинная запись может обрабатываться больше часа.'}
            </div>
          </li>
        ))}
      </ul>
    </div>
  )
}
