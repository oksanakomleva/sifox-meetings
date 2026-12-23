export interface MeetingShareLink {
  token: string
  url: string
  created_at: string
  expires_at: string | null
}

export interface MeetingAccessUser {
  id: number
  email: string
  name: string | null
  is_active: boolean
  explicit_grant: boolean
  has_access: boolean
}

export interface User {
  id: number
  email: string
  name: string
  avatar_url: string | null
  is_admin: boolean
  is_preview?: boolean
  mcp_enabled?: boolean
  is_active?: boolean
  last_login?: string | null
}

// ── AI agents (MCP) ──────────────────────────────────────────────────────────
export interface McpConnection {
  id: number
  kind: 'oauth' | 'token'
  name: string
  created_at: string
  last_used_at: string | null
  expires_at: string
}

// ── Communications (Mattermost / Gmail) ──────────────────────────────────────
export interface MmMessage {
  id: string
  channel_id: string
  channel_name: string | null
  user_id: string | null
  username: string | null
  message: string
  created_at: string
}

export interface MmChannel {
  channel_id: string
  channel_name: string | null
  count: number
}

export interface EmailMessage {
  id: string
  user_email: string
  from_email: string | null
  to_emails: string[] | null
  subject: string | null
  body_text: string | null
  received_at: string
}

export interface CommsChatMessage {
  role: 'user' | 'assistant'
  content: string
}

export interface Meeting {
  id: string
  title: string | null
  meeting_url?: string | null
  start_time: string | null
  end_time: string | null
  status: MeetingStatus
  summary: string | null
  tags: string[] | null
  topic: string | null
  meeting_type: string | null
  audio_path: string | null
  recorder_user_id?: number | null
  audio_size: number | null
  error_message: string | null
  created_at: string
  protocol_sent_at?: string | null
  visible_to_all?: boolean
  assistant_enabled?: boolean
  assistant_public_info_enabled?: boolean
  assistant_full_access?: boolean
  participants?: Participant[]
  transcript?: string
}

export type MeetingStatus =
  | 'pending'
  | 'joining'
  | 'recording'
  | 'transcribing'
  | 'analyzing'
  | 'done'
  | 'error'
  | 'no_show'

export interface Participant {
  name: string
  email: string | null
  user_id: number | null
}

export interface Calendar {
  id: number
  owner_user_id: number
  owner_email: string
  owner_name: string
  google_calendar_id: string
  name: string
  is_primary: boolean
  record_enabled: boolean
}

export interface ChatMessage {
  role: 'user' | 'assistant'
  content: string
  created_at: string
}

export interface LiveQaSourceDetail {
  source: string
  label: string
  snippet: string
  timestamp?: string
  used?: boolean
}

export interface LiveQaItem {
  question: string
  answer: string | null
  scope: 'full' | 'meeting_only' | string
  sources: string[]
  source_details: LiveQaSourceDetail[]
  search_query: string | null
  spoken: boolean
  latency_ms: number | null
  error: string | null
  asked_at: string
}

export interface LiveNote {
  id: number
  text: string
  created_at: string
}

export interface Invitation {
  id: number
  email: string
  token?: string
  expires_at: string
  accepted_at: string | null
  sent_at: string | null
  send_error: string | null
  created_at: string
  created_by_name: string | null
  url?: string
}
