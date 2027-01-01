CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    hash TEXT,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    duration TEXT,
    duration_raw REAL,
    fps REAL,
    codec TEXT,
    bitrate REAL,
    aspect_ratio TEXT,
    width INTEGER,
    height INTEGER,
    crop INTEGER,
    hdr INTEGER,
    other_codecs TEXT,
    audio_languages TEXT,
    missing_scans INTEGER NOT NULL DEFAULT 0,
    missing_since TEXT,
    scanned_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_files_path ON files(path);

CREATE TABLE IF NOT EXISTS failures (
    -- a new failure of the file replaces its row and gets a new id
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    error TEXT NOT NULL,
    -- an encode of the file has failed, which a plan does not settle
    encode_failed INTEGER NOT NULL,
    -- the failure is that the file's path stands empty, until it is filled again
    path_empty INTEGER NOT NULL,
    -- the scans in a row that did not find the file (prune_missing)
    missing_scans INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS encodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    preset TEXT NOT NULL,
    encoder TEXT NOT NULL,
    input_size INTEGER NOT NULL,
    output_size INTEGER NOT NULL,
    saved_percent REAL NOT NULL,
    chosen_crf INTEGER,
    achieved_vmaf REAL,
    encoder_preset TEXT,
    probe_encoder_preset TEXT,
    encode_seconds REAL,
    probe_count INTEGER,
    probe_seconds REAL,
    hdr INTEGER,
    source_width INTEGER,
    source_height INTEGER,
    source_codec TEXT,
    source_bit_depth INTEGER,
    source_duration REAL,
    input_bitrate REAL,
    output_bitrate REAL,
    source_file TEXT,
    output_file TEXT,
    generation INTEGER NOT NULL DEFAULT 1,
    tool_versions TEXT,
    -- legacy columns from the removed full-file VMAF verification (issue
    -- #605): no longer written or read, kept so no stored measurement is
    -- destroyed (metadata.db is user data)
    verified_vmaf REAL,
    verified_at TEXT,
    verified_subsample INTEGER,
    crf_source TEXT,
    plan_created_at TEXT,
    -- what the encode's artifact became: 'applied' (swapped into the
    -- library), 'discarded' (the swap declined, the artifact thrown away,
    -- issue #625) or 'skipped' (a skip marker row). The decline reason
    -- rides outcome_reason so the UI can say WHY nothing was reclaimed.
    outcome TEXT NOT NULL DEFAULT 'applied',
    outcome_reason TEXT,
    encoded_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    chosen_crf INTEGER,
    achieved_vmaf REAL,
    crop TEXT,
    probes TEXT,
    skipped_reason TEXT,
    estimated_size INTEGER,
    input_mtime REAL NOT NULL,
    input_size INTEGER NOT NULL,
    encoder TEXT NOT NULL,
    encoder_preset TEXT NOT NULL,
    target_vmaf REAL NOT NULL,
    crf_low INTEGER NOT NULL,
    crf_high INTEGER NOT NULL,
    sample_count INTEGER NOT NULL,
    sample_seconds REAL NOT NULL,
    crop_sample_count INTEGER NOT NULL DEFAULT 3,
    vmaf_statistic TEXT NOT NULL DEFAULT 'min',
    vmaf_recipe TEXT NOT NULL DEFAULT '',
    min_saving_percent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_plans_file ON plans(file_id);

CREATE TABLE IF NOT EXISTS crops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    bars TEXT,
    frame_width INTEGER NOT NULL,
    frame_height INTEGER NOT NULL,
    readings INTEGER NOT NULL,
    sustained_readings INTEGER NOT NULL,
    ratios TEXT NOT NULL DEFAULT '{}',
    input_mtime REAL NOT NULL,
    input_size INTEGER NOT NULL,
    detect_limit INTEGER NOT NULL DEFAULT 24,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_crops_file ON crops(file_id);

CREATE INDEX IF NOT EXISTS idx_encodes_file ON encodes(file_id);

CREATE TABLE IF NOT EXISTS retained (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    source_path TEXT NOT NULL,
    retained_path TEXT NOT NULL,
    encode_id INTEGER REFERENCES encodes(id) ON DELETE SET NULL,
    size_before INTEGER NOT NULL,
    size_after INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_retained_file ON retained(file_id);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    state TEXT NOT NULL,
    result TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT,
    finished_at TEXT,
    stage INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS probe_cache (
    key TEXT PRIMARY KEY,
    value REAL NOT NULL,
    encoded_size INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
