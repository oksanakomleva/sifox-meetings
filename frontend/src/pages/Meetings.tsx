import { api } from '../api/client'
import MeetingsView from '../components/MeetingsView'

export default function Meetings() {
  return (
    <MeetingsView
      title="Мои встречи"
      subtitle="Записи встреч, в которых вы участвовали"
      fetchDone={(limit, offset, filters) => api.meetings.list(limit, offset, filters)}
      fetchDoneDates={(startFrom, startTo) => api.meetings.completedDates(startFrom, startTo).then(r => r.dates)}
      fetchUpcoming={() => api.meetings.upcoming().then(r => r.meetings)}
    />
  )
}
