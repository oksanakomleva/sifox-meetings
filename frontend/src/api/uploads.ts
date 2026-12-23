// Upload of a ready recording in small chunks. A single large request fails on
// slow or distant connections, while a chunk can simply be sent again.
const BASE = '/api/uploads'
const CHUNK_BYTES = 4 * 1024 * 1024
const RETRY_DELAYS_MS = [1_000, 3_000, 6_000, 12_000, 20_000, 30_000, 30_000]

export const MAX_UPLOAD_BYTES = 500 * 1024 * 1024
export const UPLOAD_EXTENSIONS = ['.mp4', '.m4a', '.mp3', '.wav', '.webm', '.ogg', '.opus']

export interface RecentUpload {
  id: string
  title: string | null
  processing: boolean
  error: string | null
}

export class UploadError extends Error {
  constructor(message: string, readonly status = 0, readonly retryable = false) {
    super(message)
  }
}

const NO_CONNECTION = 'Нет связи с сервером. Проверьте интернет и продолжите загрузку.'

function errorFor(status: number, body: string): UploadError {
  if (status === 0 || status >= 502 && status <= 504 || status === 408) {
    let detail: unknown
    try { detail = JSON.parse(body).detail } catch { /* an edge error page, not our JSON */ }
    // The queue-is-full and storage messages are ours; a bare 502 is not.
    const ours = typeof detail === 'string' && /[а-яё]/i.test(detail)
    return new UploadError(ours ? detail as string : NO_CONNECTION, status, true)
  }
  if (status === 401) return new UploadError('Вы вышли из системы. Войдите снова и повторите загрузку.', status)
  if (status === 404 || status === 409) {
    return new UploadError('Загрузка прервалась на сервере. Начните её заново.', status)
  }
  try {
    const detail = JSON.parse(body).detail
    if (typeof detail === 'string' && /[а-яё]/i.test(detail)) return new UploadError(detail, status)
  } catch { /* fall through to the generic message */ }
  return new UploadError('Не удалось загрузить файл. Попробуйте ещё раз.', status)
}

// XMLHttpRequest rather than fetch: only it reports how much of a chunk was sent.
function send<T>(method: string, path: string, body: Blob | object | null, signal: AbortSignal,
  onSent?: (bytes: number) => void): Promise<T> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) return reject(new DOMException('Aborted', 'AbortError'))
    const xhr = new XMLHttpRequest()
    const abort = () => xhr.abort()
    signal.addEventListener('abort', abort)
    xhr.open(method, BASE + path)
    xhr.timeout = 180_000
    xhr.upload.onprogress = event => onSent?.(event.loaded)
    xhr.onloadend = () => signal.removeEventListener('abort', abort)
    xhr.onabort = () => reject(new DOMException('Aborted', 'AbortError'))
    xhr.onerror = xhr.ontimeout = () => reject(errorFor(0, ''))
    xhr.onload = () => {
      if (xhr.status < 200 || xhr.status >= 300) return reject(errorFor(xhr.status, xhr.responseText))
      try { resolve(xhr.responseText ? JSON.parse(xhr.responseText) : undefined) } catch { reject(errorFor(0, '')) }
    }
    if (body instanceof Blob) {
      xhr.setRequestHeader('Content-Type', 'application/octet-stream')
      xhr.send(body)
    } else {
      if (body) xhr.setRequestHeader('Content-Type', 'application/json')
      xhr.send(body ? JSON.stringify(body) : null)
    }
  })
}

const wait = (ms: number, signal: AbortSignal) => new Promise<void>((resolve, reject) => {
  const timer = window.setTimeout(resolve, ms)
  signal.addEventListener('abort', () => {
    window.clearTimeout(timer)
    reject(new DOMException('Aborted', 'AbortError'))
  }, { once: true })
})

export function checkFile(file: File): string {
  const dot = file.name.lastIndexOf('.')
  const extension = dot < 0 ? '' : file.name.slice(dot).toLowerCase()
  if (!UPLOAD_EXTENSIONS.includes(extension)) {
    return `Неподдерживаемый формат файла. Подойдут ${UPLOAD_EXTENSIONS.map(e => e.slice(1)).join(', ')}.`
  }
  if (file.size > MAX_UPLOAD_BYTES) return 'Файл больше 500 МБ. Загрузите извлечённый звук, он занимает намного меньше места.'
  if (file.size < 1000) return 'Файл пустой.'
  return ''
}

/** Keeps the server-side id, so that a failed upload can continue where it stopped. */
export interface UploadSession { id: string | null }

export async function uploadRecording(file: File, title: string, startedAt: Date | null, session: UploadSession, options: {
  signal: AbortSignal
  onProgress: (sentBytes: number) => void
  onReconnecting: (active: boolean) => void
}): Promise<void> {
  const { signal, onProgress, onReconnecting } = options
  let offset = 0
  if (!session.id) {
    const started = await send<{ meeting_id: string }>('POST', '/start', {
      filename: file.name.slice(-300), size_bytes: file.size, title: title.trim(),
      started_at: startedAt?.toISOString() ?? null,
    }, signal)
    session.id = started.meeting_id
  }
  const path = `/${session.id}`
  // The first pass of a resumed upload asks the server where to continue from.
  let resync = true
  let failures = 0
  for (;;) {
    try {
      if (resync) {
        const state = await send<{ offset: number; accepting_chunks: boolean; completed: boolean }>(
          'GET', `${path}/status`, null, signal)
        if (state.completed) return
        if (!state.accepting_chunks) throw errorFor(409, '')
        offset = state.offset
        resync = false
      }
      onProgress(offset)
      if (offset >= file.size) {
        await send('POST', `${path}/finish`, { total_bytes: file.size }, signal)
        return
      }
      const base = offset
      const result = await send<{ offset: number }>('POST', `${path}/chunk?offset=${base}`,
        file.slice(base, base + CHUNK_BYTES), signal, sent => onProgress(Math.min(base + sent, file.size)))
      offset = result.offset
      failures = 0
      onReconnecting(false)
    } catch (error) {
      // 409: the server and the page disagree about the offset; ask the server.
      const recoverable = error instanceof UploadError && (error.retryable || error.status === 409 && !resync)
      if (!recoverable || failures >= RETRY_DELAYS_MS.length) {
        if (error instanceof UploadError && [400, 404, 409].includes(error.status)) session.id = null
        throw error
      }
      onReconnecting(true)
      await wait(RETRY_DELAYS_MS[failures++], signal)
      resync = true
    }
  }
}

/** Best effort, also while the page is closing; the server drops idle uploads itself. */
export function cancelUpload(session: UploadSession) {
  if (!session.id) return
  void fetch(`${BASE}/${session.id}/cancel`, { method: 'POST', credentials: 'include', keepalive: true }).catch(() => {})
  session.id = null
}

export async function recentUploads(): Promise<RecentUpload[]> {
  const response = await fetch(BASE, { credentials: 'include' })
  if (!response.ok) throw new Error('Не удалось получить состояние загрузок')
  return (await response.json()).uploads
}
