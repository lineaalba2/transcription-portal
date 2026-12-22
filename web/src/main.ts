import './styles.css';
import { APP_BASE, ApiError, api, appUrl, getCsrfToken, setCsrfToken } from './api';
import { RecordingSseClient } from './sse';
import { getThemeMode, initThemeSync, setThemeMode, type ThemeMode } from './theme';
import type {
  AuthState,
  CaseDeny,
  CaseMember,
  CaseSearchMatch,
  CaseSummary,
  HistoryEvent,
  RecordingSnapshot,
  RecordingSummary,
  Segment,
  SegmentLease,
  Speaker,
  Suggestion,
  User,
} from './types';

const appEl = document.getElementById('app')!;

function esc(s: unknown): string {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]!));
}
function fmtHms(ms: number): string {
  const sec = Math.max(0, Math.floor((ms || 0) / 1000));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  const full = `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return full.startsWith('00:') ? full.slice(3) : full;
}
function fmtFullHms(ms: number): string {
  const sec = Math.max(0, Math.floor((ms || 0) / 1000));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}
function reviewLabelShort(state: string): string {
  if (state === 'reviewed') return 'Korrekturläst';
  if (state === 'in_progress') return 'Under granskning';
  return 'Ogranskad';
}
function parseSearchTerms(q: string): string[] {
  const out: string[] = [];
  const rx = /"([^"]+)"|(\S+)/g;
  let m: RegExpExecArray | null;
  while ((m = rx.exec(q)) !== null) {
    const t = (m[1] || m[2] || '').trim().toLowerCase();
    if (t) out.push(t);
  }
  return out;
}

function renderHighlightedText(
  rawText: string,
  segSugs: Suggestion[],
  searchTerms: string[],
  matchCounter: { total: number; activeIdx: number },
): string {
  type Span = { start: number; end: number; kind: 'sug' | 'search' };
  const spans: Span[] = [];
  const lower = rawText.toLowerCase();

  for (const term of searchTerms) {
    let idx = 0;
    while (term && (idx = lower.indexOf(term, idx)) !== -1) {
      spans.push({ start: idx, end: idx + term.length, kind: 'search' });
      idx += term.length;
    }
  }
  for (const sg of segSugs) {
    const idx = rawText.indexOf(sg.find);
    if (idx !== -1) spans.push({ start: idx, end: idx + sg.find.length, kind: 'sug' });
  }
  if (!spans.length) return esc(rawText);

  spans.sort((a, b) => a.start - b.start || (a.kind === 'search' ? -1 : 1));
  const clean: Span[] = [];
  let cursor = 0;
  for (const sp of spans) {
    if (sp.start < cursor) continue;
    clean.push(sp);
    cursor = sp.end;
  }

  let out = '';
  let pos = 0;
  for (const sp of clean) {
    if (sp.start > pos) out += esc(rawText.slice(pos, sp.start));
    const slice = esc(rawText.slice(sp.start, sp.end));
    if (sp.kind === 'search') {
      const mIdx = matchCounter.total++;
      const activeCls = mIdx === matchCounter.activeIdx ? ' aktuell' : '';
      out += `<mark class="sok-mark${activeCls}" data-match-idx="${mIdx}">${slice}</mark>`;
    } else {
      out += `<span class="forslag-ord">${slice}</span>`;
    }
    pos = sp.end;
  }
  if (pos < rawText.length) out += esc(rawText.slice(pos));
  return out;
}

interface Paragraph {
  speaker_id: string | null;
  speaker_name: string;
  speaker_role: string;
  color_idx: number | null;
  start_ms: number;
  end_ms: number;
  split_interpolated: boolean;
  segments: Segment[];
}

function groupParagraphs(segments: Segment[], speakers: Speaker[]): Paragraph[] {
  const spkMap = new Map(speakers.map((s) => [s.id, s]));
  const out: Paragraph[] = [];
  let cur: Paragraph | null = null;
  for (let i = 0; i < segments.length; i++) {
    const seg = segments[i];
    const sid = seg.speaker_id;
    const prevSid = i > 0 ? segments[i - 1].speaker_id : null;
    const isNew = i === 0 || seg.new_paragraph || sid !== prevSid || sid === null;
    if (isNew || !cur) {
      const sp = sid ? spkMap.get(sid) : undefined;
      cur = {
        speaker_id: sid,
        speaker_name: sp ? sp.name : 'Okänd',
        speaker_role: sp ? sp.role : '',
        color_idx: sp ? sp.color_idx : null,
        start_ms: seg.start_ms,
        end_ms: seg.end_ms,
        split_interpolated: seg.split_interpolated,
        segments: [seg],
      };
      out.push(cur);
    } else {
      cur.segments.push(seg);
      cur.end_ms = Math.max(cur.end_ms, seg.end_ms);
    }
  }
  return out;
}

// ---------------- Tillstånd (3-stegs flöde: Ärenden › Ärende › Förhör) ----------------
type ScreenView = 'cases' | 'case' | 'recording';

let auth: AuthState = { authenticated: false, user: null, csrf_token: null, dev_auth: false, dev_users: [] };
let view: ScreenView = 'cases';
let cases: CaseSummary[] = [];
let activeCaseId: string | null = null;
let activeCaseDetail: {
  case: CaseSummary;
  my_role: 'owner' | 'editor' | 'viewer';
  recordings: RecordingSummary[];
  members: CaseMember[];
  denies: CaseDeny[];
  directory: User[];
} | null = null;

let activeRecordingId: string | null = null;
let snapshot: RecordingSnapshot | null = null;
let sseClient: RecordingSseClient | null = null;
let sseStatus: 'connected' | 'reconnecting' = 'connected';

let editingSegId: string | null = null;
let leaseHeartbeat: number | null = null;
let searchQuery = '';
let replaceQuery = '';
let activeSearchMatchIdx = 0;
let lastSearchMatchTotal = 0;
let filterSpeakerId = '';
let showReplaceBar = false;
let showSuggestionsPanel = false;
let showQcPanel = false;
let showOriginalText = false;
let showHistoryDrawer = false;
let historyItems: HistoryEvent[] = [];
let notice: { text: string; kind: 'info' | 'conflict'; copyText?: string } | null = null;
let uploadProgress: { pct: number; label: string } | null = null;
let activePlayingSegId: string | null = null;
let followAudio = true;

// Ljudspelare
const audio = new Audio();
audio.preload = 'metadata';
let playStopAtSec: number | null = null;
let popoverListening = false;
let autoBackSec = 1.5;

audio.addEventListener('timeupdate', () => {
  if (playStopAtSec !== null && audio.currentTime >= playStopAtSec) {
    audio.pause();
    playStopAtSec = null;
    popoverListening = false;
    updatePopoverListenBtn();
  }
  updatePlayerBarDom();
  updateActiveSegmentHighlight();
});
audio.addEventListener('play', () => {
  updatePlayerBarDom();
  updatePopoverListenBtn();
});
audio.addEventListener('pause', () => {
  popoverListening = false;
  updatePlayerBarDom();
  updatePopoverListenBtn();
});
audio.addEventListener('ended', () => {
  popoverListening = false;
  updatePlayerBarDom();
  updatePopoverListenBtn();
});

function updatePopoverListenBtn(): void {
  const btn = document.getElementById('pop-listen');
  if (!btn) return;
  btn.textContent = popoverListening && !audio.paused ? '⏸ Pausa' : '▶ Lyssna på rösten';
}

function jumpTo(sec: number, stopAtSec: number | null = null): void {
  if (!snapshot?.recording.has_audio) return;
  const target = Math.max(0, sec);
  playStopAtSec = stopAtSec;
  const doSeekAndPlay = () => {
    audio.currentTime = target;
    void audio.play().catch(() => {});
  };
  if (audio.readyState >= 1) {
    doSeekAndPlay();
  } else {
    audio.addEventListener('loadedmetadata', doSeekAndPlay, { once: true });
    audio.load();
  }
}

function togglePlay(): void {
  if (!snapshot?.recording.has_audio) return;
  playStopAtSec = null;
  if (audio.paused) {
    if (autoBackSec > 0 && audio.currentTime > 0.2) {
      audio.currentTime = Math.max(0, audio.currentTime - autoBackSec);
    }
    void audio.play().catch(() => {});
  } else {
    audio.pause();
  }
}

function updatePlayerBarDom(): void {
  const playBtn = document.getElementById('bp-play');
  const timeEl = document.getElementById('bp-time');
  const fillEl = document.getElementById('bp-fill') as HTMLElement | null;
  if (playBtn) playBtn.textContent = audio.paused ? '▶' : '⏸';
  const dur = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : (snapshot?.recording.duration_ms || 0) / 1000;
  if (timeEl) timeEl.textContent = `${fmtHms(audio.currentTime * 1000)} / ${fmtHms(dur * 1000)}`;
  if (fillEl && dur > 0) fillEl.style.width = `${Math.min(100, (audio.currentTime / dur) * 100)}%`;
}

function updateActiveSegmentHighlight(): void {
  if (!snapshot || audio.paused || view !== 'recording') return;
  const tMs = Math.round(audio.currentTime * 1000);
  const seg = snapshot.segments.find((s) => tMs >= s.start_ms && tMs <= s.end_ms + 250) || null;
  const newId = seg ? seg.id : null;
  if (newId === activePlayingSegId) return;
  activePlayingSegId = newId;

  document.querySelectorAll('.seg-span.aktiv-seg').forEach((el) => el.classList.remove('aktiv-seg'));
  document.querySelectorAll('.stycke-rad.aktiv-spel').forEach((el) => el.classList.remove('aktiv-spel'));
  if (!newId) return;
  const segEl = document.querySelector<HTMLElement>(`.seg-span[data-seg-id="${CSS.escape(newId)}"]`);
  if (!segEl) return;
  segEl.classList.add('aktiv-seg');
  segEl.closest('.stycke-rad')?.classList.add('aktiv-spel');

  if (followAudio && !editingSegId) {
    const rect = segEl.getBoundingClientRect();
    if (rect.top < 80 || rect.bottom > window.innerHeight - 96) {
      segEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }
}

// ---------------- Hash-routing (Ärenden › Ärende › Förhör) ----------------
function readRouteHash(): { caseId: string | null; recId: string | null } {
  const m = /^#case\/([^/]+)(?:\/rec\/([^/]+))?/.exec(window.location.hash || '');
  if (!m) return { caseId: null, recId: null };
  return { caseId: decodeURIComponent(m[1]), recId: m[2] ? decodeURIComponent(m[2]) : null };
}

function setRouteHash(caseId: string | null, recId: string | null): void {
  const next = !caseId ? '#cases' : recId ? `#case/${encodeURIComponent(caseId)}/rec/${encodeURIComponent(recId)}` : `#case/${encodeURIComponent(caseId)}`;
  if (window.location.hash !== next) {
    history.replaceState(null, '', next);
  }
}

// ---------------- Navigering & data ----------------
async function bootstrap(): Promise<void> {
  auth = await api.authMe();
  setCsrfToken(auth.csrf_token);
  if (!auth.authenticated) {
    render();
    return;
  }
  await refreshCases();
  const route = readRouteHash();
  if (route.caseId && cases.some((c) => c.id === route.caseId)) {
    await goCase(route.caseId, route.recId);
  } else {
    goCases();
  }
}

async function refreshCases(): Promise<void> {
  cases = (await api.listCases()).cases;
}

function goCases(): void {
  stopRecordingSession();
  view = 'cases';
  activeCaseId = null;
  activeCaseDetail = null;
  activeRecordingId = null;
  snapshot = null;
  notice = null;
  setRouteHash(null, null);
  void refreshCases().then(() => render());
  render();
}

async function goCase(caseId: string, openRecId: string | null = null): Promise<void> {
  stopRecordingSession();
  activeCaseId = caseId;
  activeRecordingId = null;
  snapshot = null;
  notice = null;
  try {
    activeCaseDetail = await api.getCase(caseId);
    if (openRecId && activeCaseDetail.recordings.some((r) => r.id === openRecId)) {
      await goRecording(openRecId);
    } else {
      view = 'case';
      setRouteHash(caseId, null);
      render();
    }
  } catch (err) {
    notice = { text: err instanceof Error ? err.message : 'Kunde inte öppna ärendet.', kind: 'conflict' };
    view = 'cases';
    render();
  }
}

function stopRecordingSession(): void {
  if (sseClient) {
    sseClient.stop();
    sseClient = null;
  }
  if (leaseHeartbeat !== null) {
    window.clearInterval(leaseHeartbeat);
    leaseHeartbeat = null;
  }
  if (editingSegId && activeRecordingId) {
    void api.releaseLease(activeRecordingId, editingSegId).catch(() => {});
  }
  editingSegId = null;
  activePlayingSegId = null;
  audio.pause();
  audio.removeAttribute('src');
  audio.load();
  closePopover();
}

async function goRecording(recId: string, jumpToSec: number | null = null): Promise<void> {
  stopRecordingSession();
  activeRecordingId = recId;
  view = 'recording';
  searchQuery = '';
  replaceQuery = '';
  activeSearchMatchIdx = 0;
  filterSpeakerId = '';
  showReplaceBar = false;
  showSuggestionsPanel = false;
  showQcPanel = false;
  showHistoryDrawer = false;
  notice = null;
  setRouteHash(activeCaseId, recId);

  try {
    snapshot = await api.getSnapshot(recId);
    if (snapshot.recording.has_audio) {
      audio.src = appUrl(`/api/recordings/${encodeURIComponent(recId)}/audio`);
      audio.load();
    }
    const savedDraft = sessionStorage.getItem(`tp_draft_${recId}`);
    if (savedDraft) {
      notice = { text: 'Osparat utkast återställt lokalt.', kind: 'info', copyText: savedDraft };
      sessionStorage.removeItem(`tp_draft_${recId}`);
    }
    connectSse(recId, snapshot.recording.rev);
    render();
    if (jumpToSec !== null) jumpTo(jumpToSec);
  } catch (err) {
    notice = { text: err instanceof Error ? err.message : 'Kunde inte öppna inspelningen.', kind: 'conflict' };
    view = activeCaseDetail ? 'case' : 'cases';
    render();
  }
}

function connectSse(recId: string, sinceRev: number): void {
  sseClient = new RecordingSseClient(recId, sinceRev, {
    onStatus(st) {
      sseStatus = st;
      const el = document.getElementById('live-status');
      if (el) {
        if (st === 'reconnecting') {
          el.hidden = false;
          el.innerHTML = `<span class="live-dot reconnecting"></span> Återansluter…`;
        } else {
          el.hidden = true;
          el.innerHTML = '';
        }
      }
    },
    onUnauthorized() {
      if (editingSegId) {
        const ta = document.getElementById('active-seg-ta') as HTMLTextAreaElement | null;
        if (ta) sessionStorage.setItem(`tp_draft_${recId}`, ta.value);
      }
      notice = { text: 'Sessionen gick ut. Logga in igen.', kind: 'conflict' };
      auth.authenticated = false;
      stopRecordingSession();
      render();
    },
    onRevoked(msg) {
      stopRecordingSession();
      snapshot = null;
      activeRecordingId = null;
      notice = { text: msg, kind: 'conflict' };
      goCases();
    },
    onEvent(ev, data) {
      if (activeRecordingId !== recId) return;
      if (ev === 'lease' && snapshot) {
        const d = data as { action: string; lease?: SegmentLease; segment_id?: string };
        if (d.action === 'acquired' && d.lease) {
          snapshot.leases = snapshot.leases.filter((l) => l.segment_id !== d.lease!.segment_id);
          snapshot.leases.push(d.lease);
          renderTranscriptOnly();
        } else if (d.action === 'released' && d.segment_id) {
          snapshot.leases = snapshot.leases.filter((l) => l.segment_id !== d.segment_id);
          renderTranscriptOnly();
        }
        return;
      }
      if (ev === 'job_status' && snapshot) {
        const d = data as { status: string; progress_pct: number; progress_label: string; error_message?: string };
        snapshot.recording.status = d.status;
        snapshot.recording.progress_pct = d.progress_pct;
        snapshot.recording.progress_label = d.progress_label;
        if (d.error_message) snapshot.recording.error_message = d.error_message;
        if (d.status === 'ready') void goRecording(recId);
        else render();
        return;
      }
      if (ev === 'op' || ev === 'resync' || ev === 'suggestions_ready') {
        void reloadSnapshotPreservingEdit(recId);
      }
    },
  });
  sseClient.start();
}

async function reloadSnapshotPreservingEdit(recId: string): Promise<void> {
  const activeTa = document.getElementById('active-seg-ta') as HTMLTextAreaElement | null;
  const draftVal = activeTa ? activeTa.value : null;
  const prevEditing = editingSegId;
  const prevSeg = prevEditing && snapshot ? snapshot.segments.find((s) => s.id === prevEditing) : null;

  const fresh = await api.getSnapshot(recId);
  if (activeRecordingId !== recId) return;
  snapshot = fresh;

  if (prevEditing && draftVal !== null && prevSeg) {
    const curSeg = fresh.segments.find((s) => s.id === prevEditing);
    if (!curSeg || curSeg.seg_rev !== prevSeg.seg_rev) {
      editingSegId = null;
      notice = { text: 'Stycket ändrades av en kollega medan du skrev.', kind: 'conflict', copyText: draftVal };
    }
  }
  render();
  if (editingSegId && draftVal !== null) {
    const ta2 = document.getElementById('active-seg-ta') as HTMLTextAreaElement | null;
    if (ta2) {
      ta2.value = draftVal;
      ta2.focus();
    }
  }
}

let undoRedoBusy = false;

async function runUndoRedo(opType: 'undo' | 'redo'): Promise<void> {
  if (undoRedoBusy || !snapshot || snapshot.my_role === 'viewer') return;
  const ur = snapshot.undo_redo;
  if (opType === 'undo' && ur && !ur.can_undo) return;
  if (opType === 'redo' && ur && !ur.can_redo) return;
  undoRedoBusy = true;
  try {
    await runOp(opType, {});
  } finally {
    undoRedoBusy = false;
  }
}

async function runOp(opType: string, payload: Record<string, unknown>, successMsg?: string): Promise<boolean> {
  if (!activeRecordingId) return false;
  try {
    const res = await api.postOp(activeRecordingId, opType, payload);
    const skipped = (res.skipped_segments as { segment_id: string; locked_by: string }[] | undefined) || [];
    if (skipped.length > 0) {
      const names = [...new Set(skipped.map((s) => s.locked_by))].join(', ');
      const cnt = (res.replaced_count ?? res.accepted_count ?? 0) as number;
      notice = { text: `${cnt} ändringar sparade. ${skipped.length} stycken redigeras av ${names}.`, kind: 'info' };
    } else if (successMsg) {
      notice = { text: successMsg, kind: 'info' };
    } else {
      notice = null;
    }
    await reloadSnapshotPreservingEdit(activeRecordingId);
    if (showHistoryDrawer) {
      historyItems = (await api.getHistory(activeRecordingId)).history;
      renderHistoryDrawer();
    }
    return true;
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) {
      notice = { text: err.message || 'Konflikt: stycket ändrades samtidigt.', kind: 'conflict' };
      await reloadSnapshotPreservingEdit(activeRecordingId);
      return false;
    }
    notice = { text: err instanceof Error ? err.message : 'Kunde inte spara.', kind: 'conflict' };
    render();
    return false;
  }
}

function clearEditingStateOnly(segIdToRelease?: string | null): void {
  const sid = segIdToRelease ?? editingSegId;
  editingSegId = null;
  if (leaseHeartbeat !== null) {
    window.clearInterval(leaseHeartbeat);
    leaseHeartbeat = null;
  }
  if (sid && activeRecordingId) {
    void api.releaseLease(activeRecordingId, sid).catch(() => {});
  }
}

async function beginEditSegment(segId: string, force = false): Promise<void> {
  if (!activeRecordingId || !snapshot || snapshot.my_role === 'viewer') return;

  if (editingSegId && editingSegId !== segId) {
    const prevTa = document.getElementById('active-seg-ta') as HTMLTextAreaElement | null;
    const prevSeg = snapshot.segments.find((s) => s.id === editingSegId);
    const prevId = editingSegId;
    const prevVal = prevTa?.value.trim() || '';
    clearEditingStateOnly(prevId);
    if (prevSeg && prevVal && prevVal !== prevSeg.text) {
      await runOp('edit_text', { segment_id: prevSeg.id, expected_rev: prevSeg.seg_rev, text: prevVal });
    }
  }

  try {
    await api.acquireLease(activeRecordingId, segId, force);
    editingSegId = segId;
    if (leaseHeartbeat !== null) window.clearInterval(leaseHeartbeat);
    leaseHeartbeat = window.setInterval(() => {
      if (editingSegId && activeRecordingId) {
        void api.acquireLease(activeRecordingId, editingSegId, false).catch((e) => {
          if (e instanceof ApiError && e.status === 401) {
            const ta = document.getElementById('active-seg-ta') as HTMLTextAreaElement | null;
            if (ta && activeRecordingId) sessionStorage.setItem(`tp_draft_${activeRecordingId}`, ta.value);
          }
        });
      }
    }, 15_000);
    renderTranscriptOnly();
    const ta = document.getElementById('active-seg-ta') as HTMLTextAreaElement | null;
    if (ta) {
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    }
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) {
      notice = { text: err.message, kind: 'conflict' };
      await reloadSnapshotPreservingEdit(activeRecordingId);
    }
  }
}

function cancelEditSegment(): void {
  clearEditingStateOnly();
  renderTranscriptOnly();
}

// ---------------- Rendering ----------------
const FOYNET_ROLE_LABELS: Record<string, string> = {
  admin: 'Administratör',
  manager: 'Chef',
  superuser: 'Superuser',
  partner: 'Delägare',
  default: 'Användare',
};

function renderFoynetLogo(): string {
  return `
    <img src="${appUrl('/brand/foynet-logo.png')}" alt="Foynet" class="foynet-logo-img foynet-logo-light" />
    <img src="${appUrl('/brand/foynet-logo-dark.png')}" alt="Foynet" class="foynet-logo-img foynet-logo-dark" />`;
}

function userInitials(user: User | null): string {
  const base = (user?.email || user?.display_name || '?').split('@')[0];
  return (
    base
      .split(/[._\-\s]+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((p) => p[0]?.toUpperCase() || '')
      .join('') || '?'
  );
}

function hasDirtySegmentEdit(): boolean {
  if (!editingSegId || !snapshot) return false;
  const ta = document.getElementById('active-seg-ta') as HTMLTextAreaElement | null;
  const seg = snapshot.segments.find((s) => s.id === editingSegId);
  if (!ta || !seg) return false;
  return ta.value.trim() !== seg.text.trim();
}

function statusFallbackLabel(status: string): string {
  if (status === 'queued') return 'I kö…';
  if (status === 'processing') return 'Transkriberar…';
  if (status === 'failed') return 'Misslyckades';
  return status;
}

function renderSubBreadcrumbs(): string {
  if (view === 'cases') return '';
  if (view === 'case' && activeCaseDetail) {
    return `
      <nav class="sub-breadcrumbs" aria-label="Brödsmulor">
        <button type="button" class="crumb-link" id="crumb-cases">Ärenden</button>
        <span class="crumb-sep">›</span>
        <span class="crumb-cur">${esc(activeCaseDetail.case.title)}</span>
      </nav>`;
  }
  if (view === 'recording' && activeCaseDetail && snapshot) {
    return `
      <nav class="sub-breadcrumbs" aria-label="Brödsmulor">
        <button type="button" class="crumb-link" id="crumb-cases">Ärenden</button>
        <span class="crumb-sep">›</span>
        <button type="button" class="crumb-link" id="crumb-case">${esc(activeCaseDetail.case.title)}</button>
        <span class="crumb-sep">›</span>
        <span class="crumb-cur">${esc(snapshot.recording.person || snapshot.recording.title)}</span>
      </nav>`;
  }
  return '';
}

function renderTopbar(): string {
  const isStandaloneDev = APP_BASE === '';
  const canManage = Boolean(auth.user?.can_manage_settings || auth.user?.role === 'admin');
  const foynetTabs: Array<{ label: string; href: string; active?: boolean }> = [
    { label: 'Bibliotek', href: '/publikationer' },
    { label: 'Intern referensdata', href: '/referensdata' },
    { label: 'Publik rättsdata', href: '/rattsdata' },
    { label: 'Kunskapslager', href: '/kunskapslager' },
    { label: 'Foyflow', href: '/foyflow' },
    { label: 'Transkribering', href: appUrl('/'), active: true },
  ];
  if (canManage) {
    foynetTabs.push({ label: 'Inställningar', href: '/installningar' });
  }

  const navHtml = foynetTabs
    .map((tab) => {
      if (tab.active) {
        return `<a href="${esc(tab.href)}" class="v2-nav-link active" id="nav-transcription-home" aria-current="page">${esc(tab.label)}</a>`;
      }
      const cls = isStandaloneDev ? 'v2-nav-link dev-disabled' : 'v2-nav-link';
      return `<a href="${esc(tab.href)}" class="${cls}" data-foynet-nav="${esc(tab.href)}"${isStandaloneDev ? ' title="Länkar till Foynet V2 i produktion"' : ''}>${esc(tab.label)}</a>`;
    })
    .join('');

  const curTheme = getThemeMode();
  const roleKey = auth.user?.foynet_role || (auth.user?.role === 'admin' ? 'admin' : 'default');
  const roleLabel = FOYNET_ROLE_LABELS[roleKey] || roleKey;
  const devSel =
    auth.dev_auth && auth.dev_users.length
      ? `<div style="padding:6px 8px">
           <div class="theme-seg-label">Testkonto</div>
           <select id="dev-user-sel" class="meny-select" aria-label="Testkonto">
             ${auth.dev_users.map((u) => `<option value="${esc(u.id)}"${u.id === auth.user?.id ? ' selected' : ''}>${esc(u.display_name)}</option>`).join('')}
           </select>
         </div>
         <div class="meny-sep"></div>`
      : '';

  const themeBtns: Array<{ id: ThemeMode; label: string }> = [
    { id: 'light', label: 'Ljust' },
    { id: 'dark', label: 'Mörkt' },
    { id: 'system', label: 'System' },
  ];

  return `
    <header class="topbar${view === 'recording' ? ' topbar-scroll' : ''}">
      <div class="topbar-inre">
        <a href="/" class="brand-link" data-foynet-nav="/" aria-label="Foynet, till start">
          ${renderFoynetLogo()}
          <span class="version-pill">v.2</span>
        </a>
        <nav class="v2-nav" aria-label="Huvudmeny">${navHtml}</nav>
        <div class="topbar-hoger">
          <details class="meny" id="account-menu">
            <summary class="avatar-trigger" aria-label="Kontomeny">${esc(userInitials(auth.user))}</summary>
            <div class="meny-panel account-panel" role="menu">
              <div class="account-header">
                <div class="account-name">${esc(auth.user?.display_name || '')}</div>
                <div class="account-email">${esc(auth.user?.email || '')}</div>
                <div class="account-role">${esc(roleLabel)}</div>
              </div>
              <div class="theme-seg-wrap">
                <div class="theme-seg-label">Utseende</div>
                <div class="theme-seg" role="group" aria-label="Färgtema">
                  ${themeBtns
                    .map(
                      (b) =>
                        `<button type="button" class="theme-seg-btn${curTheme === b.id ? ' active' : ''}" data-set-theme="${b.id}" aria-pressed="${curTheme === b.id}">${b.label}</button>`,
                    )
                    .join('')}
                </div>
              </div>
              <div class="meny-sep"></div>
              ${devSel}
              <button type="button" class="meny-rad" id="btn-logout" role="menuitem">Logga ut</button>
            </div>
          </details>
        </div>
      </div>
    </header>`;
}

function renderLogin(): void {
  const devList =
    auth.dev_auth && auth.dev_users.length
      ? `<div class="dev-login-list">
           <div class="section-heading" style="margin-bottom:4px">Demokonton</div>
           ${auth.dev_users
             .map(
               (u) => `<button type="button" class="btn-outline" data-dev-login="${esc(u.id)}" style="justify-content:space-between"><span>${esc(u.display_name)}</span><span class="chevron">›</span></button>`,
             )
             .join('')}
         </div>`
      : '';

  appEl.innerHTML = `
    <div class="login-skarm">
      <div class="login-kort">
        <div class="login-logo-wrap">
          ${renderFoynetLogo()}
          <span class="version-pill">v.2</span>
        </div>
        <h1>Transkribering</h1>
        <p class="login-sub">Logga in med ditt Foyen-konto för att hantera förhör och transkript.</p>
        ${notice ? `<div class="notice-bar ${notice.kind === 'conflict' ? 'conflict' : ''}"><span>${esc(notice.text)}</span></div>` : ''}
        <a href="${appUrl('/api/auth/login')}" class="btn-primary" style="width:100%;justify-content:center">Logga in med Foyen-konto</a>
        ${devList}
      </div>
    </div>`;

  document.querySelectorAll<HTMLButtonElement>('[data-dev-login]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const res = await api.devLogin(btn.dataset.devLogin!);
      setCsrfToken(res.csrf_token);
      await bootstrap();
    });
  });
}

function renderCasesScreen(): string {
  const noticeHtml = notice
    ? `<div class="notice-bar ${notice.kind === 'conflict' ? 'conflict' : ''}"><span>${esc(notice.text)}</span><button type="button" class="btn-ghost" id="btn-dismiss-notice">✕</button></div>`
    : '';

  if (!cases.length) {
    return `
      <main class="page-body narrow">
        ${noticeHtml}
        <div class="empty-state">
          <div class="empty-icon">§</div>
          <h2>Inga ärenden ännu</h2>
          <p>Skapa ett ärende för att ladda upp och transkribera inspelningar.</p>
          <button type="button" class="btn-primary" id="btn-nytt-arende">Nytt ärende</button>
        </div>
      </main>`;
  }

  const rows = cases
    .map((c) => {
      const meta = [c.case_number, c.court].filter(Boolean).join(' · ');
      const cnt = `${c.recording_count} ${c.recording_count === 1 ? 'inspelning' : 'inspelningar'}`;
      return `
        <button type="button" class="list-row" data-open-case="${esc(c.id)}">
          <div class="list-row-main">
            <div class="list-row-title-serif">${esc(c.title)}</div>
            ${meta ? `<div class="list-row-meta">${esc(meta)}</div>` : ''}
          </div>
          <div class="list-row-trail tabular">
            <span>${esc(cnt)}</span>
            <span class="chevron">›</span>
          </div>
        </button>`;
    })
    .join('');

  return `
    <main class="page-body">
      <div class="page-header">
        <div class="page-header-left">
          <h1 class="page-title">Ärenden</h1>
        </div>
        <div class="page-actions">
          <button type="button" class="btn-primary" id="btn-nytt-arende">Nytt ärende</button>
        </div>
      </div>
      ${noticeHtml}
      <div class="card">${rows}</div>
    </main>`;
}

function fmtBytes(bytes?: number | null): string {
  if (!bytes || bytes <= 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${Math.round(kb)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb.toFixed(mb >= 100 ? 0 : 1).replace('.', ',')} MB`;
  const gb = mb / 1024;
  return `${gb.toFixed(2).replace('.', ',')} GB`;
}

function renderCaseScreen(): string {
  if (!activeCaseDetail) return '';
  const c = activeCaseDetail.case;
  const canEdit = activeCaseDetail.my_role !== 'viewer';
  const isOwner = activeCaseDetail.my_role === 'owner';
  const meta = [c.case_number, c.court].filter(Boolean).join(' · ');
  const noticeHtml = notice
    ? `<div class="notice-bar ${notice.kind === 'conflict' ? 'conflict' : ''}"><span>${esc(notice.text)}</span><button type="button" class="btn-ghost" id="btn-dismiss-notice">✕</button></div>`
    : '';

  let bodyHtml = '';
  if (uploadProgress) {
    bodyHtml = `
      <div class="empty-state">
        <h2>Laddar upp</h2>
        <div class="progress-bar"><div class="progress-fyll" style="width:${uploadProgress.pct}%"></div></div>
        <p class="tabular">${esc(uploadProgress.label)}</p>
      </div>`;
  } else if (!activeCaseDetail.recordings.length) {
    bodyHtml = `
      <div class="empty-state">
        <div class="empty-icon">▶</div>
        <h2>Inga inspelningar ännu</h2>
        <p>Ladda upp en ljud- eller videofil för att starta transkriberingen.</p>
        ${canEdit ? `<button type="button" class="btn-primary" id="btn-empty-upload">Ladda upp fil</button>` : ''}
      </div>`;
  } else {
    const rows = activeCaseDetail.recordings
      .map((r) => {
        const isReady = r.status === 'ready';
        const pillCls =
          r.review_state === 'reviewed'
            ? ' reviewed'
            : r.status === 'failed'
              ? ' failed'
              : r.review_state === 'in_progress' && isReady
                ? ' attention'
                : '';
        const pillText = isReady ? reviewLabelShort(r.review_state) : r.progress_label || statusFallbackLabel(r.status);
        const sizeStr = fmtBytes(r.file_size_bytes);
        const sub = isReady
          ? [fmtHms(r.duration_ms), sizeStr, `v${r.rev}`].filter(Boolean).join(' · ')
          : [r.original_filename, sizeStr].filter(Boolean).join(' · ');
        return `
          <button type="button" class="list-row" data-open-rec="${esc(r.id)}">
            <div class="list-row-main">
              <div class="list-row-title">${esc(r.title)}</div>
              <div class="list-row-meta tabular">${esc(sub)}</div>
            </div>
            <div class="list-row-trail">
              <span class="status-pill${pillCls}">${esc(pillText)}</span>
              <span class="chevron">›</span>
            </div>
          </button>`;
      })
      .join('');
    bodyHtml = `<div class="section-heading">Inspelningar</div><div class="card">${rows}</div>`;
  }

  return `
    <main class="page-body">
      ${renderSubBreadcrumbs()}
      <div class="page-header">
        <div class="page-header-left">
          <div class="title-row">
            <button type="button" class="back-btn" id="btn-back-cases" aria-label="Tillbaka">←</button>
            <h1 class="page-title">${esc(c.title)}</h1>
          </div>
          ${meta ? `<div class="page-meta">${esc(meta)}</div>` : ''}
        </div>
        <div class="page-actions">
          <button type="button" class="btn-outline" id="btn-atkomst">Åtkomst & jäv</button>
          ${canEdit ? `<button type="button" class="btn-primary" id="btn-ladda-upp">Ladda upp fil</button><input type="file" id="upload-file-input" hidden accept=".m4a,.mp3,.wav,.webm,.ogg,.opus,.flac,.aac,.wma,.wmv,.mxf,.mp4,.mov,.mkv,.avi,.m4v,.ts" multiple />` : ''}
          <details class="meny">
            <summary class="btn-outline" aria-label="Fler alternativ">⋯</summary>
            <div class="meny-panel">
              <button type="button" class="meny-rad" id="btn-sok-alla">Sök i alla inspelningar</button>
              ${isOwner ? `<button type="button" class="meny-rad" id="btn-redig-arende">Ärendeinställningar</button>` : ''}
            </div>
          </details>
        </div>
      </div>
      ${noticeHtml}
      ${bodyHtml}
    </main>`;
}

function renderParagraphsHtml(): string {
  if (!snapshot) return '';
  const rec = snapshot.recording;
  const canEdit = snapshot.my_role !== 'viewer';
  const pendingSugs = snapshot.suggestions.filter((s) => s.status === 'pending');
  const leasesMap = new Map(snapshot.leases.map((l) => [l.segment_id, l]));
  const searchTerms = parseSearchTerms(searchQuery);
  const paragraphs = groupParagraphs(snapshot.segments, snapshot.speakers);

  const filtered = paragraphs.filter((p) => {
    if (filterSpeakerId) {
      if (filterSpeakerId === '__okand__' && p.speaker_id !== null) return false;
      if (filterSpeakerId !== '__okand__' && p.speaker_id !== filterSpeakerId) return false;
    }
    if (searchTerms.length) {
      const hay = (p.speaker_name + ' ' + p.segments.map((s) => s.text).join(' ')).toLowerCase();
      if (!searchTerms.every((t) => hay.includes(t))) return false;
    }
    return true;
  });

  const matchCounter = { total: 0, activeIdx: activeSearchMatchIdx };

  const html = filtered
    .map((p) => {
      const dotCls = p.color_idx !== null ? `c${p.color_idx}` : 'okand';
      const segIdsJson = esc(JSON.stringify(p.segments.map((s) => s.id)));
      const tidStr = (p.split_interpolated ? '~' : '') + fmtHms(p.start_ms);
      const isRowActive = p.segments.some((s) => s.id === activePlayingSegId);

      const segsHtml = p.segments
        .map((seg) => {
          const lease = leasesMap.get(seg.id);
          const lockedByOther = lease && lease.user_id !== auth.user?.id;
          const segSugs = pendingSugs.filter((sg) => (!sg.segment_id || sg.segment_id === seg.id) && seg.text.includes(sg.find));

          if (editingSegId === seg.id && canEdit) {
            const segIdx = snapshot!.segments.findIndex((s) => s.id === seg.id);
            const nxtSeg = segIdx >= 0 ? snapshot!.segments[segIdx + 1] : undefined;
            const nxtInNextRow = !!nxtSeg && (nxtSeg.new_paragraph || nxtSeg.speaker_id !== seg.speaker_id);
            const nxtSpkName = nxtSeg
              ? (nxtSeg.speaker_id ? snapshot!.speakers.find((sp) => sp.id === nxtSeg.speaker_id)?.name : null) || 'Okänd'
              : '';
            const nxtPreview = nxtSeg ? (nxtSeg.text.length > 48 ? `${nxtSeg.text.slice(0, 48)}…` : nxtSeg.text) : '';
            const mergeLabel = nxtInNextRow ? 'Slå ihop med raden under ↓' : 'Slå ihop med nästa ↓';
            const mergeTitle = nxtSeg
              ? `Slå ihop med ${nxtInNextRow ? `raden under (${fmtHms(nxtSeg.start_ms)}, ${nxtSpkName})` : `nästa mening (${fmtHms(nxtSeg.start_ms)})`}: "${nxtPreview}"`
              : '';
            return `
              <div class="redig-box" data-edit-box="${esc(seg.id)}">
                <textarea id="active-seg-ta" rows="3">${esc(seg.text)}</textarea>
                <div class="redig-verktyg">
                  <div style="display:inline-flex;gap:4px;flex-wrap:wrap">
                    <button type="button" class="btn-ghost" id="ta-play">▶ Spela</button>
                    <button type="button" class="btn-ghost" id="ta-split">Dela</button>
                    ${nxtSeg ? `<button type="button" class="btn-ghost" id="ta-merge" data-merge-target="${esc(nxtSeg.id)}" data-merge-next-row="${nxtInNextRow ? '1' : '0'}" title="${esc(mergeTitle)}">${mergeLabel}</button>` : ''}
                    <button type="button" class="btn-ghost" id="ta-para">${seg.new_paragraph ? 'Foga samman' : 'Nytt stycke'}</button>
                    ${seg.edited ? `<button type="button" class="btn-ghost" id="ta-restore">Återställ</button>` : ''}
                    <button type="button" class="btn-ghost" id="ta-del" style="color:var(--danger)">Ta bort</button>
                  </div>
                  <div style="display:inline-flex;gap:6px">
                    <button type="button" class="btn-outline" id="ta-cancel" style="padding:4px 10px;font-size:12.5px">Avbryt</button>
                    <button type="button" class="btn-primary" id="ta-done" style="padding:4px 12px;font-size:12.5px">Klar</button>
                  </div>
                </div>
              </div>`;
          }

          const innerTxt = renderHighlightedText(seg.text, segSugs, searchTerms, matchCounter);
          const leaseBadge = lockedByOther
            ? `<span class="lease-tagg">${esc(lease.user_name)} redigerar ${canEdit ? `<button type="button" class="btn-ghost" data-takeover="${esc(seg.id)}" style="padding:0 4px;font-size:11.5px;color:var(--attention)">Ta över</button>` : ''}</span>`
            : '';
          const origBlock =
            showOriginalText && seg.edited
              ? `<div class="orig-rad">Original (${esc(fmtHms(seg.start_ms))}): ${esc(seg.raw_text)}</div>`
              : '';
          const activeSegCls = seg.id === activePlayingSegId ? ' aktiv-seg' : '';

          return `<span class="seg-span${activeSegCls}${lockedByOther ? ' last-av-annan' : ''}" data-seg-id="${esc(seg.id)}"><button type="button" class="seg-spela" data-play-seg="${esc(seg.id)}" aria-label="Spela mening">▶</button>${innerTxt}</span>${leaseBadge}${origBlock} `;
        })
        .join('');

      return `
        <div class="stycke-rad${isRowActive ? ' aktiv-spel' : ''}" data-start-ms="${p.start_ms}">
          <div class="stycke-vanster">
            <button type="button" class="talar-knapp" data-pop-spk="${esc(p.speaker_id || '')}" data-pop-segs="${segIdsJson}" data-pop-start="${p.start_ms}" data-pop-end="${p.end_ms}" ${canEdit ? '' : 'disabled'}>
              <span class="prick ${dotCls}"></span>
              <span class="namn">${esc(p.speaker_name)}</span>
            </button>
            ${p.speaker_role && p.speaker_role.toLowerCase() !== p.speaker_name.toLowerCase() ? `<span class="talar-roll">${esc(p.speaker_role)}</span>` : ''}
            <button type="button" class="tid-knapp tabular" data-jump-ms="${p.start_ms}">${esc(tidStr)}</button>
          </div>
          <div class="stycke-hoger"><div class="stycke-text">${segsHtml}</div></div>
          <button type="button" class="stycke-kopiera" data-copy-para="${esc(JSON.stringify({ title: rec.title, tid: tidStr, speaker: p.speaker_name, text: p.segments.map((s) => s.text).join(' ') }))}">Kopiera</button>
        </div>`;
    })
    .join('');

  lastSearchMatchTotal = matchCounter.total;
  if (activeSearchMatchIdx >= lastSearchMatchTotal) activeSearchMatchIdx = 0;
  return html || '<p style="padding:24px 18px;margin:0;color:var(--muted)">Inga träffar.</p>';
}

function updateSearchUi(): void {
  const cntEl = document.getElementById('sok-traff-info');
  const navEl = document.getElementById('sok-nav-wrap');
  const hasQ = searchQuery.trim().length > 0;
  if (navEl) navEl.hidden = !hasQ;
  if (cntEl) cntEl.textContent = hasQ ? (lastSearchMatchTotal > 0 ? `${activeSearchMatchIdx + 1}/${lastSearchMatchTotal}` : '0') : '';
}

function renderTranscriptOnly(): void {
  const listEl = document.getElementById('stycke-lista');
  if (!listEl) return;
  listEl.innerHTML = renderParagraphsHtml();
  updateSearchUi();
  bindTranscriptEvents();
}

function renderRecordingScreen(): string {
  if (!snapshot || !activeCaseDetail) return '';
  const rec = snapshot.recording;
  const c = activeCaseDetail.case;
  const canEdit = snapshot.my_role !== 'viewer';
  const isOwner = snapshot.my_role === 'owner';

  const contextLine = [c.title, c.case_number].filter(Boolean).join(' · ');

  if (rec.status !== 'ready') {
    const isCancelled = rec.status === 'failed' && rec.progress_label === 'Avbruten';
    const heading =
      rec.status === 'failed' ? (isCancelled ? 'Transkriberingen avbröts' : 'Transkriberingen misslyckades') : 'Transkriberar';
    const subText =
      rec.status === 'failed'
        ? isCancelled
          ? ''
          : rec.error_message || 'Ett fel uppstod.'
        : rec.progress_label || rec.status;
    return `
      <main class="page-body narrow">
        <div class="page-header">
          <div class="page-header-left">
            <div class="context-line">${esc(contextLine)}</div>
            <div class="title-row">
              <button type="button" class="back-btn" id="btn-back-case" aria-label="Tillbaka">←</button>
              <h1 class="page-title">${esc(rec.title)}</h1>
            </div>
          </div>
        </div>
        <div class="empty-state">
          <h2>${heading}</h2>
          ${rec.status !== 'failed' ? `<div class="progress-bar"><div class="progress-fyll" style="width:${rec.progress_pct}%"></div></div>` : ''}
          ${subText ? `<p>${esc(subText)}</p>` : ''}
          <div style="display:inline-flex;gap:10px;align-items:center;justify-content:center;flex-wrap:wrap">
            ${rec.status !== 'failed' && canEdit ? `<button type="button" class="btn-outline" id="btn-cancel-job">Avbryt transkribering</button>` : ''}
            ${rec.status === 'failed' && canEdit ? `<button type="button" class="btn-primary" id="btn-retry-job">Försök igen</button>` : ''}
            ${rec.status === 'failed' && canEdit ? `<button type="button" class="btn-outline" id="btn-delete-failed-rec">Ta bort</button>` : ''}
          </div>
        </div>
      </main>`;
  }

  const pendingSugs = snapshot.suggestions.filter((s) => s.status === 'pending');
  const rs = rec.review_status;

  // Guidat 1-stegs primärval (DESIGN.md § 3 & § 4): Granska förslag → Markera korrekturläst → Exportera Word
  let primaryBtnHtml = '';
  let secondaryBtnHtml = '';
  const exportMenuItems = `
    <a class="meny-rad" href="${appUrl(`/api/recordings/${encodeURIComponent(rec.id)}/export/docx`)}">Word (.docx)</a>
    <button type="button" class="meny-rad" id="btn-copy-word">Kopiera för Word</button>
    <a class="meny-rad" href="${appUrl(`/api/recordings/${encodeURIComponent(rec.id)}/export/txt`)}">Text (.txt)</a>
    <a class="meny-rad" href="${appUrl(`/api/recordings/${encodeURIComponent(rec.id)}/export/txt10s`)}">10 s-lästext (.txt)</a>
    <a class="meny-rad" href="${appUrl(`/api/recordings/${encodeURIComponent(rec.id)}/export/srt`)}">Undertexter (.srt)</a>
    <a class="meny-rad" href="${appUrl(`/api/recordings/${encodeURIComponent(rec.id)}/export/json`)}">JSON (Schema v2)</a>
    ${rec.has_audio ? `<div class="meny-sep"></div><a class="meny-rad" href="${appUrl(`/api/recordings/${encodeURIComponent(rec.id)}/audio?download=1`)}">Ljudfil (.m4a)</a>` : ''}`;

  if (canEdit && pendingSugs.length > 0) {
    primaryBtnHtml = `<button type="button" class="btn-primary" id="btn-primary-sugs">Granska förslag (${pendingSugs.length})</button>`;
    secondaryBtnHtml = `<details class="meny"><summary class="btn-outline">Exportera ▾</summary><div class="meny-panel">${exportMenuItems}</div></details>`;
  } else if (canEdit && rs.state !== 'reviewed') {
    primaryBtnHtml = `<button type="button" class="btn-primary" id="btn-primary-review">Markera korrekturläst</button>`;
    secondaryBtnHtml = `<details class="meny"><summary class="btn-outline">Exportera ▾</summary><div class="meny-panel">${exportMenuItems}</div></details>`;
  } else if (canEdit) {
    primaryBtnHtml = `<a class="btn-primary" href="${appUrl(`/api/recordings/${encodeURIComponent(rec.id)}/export/docx`)}">Exportera Word</a>`;
    secondaryBtnHtml = `<details class="meny"><summary class="btn-outline">Fler format ▾</summary><div class="meny-panel">${exportMenuItems}</div></details>`;
  }

  const statusPillCls = rs.state === 'reviewed' ? ' reviewed' : rs.state === 'unreviewed' ? ' attention' : '';
  const statusPillText =
    rs.state === 'in_progress' && rs.reviewed_until_ms !== null
      ? `Under granskning t.o.m. ${fmtHms(rs.reviewed_until_ms)}`
      : reviewLabelShort(rs.state);

  const spkCounts = new Map<string, number>();
  let unknownCount = 0;
  for (const s of snapshot.segments) {
    if (s.speaker_id) spkCounts.set(s.speaker_id, (spkCounts.get(s.speaker_id) || 0) + 1);
    else unknownCount++;
  }
  const speakerChipsHtml =
    snapshot.speakers
      .map(
        (sp) => `
      <button type="button" class="talar-chip${filterSpeakerId === sp.id ? ' aktiv' : ''}" data-chip-spk="${esc(sp.id)}">
        <span class="prick c${sp.color_idx % 8}"></span>
        <span>${esc(sp.name)}</span>
      </button>`,
      )
      .join('') +
    (unknownCount > 0
      ? `<button type="button" class="talar-chip${filterSpeakerId === '__okand__' ? ' aktiv' : ''}" data-chip-spk="__okand__"><span class="prick okand"></span><span>Okänd</span></button>`
      : '');

  const segById = new Map(snapshot.segments.map((s) => [s.id, s]));
  const sugsStripHtml =
    showSuggestionsPanel && pendingSugs.length
      ? `<div class="strip-panel">
           <div class="strip-header">
             <span class="section-heading" style="margin:0">Förslag att granska (${pendingSugs.length})</span>
             <div style="display:inline-flex;gap:6px">
               ${canEdit ? `<button type="button" class="btn-ghost" id="btn-accept-all-sugs" style="color:var(--primary)">Godkänn alla</button>` : ''}
               <button type="button" class="btn-ghost" id="btn-close-sugs">Stäng</button>
             </div>
           </div>
           ${pendingSugs
             .map((sg) => {
               const seg = sg.segment_id ? segById.get(sg.segment_id) : snapshot!.segments.find((s) => s.text.includes(sg.find));
               const tidBtn = seg
                 ? `<button type="button" class="tid-knapp tabular" data-jump-ms="${seg.start_ms}" style="padding-left:0;margin-right:8px">▶ ${esc(fmtHms(seg.start_ms))}</button>`
                 : '';
               return `
                 <div class="strip-row">
                   <div>${tidBtn}<span class="forslag-gammal">${esc(sg.find)}</span> → <span class="forslag-ny">${esc(sg.replace)}</span></div>
                   ${
                     canEdit
                       ? `<div style="display:inline-flex;gap:6px;flex-shrink:0">
                            <button type="button" class="btn-outline" data-sug-accept="${esc(sg.id)}" style="padding:3px 9px;font-size:12.5px">Godkänn</button>
                            <button type="button" class="btn-ghost" data-sug-dismiss="${esc(sg.id)}" style="padding:3px 8px;font-size:12.5px">Avvisa</button>
                          </div>`
                       : ''
                   }
                 </div>`;
             })
             .join('')}
         </div>`
      : '';

  const replaceStripHtml =
    showReplaceBar && canEdit
      ? `<div class="strip-panel" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
           <input id="inp-replace" class="search-input" type="text" value="${esc(replaceQuery)}" placeholder="Ersätt med…" />
           <button type="button" class="btn-outline" id="btn-rep-next" style="padding:5px 10px;font-size:12.5px">Ersätt nästa</button>
           <button type="button" class="btn-outline" id="btn-rep-all" style="padding:5px 10px;font-size:12.5px">Ersätt alla</button>
           <button type="button" class="btn-ghost" id="btn-close-rep" style="margin-left:auto">Stäng</button>
         </div>`
      : '';

  const qc = rec.qc || {};
  const qcStripHtml = showQcPanel
    ? `<div class="strip-panel">
         <div class="strip-header">
           <span class="section-heading" style="margin:0">Kvalitetskontroll</span>
           <button type="button" class="btn-ghost" id="btn-close-qc">Stäng</button>
         </div>
         <div class="kv-row"><span style="color:var(--muted)">Talartäckning</span><span class="tabular">${qc.speaker_coverage_pct ?? '–'} % (${qc.word_count ?? '–'} ord)</span></div>
         <div class="kv-row"><span style="color:var(--muted)">Original SHA-256</span><span style="font-family:var(--font-mono);font-size:11.5px;word-break:break-all">${esc(rec.source_sha256)}</span></div>
         ${
           (qc.repetition_warnings || []).length
             ? `<div class="kv-row"><span style="color:var(--danger)">Upprepningar</span><span>${(qc.repetition_warnings || []).map((w) => `<button type="button" class="tid-knapp" data-jump-ms="${w.start_ms}">▶ ${esc(fmtHms(w.start_ms))}</button>`).join(' ')}</span></div>`
             : ''
         }
         ${
           (qc.silence_gaps || []).length
             ? `<div class="kv-row"><span style="color:var(--muted)">Tysta avsnitt (≥ 15 s)</span><span>${(qc.silence_gaps || []).map((g) => `<button type="button" class="tid-knapp" data-jump-ms="${g.start_ms}">▶ ${esc(fmtHms(g.start_ms))}</button>`).join(' ')}</span></div>`
             : ''
         }
       </div>`
    : '';

  const noticeHtml = notice
    ? `<div class="notice-bar ${notice.kind === 'conflict' ? 'conflict' : ''}">
         <span>${esc(notice.text)}</span>
         <div style="display:inline-flex;gap:6px">
           ${notice.copyText ? `<button type="button" class="btn-outline" id="btn-copy-conflict" style="padding:3px 8px;font-size:12px">Kopiera utkast</button>` : ''}
           <button type="button" class="btn-ghost" id="btn-dismiss-notice">✕</button>
         </div>
       </div>`
    : '';

  const paragraphsHtml = renderParagraphsHtml();
  const hasQ = searchQuery.trim().length > 0;
  const ur = snapshot.undo_redo;
  const canUndo = ur ? ur.can_undo : rec.rev > 0;
  const canRedo = ur ? ur.can_redo : false;
  const isMac = /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent);
  const undoKey = isMac ? '⌘Z' : 'Ctrl+Z';
  const redoKey = isMac ? '⇧⌘Z' : 'Ctrl+Y';
  const undoTitle = canUndo
    ? `Ångra${ur?.next_undo_op ? `: ${OP_LABELS[ur.next_undo_op] || ur.next_undo_op}` : ''} (${undoKey})${ur && ur.undo_count > 1 ? ` · ${ur.undo_count} steg` : ''}`
    : `Ångra (${undoKey})`;
  const redoTitle = canRedo
    ? `Gör om${ur?.next_redo_op ? `: ${OP_LABELS[ur.next_redo_op] || ur.next_redo_op}` : ''} (${redoKey})${ur && ur.redo_count > 1 ? ` · ${ur.redo_count} steg` : ''}`
    : `Gör om (${redoKey})`;

  return `
    <main class="page-body">
      ${renderSubBreadcrumbs()}
      <div class="page-header">
        <div class="page-header-left">
          <div class="title-row">
            <button type="button" class="back-btn" id="btn-back-case" aria-label="Tillbaka till ärendet">←</button>
            <h1 class="page-title">${esc(rec.title)}</h1>
          </div>
          <div class="page-meta tabular">
            <span class="status-pill${statusPillCls}">${esc(statusPillText)}</span>
            <span>${esc(fmtHms(rec.duration_ms))}</span>
            ${sseStatus === 'reconnecting' ? `<span id="live-status"><span class="live-dot reconnecting"></span> Återansluter…</span>` : `<span id="live-status" hidden></span>`}
            ${rs.state === 'in_progress' && rs.reviewed_until_ms !== null ? `<button type="button" class="btn-ghost" id="btn-jump-bookmark" style="padding:1px 6px;font-size:12.5px">Hoppa till bokmärke</button>` : ''}
          </div>
        </div>
        <div class="page-actions">
          ${secondaryBtnHtml}
          ${primaryBtnHtml}
          <details class="meny">
            <summary class="btn-outline" aria-label="Fler alternativ">⋯</summary>
            <div class="meny-panel">
              <button type="button" class="meny-rad" id="btn-historik">Historik (v${rec.rev})</button>
              <button type="button" class="meny-rad" id="btn-toggle-qc">Kvalitetskontroll</button>
              <button type="button" class="meny-rad" id="btn-atkomst">Åtkomst & jäv</button>
              <button type="button" class="meny-rad" id="btn-sok-alla">Sök i alla inspelningar</button>
              <div class="meny-sep"></div>
              <label class="meny-rad" style="display:flex;align-items:center;gap:8px;cursor:pointer">
                <input type="checkbox" id="cb-visa-orig"${showOriginalText ? ' checked' : ''} /> Visa originaltext
              </label>
              ${canEdit ? `<button type="button" class="meny-rad" id="btn-set-bookmark">Sätt granskningsbokmärke här</button>` : ''}
              <div style="padding:6px 10px">
                <div style="font-size:11.5px;color:var(--muted);margin-bottom:4px">Auto-backning</div>
                <select id="sel-autoback" class="meny-select">
                  ${[0, 1, 1.5, 2].map((s) => `<option value="${s}"${autoBackSec === s ? ' selected' : ''}>${s === 0 ? 'Av' : `${s} s`}</option>`).join('')}
                </select>
              </div>
              ${
                canEdit
                  ? `<div style="padding:4px 10px 6px">
                       <div style="font-size:11.5px;color:var(--muted);margin-bottom:4px">Status</div>
                       <select id="sel-review-state" class="meny-select">
                         <option value="unreviewed"${rs.state === 'unreviewed' ? ' selected' : ''}>Ogranskad</option>
                         <option value="in_progress"${rs.state === 'in_progress' ? ' selected' : ''}>Under granskning</option>
                         <option value="reviewed"${rs.state === 'reviewed' ? ' selected' : ''}>Korrekturläst</option>
                       </select>
                     </div>
                     <div class="meny-sep"></div>
                     <button type="button" class="meny-rad" id="btn-redig-rec">Redigera uppgifter</button>`
                  : ''
              }
              ${isOwner ? `<button type="button" class="meny-rad danger" id="btn-arkiv-rec">Arkivera inspelning</button>` : ''}
            </div>
          </details>
        </div>
      </div>

      ${noticeHtml}

      <div class="card">
        <div class="doc-toolbar">
          <div class="talare-rad">${speakerChipsHtml}</div>
          <div class="search-wrap">
            ${
              canEdit
                ? `<span class="undo-redo-group">
                     <button type="button" class="btn-ghost undo-btn" id="btn-undo" title="${esc(undoTitle)}"${canUndo ? '' : ' disabled'}>↶ Ångra</button>
                     <button type="button" class="btn-ghost undo-btn" id="btn-redo" title="${esc(redoTitle)}"${canRedo ? '' : ' disabled'}>↷ Gör om</button>
                   </span>`
                : ''
            }
            <input id="inp-search" class="search-input" type="search" value="${esc(searchQuery)}" placeholder="Sök i texten" />
            <span id="sok-nav-wrap" style="display:inline-flex;align-items:center;gap:4px"${hasQ ? '' : ' hidden'}>
              <span class="search-count tabular" id="sok-traff-info">${hasQ ? (lastSearchMatchTotal > 0 ? `${activeSearchMatchIdx + 1}/${lastSearchMatchTotal}` : '0') : ''}</span>
              <button type="button" class="btn-ghost" id="btn-sok-prev" style="padding:3px 6px">←</button>
              <button type="button" class="btn-ghost" id="btn-sok-next" style="padding:3px 6px">→</button>
              ${canEdit ? `<button type="button" class="btn-ghost" id="btn-toggle-replace">Ersätt</button>` : ''}
            </span>
          </div>
        </div>

        ${sugsStripHtml}
        ${replaceStripHtml}
        ${qcStripHtml}

        <div id="stycke-lista">${paragraphsHtml}</div>
      </div>
    </main>

    <div class="botten-spelare">
      <div class="botten-progress" id="bp-progress"><div class="botten-progress-fyll" id="bp-fill"></div></div>
      <div class="botten-rad">
        <button type="button" class="spela-cirkel" id="bp-play" aria-label="Spela">${audio.paused ? '▶' : '⏸'}</button>
        <button type="button" class="btn-ghost tabular" id="bp-back">&minus;5 s</button>
        <button type="button" class="btn-ghost tabular" id="bp-fwd">+5 s</button>
        <span class="botten-tid tabular" id="bp-time">00:00 / ${esc(fmtHms(rec.duration_ms))}</span>
        <label class="folj-etikett" style="margin-left:8px"><input type="checkbox" id="cb-folj-ljud"${followAudio ? ' checked' : ''} /> Följ ljud</label>
        <span style="flex:1"></span>
        <select id="bp-speed" aria-label="Hastighet" class="dev-select tabular">
          ${[0.75, 1, 1.25, 1.5, 1.75, 2].map((r) => `<option value="${r}"${audio.playbackRate === r ? ' selected' : ''}>${r}×</option>`).join('')}
        </select>
      </div>
    </div>`;
}

function render(): void {
  if (!auth.authenticated || !auth.user) {
    renderLogin();
    return;
  }
  const screenHtml = view === 'cases' ? renderCasesScreen() : view === 'case' ? renderCaseScreen() : renderRecordingScreen();

  appEl.innerHTML = `
    ${renderTopbar()}
    ${screenHtml}
    <aside id="history-drawer" class="drawer" hidden></aside>
    <div id="speaker-popover" class="popover" hidden></div>
    <dialog id="nytt-arende-modal" class="modal"></dialog>
    <dialog id="redig-arende-modal" class="modal"></dialog>
    <dialog id="atkomst-modal" class="modal"></dialog>
    <dialog id="sok-alla-modal" class="modal"></dialog>
  `;

  bindGlobalScreenEvents();
  if (view === 'recording') {
    bindRecordingEvents();
    bindTranscriptEvents();
    updatePlayerBarDom();
  }
  if (showHistoryDrawer) renderHistoryDrawer();
}

// ---------------- Event-bindningar ----------------
function bindGlobalScreenEvents(): void {
  document.getElementById('nav-transcription-home')?.addEventListener('click', (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    if (uploadProgress) {
      if (!confirm('En filuppladdning pågår. Vill du avbryta och gå till ärendelistan?')) return;
    } else if (hasDirtySegmentEdit()) {
      if (!confirm('Du har osparade ändringar i texten. Vill du lämna utan att spara?')) return;
    }
    void goCases();
  });

  document.querySelectorAll<HTMLAnchorElement>('[data-foynet-nav]').forEach((a) => {
    a.addEventListener('click', (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      if (APP_BASE === '') {
        e.preventDefault();
        notice = { text: `Navigering till ${a.dataset.foynetNav} fungerar när portalen körs på foynet.se.`, kind: 'info' };
        render();
        return;
      }
      if (uploadProgress) {
        if (!confirm('En filuppladdning pågår och avbryts om du lämnar sidan. Vill du fortsätta?')) {
          e.preventDefault();
          return;
        }
      } else if (hasDirtySegmentEdit()) {
        if (!confirm('Du har osparade ändringar i texten. Vill du lämna utan att spara?')) {
          e.preventDefault();
          return;
        }
      }
      stopRecordingSession();
    });
  });

  document.querySelectorAll<HTMLButtonElement>('[data-set-theme]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const mode = btn.dataset.setTheme as ThemeMode;
      setThemeMode(mode);
      document.querySelectorAll<HTMLButtonElement>('[data-set-theme]').forEach((b) => {
        const active = b.dataset.setTheme === mode;
        b.classList.toggle('active', active);
        b.setAttribute('aria-pressed', String(active));
      });
    });
  });

  document.getElementById('crumb-cases')?.addEventListener('click', goCases);
  document.getElementById('btn-back-cases')?.addEventListener('click', goCases);
  document.getElementById('crumb-case')?.addEventListener('click', () => {
    if (activeCaseId) void goCase(activeCaseId);
  });
  document.getElementById('btn-back-case')?.addEventListener('click', () => {
    if (activeCaseId) void goCase(activeCaseId);
  });

  document.getElementById('dev-user-sel')?.addEventListener('change', async (e) => {
    const uid = (e.target as HTMLSelectElement).value;
    stopRecordingSession();
    const res = await api.devLogin(uid);
    setCsrfToken(res.csrf_token);
    activeCaseId = null;
    activeCaseDetail = null;
    activeRecordingId = null;
    snapshot = null;
    view = 'cases';
    setRouteHash(null, null);
    await bootstrap();
  });

  document.getElementById('btn-logout')?.addEventListener('click', async () => {
    stopRecordingSession();
    try {
      sessionStorage.clear();
      if (!auth.dev_auth) {
        localStorage.removeItem('foynetv2_authToken');
      }
    } catch {
      /* ignore */
    }
    await api.logout();
    auth.authenticated = false;
    auth.user = null;
    setCsrfToken(null);
    render();
  });

  document.getElementById('btn-dismiss-notice')?.addEventListener('click', () => {
    notice = null;
    render();
  });
  document.getElementById('btn-copy-conflict')?.addEventListener('click', () => {
    if (notice?.copyText && navigator.clipboard) void navigator.clipboard.writeText(notice.copyText);
  });

  document.getElementById('btn-nytt-arende')?.addEventListener('click', openCreateCaseModal);
  document.getElementById('btn-atkomst')?.addEventListener('click', openAccessModal);
  document.getElementById('btn-sok-alla')?.addEventListener('click', openCaseSearchModal);
  document.getElementById('btn-redig-arende')?.addEventListener('click', openEditCaseModal);

  document.querySelectorAll<HTMLButtonElement>('[data-open-case]').forEach((b) => {
    b.addEventListener('click', () => void goCase(b.dataset.openCase!));
  });
  document.querySelectorAll<HTMLButtonElement>('[data-open-rec]').forEach((b) => {
    b.addEventListener('click', () => void goRecording(b.dataset.openRec!));
  });

  // Uppladdning i ärendevyn
  const upInp = document.getElementById('upload-file-input') as HTMLInputElement | null;
  document.getElementById('btn-ladda-upp')?.addEventListener('click', () => upInp?.click());
  document.getElementById('btn-empty-upload')?.addEventListener('click', () => upInp?.click());
  upInp?.addEventListener('change', async () => {
    const files = Array.from(upInp.files || []);
    upInp.value = '';
    if (!files.length || !activeCaseId) return;
    let lastRecId: string | null = null;
    try {
      for (let i = 0; i < files.length; i++) {
        const file = files[i];
        const prefix = files.length > 1 ? `${i + 1}/${files.length} · ` : '';
        uploadProgress = { pct: 1, label: `${prefix}${file.name}` };
        render();
        const res = await api.uploadFileChunked(activeCaseId, file, (pct, label) => {
          uploadProgress = { pct, label: `${prefix}${label}` };
          render();
        });
        lastRecId = res.recording_id;
      }
      uploadProgress = null;
      activeCaseDetail = await api.getCase(activeCaseId);
      if (lastRecId) await goRecording(lastRecId);
      else render();
    } catch (err) {
      uploadProgress = null;
      notice = { text: err instanceof Error ? err.message : 'Uppladdningen misslyckades.', kind: 'conflict' };
      render();
    }
  });
}

function scrollToActiveSearchMatch(): void {
  const el = document.querySelector<HTMLElement>(`mark.sok-mark[data-match-idx="${activeSearchMatchIdx}"]`);
  if (el) {
    document.querySelectorAll('mark.sok-mark.aktuell').forEach((m) => m.classList.remove('aktuell'));
    el.classList.add('aktuell');
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
  updateSearchUi();
}

async function copyForWord(): Promise<void> {
  if (!snapshot || !activeCaseDetail) return;
  const rec = snapshot.recording;
  const c = activeCaseDetail.case;
  const paragraphs = groupParagraphs(snapshot.segments, snapshot.speakers);
  const sub = [c.court, c.case_number].filter(Boolean).join(' · ');
  const htmlDoc = [
    `<h2 style="font-family:Calibri,sans-serif;color:#173f35;margin-bottom:4pt">${esc(rec.title)}</h2>`,
    sub ? `<p style="font-family:Calibri,sans-serif;color:#5b6472;font-size:10pt;margin:0 0 4pt">${esc(sub)}</p>` : '',
    `<p style="font-family:Calibri,sans-serif;color:#7a2e1d;font-style:italic;font-size:9.5pt;margin:0 0 10pt">Arbetsutskrift – originalljudet är primärt bevismedel. Kontrollera ordalydelsen mot ljudet före citat. (v${rec.rev} · SHA-256: ${esc(rec.source_sha256)})</p>`,
    ...paragraphs.map((p) => {
      const tid = (p.split_interpolated ? '~' : '') + fmtFullHms(p.start_ms);
      const lbl = p.speaker_id
        ? p.speaker_role && p.speaker_role.toLowerCase() !== p.speaker_name.toLowerCase()
          ? `${p.speaker_name} (${p.speaker_role})`
          : p.speaker_name
        : '';
      const txt = p.segments.map((s) => s.text).join(' ');
      if (lbl) {
        return `<p style="font-family:Calibri,sans-serif;margin:8pt 0 2pt"><strong style="color:#173f35">${esc(lbl)}</strong> <span style="color:#5b6472;font-size:9.5pt">[${esc(tid)}]</span></p><p style="font-family:Calibri,sans-serif;margin:0 0 6pt">${esc(txt)}</p>`;
      }
      return `<p style="font-family:Calibri,sans-serif;margin:4pt 0 6pt"><span style="color:#5b6472;font-size:9.5pt">[${esc(tid)}]</span> ${esc(txt)}</p>`;
    }),
  ].join('');
  const plain = paragraphs
    .map((p) => {
      const tid = (p.split_interpolated ? '~' : '') + fmtFullHms(p.start_ms);
      const txt = p.segments.map((s) => s.text).join(' ');
      return p.speaker_id ? `${p.speaker_name} [${tid}]\n${txt}` : `[${tid}] ${txt}`;
    })
    .join('\n\n');
  try {
    if (typeof ClipboardItem !== 'undefined' && navigator.clipboard?.write) {
      await navigator.clipboard.write([
        new ClipboardItem({
          'text/html': new Blob([htmlDoc], { type: 'text/html' }),
          'text/plain': new Blob([plain], { type: 'text/plain' }),
        }),
      ]);
    } else if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(plain);
    }
    notice = { text: 'Kopierat för Word.', kind: 'info' };
    render();
  } catch {
    notice = { text: 'Kunde inte kopiera till urklipp.', kind: 'conflict' };
    render();
  }
}

function bindRecordingEvents(): void {
  document.getElementById('btn-cancel-job')?.addEventListener('click', async () => {
    if (!activeRecordingId) return;
    const btn = document.getElementById('btn-cancel-job') as HTMLButtonElement | null;
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Avbryter…';
    }
    try {
      await api.cancelJob(activeRecordingId);
      await goRecording(activeRecordingId);
    } catch (err) {
      notice = { text: err instanceof Error ? err.message : 'Kunde inte avbryta.', kind: 'conflict' };
      render();
    }
  });

  document.getElementById('btn-delete-failed-rec')?.addEventListener('click', async () => {
    if (!activeRecordingId || !activeCaseId) return;
    await api.archiveRecording(activeRecordingId);
    await goCase(activeCaseId);
  });

  document.getElementById('btn-retry-job')?.addEventListener('click', async () => {
    if (!activeRecordingId) return;
    await api.retryJob(activeRecordingId);
    await goRecording(activeRecordingId);
  });

  document.getElementById('btn-primary-sugs')?.addEventListener('click', () => {
    showSuggestionsPanel = !showSuggestionsPanel;
    render();
  });
  document.getElementById('btn-primary-review')?.addEventListener('click', () => {
    void runOp('set_review_status', { state: 'reviewed' });
  });
  document.getElementById('btn-copy-word')?.addEventListener('click', () => void copyForWord());
  document.getElementById('btn-historik')?.addEventListener('click', async () => {
    if (!activeRecordingId) return;
    showHistoryDrawer = !showHistoryDrawer;
    if (showHistoryDrawer) historyItems = (await api.getHistory(activeRecordingId)).history;
    renderHistoryDrawer();
  });
  document.getElementById('btn-toggle-qc')?.addEventListener('click', () => {
    showQcPanel = !showQcPanel;
    render();
  });
  document.getElementById('btn-close-qc')?.addEventListener('click', () => {
    showQcPanel = false;
    render();
  });
  document.getElementById('btn-close-sugs')?.addEventListener('click', () => {
    showSuggestionsPanel = false;
    render();
  });
  document.getElementById('btn-accept-all-sugs')?.addEventListener('click', () => {
    showSuggestionsPanel = false;
    void runOp('accept_all_suggestions', {});
  });
  document.getElementById('btn-undo')?.addEventListener('click', () => void runUndoRedo('undo'));
  document.getElementById('btn-redo')?.addEventListener('click', () => void runUndoRedo('redo'));
  document.getElementById('cb-visa-orig')?.addEventListener('change', (e) => {
    showOriginalText = (e.target as HTMLInputElement).checked;
    render();
  });
  document.getElementById('sel-autoback')?.addEventListener('change', (e) => {
    autoBackSec = parseFloat((e.target as HTMLSelectElement).value) || 0;
  });
  document.getElementById('sel-review-state')?.addEventListener('change', (e) => {
    void runOp('set_review_status', { state: (e.target as HTMLSelectElement).value });
  });
  document.getElementById('btn-set-bookmark')?.addEventListener('click', () => {
    const ms = Math.round(audio.currentTime * 1000);
    void runOp('set_review_status', { state: 'in_progress', reviewed_until_ms: ms });
  });
  document.getElementById('btn-jump-bookmark')?.addEventListener('click', () => {
    const ms = snapshot?.recording.review_status.reviewed_until_ms;
    if (ms !== null && ms !== undefined) jumpTo(ms / 1000);
  });
  document.getElementById('btn-redig-rec')?.addEventListener('click', openEditRecordingModal);
  document.getElementById('btn-arkiv-rec')?.addEventListener('click', async () => {
    if (!activeRecordingId || !activeCaseId) return;
    if (!window.confirm('Arkivera denna inspelning?')) return;
    try {
      await api.archiveRecording(activeRecordingId);
      await goCase(activeCaseId);
    } catch (err) {
      notice = { text: err instanceof Error ? err.message : 'Kunde inte arkivera.', kind: 'conflict' };
      render();
    }
  });

  // Sök & ersätt
  const searchEl = document.getElementById('inp-search') as HTMLInputElement | null;
  searchEl?.addEventListener('input', () => {
    searchQuery = searchEl.value;
    activeSearchMatchIdx = 0;
    renderTranscriptOnly();
  });
  document.getElementById('btn-sok-next')?.addEventListener('click', () => {
    if (lastSearchMatchTotal <= 0) return;
    activeSearchMatchIdx = (activeSearchMatchIdx + 1) % lastSearchMatchTotal;
    scrollToActiveSearchMatch();
  });
  document.getElementById('btn-sok-prev')?.addEventListener('click', () => {
    if (lastSearchMatchTotal <= 0) return;
    activeSearchMatchIdx = (activeSearchMatchIdx - 1 + lastSearchMatchTotal) % lastSearchMatchTotal;
    scrollToActiveSearchMatch();
  });
  document.getElementById('btn-toggle-replace')?.addEventListener('click', () => {
    showReplaceBar = !showReplaceBar;
    render();
  });
  document.getElementById('btn-close-rep')?.addEventListener('click', () => {
    showReplaceBar = false;
    render();
  });
  const repInp = document.getElementById('inp-replace') as HTMLInputElement | null;
  repInp?.addEventListener('input', () => {
    replaceQuery = repInp.value;
  });
  document.getElementById('btn-rep-next')?.addEventListener('click', () => {
    if (!searchQuery.trim()) return;
    void runOp('replace_all', { find: searchQuery, replace: replaceQuery, all: false });
  });
  document.getElementById('btn-rep-all')?.addEventListener('click', () => {
    if (!searchQuery.trim()) return;
    void runOp('replace_all', { find: searchQuery, replace: replaceQuery, all: true });
  });

  // Förslag & QC tidskoder
  document.querySelectorAll<HTMLButtonElement>('[data-sug-accept]').forEach((b) => {
    b.addEventListener('click', () => void runOp('resolve_suggestion', { suggestion_id: b.dataset.sugAccept, decision: 'accepted' }));
  });
  document.querySelectorAll<HTMLButtonElement>('[data-sug-dismiss]').forEach((b) => {
    b.addEventListener('click', () => void runOp('resolve_suggestion', { suggestion_id: b.dataset.sugDismiss, decision: 'dismissed' }));
  });
  document.querySelectorAll<HTMLButtonElement>('.strip-panel [data-jump-ms]').forEach((b) => {
    b.addEventListener('click', () => jumpTo(Number(b.dataset.jumpMs) / 1000));
  });

  // Talare-chips (direkt filtrering utan fördröjning; talarbyte görs via klick på talarnamnet i texten)
  document.querySelectorAll<HTMLButtonElement>('[data-chip-spk]').forEach((b) => {
    const sid = b.dataset.chipSpk!;
    b.addEventListener('click', () => {
      filterSpeakerId = filterSpeakerId === sid ? '' : sid;
      render();
    });
  });

  // Bottenspelare
  document.getElementById('bp-play')?.addEventListener('click', togglePlay);
  document.getElementById('bp-back')?.addEventListener('click', () => {
    playStopAtSec = null;
    audio.currentTime = Math.max(0, audio.currentTime - 5);
  });
  document.getElementById('bp-fwd')?.addEventListener('click', () => {
    playStopAtSec = null;
    audio.currentTime = Math.min(audio.duration || 1e9, audio.currentTime + 5);
  });
  document.getElementById('cb-folj-ljud')?.addEventListener('change', (e) => {
    followAudio = (e.target as HTMLInputElement).checked;
  });
  document.getElementById('bp-speed')?.addEventListener('change', (e) => {
    audio.playbackRate = parseFloat((e.target as HTMLSelectElement).value) || 1;
  });
  document.getElementById('bp-progress')?.addEventListener('click', (e) => {
    const bar = e.currentTarget as HTMLElement;
    const rect = bar.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const dur = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : (snapshot?.recording.duration_ms || 0) / 1000;
    if (dur > 0) {
      playStopAtSec = null;
      audio.currentTime = frac * dur;
    }
  });
}

function bindTranscriptEvents(): void {
  const canEdit = snapshot?.my_role !== 'viewer';

  document.querySelectorAll<HTMLButtonElement>('#stycke-lista [data-play-seg]').forEach((b) => {
    b.addEventListener('click', (e) => {
      e.stopPropagation();
      const seg = snapshot?.segments.find((s) => s.id === b.dataset.playSeg);
      if (seg) jumpTo(seg.start_ms / 1000, Math.max(seg.start_ms / 1000 + 0.8, seg.end_ms / 1000 + 0.15));
    });
  });
  document.querySelectorAll<HTMLButtonElement>('#stycke-lista [data-jump-ms]').forEach((b) => {
    b.addEventListener('click', () => jumpTo(Number(b.dataset.jumpMs) / 1000));
  });
  document.querySelectorAll<HTMLButtonElement>('#stycke-lista [data-pop-spk]').forEach((b) => {
    b.addEventListener('click', (e) => {
      e.stopPropagation();
      const spkId = b.dataset.popSpk || null;
      const segIds = JSON.parse(b.dataset.popSegs || '[]') as string[];
      openSpeakerPopover(b, spkId, segIds, Number(b.dataset.popStart || 0), Number(b.dataset.popEnd || 0), false);
    });
  });
  document.querySelectorAll<HTMLButtonElement>('#stycke-lista [data-copy-para]').forEach((b) => {
    b.addEventListener('click', () => {
      const info = JSON.parse(b.dataset.copyPara || '{}') as { title: string; tid: string; speaker: string; text: string };
      const cite = `[${info.title}, ${info.tid}, ${info.speaker}] "${info.text}"`;
      if (navigator.clipboard) void navigator.clipboard.writeText(cite);
      const old = b.textContent;
      b.textContent = 'Kopierat';
      window.setTimeout(() => {
        b.textContent = old;
      }, 1000);
    });
  });
  document.querySelectorAll<HTMLElement>('#stycke-lista [data-seg-id]').forEach((el) => {
    el.addEventListener('click', () => {
      if (canEdit) void beginEditSegment(el.dataset.segId!, false);
    });
  });
  document.querySelectorAll<HTMLButtonElement>('#stycke-lista [data-takeover]').forEach((b) => {
    b.addEventListener('click', (e) => {
      e.stopPropagation();
      void beginEditSegment(b.dataset.takeover!, true);
    });
  });

  const activeTa = document.getElementById('active-seg-ta') as HTMLTextAreaElement | null;
  if (activeTa && editingSegId && snapshot) {
    const seg = snapshot.segments.find((s) => s.id === editingSegId);
    if (seg) {
      const saveAndClose = async () => {
        const val = activeTa.value.trim();
        clearEditingStateOnly(seg.id);
        if (val && val !== seg.text) {
          await runOp('edit_text', { segment_id: seg.id, expected_rev: seg.seg_rev, text: val });
        } else {
          renderTranscriptOnly();
        }
      };
      const doSplit = async () => {
        const pos = activeTa.selectionStart;
        const val = activeTa.value.trim();
        clearEditingStateOnly(seg.id);
        let curRev = seg.seg_rev;
        if (val && val !== seg.text) {
          const ok = await runOp('edit_text', { segment_id: seg.id, expected_rev: curRev, text: val });
          if (!ok) return;
          curRev = snapshot?.segments.find((s) => s.id === seg.id)?.seg_rev ?? curRev + 1;
        }
        await runOp('split_segment', { segment_id: seg.id, expected_rev: curRev, cursor_pos: pos });
      };

      activeTa.addEventListener('keydown', (e) => {
        if (e.ctrlKey && e.altKey) return;
        if (e.key === 'Escape') {
          e.preventDefault();
          cancelEditSegment();
          return;
        }
        if ((e.metaKey || e.ctrlKey) && !e.shiftKey && e.key === 'Enter') {
          e.preventDefault();
          void saveAndClose();
          return;
        }
        if (e.ctrlKey && e.shiftKey && e.code === 'Space') {
          e.preventDefault();
          togglePlay();
          return;
        }
        if (e.ctrlKey && !e.shiftKey && (e.key === ',' || e.key === '.')) {
          e.preventDefault();
          playStopAtSec = null;
          audio.currentTime = Math.max(0, Math.min(audio.duration || 1e9, audio.currentTime + (e.key === ',' ? -5 : 5)));
          return;
        }
        if (e.ctrlKey && e.shiftKey && e.key === 'Enter') {
          e.preventDefault();
          void doSplit();
        }
      });

      document.getElementById('ta-play')?.addEventListener('click', () => {
        jumpTo(seg.start_ms / 1000, Math.max(seg.start_ms / 1000 + 0.8, seg.end_ms / 1000 + 0.15));
      });
      document.getElementById('ta-cancel')?.addEventListener('click', cancelEditSegment);
      document.getElementById('ta-done')?.addEventListener('click', () => void saveAndClose());
      document.getElementById('ta-split')?.addEventListener('click', () => void doSplit());
      const mergeBtn = document.getElementById('ta-merge') as HTMLButtonElement | null;
      const setMergeHighlight = (on: boolean) => {
        const tid = mergeBtn?.dataset.mergeTarget;
        if (!tid) return;
        const targetSpan = document.querySelector<HTMLElement>(`#stycke-lista [data-seg-id="${CSS.escape(tid)}"]`);
        if (targetSpan) {
          targetSpan.classList.toggle('merge-target', on);
          if (mergeBtn?.dataset.mergeNextRow === '1') {
            targetSpan.closest('.stycke-rad')?.classList.toggle('merge-target-row', on);
          }
        }
      };
      mergeBtn?.addEventListener('mouseenter', () => setMergeHighlight(true));
      mergeBtn?.addEventListener('mouseleave', () => setMergeHighlight(false));
      mergeBtn?.addEventListener('focus', () => setMergeHighlight(true));
      mergeBtn?.addEventListener('blur', () => setMergeHighlight(false));
      mergeBtn?.addEventListener('click', async () => {
        setMergeHighlight(false);
        const idx = snapshot!.segments.findIndex((s) => s.id === seg.id);
        const nxt = snapshot!.segments[idx + 1];
        if (!nxt) return;
        const val = activeTa.value.trim();
        clearEditingStateOnly(seg.id);
        let curRev = seg.seg_rev;
        if (val && val !== seg.text) {
          const ok = await runOp('edit_text', { segment_id: seg.id, expected_rev: curRev, text: val });
          if (!ok) return;
          curRev = snapshot?.segments.find((s) => s.id === seg.id)?.seg_rev ?? curRev + 1;
        }
        await runOp('merge_segments', { segment_a_id: seg.id, expected_rev_a: curRev, segment_b_id: nxt.id, expected_rev_b: nxt.seg_rev });
      });
      document.getElementById('ta-para')?.addEventListener('click', async () => {
        clearEditingStateOnly(seg.id);
        await runOp('toggle_paragraph', { segment_id: seg.id, expected_rev: seg.seg_rev, new_paragraph: !seg.new_paragraph });
      });
      document.getElementById('ta-restore')?.addEventListener('click', async () => {
        clearEditingStateOnly(seg.id);
        await runOp('restore_original', { segment_id: seg.id, expected_rev: seg.seg_rev });
      });
      document.getElementById('ta-del')?.addEventListener('click', async () => {
        clearEditingStateOnly(seg.id);
        await runOp('delete_segment', { segment_id: seg.id, expected_rev: seg.seg_rev });
      });
    }
  }
}

// ---------------- "Vem talar?" Popover (minimalistisk, självförklarande) ----------------
function closePopover(): void {
  const pop = document.getElementById('speaker-popover');
  if (pop) {
    pop.hidden = true;
    pop.innerHTML = '';
  }
  popoverListening = false;
}

function openSpeakerPopover(
  anchor: HTMLElement,
  currentSpkId: string | null,
  segIds: string[],
  startMs: number,
  endMs: number,
  defaultAll: boolean,
): void {
  const pop = document.getElementById('speaker-popover');
  if (!pop || !snapshot) return;
  const curSpk = currentSpkId ? snapshot.speakers.find((s) => s.id === currentSpkId) : null;
  const spkCounts = new Map<string, number>();
  for (const s of snapshot.segments) {
    if (s.speaker_id) spkCounts.set(s.speaker_id, (spkCounts.get(s.speaker_id) || 0) + 1);
  }
  const rect = anchor.getBoundingClientRect();
  pop.style.left = `${Math.max(12, Math.min(window.innerWidth - 304, rect.left))}px`;
  pop.style.top = `${Math.max(12, Math.min(window.innerHeight - 360, rect.bottom + 6))}px`;

  const listHtml =
    snapshot.speakers
      .map(
        (sp) => `
      <button type="button" class="pop-val${sp.id === currentSpkId ? ' vald' : ''}" data-pick-spk="${esc(sp.id)}">
        <span style="display:inline-flex;align-items:center;gap:8px;min-width:0">
          <span class="avatar c${sp.color_idx % 8}">${esc((sp.name[0] || '?').toUpperCase())}</span>
          <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(sp.name)}</span>
        </span>
        <span class="tabular" style="color:var(--muted);font-size:12px">${spkCounts.get(sp.id) || 0}</span>
      </button>`,
      )
      .join('') +
    `<button type="button" class="pop-val${!currentSpkId ? ' vald' : ''}" data-pick-spk="__okand__">
       <span style="display:inline-flex;align-items:center;gap:8px"><span class="avatar okand">?</span><span>Okänd</span></span>
     </button>`;

  pop.innerHTML = `
    <div class="pop-huvud">
      <strong style="font-size:13.5px">Talare</strong>
      <button type="button" class="modal-close" id="pop-close" aria-label="Stäng">✕</button>
    </div>
    <button type="button" class="pop-lyssna" id="pop-listen">▶ Lyssna på rösten</button>
    ${
      curSpk
        ? `<div class="pop-scope">
             <label><input type="checkbox" id="pop-all-cb"${defaultAll ? ' checked' : ''} /><span>Ändra alla "${esc(curSpk.name)}"</span></label>
           </div>`
        : ''
    }
    <div class="pop-rad">
      <input id="pop-rename-inp" type="text" value="${esc(curSpk?.name || '')}" placeholder="Namn" />
      <button type="button" class="btn-primary" id="pop-rename-save" style="padding:5px 10px;font-size:12.5px">Spara</button>
    </div>
    <div class="pop-lista">${listHtml}</div>
    <div class="pop-rad" style="margin-top:8px;margin-bottom:0">
      <input id="pop-new-inp" type="text" placeholder="Ny talare…" />
      <button type="button" class="btn-outline" id="pop-new-btn" style="padding:5px 9px;font-size:12.5px">Lägg till</button>
    </div>`;
  pop.hidden = false;

  const isAll = () => Boolean((document.getElementById('pop-all-cb') as HTMLInputElement | null)?.checked);
  document.getElementById('pop-close')?.addEventListener('click', closePopover);
  document.getElementById('pop-listen')?.addEventListener('click', () => {
    if (popoverListening && !audio.paused) {
      audio.pause();
      popoverListening = false;
      updatePopoverListenBtn();
      return;
    }
    popoverListening = true;
    const s = startMs / 1000;
    jumpTo(s, Math.max(s + 1.5, Math.min(endMs / 1000, s + 12)));
    updatePopoverListenBtn();
  });

  const renameInp = document.getElementById('pop-rename-inp') as HTMLInputElement | null;
  if (renameInp) {
    renameInp.focus();
    renameInp.select();
  }

  const doRename = async () => {
    const newName = renameInp?.value.trim() || '';
    if (!newName || !activeRecordingId || !snapshot) return;
    closePopover();
    if (curSpk && isAll()) {
      await runOp('rename_speaker', { speaker_id: curSpk.id, expected_rev: curSpk.speaker_rev, name: newName });
    } else {
      const existing = snapshot.speakers.find((s) => s.name.toLowerCase() === newName.toLowerCase());
      if (existing) {
        await runOp('assign_speaker', { segment_ids: segIds, speaker_id: existing.id });
      } else {
        try {
          const ev = await api.postOp(activeRecordingId, 'add_speaker', { name: newName, role: '' });
          const createdId = ((ev.after as { speaker?: { id: string } })?.speaker?.id) || null;
          if (createdId) await runOp('assign_speaker', { segment_ids: segIds, speaker_id: createdId });
        } catch (err) {
          notice = { text: err instanceof Error ? err.message : 'Kunde inte lägga till talare.', kind: 'conflict' };
          render();
        }
      }
    }
  };
  document.getElementById('pop-rename-save')?.addEventListener('click', () => void doRename());
  renameInp?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') void doRename();
  });

  pop.querySelectorAll<HTMLButtonElement>('[data-pick-spk]').forEach((b) => {
    b.addEventListener('click', async () => {
      const targetId = b.dataset.pickSpk === '__okand__' ? null : b.dataset.pickSpk!;
      closePopover();
      if (curSpk && isAll()) {
        if (targetId && targetId !== curSpk.id) {
          await runOp('merge_speakers', { source_speaker_id: curSpk.id, target_speaker_id: targetId });
        } else if (!targetId) {
          const allIds = snapshot!.segments.filter((s) => s.speaker_id === curSpk.id).map((s) => s.id);
          await runOp('assign_speaker', { segment_ids: allIds, speaker_id: null });
        }
      } else {
        await runOp('assign_speaker', { segment_ids: segIds, speaker_id: targetId });
      }
    });
  });

  const addNew = async () => {
    const newName = (document.getElementById('pop-new-inp') as HTMLInputElement).value.trim();
    if (!newName || !activeRecordingId) return;
    closePopover();
    try {
      const ev = await api.postOp(activeRecordingId, 'add_speaker', { name: newName, role: '' });
      const createdId = ((ev.after as { speaker?: { id: string } })?.speaker?.id) || null;
      if (createdId) {
        const targetSegs = curSpk && isAll() ? snapshot!.segments.filter((s) => s.speaker_id === curSpk.id).map((s) => s.id) : segIds;
        await runOp('assign_speaker', { segment_ids: targetSegs, speaker_id: createdId });
      }
    } catch (err) {
      notice = { text: err instanceof Error ? err.message : 'Kunde inte lägga till talare.', kind: 'conflict' };
      render();
    }
  };
  document.getElementById('pop-new-btn')?.addEventListener('click', () => void addNew());
  document.getElementById('pop-new-inp')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') void addNew();
  });
}

// Klick utanför stänger popover & menyer
document.addEventListener('click', (e) => {
  const target = e.target as Node;
  const pop = document.getElementById('speaker-popover');
  if (pop && !pop.hidden && !pop.contains(target)) closePopover();
  document.querySelectorAll<HTMLDetailsElement>('details.meny[open]').forEach((d) => {
    if (!d.contains(target)) d.open = false;
  });
});

// Svensksäkra kortkommandon
document.addEventListener('keydown', (e) => {
  if (e.ctrlKey && e.altKey) return;
  const el = e.target as HTMLElement | null;
  const tag = el?.tagName || '';
  const inField = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
  const inInteractiveUi = Boolean(el?.closest('button, a, summary, header, dialog, [role="menu"], [role="menuitem"], [role="dialog"]'));

  if (e.key === 'Escape') {
    const pop = document.getElementById('speaker-popover');
    if (pop && !pop.hidden) {
      closePopover();
      return;
    }
    if (showHistoryDrawer) {
      showHistoryDrawer = false;
      renderHistoryDrawer();
      return;
    }
    const openMenu = document.querySelector<HTMLDetailsElement>('details.meny[open]');
    if (openMenu) {
      openMenu.open = false;
      return;
    }
  }
  if (inField || view !== 'recording') return;

  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') {
    if (snapshot && snapshot.my_role !== 'viewer') {
      e.preventDefault();
      void runUndoRedo(e.shiftKey ? 'redo' : 'undo');
    }
    return;
  }
  if (e.ctrlKey && !e.metaKey && !e.shiftKey && e.key.toLowerCase() === 'y') {
    if (snapshot && snapshot.my_role !== 'viewer') {
      e.preventDefault();
      void runUndoRedo('redo');
    }
    return;
  }
  if (inInteractiveUi || !snapshot?.recording.has_audio) return;

  if (e.code === 'Space' && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    togglePlay();
  } else if (e.key === 'ArrowLeft' && !e.metaKey && !e.ctrlKey) {
    e.preventDefault();
    playStopAtSec = null;
    audio.currentTime = Math.max(0, audio.currentTime - (e.shiftKey ? 10 : 3));
  } else if (e.key === 'ArrowRight' && !e.metaKey && !e.ctrlKey) {
    e.preventDefault();
    playStopAtSec = null;
    audio.currentTime = Math.min(audio.duration || 1e9, audio.currentTime + (e.shiftKey ? 10 : 3));
  }
});

// Skydda pågående filuppladdning eller osparad textredigering vid navigering
window.addEventListener('beforeunload', (e) => {
  if (uploadProgress !== null || hasDirtySegmentEdit()) {
    e.preventDefault();
    e.returnValue = '';
  }
});

// Släpp aktivt redigeringslås på servern när fliken lämnas
window.addEventListener('pagehide', () => {
  if (!editingSegId || !activeRecordingId) return;
  const tok = getCsrfToken();
  if (!tok) return;
  try {
    void fetch(appUrl(`/api/recordings/${encodeURIComponent(activeRecordingId)}/leases/${encodeURIComponent(editingSegId)}`), {
      method: 'DELETE',
      credentials: 'same-origin',
      headers: { 'X-CSRF-Token': tok },
      keepalive: true,
    });
  } catch {
    /* ignore */
  }
});

// ---------------- Historik-drawer ----------------
const OP_LABELS: Record<string, string> = {
  edit_text: 'Redigerade text',
  split_segment: 'Delade stycke',
  merge_segments: 'Slog ihop stycken',
  delete_segment: 'Tog bort stycke',
  restore_original: 'Återställde original',
  toggle_paragraph: 'Styckebrytning',
  assign_speaker: 'Bytte talare',
  rename_speaker: 'Döpte om talare',
  add_speaker: 'Ny talare',
  merge_speakers: 'Slog ihop talare',
  replace_all: 'Sök & ersätt',
  resolve_suggestion: 'Hanterade förslag',
  accept_all_suggestions: 'Godkände alla förslag',
  set_review_status: 'Ändrade status',
  undo: 'Ångrade ändring',
  redo: 'Gjorde om ändring',
};

function describeHistoryOp(h: HistoryEvent): string {
  if (h.op_type === 'undo') {
    const inner = typeof h.before?.undone_op === 'string' ? h.before.undone_op : '';
    return inner ? `Ångrade: ${OP_LABELS[inner] || inner}` : OP_LABELS.undo;
  }
  if (h.op_type === 'redo') {
    const inner = typeof h.before?.redone_op === 'string' ? h.before.redone_op : '';
    return inner ? `Gjorde om: ${OP_LABELS[inner] || inner}` : OP_LABELS.redo;
  }
  return OP_LABELS[h.op_type] || h.op_type;
}

function renderHistoryDrawer(): void {
  const drawer = document.getElementById('history-drawer');
  if (!drawer) return;
  if (!showHistoryDrawer) {
    drawer.hidden = true;
    return;
  }
  drawer.hidden = false;
  drawer.innerHTML = `
    <div class="drawer-huvud">
      <h3>Historik</h3>
      <button type="button" class="modal-close" id="btn-close-hist" aria-label="Stäng">✕</button>
    </div>
    <div class="drawer-kropp">
      ${
        historyItems.length
          ? historyItems
              .map(
                (h) => `
              <div class="hist-row">
                <div class="hist-tid tabular">${esc(h.created_at.slice(11, 19))}</div>
                <div>
                  <div style="font-weight:500">v${h.rev} · ${esc(describeHistoryOp(h))}</div>
                  <div style="color:var(--muted);font-size:12px">${esc(h.actor_name)}</div>
                </div>
              </div>`,
              )
              .join('')
          : '<p style="color:var(--muted);font-size:13.5px">Inga ändringar ännu.</p>'
      }
    </div>`;
  document.getElementById('btn-close-hist')?.addEventListener('click', () => {
    showHistoryDrawer = false;
    renderHistoryDrawer();
  });
}

// ---------------- Dialoger (DESIGN.md: Avbryt längst till vänster, Primär längst till höger, ingen fot-linje) ----------------
function openCreateCaseModal(): void {
  const dlg = document.getElementById('nytt-arende-modal') as HTMLDialogElement | null;
  if (!dlg) return;
  dlg.innerHTML = `
    <div class="modal-head">
      <div><h3>Nytt ärende</h3></div>
      <button type="button" class="modal-close" id="na-x" aria-label="Stäng">✕</button>
    </div>
    <div class="falt"><label for="na-titel">Ärendenamn</label><input id="na-titel" type="text" placeholder="t.ex. Kvarteret Eken" /></div>
    <details style="margin-top:4px">
      <summary style="cursor:pointer;font-size:13px;color:var(--muted)">Språk (Svenska)</summary>
      <div style="margin-top:10px">
        <div class="falt" style="margin-bottom:0">
          <select id="na-sprak" aria-label="Språk">
            <option value="sv" selected>Svenska</option>
            <option value="en">Engelska</option>
            <option value="auto">Automatiskt</option>
          </select>
        </div>
      </div>
    </details>
    <div class="modal-fot">
      <button type="button" class="btn-outline" id="na-stang">Avbryt</button>
      <button type="button" class="btn-primary" id="na-spara">Skapa ärende</button>
    </div>`;
  const submitCreate = async () => {
    const titel = (document.getElementById('na-titel') as HTMLInputElement).value.trim();
    if (!titel) return;
    const res = await api.createCase({
      title: titel,
      case_number: '',
      court: '',
      language: (document.getElementById('na-sprak') as HTMLSelectElement).value,
      initial_prompt: '',
    });
    dlg.close();
    await refreshCases();
    await goCase(res.case.id);
  };
  document.getElementById('na-x')?.addEventListener('click', () => dlg.close());
  document.getElementById('na-stang')?.addEventListener('click', () => dlg.close());
  document.getElementById('na-spara')?.addEventListener('click', () => void submitCreate());
  const titleInp = document.getElementById('na-titel') as HTMLInputElement | null;
  titleInp?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      void submitCreate();
    }
  });
  dlg.showModal();
  titleInp?.focus();
}

function openCaseSearchModal(): void {
  const dlg = document.getElementById('sok-alla-modal') as HTMLDialogElement | null;
  if (!dlg || !activeCaseDetail) return;
  dlg.innerHTML = `
    <div class="modal-head">
      <div><h3>Sök i alla inspelningar</h3><p class="modal-sub">${esc(activeCaseDetail.case.title)}</p></div>
      <button type="button" class="modal-close" id="sa-x" aria-label="Stäng">✕</button>
    </div>
    <div style="display:flex;gap:8px;margin-bottom:14px">
      <input id="sa-inp" type="search" placeholder="Sökord eller &quot;fras&quot;" style="flex:1;border:1px solid var(--border);border-radius:7px;padding:7px 10px" />
      <button type="button" class="btn-primary" id="sa-run">Sök</button>
    </div>
    <div id="sa-results" style="max-height:320px;overflow-y:auto"></div>
    <div class="modal-fot">
      <button type="button" class="btn-outline" id="sa-close">Stäng</button>
    </div>`;

  const runSearch = async () => {
    const q = (document.getElementById('sa-inp') as HTMLInputElement).value.trim();
    const box = document.getElementById('sa-results')!;
    if (!q || !activeCaseId) return;
    box.innerHTML = '<p style="color:var(--muted);font-size:13px">Söker…</p>';
    const res = await api.searchCase(activeCaseId, q);
    if (!res.matches.length) {
      box.innerHTML = '<p style="color:var(--muted);font-size:13px">Inga träffar.</p>';
      return;
    }
    box.innerHTML = res.matches
      .map(
        (m: CaseSearchMatch) => `
        <button type="button" class="list-row" style="padding:10px 4px" data-jump-rec="${esc(m.recording_id)}" data-jump-ms="${m.start_ms}">
          <div class="list-row-main">
            <div style="font-size:12.5px;color:var(--primary);font-weight:500">${esc(m.recording_title)} · <span class="tabular">${esc(fmtHms(m.start_ms))}</span></div>
            <div style="font-size:13.5px;margin-top:2px">${esc(m.text)}</div>
          </div>
          <span class="chevron">›</span>
        </button>`,
      )
      .join('');
    box.querySelectorAll<HTMLButtonElement>('[data-jump-rec]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.jumpRec!;
        const ms = Number(btn.dataset.jumpMs || 0);
        dlg.close();
        if (rid === activeRecordingId && view === 'recording') jumpTo(ms / 1000);
        else await goRecording(rid, ms / 1000);
      });
    });
  };
  document.getElementById('sa-run')?.addEventListener('click', () => void runSearch());
  const saInp = document.getElementById('sa-inp') as HTMLInputElement;
  saInp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') void runSearch();
  });
  document.getElementById('sa-x')?.addEventListener('click', () => dlg.close());
  document.getElementById('sa-close')?.addEventListener('click', () => dlg.close());
  dlg.showModal();
  saInp.focus();
}

function openEditCaseModal(): void {
  const dlg = document.getElementById('redig-arende-modal') as HTMLDialogElement | null;
  if (!dlg || !activeCaseDetail) return;
  const c = activeCaseDetail.case;
  dlg.innerHTML = `
    <div class="modal-head">
      <div><h3>Ärendeinställningar</h3></div>
      <button type="button" class="modal-close" id="ec-x" aria-label="Stäng">✕</button>
    </div>
    <div class="falt"><label for="ec-titel">Ärendenamn</label><input id="ec-titel" type="text" value="${esc(c.title)}" /></div>
    <div class="falt">
      <label for="ec-sprak">Språk</label>
      <select id="ec-sprak">
        <option value="sv"${(c.language || 'sv') === 'sv' ? ' selected' : ''}>Svenska</option>
        <option value="en"${c.language === 'en' ? ' selected' : ''}>Engelska</option>
        <option value="auto"${c.language === 'auto' ? ' selected' : ''}>Automatiskt</option>
      </select>
    </div>
    <label style="display:flex;align-items:center;gap:10px;font-size:13.5px;cursor:pointer">
      <input type="checkbox" id="ec-hold"${c.legal_hold ? ' checked' : ''} /> Bevarandespärr (hindrar arkivering)
    </label>
    <div class="modal-fot">
      <div class="modal-fot-left">
        <button type="button" class="btn-outline" id="ec-stang">Avbryt</button>
        <button type="button" class="btn-danger-outline" id="ec-arkiv">Arkivera</button>
      </div>
      <button type="button" class="btn-primary" id="ec-spara">Spara</button>
    </div>`;
  document.getElementById('ec-x')?.addEventListener('click', () => dlg.close());
  document.getElementById('ec-stang')?.addEventListener('click', () => dlg.close());
  document.getElementById('ec-spara')?.addEventListener('click', async () => {
    await api.updateCase(c.id, {
      title: (document.getElementById('ec-titel') as HTMLInputElement).value.trim() || c.title,
      language: (document.getElementById('ec-sprak') as HTMLSelectElement).value,
      legal_hold: (document.getElementById('ec-hold') as HTMLInputElement).checked,
    });
    dlg.close();
    await refreshCases();
    activeCaseDetail = await api.getCase(c.id);
    render();
  });
  document.getElementById('ec-arkiv')?.addEventListener('click', async () => {
    if (!window.confirm('Arkivera detta ärende?')) return;
    try {
      await api.archiveCase(c.id);
      dlg.close();
      goCases();
    } catch (err) {
      notice = { text: err instanceof Error ? err.message : 'Kunde inte arkivera.', kind: 'conflict' };
      dlg.close();
      render();
    }
  });
  dlg.showModal();
}

function openEditRecordingModal(): void {
  const dlg = document.getElementById('redig-arende-modal') as HTMLDialogElement | null;
  if (!dlg || !snapshot) return;
  const rec = snapshot.recording;
  dlg.innerHTML = `
    <div class="modal-head">
      <div><h3>Inspelningsuppgifter</h3></div>
      <button type="button" class="modal-close" id="er-x" aria-label="Stäng">✕</button>
    </div>
    <div class="falt"><label for="er-titel">Titel</label><input id="er-titel" type="text" value="${esc(rec.title)}" /></div>
    <div class="falt"><label for="er-person">Person</label><input id="er-person" type="text" value="${esc(rec.person)}" /></div>
    <div class="falt"><label for="er-roll">Roll</label><input id="er-roll" type="text" value="${esc(rec.role)}" /></div>
    <div class="falt"><label for="er-del">Del</label><input id="er-del" type="text" value="${esc(rec.recording_part)}" /></div>
    <div class="modal-fot">
      <button type="button" class="btn-outline" id="er-stang">Avbryt</button>
      <button type="button" class="btn-primary" id="er-spara">Spara</button>
    </div>`;
  document.getElementById('er-x')?.addEventListener('click', () => dlg.close());
  document.getElementById('er-stang')?.addEventListener('click', () => dlg.close());
  document.getElementById('er-spara')?.addEventListener('click', async () => {
    await api.updateRecording(rec.id, {
      title: (document.getElementById('er-titel') as HTMLInputElement).value.trim() || rec.title,
      person: (document.getElementById('er-person') as HTMLInputElement).value.trim(),
      role: (document.getElementById('er-roll') as HTMLInputElement).value.trim(),
      recording_part: (document.getElementById('er-del') as HTMLInputElement).value.trim(),
    });
    dlg.close();
    if (activeCaseId) activeCaseDetail = await api.getCase(activeCaseId);
    snapshot = await api.getSnapshot(rec.id);
    render();
  });
  dlg.showModal();
}

const ROLE_LABELS: Record<string, string> = {
  owner: 'Ägare',
  editor: 'Redigerare',
  viewer: 'Läsare',
};

function openAccessModal(): void {
  const dlg = document.getElementById('atkomst-modal') as HTMLDialogElement | null;
  if (!dlg || !activeCaseDetail) return;
  const isOwner = activeCaseDetail.my_role === 'owner';
  const memberIds = new Set(activeCaseDetail.members.map((m) => m.id));
  const denyIds = new Set(activeCaseDetail.denies.map((d) => d.id));

  const addableUsers = activeCaseDetail.directory.filter((u) => !memberIds.has(u.id) && !denyIds.has(u.id));
  const deniableUsers = activeCaseDetail.directory.filter((u) => u.id !== auth.user?.id && !denyIds.has(u.id));

  const addOptions =
    '<option value="" selected disabled>Välj kollega…</option>' +
    addableUsers.map((u) => `<option value="${esc(u.email)}">${esc(u.display_name)}</option>`).join('');
  const denyOptions =
    '<option value="" selected disabled>Välj kollega att spärra…</option>' +
    deniableUsers.map((u) => `<option value="${esc(u.email)}">${esc(u.display_name)}</option>`).join('');

  const membersHtml = activeCaseDetail.members
    .map(
      (m) => `
      <div class="kv-row">
        <div><strong>${esc(m.display_name)}</strong> <span style="color:var(--muted)">· ${esc(ROLE_LABELS[m.role] || m.role)}</span></div>
        ${isOwner && m.id !== auth.user?.id ? `<button type="button" class="btn-ghost" data-rm-member="${esc(m.id)}" style="color:var(--danger)">Ta bort</button>` : ''}
      </div>`,
    )
    .join('');

  const deniesHtml = activeCaseDetail.denies
    .map(
      (d) => `
      <div class="kv-row">
        <div><strong style="color:var(--danger)">${esc(d.display_name)}</strong>${d.reason ? ` <span style="color:var(--muted)">· ${esc(d.reason)}</span>` : ''}</div>
        ${isOwner ? `<button type="button" class="btn-ghost" data-rm-deny="${esc(d.id)}">Häv</button>` : ''}
      </div>`,
    )
    .join('');

  dlg.innerHTML = `
    <div class="modal-head">
      <div><h3>Åtkomst & jäv</h3></div>
      <button type="button" class="modal-close" id="at-x" aria-label="Stäng">✕</button>
    </div>

    <div style="margin-bottom:14px">${membersHtml}</div>
    ${
      isOwner && addableUsers.length
        ? `<div style="display:flex;gap:6px;margin-bottom:22px">
             <select id="am-email" class="kv-select" style="flex:1">${addOptions}</select>
             <select id="am-role" class="kv-select">
               <option value="editor">Redigerare</option>
               <option value="viewer">Läsare</option>
               <option value="owner">Ägare</option>
             </select>
             <button type="button" class="btn-primary" id="am-add" style="height:34px;padding:0 12px;font-size:13px" disabled>Lägg till</button>
           </div>`
        : ''
    }

    ${
      isOwner
        ? `<div class="section-heading" style="color:var(--danger)">Jävsspärrade</div>
           ${deniesHtml ? `<div style="margin-bottom:10px">${deniesHtml}</div>` : ''}
           ${
             deniableUsers.length
               ? `<div style="display:flex;gap:6px">
                    <select id="ad-email" class="kv-select" style="flex:1">${denyOptions}</select>
                    <input id="ad-reason" class="kv-input" type="text" placeholder="Skäl (valfritt)" style="width:130px" />
                    <button type="button" class="btn-danger-outline" id="ad-add" style="height:34px;padding:0 11px;font-size:13px" disabled>Spärra</button>
                  </div>`
               : ''
           }`
        : ''
    }

    <div class="modal-fot">
      <button type="button" class="btn-outline" id="atkomst-stang">Stäng</button>
    </div>`;

  const reloadModal = async () => {
    if (!activeCaseId) return;
    activeCaseDetail = await api.getCase(activeCaseId);
    dlg.close();
    openAccessModal();
  };

  const amSel = document.getElementById('am-email') as HTMLSelectElement | null;
  const amBtn = document.getElementById('am-add') as HTMLButtonElement | null;
  amSel?.addEventListener('change', () => {
    if (amBtn) amBtn.disabled = !amSel.value;
  });

  const adSel = document.getElementById('ad-email') as HTMLSelectElement | null;
  const adBtn = document.getElementById('ad-add') as HTMLButtonElement | null;
  adSel?.addEventListener('change', () => {
    if (adBtn) adBtn.disabled = !adSel.value;
  });

  document.getElementById('at-x')?.addEventListener('click', () => dlg.close());
  document.getElementById('atkomst-stang')?.addEventListener('click', () => dlg.close());
  amBtn?.addEventListener('click', async () => {
    if (!amSel?.value) return;
    await api.addMember(activeCaseId!, amSel.value, (document.getElementById('am-role') as HTMLSelectElement).value);
    await reloadModal();
  });
  adBtn?.addEventListener('click', async () => {
    if (!adSel?.value) return;
    await api.addDeny(activeCaseId!, adSel.value, (document.getElementById('ad-reason') as HTMLInputElement).value.trim());
    await reloadModal();
  });
  dlg.querySelectorAll<HTMLButtonElement>('[data-rm-member]').forEach((b) => {
    b.addEventListener('click', async () => {
      await api.removeMember(activeCaseId!, b.dataset.rmMember!);
      await reloadModal();
    });
  });
  dlg.querySelectorAll<HTMLButtonElement>('[data-rm-deny]').forEach((b) => {
    b.addEventListener('click', async () => {
      await api.removeDeny(activeCaseId!, b.dataset.rmDeny!);
      await reloadModal();
    });
  });
  dlg.showModal();
}

initThemeSync(() => {
  const mode = getThemeMode();
  document.querySelectorAll<HTMLButtonElement>('[data-set-theme]').forEach((b) => {
    const active = b.dataset.setTheme === mode;
    b.classList.toggle('active', active);
    b.setAttribute('aria-pressed', String(active));
  });
});

void bootstrap();
