import { useState } from 'react'
import { api } from '../api/client'
import MeetingsView from '../components/MeetingsView'
import RecentUploads from '../components/RecentUploads'
import UploadRecordingModal from '../components/UploadRecordingModal'
import { useAuth } from '../hooks/useAuth'

export default function Meetings() {
  const { user } = useAuth()
  const [showUpload, setShowUpload] = useState(false)
  const [uploadCount, setUploadCount] = useState(0)
  const [processedCount, setProcessedCount] = useState(0)

  return (
    <>
      <MeetingsView
        title="Мои встречи"
        subtitle="Записи встреч, в которых вы участвовали или которые загрузили сами"
        fetchDone={(limit, offset, filters) => api.meetings.list(limit, offset, filters)}
        fetchDoneDates={(startFrom, startTo) => api.meetings.completedDates(startFrom, startTo).then(r => r.dates)}
        fetchUpcoming={() => api.meetings.upcoming().then(r => r.meetings)}
        refreshToken={processedCount}
        headerAction={
          <button type="button" className="btn btn-secondary" onClick={() => setShowUpload(true)}
            disabled={user?.is_preview}
            title={user?.is_preview ? 'В режиме просмотра нельзя загружать записи' : undefined}>
            ⬆ Загрузить запись
          </button>
        }
        notice={<RecentUploads refreshToken={uploadCount} onProcessed={() => setProcessedCount(n => n + 1)} />}
      />
      {showUpload && (
        <UploadRecordingModal
          onClose={() => setShowUpload(false)}
          onUploaded={() => setUploadCount(n => n + 1)}
        />
      )}
    </>
  )
}
