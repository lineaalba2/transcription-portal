export interface User {
  id: string;
  email: string;
  display_name: string;
  role: string;
  foynet_role?: string;
  can_manage_settings?: boolean;
}

export interface AuthState {
  authenticated: boolean;
  user: User | null;
  csrf_token: string | null;
  dev_auth: boolean;
  dev_users: User[];
}

export interface CaseSummary {
  id: string;
  title: string;
  case_number: string;
  court: string;
  language?: string;
  initial_prompt?: string;
  legal_hold?: boolean;
  my_role: 'owner' | 'editor' | 'viewer';
  recording_count: number;
  updated_at: string;
}

export interface CaseMember {
  id: string;
  email: string;
  display_name: string;
  role: 'owner' | 'editor' | 'viewer';
  created_at: string;
}

export interface CaseDeny {
  id: string;
  email: string;
  display_name: string;
  reason: string;
  created_at: string;
}

export interface RecordingSummary {
  id: string;
  slug: string;
  title: string;
  person: string;
  role: string;
  recording_part: string;
  sort_order?: number;
  original_filename: string;
  file_size_bytes?: number | null;
  duration_ms: number;
  status: string;
  progress_pct: number;
  progress_label: string;
  error_message: string;
  review_state: 'unreviewed' | 'in_progress' | 'reviewed';
  rev: number;
}

export interface Speaker {
  id: string;
  name: string;
  role: string;
  color_idx: number;
  source: string;
  speaker_rev: number;
}

export interface Segment {
  id: string;
  order_key: string;
  start_ms: number;
  end_ms: number;
  raw_text: string;
  text: string;
  speaker_id: string | null;
  new_paragraph: boolean;
  edited: boolean;
  split_interpolated: boolean;
  merged: boolean;
  seg_rev: number;
}

export interface Suggestion {
  id: string;
  segment_id: string | null;
  find: string;
  replace: string;
  reason: string;
  status: 'pending' | 'accepted' | 'dismissed' | 'stale';
}

export interface SegmentLease {
  segment_id: string;
  user_id: string;
  user_name: string;
  expires_at: string;
}

export interface ReviewStatus {
  state: 'unreviewed' | 'in_progress' | 'reviewed';
  reviewed_until_ms: number | null;
  reviewer: string | null;
  reviewed_at: string | null;
}

export interface QcReport {
  passed?: boolean;
  segment_count?: number;
  word_count?: number;
  speaker_coverage_pct?: number;
  source_sha256_ok?: boolean;
  repetition_warnings?: { start_ms: number; count: number; text: string }[];
  silence_gaps?: { start_ms: number; end_ms: number; duration_ms: number }[];
  end_after_media?: number;
  non_monotonic?: number;
  warnings?: string[];
}

export interface CaseSearchMatch {
  recording_id: string;
  recording_title: string;
  segment_id: string;
  start_ms: number;
  end_ms: number;
  speaker_name: string;
  text: string;
}

export interface UndoRedoState {
  can_undo: boolean;
  can_redo: boolean;
  undo_count: number;
  redo_count: number;
  next_undo_op: string | null;
  next_redo_op: string | null;
}

export interface RecordingSnapshot {
  my_role: 'owner' | 'editor' | 'viewer';
  undo_redo?: UndoRedoState;
  recording: {
    id: string;
    case_id: string;
    slug: string;
    title: string;
    person: string;
    role: string;
    recording_part: string;
    original_filename: string;
    source_sha256: string;
    duration_ms: number;
    model: string;
    engine: string;
    status: string;
    progress_pct: number;
    progress_label: string;
    error_message: string;
    summary: string;
    qc?: QcReport;
    review_status: ReviewStatus;
    rev: number;
    has_audio: boolean;
  };
  speakers: Speaker[];
  segments: Segment[];
  suggestions: Suggestion[];
  leases: SegmentLease[];
}

export interface HistoryEvent {
  id: string;
  rev: number;
  actor_id: string;
  actor_name: string;
  op_type: string;
  undoes_event_id: string | null;
  affected_segment_ids: string[];
  before: Record<string, unknown>;
  after: Record<string, unknown>;
  event_hash: string;
  created_at: string;
}
