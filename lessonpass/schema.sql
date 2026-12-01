CREATE TABLE IF NOT EXISTS site (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1))
) STRICT;

CREATE TABLE IF NOT EXISTS staff (
    username TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    password TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    epoch INTEGER NOT NULL DEFAULT 1 CHECK(epoch > 0),
    reset_required INTEGER NOT NULL DEFAULT 0 CHECK(reset_required IN (0, 1)),
    owner INTEGER NOT NULL DEFAULT 0 CHECK(owner IN (0, 1))
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS single_owner ON staff(owner) WHERE owner = 1;

CREATE TABLE IF NOT EXISTS staff_assignment (
    username TEXT NOT NULL REFERENCES staff(username),
    site TEXT NOT NULL REFERENCES site(code),
    role TEXT NOT NULL CHECK(role IN ('clerk', 'reviewer')),
    PRIMARY KEY (username, site)
) STRICT;

CREATE TABLE IF NOT EXISTS member (
    member_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    badge TEXT UNIQUE NOT NULL,
    pin TEXT,
    epoch INTEGER NOT NULL DEFAULT 0 CHECK(epoch >= 0),
    held INTEGER NOT NULL DEFAULT 0 CHECK(held IN (0, 1) AND (held = 0 OR epoch > 0)),
    CHECK((epoch = 0) = (pin IS NULL))
) STRICT;

CREATE TABLE IF NOT EXISTS registration (
    member_id TEXT NOT NULL REFERENCES member(member_id),
    site TEXT NOT NULL REFERENCES site(code),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    PRIMARY KEY (member_id, site)
) STRICT;

CREATE TABLE IF NOT EXISTS terminal (
    terminal_id TEXT PRIMARY KEY,
    site TEXT NOT NULL REFERENCES site(code),
    label TEXT NOT NULL,
    digest TEXT UNIQUE NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    staged INTEGER NOT NULL DEFAULT 0 CHECK(staged IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0)
) STRICT;

CREATE TABLE IF NOT EXISTS terminal_handoff (
    handoff_id TEXT PRIMARY KEY,
    site TEXT NOT NULL REFERENCES site(code),
    old_terminal_id TEXT NOT NULL REFERENCES terminal(terminal_id),
    new_terminal_id TEXT NOT NULL REFERENCES terminal(terminal_id),
    old_terminal_revision INTEGER NOT NULL CHECK(old_terminal_revision > 0),
    new_terminal_revision INTEGER NOT NULL CHECK(new_terminal_revision > 0),
    state TEXT NOT NULL CHECK(state IN ('planned', 'completed', 'cancelled')),
    reason TEXT NOT NULL,
    requested_by TEXT NOT NULL REFERENCES staff(username),
    confirmed_by TEXT REFERENCES staff(username),
    cancelled_by TEXT REFERENCES staff(username),
    cancel_reason TEXT,
    health_at INTEGER,
    health_by TEXT,
    health_passed INTEGER CHECK(health_passed IN (0, 1)),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    completed_at INTEGER,
    cancelled_at INTEGER,
    CHECK(old_terminal_id <> new_terminal_id),
    CHECK((state = 'completed') = (completed_at IS NOT NULL)),
    CHECK((state = 'cancelled') = (cancelled_at IS NOT NULL)),
    CHECK((health_at IS NULL) = (health_passed IS NULL)),
    CHECK((health_at IS NULL) = (health_by IS NULL))
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS one_planned_handoff_per_source
ON terminal_handoff(old_terminal_id) WHERE state = 'planned';
CREATE UNIQUE INDEX IF NOT EXISTS one_planned_handoff_per_target
ON terminal_handoff(new_terminal_id) WHERE state = 'planned';
CREATE INDEX IF NOT EXISTS handoffs_by_site
ON terminal_handoff(site, state, created_at, handoff_id);

CREATE TABLE IF NOT EXISTS staff_session (
    digest TEXT PRIMARY KEY,
    username TEXT NOT NULL REFERENCES staff(username),
    epoch INTEGER NOT NULL,
    started_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    ended_at INTEGER,
    end_reason TEXT
) STRICT;

CREATE INDEX IF NOT EXISTS staff_sessions_by_user ON staff_session(username) WHERE ended_at IS NULL;

CREATE TABLE IF NOT EXISTS member_session (
    digest TEXT PRIMARY KEY,
    receipt TEXT UNIQUE NOT NULL,
    member_id TEXT NOT NULL REFERENCES member(member_id),
    terminal_id TEXT NOT NULL REFERENCES terminal(terminal_id),
    site TEXT NOT NULL REFERENCES site(code),
    epoch INTEGER NOT NULL,
    registration_revision INTEGER NOT NULL,
    terminal_revision INTEGER NOT NULL,
    started_at INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    ended_at INTEGER,
    end_reason TEXT,
    FOREIGN KEY(member_id, site) REFERENCES registration(member_id, site)
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS live_seat ON member_session(terminal_id) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS live_member_sessions ON member_session(member_id, site) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS live_site_sessions ON member_session(site) WHERE ended_at IS NULL;

CREATE TABLE IF NOT EXISTS challenge (
    digest TEXT PRIMARY KEY,
    terminal_id TEXT NOT NULL REFERENCES terminal(terminal_id),
    terminal_revision INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    ended_at INTEGER
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS live_challenge ON challenge(terminal_id) WHERE ended_at IS NULL;

CREATE TABLE IF NOT EXISTS permit (
    permit_id TEXT PRIMARY KEY,
    member_id TEXT NOT NULL REFERENCES member(member_id),
    site TEXT NOT NULL REFERENCES site(code),
    terminal_id TEXT NOT NULL REFERENCES terminal(terminal_id),
    terminal_revision INTEGER NOT NULL,
    registration_revision INTEGER NOT NULL,
    expected_epoch INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('initial', 'recovery')),
    reason TEXT NOT NULL,
    requested_by TEXT NOT NULL REFERENCES staff(username),
    reviewed_by TEXT REFERENCES staff(username),
    handed_off TEXT NOT NULL DEFAULT 'none'
        CHECK(handed_off IN ('none', 'reviewer_required', 'pending_review', 'invalidated')),
    state TEXT NOT NULL CHECK(state IN ('submitted', 'approved', 'cancelled', 'collected', 'expired')),
    pickup_digest TEXT UNIQUE,
    failed_pickups INTEGER NOT NULL DEFAULT 0 CHECK(failed_pickups >= 0),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    CHECK((state = 'approved') = (pickup_digest IS NOT NULL)),
    CHECK(reviewed_by IS NULL OR requested_by <> reviewed_by),
    FOREIGN KEY(member_id, site) REFERENCES registration(member_id, site)
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS one_open_permit ON permit(member_id)
WHERE state IN ('submitted', 'approved');
CREATE INDEX IF NOT EXISTS open_permits_by_site ON permit(site, state, created_at, permit_id)
WHERE state IN ('submitted', 'approved');
CREATE INDEX IF NOT EXISTS open_permits_by_terminal ON permit(terminal_id)
WHERE state IN ('submitted', 'approved');
CREATE INDEX IF NOT EXISTS relabelled_permits ON permit(site, handed_off)
WHERE handed_off <> 'none';

CREATE TABLE IF NOT EXISTS handoff_requeue (
    permit_id TEXT PRIMARY KEY REFERENCES permit(permit_id),
    handoff_id TEXT NOT NULL REFERENCES terminal_handoff(handoff_id),
    previous_terminal_id TEXT NOT NULL REFERENCES terminal(terminal_id),
    previous_terminal_revision INTEGER NOT NULL,
    new_terminal_id TEXT NOT NULL REFERENCES terminal(terminal_id),
    new_terminal_revision INTEGER NOT NULL,
    original_expires_at INTEGER NOT NULL,
    new_pickup_digest TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS throttle (
    bucket TEXT NOT NULL,
    subject TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    failures INTEGER NOT NULL CHECK(failures > 0),
    blocked_until INTEGER NOT NULL,
    PRIMARY KEY(bucket, subject)
) STRICT;

CREATE TABLE IF NOT EXISTS audit (
    sequence INTEGER PRIMARY KEY,
    occurred_at INTEGER NOT NULL,
    site TEXT REFERENCES site(code),
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    subject TEXT NOT NULL,
    outcome TEXT NOT NULL,
    detail TEXT NOT NULL
) STRICT;

CREATE INDEX IF NOT EXISTS audit_site_sequence ON audit(site, sequence);
CREATE INDEX IF NOT EXISTS audit_subject_sequence ON audit(subject, sequence);

CREATE TABLE IF NOT EXISTS service_settings (
    setting TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS intake (
    site TEXT NOT NULL,
    reference TEXT NOT NULL,
    member_id TEXT NOT NULL,
    submitted_name TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(site, reference),
    UNIQUE(site, member_id),
    FOREIGN KEY(member_id, site) REFERENCES registration(member_id, site)
) STRICT;
