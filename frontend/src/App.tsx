import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import { AuthProvider, useAuth } from './hooks/useAuth'
import Sidebar from './components/Sidebar'
import Login from './pages/Login'
import Dashboard from './pages/Dashboard'
import Meetings from './pages/Meetings'
import MeetingDetail from './pages/MeetingDetail'
import ShareView from './pages/ShareView'
import AdminCalendars from './pages/admin/AdminCalendars'
import AdminUsers from './pages/admin/AdminUsers'
import AdminMeetings from './pages/admin/AdminMeetings'
import AdminStorage from './pages/admin/AdminStorage'
import Communications from './pages/admin/Communications'
import ExtensionTokens from './pages/settings/ExtensionTokens'
import Agents from './pages/settings/Agents'

function ProtectedLayout() {
  const { user, loading } = useAuth()

  if (loading) {
    return (
      <div style={{
        minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center',
        background: 'var(--color-bg)',
      }}>
        <span className="spinner" style={{ width: 36, height: 36, borderWidth: 3 }} />
      </div>
    )
  }

  if (!user) {
    return <Navigate to="/login" replace />
  }

  return (
    <div className="app-layout">
      <Sidebar />
      <Routes>
        <Route path="/" element={<Dashboard />} />
        <Route path="/meetings" element={<Meetings />} />
        <Route path="/meetings/:id" element={<MeetingDetail />} />
        <Route path="/settings/extension" element={<ExtensionTokens />} />
        {user.mcp_enabled && !user.is_preview && <Route path="/settings/agents" element={<Agents />} />}
        {user.is_admin && (
          <>
            <Route path="/admin/calendars" element={<AdminCalendars />} />
            <Route path="/admin/users" element={<AdminUsers />} />
            <Route path="/admin/meetings" element={<AdminMeetings />} />
            <Route path="/admin/communications" element={<Communications />} />
            <Route path="/admin/storage" element={<AdminStorage />} />
          </>
        )}
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </div>
  )
}

export default function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <Routes>
          <Route path="/login" element={<Login />} />
          {/* Public, password-gated meeting view — outside the auth guard */}
          <Route path="/share/:token" element={<ShareView />} />
          <Route path="/*" element={<ProtectedLayout />} />
        </Routes>
      </AuthProvider>
    </BrowserRouter>
  )
}
