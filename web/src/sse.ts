/**
 * fetch-baserad SSE-klient som rent särskiljer 401 (utgången session), 403 (policy_epoch/jäv)
 * och nätverksavbrott, samt automatiskt återansluter med Last-Event-ID.
 */
import { appUrl } from './api';

export interface SseHandlers {
  onEvent: (eventType: string, data: Record<string, unknown>, id: string | null) => void;
  onUnauthorized: () => void;
  onRevoked: (reason: string) => void;
  onStatus: (state: 'connected' | 'reconnecting') => void;
}

export class RecordingSseClient {
  private abort: AbortController | null = null;
  private stopped = false;
  private lastRev: number;
  private recordingId: string;
  private handlers: SseHandlers;

  constructor(recordingId: string, initialRev: number, handlers: SseHandlers) {
    this.recordingId = recordingId;
    this.lastRev = initialRev;
    this.handlers = handlers;
  }

  updateRev(rev: number): void {
    if (rev > this.lastRev) this.lastRev = rev;
  }

  start(): void {
    this.stopped = false;
    void this.connectLoop();
  }

  stop(): void {
    this.stopped = true;
    if (this.abort) this.abort.abort();
    this.abort = null;
  }

  private async connectLoop(): Promise<void> {
    let backoffMs = 1000;
    while (!this.stopped) {
      this.abort = new AbortController();
      try {
        const res = await fetch(
          appUrl(`/api/recordings/${encodeURIComponent(this.recordingId)}/stream?since_rev=${this.lastRev}`),
          {
            method: 'GET',
            headers: { Accept: 'text/event-stream', 'Last-Event-ID': String(this.lastRev) },
            credentials: 'same-origin',
            signal: this.abort.signal,
          },
        );
        if (res.status === 401) {
          this.stopped = true;
          this.handlers.onUnauthorized();
          return;
        }
        if (res.status === 403) {
          this.stopped = true;
          this.handlers.onRevoked('Åtkomsten till ärendet har återkallats.');
          return;
        }
        if (!res.ok || !res.body) {
          throw new Error(`SSE HTTP ${res.status}`);
        }
        backoffMs = 1000;
        this.handlers.onStatus('connected');

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (!this.stopped) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split('\n\n');
          buffer = frames.pop() ?? '';
          for (const frame of frames) {
            this.parseFrame(frame);
          }
        }
      } catch {
        if (this.stopped) return;
      }
      if (this.stopped) return;
      this.handlers.onStatus('reconnecting');
      await new Promise((r) => setTimeout(r, backoffMs));
      backoffMs = Math.min(10000, backoffMs * 2);
    }
  }

  private parseFrame(frame: string): void {
    let evType = 'message';
    let evId: string | null = null;
    const dataLines: string[] = [];
    for (const rawLine of frame.split('\n')) {
      const line = rawLine.replace(/\r$/, '');
      if (!line || line.startsWith(':')) continue;
      if (line.startsWith('event:')) evType = line.slice(6).trim();
      else if (line.startsWith('id:')) evId = line.slice(3).trim();
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
    }
    if (!dataLines.length) return;
    try {
      const parsed = JSON.parse(dataLines.join('\n')) as Record<string, unknown>;
      if (evType === 'revoked') {
        this.stopped = true;
        this.handlers.onRevoked('Åtkomsten har återkallats (policy_epoch).');
        return;
      }
      if (evId && /^\d+$/.test(evId)) this.updateRev(parseInt(evId, 10));
      this.handlers.onEvent(evType, parsed, evId);
    } catch {
      /* ignore malformed frame */
    }
  }
}
