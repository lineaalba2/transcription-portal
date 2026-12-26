-- PostgreSQL 17 produktionsschema för Foyen Transkriptportal
-- Låser samtliga invarianter från arkitekturgranskningen:
--   * UUIDv7-segment-ID:n + ASCII base-62 order_key med COLLATE "C"
--   * Soft-delete tombstones på både segments och speakers
--   * Serialiserad recording_rev via FOR UPDATE på recordings
--   * Append-only transcript_events + security_audit_events med UPDATE/DELETE-spärr
--   * Ärendeisolering (creator-only) + etiska väggar (case_denies, deny > allow) + policy_epoch

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'staff',
    suspended BOOLEAN NOT NULL DEFAULT FALSE,
    policy_epoch INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    policy_epoch INTEGER NOT NULL DEFAULT 1,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS sso_pending (
    id TEXT PRIMARY KEY,
    cookie_nonce TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    case_number TEXT NOT NULL DEFAULT '',
    court TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'sv',
    initial_prompt TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL REFERENCES users(id),
    legal_hold BOOLEAN NOT NULL DEFAULT FALSE,
    archived_at TIMESTAMPTZ,
    policy_epoch INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS case_members (
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('owner', 'editor', 'viewer')),
    added_by TEXT NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (case_id, user_id)
);

-- Etiska väggar / jävsspärr (deny overrides allow överallt)
CREATE TABLE IF NOT EXISTS case_denies (
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (case_id, user_id)
);

CREATE TABLE IF NOT EXISTS recordings (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    person TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    recording_part TEXT NOT NULL DEFAULT '',
    recording_ext_id TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    original_filename TEXT NOT NULL,
    original_relpath TEXT NOT NULL DEFAULT '',
    playback_relpath TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT 'KBLab/kb-whisper-large',
    engine TEXT NOT NULL DEFAULT 'kb-whisper',
    status TEXT NOT NULL DEFAULT 'uploading'
        CHECK (status IN ('uploading', 'queued', 'preparing_audio', 'transcribing', 'diarizing', 'ready', 'enriching_ai', 'failed')),
    progress_pct INTEGER NOT NULL DEFAULT 0,
    progress_label TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    qc_json TEXT NOT NULL DEFAULT '{}',
    review_state TEXT NOT NULL DEFAULT 'unreviewed'
        CHECK (review_state IN ('unreviewed', 'in_progress', 'reviewed')),
    reviewed_until_ms INTEGER,
    reviewer_name TEXT,
    reviewed_at TEXT,
    rev INTEGER NOT NULL DEFAULT 0,
    last_event_hash TEXT NOT NULL DEFAULT 'GENESIS',
    archived_at TIMESTAMPTZ,
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_recordings_case ON recordings(case_id);

CREATE TABLE IF NOT EXISTS speakers (
    id TEXT PRIMARY KEY,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    color_idx INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'diarization',
    speaker_rev INTEGER NOT NULL DEFAULT 1,
    deleted_at TIMESTAMPTZ,
    merged_into_speaker_id TEXT REFERENCES speakers(id)
);
CREATE INDEX IF NOT EXISTS idx_speakers_rec ON speakers(recording_id);

CREATE TABLE IF NOT EXISTS segments (
    id TEXT PRIMARY KEY,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    order_key TEXT COLLATE "C" NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    raw_text TEXT NOT NULL,
    text TEXT NOT NULL,
    speaker_id TEXT REFERENCES speakers(id),
    new_paragraph BOOLEAN NOT NULL DEFAULT FALSE,
    edited BOOLEAN NOT NULL DEFAULT FALSE,
    split_interpolated BOOLEAN NOT NULL DEFAULT FALSE,
    merged BOOLEAN NOT NULL DEFAULT FALSE,
    seg_rev INTEGER NOT NULL DEFAULT 1,
    deleted_at TIMESTAMPTZ,
    merged_into_segment_id TEXT REFERENCES segments(id),
    UNIQUE (recording_id, order_key)
);
CREATE INDEX IF NOT EXISTS idx_segments_rec_order ON segments(recording_id, order_key COLLATE "C");

CREATE TABLE IF NOT EXISTS suggestions (
    id TEXT PRIMARY KEY,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    segment_id TEXT REFERENCES segments(id),
    find_text TEXT NOT NULL,
    replace_text TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'accepted', 'dismissed', 'stale')),
    resolved_by TEXT REFERENCES users(id),
    resolved_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_suggestions_rec ON suggestions(recording_id);

CREATE TABLE IF NOT EXISTS segment_leases (
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    segment_id TEXT NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    user_name TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (recording_id, segment_id)
);

-- Manipuleringsskyddad append-only händelselogg för all transkriptredigering
CREATE TABLE IF NOT EXISTS transcript_events (
    id TEXT PRIMARY KEY,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE RESTRICT,
    rev INTEGER NOT NULL,
    client_op_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES users(id),
    actor_name TEXT NOT NULL,
    op_type TEXT NOT NULL,
    undoes_event_id TEXT,
    affected_segment_ids TEXT NOT NULL DEFAULT '[]',
    before_json TEXT NOT NULL DEFAULT '{}',
    after_json TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    event_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (recording_id, rev),
    UNIQUE (recording_id, client_op_id)
);
CREATE INDEX IF NOT EXISTS idx_events_rec_rev ON transcript_events(recording_id, rev);

-- Säkerhets- och åtkomstlogg (läsning, ljudströmning, export, ACL/jäv, 403)
CREATE TABLE IF NOT EXISTS security_audit_events (
    id TEXT PRIMARY KEY,
    case_id TEXT,
    recording_id TEXT,
    actor_id TEXT,
    actor_name TEXT,
    action TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    event_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sec_audit_created ON security_audit_events(created_at);

CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    total_size BIGINT NOT NULL,
    chunk_size INTEGER NOT NULL,
    received_chunks TEXT NOT NULL DEFAULT '[]',
    temp_dir TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'aborted')),
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS transcription_jobs (
    id TEXT PRIMARY KEY,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    stage TEXT NOT NULL DEFAULT 'queued',
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    worker_id TEXT,
    lease_expires_at TIMESTAMPTZ,
    error_message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON transcription_jobs(status, lease_expires_at);

-- Isolerade zero-retention direktjobb (Foyflow Desktop -> GPU-worker på rigg)
-- Rör aldrig portalens cases/recordings och lagrar aldrig transkripttext i Postgres.
CREATE TABLE IF NOT EXISTS direct_jobs (
    id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK (mode IN ('single', 'dual_track')),
    language TEXT NOT NULL DEFAULT 'sv',
    diarize BOOLEAN NOT NULL DEFAULT TRUE,
    initial_prompt TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'uploading'
        CHECK (status IN ('uploading', 'assembling', 'queued', 'preparing_audio', 'transcribing', 'diarizing', 'completed', 'failed', 'cancelled')),
    stage TEXT NOT NULL DEFAULT 'uploading',
    progress_pct INTEGER NOT NULL DEFAULT 0,
    progress_label TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    worker_id TEXT,
    lease_expires_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    detected_language TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT '',
    result_relpath TEXT NOT NULL DEFAULT '',
    result_sha256 TEXT NOT NULL DEFAULT '',
    fetched_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_direct_jobs_claim ON direct_jobs(status, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_direct_jobs_owner ON direct_jobs(owner_user_id, status);
CREATE INDEX IF NOT EXISTS idx_direct_jobs_expires ON direct_jobs(expires_at);

CREATE TABLE IF NOT EXISTS direct_job_tracks (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES direct_jobs(id) ON DELETE CASCADE,
    track_role TEXT NOT NULL CHECK (track_role IN ('mono', 'microphone', 'system')),
    speaker_label TEXT NOT NULL DEFAULT '',
    offset_ms INTEGER NOT NULL DEFAULT 0,
    ext TEXT NOT NULL,
    total_size BIGINT NOT NULL,
    chunk_size INTEGER NOT NULL,
    expected_sha256 TEXT NOT NULL DEFAULT '',
    received_chunks TEXT NOT NULL DEFAULT '[]',
    assembled_relpath TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'uploading' CHECK (status IN ('uploading', 'ready')),
    UNIQUE (job_id, track_role)
);
CREATE INDEX IF NOT EXISTS idx_direct_tracks_job ON direct_job_tracks(job_id);

-- Immutability triggers på append-only loggtabeller (SEC-D019)
CREATE OR REPLACE FUNCTION tp_forbid_audit_mutation() RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'Append-only audit table % cannot be modified or deleted', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_no_mutate_transcript_events ON transcript_events;
CREATE TRIGGER trg_no_mutate_transcript_events
    BEFORE UPDATE OR DELETE ON transcript_events
    FOR EACH ROW EXECUTE FUNCTION tp_forbid_audit_mutation();

DROP TRIGGER IF EXISTS trg_no_mutate_security_audit ON security_audit_events;
CREATE TRIGGER trg_no_mutate_security_audit
    BEFORE UPDATE OR DELETE ON security_audit_events
    FOR EACH ROW EXECUTE FUNCTION tp_forbid_audit_mutation();
