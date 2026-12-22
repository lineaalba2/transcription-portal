import type {
  AuthState,
  CaseDeny,
  CaseMember,
  CaseSearchMatch,
  CaseSummary,
  HistoryEvent,
  RecordingSnapshot,
  RecordingSummary,
  User,
} from './types';

let csrfToken: string | null = null;

export const APP_BASE = (() => {
  if (typeof window === 'undefined') return '';
  const p = window.location.pathname;
  if (p === '/transkribering' || p.startsWith('/transkribering/')) return '/transkribering';
  return '';
})();

export function appUrl(path: string): string {
  return `${APP_BASE}${path}`;
}

export function setCsrfToken(tok: string | null): void {
  csrfToken = tok;
}

export function getCsrfToken(): string | null {
  return csrfToken;
}

export class ApiError extends Error {
  status: number;
  detail: unknown;
  constructor(status: number, detail: unknown) {
    const msg =
      typeof detail === 'string'
        ? detail
        : detail && typeof detail === 'object' && 'message' in detail
          ? String((detail as { message: unknown }).message)
          : `HTTP ${status}`;
    super(msg);
    this.status = status;
    this.detail = detail;
  }
}

function genOpId(): string {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
  return 'op-' + Math.random().toString(36).slice(2) + Date.now().toString(36);
}

async function req<T>(url: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers || {});
  if (init.method && init.method !== 'GET' && csrfToken) {
    headers.set('X-CSRF-Token', csrfToken);
  }
  if (init.body && typeof init.body === 'string' && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const res = await fetch(appUrl(url), { ...init, headers, credentials: 'same-origin' });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    const detail = data && typeof data === 'object' && 'detail' in data ? (data as { detail: unknown }).detail : data;
    throw new ApiError(res.status, detail);
  }
  return data as T;
}

export const api = {
  authMe: () => req<AuthState>('/api/auth/me'),
  devLogin: (user_id: string) =>
    req<{ user: User; csrf_token: string }>('/api/auth/dev-login', {
      method: 'POST',
      body: JSON.stringify({ user_id }),
    }),
  logout: () => req<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),

  listCases: () => req<{ cases: CaseSummary[] }>('/api/cases'),
  createCase: (payload: { title: string; case_number: string; court: string; language?: string; initial_prompt?: string }) =>
    req<{ case: CaseSummary }>('/api/cases', { method: 'POST', body: JSON.stringify(payload) }),
  updateCase: (
    caseId: string,
    payload: { title?: string; case_number?: string; court?: string; language?: string; initial_prompt?: string; legal_hold?: boolean },
  ) => req<{ case: CaseSummary }>(`/api/cases/${encodeURIComponent(caseId)}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  archiveCase: (caseId: string) =>
    req<{ ok: boolean }>(`/api/cases/${encodeURIComponent(caseId)}`, { method: 'DELETE' }),
  getCase: (caseId: string) =>
    req<{
      case: CaseSummary;
      my_role: 'owner' | 'editor' | 'viewer';
      recordings: RecordingSummary[];
      members: CaseMember[];
      denies: CaseDeny[];
      directory: User[];
    }>(`/api/cases/${encodeURIComponent(caseId)}`),
  searchCase: (caseId: string, q: string) =>
    req<{ query: string; total: number; matches: CaseSearchMatch[] }>(
      `/api/cases/${encodeURIComponent(caseId)}/search?q=${encodeURIComponent(q)}`,
    ),
  addMember: (caseId: string, email: string, role: string) =>
    req<{ ok: boolean }>(`/api/cases/${encodeURIComponent(caseId)}/members`, {
      method: 'POST',
      body: JSON.stringify({ email, role }),
    }),
  removeMember: (caseId: string, userId: string) =>
    req<{ ok: boolean }>(`/api/cases/${encodeURIComponent(caseId)}/members/${encodeURIComponent(userId)}`, {
      method: 'DELETE',
    }),
  addDeny: (caseId: string, email: string, reason: string) =>
    req<{ ok: boolean }>(`/api/cases/${encodeURIComponent(caseId)}/denies`, {
      method: 'POST',
      body: JSON.stringify({ email, reason }),
    }),
  removeDeny: (caseId: string, userId: string) =>
    req<{ ok: boolean }>(`/api/cases/${encodeURIComponent(caseId)}/denies/${encodeURIComponent(userId)}`, {
      method: 'DELETE',
    }),

  getSnapshot: (recordingId: string) =>
    req<RecordingSnapshot>(`/api/recordings/${encodeURIComponent(recordingId)}/snapshot`),
  updateRecording: (recordingId: string, payload: { title?: string; person?: string; role?: string; recording_part?: string }) =>
    req<{ recording: RecordingSummary }>(`/api/recordings/${encodeURIComponent(recordingId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  archiveRecording: (recordingId: string) =>
    req<{ ok: boolean }>(`/api/recordings/${encodeURIComponent(recordingId)}`, { method: 'DELETE' }),
  getHistory: (recordingId: string) =>
    req<{ history: HistoryEvent[] }>(`/api/recordings/${encodeURIComponent(recordingId)}/history`),
  postOp: (recordingId: string, op_type: string, payload: Record<string, unknown>) =>
    req<Record<string, unknown>>(`/api/recordings/${encodeURIComponent(recordingId)}/ops`, {
      method: 'POST',
      body: JSON.stringify({ op_type, client_op_id: genOpId(), payload }),
    }),
  acquireLease: (recordingId: string, segment_id: string, force = false) =>
    req<{ lease: { segment_id: string; user_id: string; user_name: string; expires_at: string } }>(
      `/api/recordings/${encodeURIComponent(recordingId)}/leases`,
      { method: 'POST', body: JSON.stringify({ segment_id, force }) },
    ),
  releaseLease: (recordingId: string, segmentId: string) =>
    req<{ ok: boolean }>(`/api/recordings/${encodeURIComponent(recordingId)}/leases/${encodeURIComponent(segmentId)}`, {
      method: 'DELETE',
    }),
  retryJob: (recordingId: string) =>
    req<{ job_id: string }>(`/api/recordings/${encodeURIComponent(recordingId)}/retry`, { method: 'POST' }),
  cancelJob: (recordingId: string) =>
    req<{ ok: boolean }>(`/api/recordings/${encodeURIComponent(recordingId)}/cancel`, { method: 'POST' }),

  async uploadFileChunked(
    caseId: string,
    file: File,
    onProgress: (pct: number, label: string) => void,
  ): Promise<{ recording_id: string; job_id: string }> {
    const chunkSize = 8 * 1024 * 1024;
    const init = await req<{ upload_id: string; recording_id: string; chunk_size: number; total_chunks: number }>(
      `/api/cases/${encodeURIComponent(caseId)}/uploads`,
      {
        method: 'POST',
        body: JSON.stringify({ filename: file.name, total_size: file.size, chunk_size: chunkSize }),
      },
    );
    for (let idx = 0; idx < init.total_chunks; idx++) {
      const start = idx * init.chunk_size;
      const end = Math.min(file.size, start + init.chunk_size);
      const slice = file.slice(start, end);
      const headers = new Headers();
      if (csrfToken) headers.set('X-CSRF-Token', csrfToken);
      const res = await fetch(appUrl(`/api/uploads/${encodeURIComponent(init.upload_id)}/chunks/${idx}`), {
        method: 'PUT',
        headers,
        body: slice,
        credentials: 'same-origin',
      });
      if (!res.ok) throw new ApiError(res.status, await res.text());
      const pct = Math.min(99, Math.round(((idx + 1) * 100) / init.total_chunks));
      onProgress(pct, `Laddar upp (${pct} %)…`);
    }
    onProgress(100, 'Slutför och köar transkribering…');
    return req<{ recording_id: string; job_id: string }>(
      `/api/uploads/${encodeURIComponent(init.upload_id)}/complete`,
      { method: 'POST' },
    );
  },
};
