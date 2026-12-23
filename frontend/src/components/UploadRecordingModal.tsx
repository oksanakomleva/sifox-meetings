import { useEffect, useRef, useState, type CSSProperties } from 'react'
import {
  cancelUpload, checkFile, uploadRecording, UPLOAD_EXTENSIONS, type UploadSession,
} from '../api/uploads'

interface Props {
  onClose: () => void
  onUploaded: () => void
}

const overlay: CSSProperties = {
  position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.35)', zIndex: 200,
  display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 16,
}
const panel: CSSProperties = {
  background: 'var(--color-surface)', border: '1px solid var(--color-border)',
  borderRadius: 'var(--radius-lg)', boxShadow: '0 12px 40px rgba(0,0,0,0.25)',
  width: 'min(480px, 96vw)', padding: 'var(--space-6)',
  display: 'flex', flexDirection: 'column', gap: 'var(--space-4)',
}
const field: CSSProperties = {
  padding: '8px 10px', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-md)',
  background: 'var(--color-surface-2)', color: 'var(--color-text)', fontSize: 'var(--font-size-sm)',
}

// Value for datetime-local: local time without a zone.
const localMinute = (date: Date) =>
  new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)

const megabytes = (bytes: number) => (bytes / 1024 / 1024).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0)

export default function UploadRecordingModal({ onClose, onUploaded }: Props) {
  const [file, setFile] = useState<File | null>(null)
  const [title, setTitle] = useState('')
  const [startedAt, setStartedAt] = useState('')
  const dateInput = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState(false)
  const [sent, setSent] = useState(0)
  const [reconnecting, setReconnecting] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState(false)
  const session = useRef<UploadSession>({ id: null })
  const controller = useRef<AbortController | null>(null)

  const discard = () => {
    controller.current?.abort()
    cancelUpload(session.current)
  }

  // Leaving the page (or this view) drops an unfinished upload.
  useEffect(() => {
    window.addEventListener('pagehide', discard)
    return () => { window.removeEventListener('pagehide', discard); discard() }
  }, [])

  useEffect(() => {
    if (!busy) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [busy])

  const choose = (next: File | null) => {
    cancelUpload(session.current)
    setFile(next); setSent(0)
    setError(next ? checkFile(next) : '')
  }

  const upload = async () => {
    if (!file) return
    // A half-filled field has an empty value: without this check the date the
    // user began to type would be silently replaced by the upload time.
    if (dateInput.current?.validity.badInput) {
      setError('Укажите и дату, и время встречи или очистите поле.')
      return
    }
    const meetingStart = startedAt ? new Date(startedAt) : null
    if (meetingStart && meetingStart.getTime() > Date.now()) {
      setError('Дата встречи не может быть в будущем.')
      return
    }
    const current = new AbortController()
    controller.current = current
    setBusy(true); setError(''); setReconnecting(false)
    try {
      await uploadRecording(file, title, meetingStart, session.current, {
        signal: current.signal, onProgress: setSent, onReconnecting: setReconnecting,
      })
      session.current.id = null
      setDone(true)
      onUploaded()
    } catch (e) {
      if (current.signal.aborted) return
      setError(e instanceof Error ? e.message : 'Ошибка загрузки')
    } finally {
      setBusy(false); setReconnecting(false)
    }
  }

  const percent = file ? Math.min(100, Math.floor(sent / file.size * 100)) : 0
  const started = busy || Boolean(session.current.id)
  const invalid = file ? Boolean(checkFile(file)) : true

  return (
    <div style={overlay} onClick={started ? undefined : onClose}>
      <div className="modal-panel" style={panel} role="dialog" aria-modal="true" aria-labelledby="upload-title"
        onClick={e => e.stopPropagation()}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <h2 id="upload-title" style={{ fontSize: 'var(--font-size-lg)', fontWeight: 700, margin: 0 }}>Загрузить запись</h2>
          {!busy && (
            <button className="btn btn-ghost" onClick={onClose} aria-label="Закрыть" style={{ padding: 4, height: 'auto' }}>✕</button>
          )}
        </div>

        {done ? (
          <>
            <div role="status" style={{ color: 'var(--color-success, #16a34a)' }}>
              ✓ Файл загружен. Готовим расшифровку и протокол: встреча появится в «Завершённых»
              {startedAt && ` с датой ${new Date(startedAt).toLocaleDateString('ru-RU')}`}, ждать здесь не нужно.
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
              <button className="btn btn-primary" onClick={onClose}>Понятно</button>
            </div>
          </>
        ) : (
          <>
            <p style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)', margin: 0 }}>
              Видео или аудио до 500 МБ: {UPLOAD_EXTENSIONS.map(e => e.slice(1)).join(', ')}. Мы сохраним только звук,
              сделаем расшифровку и протокол. Если видео больше, загрузите извлечённый звук.
            </p>
            <input type="file" aria-label="Файл записи" accept={UPLOAD_EXTENSIONS.join(',')} disabled={busy}
              onChange={e => choose(e.target.files?.[0] || null)} />
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              <label htmlFor="upload-meeting-title" style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-secondary)' }}>Название</label>
              <input id="upload-meeting-title" style={field} value={title} maxLength={300} disabled={started}
                onChange={e => setTitle(e.target.value)}
                placeholder={file?.name.replace(/\.[^.]+$/, '') || 'Название встречи'} />
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              <label htmlFor="upload-meeting-start" style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-secondary)' }}>
                Дата и время встречи (необязательно)
              </label>
              <input id="upload-meeting-start" ref={dateInput} type="datetime-local" style={field} value={startedAt}
                max={localMinute(new Date())} disabled={started} aria-describedby="upload-meeting-start-hint"
                onChange={e => { setStartedAt(e.target.value); setError(file ? checkFile(file) : '') }} />
              <span id="upload-meeting-start-hint" style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-secondary)' }}>
                Если не указать, встреча получит время загрузки.
              </span>
            </div>
            {file && started && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6, fontSize: 'var(--font-size-sm)' }}>
                <div role="progressbar" aria-label="Ход загрузки" aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent}
                  style={{ height: 8, borderRadius: 'var(--radius-full)', background: 'var(--color-surface-2)', overflow: 'hidden' }}>
                  <div style={{ width: `${percent}%`, height: '100%', background: 'var(--color-accent)', transition: 'width 0.2s' }} />
                </div>
                <div>Загружено {megabytes(sent)} из {megabytes(file.size)} МБ ({percent}%)</div>
                {busy && (
                  <div style={{ color: 'var(--color-text-secondary)' }}>
                    {reconnecting ? 'Связь прервалась, пробуем продолжить…' : 'Не закрывайте вкладку, пока файл загружается.'}
                  </div>
                )}
              </div>
            )}
            {error && <div role="alert" style={{ color: 'var(--color-error)', fontSize: 'var(--font-size-sm)' }}>{error}</div>}
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 'var(--space-2)' }}>
              <button className="btn btn-secondary" onClick={() => { discard(); onClose() }}>
                {busy ? 'Отменить загрузку' : 'Отмена'}
              </button>
              <button className="btn btn-primary" onClick={upload} disabled={busy || invalid}>
                {busy ? 'Загрузка…' : started ? 'Продолжить загрузку' : 'Загрузить'}
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  )
}
