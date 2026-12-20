PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS ingest_state (
  path TEXT PRIMARY KEY,
  dev INTEGER NOT NULL,
  ino INTEGER NOT NULL,
  offset INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS programs (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  paid INTEGER NOT NULL DEFAULT 1,
  active INTEGER NOT NULL DEFAULT 0,
  notes TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(name, platform, url)
);

CREATE TABLE IF NOT EXISTS program_scopes (
  program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
  apex TEXT NOT NULL,
  PRIMARY KEY (program_id, apex)
);
CREATE INDEX IF NOT EXISTS idx_scopes_apex ON program_scopes(apex);

CREATE TABLE IF NOT EXISTS assets (
  id INTEGER PRIMARY KEY,
  host TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'new',
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_checked TEXT,
  last_nuclei_at TEXT,
  resolved_ips TEXT,
  http_url TEXT,
  final_url TEXT,
  http_status INTEGER,
  http_title TEXT,
  http_tech TEXT,
  http_server TEXT,
  http_content_length INTEGER,
  tls_issuer TEXT,
  tls_not_after TEXT,
  cdn TEXT,
  waf TEXT,
  screenshot TEXT,
  notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_assets_status ON assets(status);
CREATE INDEX IF NOT EXISTS idx_assets_checked ON assets(last_checked);

CREATE TABLE IF NOT EXISTS asset_programs (
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
  PRIMARY KEY (asset_id, program_id)
);
CREATE INDEX IF NOT EXISTS idx_asset_programs_program ON asset_programs(program_id);

CREATE TABLE IF NOT EXISTS asset_sources (
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  source TEXT NOT NULL,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (asset_id, source)
);
CREATE INDEX IF NOT EXISTS idx_asset_sources_source ON asset_sources(source);

CREATE TABLE IF NOT EXISTS umbrella_meta (
  asset_id INTEGER PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
  first_seen_iso TEXT,
  security_categories TEXT,
  fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS dns_records (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  rtype TEXT NOT NULL,
  value TEXT NOT NULL,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(asset_id, rtype, value)
);
CREATE INDEX IF NOT EXISTS idx_dns_asset ON dns_records(asset_id);

CREATE TABLE IF NOT EXISTS http_snapshots (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  checked_at TEXT NOT NULL DEFAULT (datetime('now')),
  url TEXT,
  status_code INTEGER,
  title TEXT,
  server TEXT,
  tech TEXT,
  content_length INTEGER,
  tls_issuer TEXT,
  tls_not_after TEXT,
  cdn TEXT,
  waf TEXT
);
CREATE INDEX IF NOT EXISTS idx_http_snapshots_asset ON http_snapshots(asset_id);

CREATE TABLE IF NOT EXISTS ports (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  port INTEGER NOT NULL,
  service TEXT,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(asset_id, port)
);

CREATE TABLE IF NOT EXISTS findings (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  template_id TEXT NOT NULL,
  cve_id TEXT,
  name TEXT,
  severity TEXT,
  matched_at TEXT NOT NULL,
  extracted TEXT,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  status TEXT NOT NULL DEFAULT 'new',
  UNIQUE(asset_id, template_id, matched_at)
);
CREATE INDEX IF NOT EXISTS idx_findings_cve ON findings(cve_id);
CREATE INDEX IF NOT EXISTS idx_findings_severity ON findings(severity);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER REFERENCES assets(id) ON DELETE CASCADE,
  program_id INTEGER REFERENCES programs(id) ON DELETE SET NULL,
  event_type TEXT NOT NULL,
  severity TEXT NOT NULL DEFAULT 'info',
  title TEXT NOT NULL,
  detail TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  notified_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
CREATE INDEX IF NOT EXISTS idx_events_notified ON events(notified_at);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  started_at TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at TEXT,
  status TEXT NOT NULL DEFAULT 'running',
  stats TEXT
);
