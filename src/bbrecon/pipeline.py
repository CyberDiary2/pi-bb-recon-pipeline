#!/usr/bin/env python3
"""BBRecon pipeline: scope sync, CT/Umbrella ingestion, enrichment, diffing, alerts.

Commands:
  init-db         create the SQLite schema
  sync-programs   seed programs/scopes from ct-monitor's programs.json
  set-active      activate/deactivate programs by name or URL substring
  ingest-ct       import new hosts from ct-monitor's gungnir domain files
  umbrella        fetch subdomains from Cisco Umbrella Investigate (active programs)
  passive         run subfinder against active program apexes
  enrich          resolve DNS and probe HTTP for queued/stale assets, emit changes
  nuclei          run a rate-limited curated nuclei scan on live assets
  notify          deliver un-notified events to Discord/ntfy
  digest          write (and optionally send) a 24-hour markdown digest
  stats           print database counts
"""
from __future__ import annotations

import argparse
import concurrent.futures
import difflib
import glob
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import dns.exception
import dns.resolver

BBRECON_HOME = Path(os.environ.get("BBRECON_HOME", Path.home() / "bbrecon"))
DB_PATH = BBRECON_HOME / "data" / "recon.db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
EXCLUDES_FILE = BBRECON_HOME / "config" / "excludes.txt"
ENV_FILE = BBRECON_HOME / "config" / "env"
CT_DIR = Path(os.environ.get("BBRECON_CT_DIR", Path.home() / "bugbounty" / "gungnir" / "domains"))
PROGRAMS_JSON = Path(os.environ.get("BBRECON_PROGRAMS_JSON", Path.home() / "bugbounty" / "ct-monitor" / "programs.json"))

HOST_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9_-]{1,63}(?<!-)(\.(?!-)[a-z0-9_-]{1,63}(?<!-))+$"
)
SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4, "unknown": 0}


def load_env_file(path: Path = ENV_FILE) -> None:
    """Load simple KEY=VALUE lines into os.environ without overriding existing vars."""
    if not path.exists():
        return
    for raw in path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def db() -> sqlite3.Connection:
    BBRECON_HOME.joinpath("data").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_PATH.read_text())
    conn.commit()


def load_excludes() -> list[str]:
    if not EXCLUDES_FILE.exists():
        return []
    out: list[str] = []
    for raw in EXCLUDES_FILE.read_text(errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip().lower().strip(".")
        if line:
            out.append(line)
    return out


def host_excluded(host: str, excludes: list[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in excludes)


def ignore_excluded_assets(conn: sqlite3.Connection, excludes: list[str]) -> int:
    """Retroactively mark previously ingested hosts ignored when an exclude suffix is added."""
    if not excludes:
        return 0
    marked = 0
    for row in conn.execute("SELECT id, host FROM assets WHERE status != 'ignored'").fetchall():
        if host_excluded(row["host"], excludes):
            conn.execute("UPDATE assets SET status = 'ignored' WHERE id = ?", (row["id"],))
            marked += 1
    if marked:
        conn.commit()
    return marked


def normalize_host(value: str) -> str:
    host = (value or "").strip().lower().rstrip(".")
    if host.startswith("*."):
        host = host[2:]
    return host


def valid_host(host: str) -> bool:
    return bool(HOST_RE.fullmatch(host))


def load_scope_map(conn: sqlite3.Connection) -> dict[str, list[tuple[int, int]]]:
    """Return apex -> [(program_id, active), ...]."""
    scope: dict[str, list[tuple[int, int]]] = {}
    rows = conn.execute(
        "SELECT s.apex, p.id AS program_id, p.active FROM program_scopes s "
        "JOIN programs p ON p.id = s.program_id"
    ).fetchall()
    for row in rows:
        scope.setdefault(row["apex"], []).append((row["program_id"], row["active"]))
    return scope


def host_programs(host: str, scope_map: dict[str, list[tuple[int, int]]]) -> list[tuple[int, int]]:
    labels = host.split(".")
    found: list[tuple[int, int]] = []
    seen: set[int] = set()
    for i in range(len(labels) - 1):
        cand = ".".join(labels[i:])
        for pid, active in scope_map.get(cand, ()):
            if pid not in seen:
                seen.add(pid)
                found.append((pid, active))
    return found


def add_host(
    conn: sqlite3.Connection,
    host: str,
    source: str,
    scope_map: dict[str, list[tuple[int, int]]],
    excludes: list[str],
    umbrella_meta: dict | None = None,
) -> tuple[int | None, bool, bool]:
    """Insert/update an asset if it is in a known program scope.

    Returns (asset_id, was_new, belongs_to_active_program).
    """
    host = normalize_host(host)
    if not valid_host(host) or host_excluded(host, excludes):
        return None, False, False
    matches = host_programs(host, scope_map)
    if not matches:
        return None, False, False
    active_any = any(bool(active) for _, active in matches)
    now = utcnow()
    cur = conn.execute(
        "INSERT OR IGNORE INTO assets(host, status, first_seen, last_seen) VALUES(?, 'new', ?, ?)",
        (host, now, now),
    )
    is_new = cur.rowcount == 1
    row = conn.execute("SELECT id, status FROM assets WHERE host = ?", (host,)).fetchone()
    aid = int(row["id"])
    if not is_new:
        conn.execute("UPDATE assets SET last_seen = ? WHERE id = ?", (now, aid))
    for pid, _ in matches:
        conn.execute("INSERT OR IGNORE INTO asset_programs(asset_id, program_id) VALUES(?, ?)", (aid, pid))
    conn.execute(
        "INSERT INTO asset_sources(asset_id, source, first_seen, last_seen) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(asset_id, source) DO UPDATE SET last_seen = excluded.last_seen",
        (aid, source, now, now),
    )
    if umbrella_meta:
        conn.execute(
            "INSERT INTO umbrella_meta(asset_id, first_seen_iso, security_categories, fetched_at) "
            "VALUES(?, ?, ?, ?) ON CONFLICT(asset_id) DO UPDATE SET "
            "first_seen_iso = COALESCE(excluded.first_seen_iso, umbrella_meta.first_seen_iso), "
            "security_categories = COALESCE(excluded.security_categories, umbrella_meta.security_categories), "
            "fetched_at = excluded.fetched_at",
            (
                aid,
                umbrella_meta.get("first_seen_iso"),
                json.dumps(umbrella_meta.get("security_categories") or []),
                now,
            ),
        )
    if is_new:
        conn.execute("UPDATE assets SET status = ? WHERE id = ?", ("queued" if active_any else "passive", aid))
    elif active_any and row["status"] in ("new", "passive") and not umbrella_meta:
        conn.execute("UPDATE assets SET status = 'queued' WHERE id = ?", (aid,))
    return aid, is_new, active_any


def add_event(
    conn: sqlite3.Connection,
    asset_id: int,
    event_type: str,
    severity: str,
    title: str,
    detail=None,
) -> None:
    prow = conn.execute(
        "SELECT ap.program_id FROM asset_programs ap JOIN programs p ON p.id = ap.program_id "
        "WHERE ap.asset_id = ? ORDER BY p.active DESC, p.id LIMIT 1",
        (asset_id,),
    ).fetchone()
    program_id = prow["program_id"] if prow else None
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, sort_keys=True)
    conn.execute(
        "INSERT INTO events(asset_id, program_id, event_type, severity, title, detail) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (asset_id, program_id, event_type, severity, title, detail),
    )


def start_run(conn: sqlite3.Connection, kind: str) -> int:
    cur = conn.execute("INSERT INTO runs(kind, started_at, status) VALUES(?, ?, 'running')", (kind, utcnow()))
    conn.commit()
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, stats: dict) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, stats = ? WHERE id = ?",
        (utcnow(), status, json.dumps(stats, sort_keys=True), run_id),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Programs and scope
# ---------------------------------------------------------------------------
def cmd_init_db(args) -> int:
    BBRECON_HOME.joinpath("data").mkdir(parents=True, exist_ok=True)
    BBRECON_HOME.joinpath("reports").mkdir(exist_ok=True)
    conn = db()
    init_schema(conn)
    print(f"schema ready at {DB_PATH}")
    return 0


def cmd_sync_programs(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "sync-programs")
    if not PROGRAMS_JSON.exists():
        print(f"missing {PROGRAMS_JSON}", file=sys.stderr)
        finish_run(conn, rid, "error", {"error": "missing programs.json"})
        return 1
    data = json.loads(PROGRAMS_JSON.read_text())
    new_programs = new_scopes = 0
    desired_scopes: set[tuple[int, str]] = set()
    seen_programs: set[int] = set()
    for apex_raw, buckets in data.items():
        apex = normalize_host(apex_raw)
        if not valid_host(apex) or not isinstance(buckets, dict):
            continue
        for kind, paid in (("p", 1), ("v", 0)):
            for entry in buckets.get(kind) or []:
                if not isinstance(entry, (list, tuple)) or not entry:
                    continue
                name = str(entry[0] if len(entry) > 0 else "").strip()
                platform = str(entry[1] if len(entry) > 1 else "").strip()
                url = str(entry[2] if len(entry) > 2 else "").strip()
                if not name:
                    continue
                row = conn.execute(
                    "SELECT id FROM programs WHERE name = ? AND platform = ? AND url = ?",
                    (name, platform, url),
                ).fetchone()
                if row:
                    pid = int(row["id"])
                    conn.execute(
                        "UPDATE programs SET paid = ?, updated_at = ? WHERE id = ?",
                        (paid, utcnow(), pid),
                    )
                else:
                    cur = conn.execute(
                        "INSERT INTO programs(name, platform, url, paid, active) VALUES(?, ?, ?, ?, 0)",
                        (name, platform, url, paid),
                    )
                    pid = int(cur.lastrowid)
                    new_programs += 1
                cur = conn.execute(
                    "INSERT OR IGNORE INTO program_scopes(program_id, apex) VALUES(?, ?)",
                    (pid, apex),
                )
                new_scopes += cur.rowcount
                desired_scopes.add((pid, apex))
                seen_programs.add(pid)
    # Reconcile removals: if a scope or whole program disappears from
    # programs.json (e.g. scope shrank or program was removed/denied), drop the
    # stale scope and deactivate the vanished program so it is never probed.
    removed_scopes = 0
    existing = conn.execute("SELECT program_id, apex FROM program_scopes").fetchall()
    for row in existing:
        key = (int(row["program_id"]), row["apex"])
        if key not in desired_scopes:
            conn.execute(
                "DELETE FROM program_scopes WHERE program_id = ? AND apex = ?", key
            )
            removed_scopes += 1
    deactivated = 0
    now = utcnow()
    for prow in conn.execute("SELECT id FROM programs").fetchall():
        if int(prow["id"]) not in seen_programs:
            cur = conn.execute(
                "UPDATE programs SET active = 0, updated_at = ? WHERE id = ? AND active = 1",
                (now, prow["id"]),
            )
            deactivated += cur.rowcount
    conn.commit()
    total_p = conn.execute("SELECT COUNT(*) AS c FROM programs").fetchone()["c"]
    total_s = conn.execute("SELECT COUNT(*) AS c FROM program_scopes").fetchone()["c"]
    stats = {
        "new_programs": new_programs, "new_scopes": new_scopes,
        "removed_scopes": removed_scopes, "deactivated_programs": deactivated,
        "programs": total_p, "scopes": total_s,
    }
    finish_run(conn, rid, "ok", stats)
    print(json.dumps(stats))
    return 0


def cmd_set_active(args) -> int:
    conn = db()
    init_schema(conn)
    pattern = f"%{args.pattern.strip().lower()}%"
    rows = conn.execute(
        "SELECT id, name, platform, url, active FROM programs "
        "WHERE lower(name) LIKE ? OR lower(url) LIKE ? ORDER BY name, platform",
        (pattern, pattern),
    ).fetchall()
    if not rows:
        print("no program matched", file=sys.stderr)
        return 1
    if len(rows) > 1 and not args.all:
        print(f"{len(rows)} programs matched; refine the pattern or pass --all:")
        for r in rows[:100]:
            print(f"  [{r['id']}] {r['name']} ({r['platform']}) {r['url']}")
        return 2
    new_state = 0 if args.off else 1
    for r in rows:
        conn.execute("UPDATE programs SET active = ?, updated_at = ? WHERE id = ?", (new_state, utcnow(), r["id"]))
        if new_state:
            conn.execute(
                "UPDATE assets SET status = 'queued' WHERE status = 'passive' AND id IN "
                "(SELECT asset_id FROM asset_programs WHERE program_id = ?)",
                (r["id"],),
            )
        print(f"{'activated' if new_state else 'deactivated'}: [{r['id']}] {r['name']} ({r['platform']})")
    conn.commit()
    return 0


# ---------------------------------------------------------------------------
# Ingest CT monitor output
# ---------------------------------------------------------------------------
def ingest_file(conn: sqlite3.Connection, path: Path, scope_map, excludes: list[str]) -> dict:
    stats = {"lines": 0, "new": 0, "existing": 0, "skipped": 0}
    try:
        st = path.stat()
    except FileNotFoundError:
        return stats
    row = conn.execute("SELECT dev, ino, offset FROM ingest_state WHERE path = ?", (str(path),)).fetchone()
    offset = 0
    if row and int(row["dev"]) == int(st.st_dev) and int(row["ino"]) == int(st.st_ino) and int(row["offset"]) <= st.st_size:
        offset = int(row["offset"])
    if offset >= st.st_size:
        return stats
    consumed = 0
    with path.open("rb") as fh:
        fh.seek(offset)
        data = fh.read()
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        consumed += len(raw)
        host = raw.decode("utf-8", "ignore").strip().lower()
        if not host or host.startswith("#"):
            stats["skipped"] += 1
            continue
        stats["lines"] += 1
        aid, is_new, _active = add_host(conn, host, "ct", scope_map, excludes)
        if aid is None:
            stats["skipped"] += 1
        elif is_new:
            stats["new"] += 1
        else:
            stats["existing"] += 1
    new_offset = offset + consumed
    conn.execute(
        "INSERT INTO ingest_state(path, dev, ino, offset, updated_at) VALUES(?, ?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET dev = excluded.dev, ino = excluded.ino, "
        "offset = excluded.offset, updated_at = excluded.updated_at",
        (str(path), int(st.st_dev), int(st.st_ino), new_offset, utcnow()),
    )
    return stats


def cmd_ingest_ct(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "ingest-ct")
    scope_map = load_scope_map(conn)
    excludes = load_excludes()
    files = sorted(glob.glob(str(CT_DIR / "domains-*.txt")))
    files += sorted(glob.glob(str(CT_DIR / ".pending-*.txt")))
    totals = {"files": 0, "lines": 0, "new": 0, "existing": 0, "skipped": 0}
    try:
        for fname in files:
            res = ingest_file(conn, Path(fname), scope_map, excludes)
            totals["files"] += 1
            for k in ("lines", "new", "existing", "skipped"):
                totals[k] += res[k]
            conn.commit()
        finish_run(conn, rid, "ok", totals)
        print(json.dumps(totals))
        return 0
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        finish_run(conn, rid, "error", {"error": str(exc)})
        raise


# ---------------------------------------------------------------------------
# Cisco Umbrella Investigate
# ---------------------------------------------------------------------------
def umbrella_first_seen_iso(value) -> str | None:
    if value is None:
        return None
    try:
        num = float(value)
        if num > 10**12:  # some Umbrella endpoints return milliseconds
            num /= 1000.0
        return datetime.fromtimestamp(num, timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return str(value)


def umbrella_get(path: str, token: str):
    base = os.environ.get("UMBRELLA_BASE", "https://investigate.api.umbrella.com").rstrip("/")
    url = base + path
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "bbrecon/1.0",
        },
    )
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read(300).decode("utf-8", "replace")
            if exc.code == 429 and attempt == 1:
                wait = 10.0
                try:
                    wait = float(exc.headers.get("Retry-After", wait))
                except (TypeError, ValueError):
                    pass
                print(f"[umbrella] 429 rate limited, sleeping {wait:.1f}s", file=sys.stderr)
                time.sleep(wait + 0.5)
                continue
            if exc.code in (401, 403):
                raise RuntimeError(f"Umbrella auth/permission error {exc.code}: {body}") from exc
            print(f"[umbrella] HTTP {exc.code} for {path}: {body}", file=sys.stderr)
            return None
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            print(f"[umbrella] request error for {path}: {exc}", file=sys.stderr)
            return None
    return None


def cmd_umbrella(args) -> int:
    conn = db()
    init_schema(conn)
    token = os.environ.get("UMBRELLA_API_TOKEN", "").strip()
    if not token:
        print("UMBRELLA_API_TOKEN is not set; skipping Umbrella fetch")
        return 0
    rid = start_run(conn, "umbrella")
    scope_map = load_scope_map(conn)
    excludes = load_excludes()
    delay = float(os.environ.get("UMBRELLA_DELAY", "1.0"))
    search_enabled = os.environ.get("UMBRELLA_SEARCH", "0").strip().lower() in ("1", "true", "yes")
    search_max = int(os.environ.get("UMBRELLA_SEARCH_MAX", "2000"))
    max_pages = int(os.environ.get("UMBRELLA_MAX_PAGES", "20"))
    page_limit = int(os.environ.get("UMBRELLA_PAGE_LIMIT", "100"))
    page_limit = max(1, min(100, page_limit))
    apexes = [
        r["apex"]
        for r in conn.execute(
            "SELECT DISTINCT s.apex FROM program_scopes s JOIN programs p ON p.id = s.program_id "
            "WHERE p.active = 1 ORDER BY s.apex"
        ).fetchall()
    ]
    stats = {
        "apexes": len(apexes), "api_calls": 0, "api_items": 0,
        "new_assets": 0, "new_scopes": 0, "errors": 0,
    }
    try:
        for apex in apexes:
            seen_names: set[str] = set()
            offset_name: str | None = None
            for _page in range(max_pages):
                query = {"limit": str(page_limit)}
                if offset_name:
                    query["offsetName"] = offset_name
                data = umbrella_get(
                    f"/subdomains/{urllib.parse.quote(apex, safe='')}?{urllib.parse.urlencode(query)}",
                    token,
                )
                stats["api_calls"] += 1
                time.sleep(delay)
                if data is None or not isinstance(data, list):
                    stats["errors"] += 1
                    break
                fresh_names = 0
                last_name = ""
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    name = normalize_host(str(item.get("name", "")))
                    if not name or name in seen_names:
                        continue
                    seen_names.add(name)
                    fresh_names += 1
                    last_name = name
                    if not (name == apex or name.endswith("." + apex)):
                        continue
                    stats["api_items"] += 1
                    meta = {
                        "first_seen_iso": umbrella_first_seen_iso(
                            item.get("firstSeen") or item.get("firstSeenISO")
                        ),
                        "security_categories": item.get("securityCategories") or [],
                    }
                    aid, is_new, active_any = add_host(conn, name, "umbrella", scope_map, excludes, meta)
                    if aid is None:
                        continue
                    if is_new:
                        stats["new_assets"] += 1
                        if active_any:
                            stats["new_scopes"] += 1
                conn.commit()
                if len(data) < page_limit or not fresh_names or not last_name:
                    break
                if last_name == offset_name:
                    break
                offset_name = last_name
            if search_enabled:
                expr = r".*[.]" + re.escape(apex)
                offset = 0
                fetched = 0
                while fetched < search_max:
                    limit = min(1000, search_max - fetched)
                    path = "/search/" + urllib.parse.quote(expr, safe="") + (
                        f"?start=-30days&limit={limit}&offset={offset}&includecategory=true"
                    )
                    res = umbrella_get(path, token)
                    stats["api_calls"] += 1
                    time.sleep(delay)
                    if not isinstance(res, dict):
                        stats["errors"] += 1
                        break
                    matches = res.get("matches") or []
                    for item in matches:
                        if not isinstance(item, dict):
                            continue
                        name = normalize_host(str(item.get("name", "")))
                        if not (name == apex or name.endswith("." + apex)):
                            continue
                        stats["api_items"] += 1
                        meta = {
                            "first_seen_iso": umbrella_first_seen_iso(item.get("firstSeen")),
                            "security_categories": item.get("securityCategories") or [],
                        }
                        aid, is_new, _active_any = add_host(conn, name, "umbrella", scope_map, excludes, meta)
                        if aid is not None and is_new:
                            stats["new_assets"] += 1
                    fetched += len(matches)
                    offset += len(matches)
                    if not matches or not res.get("moreDataAvailable"):
                        break
        finish_run(conn, rid, "ok", stats)
        print(json.dumps(stats))
        return 0
    except RuntimeError as exc:
        conn.commit()
        finish_run(conn, rid, "error", {"error": str(exc), **stats})
        print(f"[umbrella] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        conn.commit()
        finish_run(conn, rid, "error", {"error": str(exc), **stats})
        raise


# ---------------------------------------------------------------------------
# Passive subdomain discovery with subfinder
# ---------------------------------------------------------------------------
def cmd_passive(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "passive")
    scope_map = load_scope_map(conn)
    excludes = load_excludes()
    apexes = [
        r["apex"]
        for r in conn.execute(
            "SELECT DISTINCT s.apex FROM program_scopes s JOIN programs p ON p.id = s.program_id "
            "WHERE p.active = 1 ORDER BY s.apex"
        ).fetchall()
    ]
    stats = {"apexes": len(apexes), "output_hosts": 0, "new_assets": 0}
    if not apexes:
        finish_run(conn, rid, "ok", stats)
        print("no active programs; activate one first")
        return 0
    subfinder = os.environ.get("SUBFINDER_BIN", "subfinder")
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write("\n".join(apexes) + "\n")
        apex_file = tf.name
    try:
        cmd = [
            subfinder, "-dL", apex_file, "-silent", "-json", "-timeout", "30",
            "-max-time", "15", "-rl", "10", "-duc",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired:
            finish_run(conn, rid, "error", {"error": "subfinder timeout", **stats})
            print("subfinder timed out after 1800s", file=sys.stderr)
            return 1
        if proc.stderr.strip():
            print(proc.stderr[:2000], file=sys.stderr)
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            host = normalize_host(str(obj.get("host") or obj.get("input") or ""))
            if not host:
                continue
            stats["output_hosts"] += 1
            aid, is_new, _ = add_host(conn, host, "subfinder", scope_map, excludes)
            if aid is not None and is_new:
                stats["new_assets"] += 1
        conn.commit()
        finish_run(conn, rid, "ok", stats)
        print(json.dumps(stats))
        return 0
    except FileNotFoundError:
        finish_run(conn, rid, "error", {"error": "subfinder not found"})
        print("subfinder not found; check PATH", file=sys.stderr)
        return 1
    finally:
        try:
            os.unlink(apex_file)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# DNS + HTTP enrichment and change detection
# ---------------------------------------------------------------------------
def resolve_dns(host: str) -> list[tuple[str, str]]:
    resolver = dns.resolver.Resolver(configure=True)
    resolver.timeout = 2.0
    resolver.lifetime = 4.0
    found: set[tuple[str, str]] = set()
    for rtype in ("A", "AAAA", "CNAME", "MX", "NS", "TXT"):
        try:
            answers = resolver.resolve(host, rtype, raise_on_no_answer=False)
            for rr in answers:
                if rtype == "TXT" and hasattr(rr, "strings"):
                    value = "".join(
                        s.decode("utf-8", "replace") if isinstance(s, bytes) else str(s)
                        for s in rr.strings
                    )
                else:
                    value = rr.to_text().strip('"').rstrip(".")
                value = value.strip()
                if value:
                    found.add((rtype, value[:500]))
        except (dns.exception.DNSException, OSError):
            continue
    return sorted(found)


def _score_http(obj: dict) -> int:
    score = 0
    url = str(obj.get("url") or "")
    if url.startswith("https://"):
        score += 10
    try:
        status = int(obj.get("status_code") or 0)
    except (TypeError, ValueError):
        status = 0
    if status:
        score += 5
    if 200 <= status < 400:
        score += 3
    return score


def run_httpx(hosts: list[str]) -> dict[str, dict]:
    if not hosts:
        return {}
    httpx_bin = os.environ.get("HTTPX_BIN", "httpx")
    threads = os.environ.get("HTTPX_THREADS", "10")
    rate = os.environ.get("HTTPX_RATE_LIMIT", "20")
    timeout = int(os.environ.get("HTTPX_TIMEOUT", "900"))
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write("\n".join(hosts) + "\n")
        host_file = tf.name
    try:
        cmd = [
            httpx_bin, "-silent", "-json", "-l", host_file,
            "-status-code", "-title", "-tech-detect", "-server", "-tls-grab",
            "-content-length", "-follow-redirects",
            "-threads", threads, "-rate-limit", rate,
            "-timeout", "8", "-retries", "1", "-duc",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.stderr.strip():
            print(proc.stderr[:2000], file=sys.stderr)
    except FileNotFoundError:
        print("httpx not found (or wrong httpx chosen); check PATH", file=sys.stderr)
        return {}
    except subprocess.TimeoutExpired:
        print("httpx timed out", file=sys.stderr)
        return {}
    finally:
        try:
            os.unlink(host_file)
        except OSError:
            pass
    results: dict[str, dict] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        inp = str(obj.get("input") or obj.get("host") or "")
        if "://" in inp:
            inp = urllib.parse.urlparse(inp).hostname or ""
        else:
            inp = urllib.parse.urlparse("//" + inp).hostname or ""
        inp = normalize_host(inp)
        if not inp:
            continue
        prev = results.get(inp)
        if prev is None or _score_http(obj) > _score_http(prev):
            results[inp] = obj
    return results


def extract_http_fields(obj: dict) -> dict:
    tls = obj.get("tls") if isinstance(obj.get("tls"), dict) else {}
    tech = obj.get("tech")
    if not isinstance(tech, list):
        tech = [tech] if tech else []
    cdn = obj.get("cdn")
    if cdn is True:
        cdn = "detected"
    elif not cdn:
        cdn = None
    waf = obj.get("waf")
    if waf is True:
        waf = "detected"
    elif not waf:
        waf = None
    try:
        content_length = int(obj.get("content_length")) if obj.get("content_length") is not None else None
    except (TypeError, ValueError):
        content_length = None
    try:
        status = int(obj.get("status_code")) if obj.get("status_code") is not None else None
    except (TypeError, ValueError):
        status = None
    issuer = tls.get("issuer_cn") or tls.get("issuer_dn") or tls.get("issuer")
    if isinstance(issuer, dict):
        issuer = json.dumps(issuer)
    return {
        "url": str(obj.get("url") or "") or None,
        "status": status,
        "title": (str(obj.get("title")) if obj.get("title") is not None else None),
        "tech": json.dumps(tech) if tech else None,
        "server": obj.get("server") or obj.get("webserver"),
        "content_length": content_length,
        "tls_issuer": str(issuer)[:300] if issuer else None,
        "tls_not_after": str(tls.get("not_after") or tls.get("expired_at") or "")[:100] or None,
        "cdn": str(cdn) if cdn else None,
        "waf": str(waf) if waf else None,
    }


def update_dns(conn: sqlite3.Connection, asset_id: int, records: list[tuple[str, str]]):
    now = utcnow()
    prior = {
        (r["rtype"], r["value"])
        for r in conn.execute(
            "SELECT rtype, value FROM dns_records WHERE asset_id = ? AND active = 1", (asset_id,)
        ).fetchall()
    }
    current = set(records)
    added = current - prior
    removed = prior - current
    for rtype, value in current:
        conn.execute(
            "INSERT INTO dns_records(asset_id, rtype, value, first_seen, last_seen, active) "
            "VALUES(?, ?, ?, ?, ?, 1) ON CONFLICT(asset_id, rtype, value) DO UPDATE SET "
            "last_seen = excluded.last_seen, active = 1",
            (asset_id, rtype, value, now, now),
        )
    for rtype, value in removed:
        conn.execute(
            "UPDATE dns_records SET active = 0 WHERE asset_id = ? AND rtype = ? AND value = ?",
            (asset_id, rtype, value),
        )
    return added, removed


def dns_all_public(records: list[tuple[str, str]]) -> bool:
    """True only when the host has A/AAAA records and every address is globally routable.

    Prevents HTTP/nuclei probing from being pointed at RFC1918, loopback, link-local,
    CGNAT or other non-public addresses (including DNS rebinding to a LAN target).
    """
    ips = [value for rtype, value in records if rtype in ("A", "AAAA")]
    if not ips:
        return False
    try:
        return all(ipaddress.ip_address(ip).is_global for ip in ips)
    except ValueError:
        return False


def cmd_enrich(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "enrich")
    batch = int(os.environ.get("ENRICH_BATCH", "25"))
    recheck_hours = int(os.environ.get("ENRICH_RECHECK_HOURS", "24"))
    excludes = load_excludes()
    ignored_now = ignore_excluded_assets(conn, excludes)
    rows = conn.execute(
        """
        SELECT DISTINCT a.* FROM assets a
        JOIN asset_programs ap ON ap.asset_id = a.id
        JOIN programs p ON p.id = ap.program_id
        WHERE p.active = 1 AND a.status NOT IN ('ignored')
          AND (a.last_checked IS NULL OR a.last_checked < datetime('now', ?))
        ORDER BY (a.last_checked IS NOT NULL), a.id
        LIMIT ?
        """,
        (f"-{recheck_hours} hours", batch),
    ).fetchall()
    stats = {
        "candidates": len(rows), "ignored_excluded": ignored_now, "dns_ok": 0, "http_ok": 0, "live": 0,
        "resolved": 0, "dead": 0, "skipped_private": 0, "events": 0,
    }
    if not rows:
        finish_run(conn, rid, "ok", stats)
        print(json.dumps(stats))
        return 0
    hosts = [r["host"] for r in rows]
    dns_map: dict[str, list[tuple[str, str]]] = {}
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(hosts))) as pool:
            for host, records in zip(hosts, pool.map(resolve_dns, hosts)):
                dns_map[host] = records
    except Exception as exc:  # noqa: BLE001
        print(f"[enrich] dns pool error: {exc}", file=sys.stderr)
        dns_map = {host: [] for host in hosts}
    resolving = [h for h in hosts if dns_map.get(h)]
    probe_hosts = [h for h in resolving if dns_all_public(dns_map[h])]
    stats["skipped_private"] = len(resolving) - len(probe_hosts)
    http_map = run_httpx(probe_hosts)
    events_before = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
    for asset in rows:
        aid = int(asset["id"])
        host = asset["host"]
        first_check = asset["last_checked"] is None
        old_status = asset["status"]
        records = dns_map.get(host, [])
        added, removed = update_dns(conn, aid, records)
        still_resolves = bool(records)
        http = http_map.get(host)
        if http:
            hf = extract_http_fields(http)
        else:
            hf = {
                "url": None, "status": None, "title": None, "tech": None, "server": None,
                "content_length": None, "tls_issuer": None, "tls_not_after": None,
                "cdn": None, "waf": None,
            }
        new_status = "live" if http else ("resolved" if still_resolves else "dead")
        now = utcnow()
        old_http = {
            "http_status": asset["http_status"],
            "http_title": asset["http_title"],
            "http_tech": asset["http_tech"],
            "http_server": asset["http_server"],
            "tls_issuer": asset["tls_issuer"],
        }
        new_http = {
            "http_status": hf["status"],
            "http_title": hf["title"],
            "http_tech": hf["tech"],
            "http_server": hf["server"],
            "tls_issuer": hf["tls_issuer"],
        }
        if first_check:
            if http:
                add_event(
                    conn, aid, "new_live_host", "medium",
                    f"New live host: {host} [{hf['status']}]",
                    {"url": hf["url"], "title": hf["title"], "tech": hf["tech"], "server": hf["server"]},
                )
            elif still_resolves:
                add_event(
                    conn, aid, "new_resolved_host", "low", f"New resolved host: {host}",
                    {"ips": sorted(v for t, v in records if t in ("A", "AAAA")), "dns": records},
                )
        else:
            if added or removed:
                add_event(
                    conn, aid, "dns_change", "info", f"DNS changed: {host}",
                    {"added": sorted(added), "removed": sorted(removed)},
                )
            if http is None:
                if not still_resolves and old_status in ("live", "resolved"):
                    add_event(
                        conn, aid, "host_dead", "medium", f"Host no longer resolves: {host}",
                        {"previous_status": old_status, "removed": sorted(removed)},
                    )
                elif still_resolves and old_status == "live":
                    add_event(
                        conn, aid, "http_down", "medium", f"HTTP went down: {host}",
                        {"previous_http_status": old_http["http_status"], "resolves": True},
                    )
            else:
                if old_http["http_status"] is None and old_status in ("queued", "resolved", "dead", "passive", "new"):
                    add_event(
                        conn, aid, "host_came_alive", "medium",
                        f"Host is now live: {host} [{hf['status']}]",
                        {"url": hf["url"], "title": hf["title"], "tech": hf["tech"]},
                    )
                else:
                    changed = {
                        k: {"old": old_http[k], "new": new_http[k]}
                        for k in new_http if old_http[k] != new_http[k]
                    }
                    if changed:
                        add_event(
                            conn, aid, "http_change", "info", f"HTTP changed: {host}",
                            {"url": hf["url"], "changes": changed},
                        )
        http_changed = any(old_http[k] != new_http[k] for k in new_http)
        if http and (first_check or http_changed):
            conn.execute(
                "INSERT INTO http_snapshots(asset_id, checked_at, url, status_code, title, server, tech, "
                "content_length, tls_issuer, tls_not_after, cdn, waf) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid, now, hf["url"], hf["status"], hf["title"], hf["server"], hf["tech"],
                    hf["content_length"], hf["tls_issuer"], hf["tls_not_after"], hf["cdn"], hf["waf"],
                ),
            )
        resolved_ips = sorted(v for t, v in records if t in ("A", "AAAA"))
        conn.execute(
            """
            UPDATE assets SET status = ?, last_checked = ?, last_seen = CASE WHEN ? THEN ? ELSE last_seen END,
              resolved_ips = ?, http_url = ?, final_url = ?, http_status = ?, http_title = ?,
              http_tech = ?, http_server = ?, http_content_length = ?, tls_issuer = ?,
              tls_not_after = ?, cdn = ?, waf = ?
            WHERE id = ?
            """,
            (
                new_status, now, 1 if (still_resolves or http) else 0, now,
                json.dumps(resolved_ips) if resolved_ips else None,
                hf["url"], hf["url"], hf["status"], hf["title"], hf["tech"], hf["server"],
                hf["content_length"], hf["tls_issuer"], hf["tls_not_after"], hf["cdn"], hf["waf"], aid,
            ),
        )
        stats["live" if http else ("resolved" if still_resolves else "dead")] += 1
        if still_resolves:
            stats["dns_ok"] += 1
        if http:
            stats["http_ok"] += 1
        conn.commit()
    events_after = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
    stats["events"] = events_after - events_before
    finish_run(conn, rid, "ok", stats)
    print(json.dumps(stats))
    return 0


# ---------------------------------------------------------------------------
# Nuclei scan
# ---------------------------------------------------------------------------
def extract_cves(info: dict, template_id: str) -> str | None:
    classification = info.get("classification") if isinstance(info.get("classification"), dict) else {}
    cves = classification.get("cve-id") or classification.get("cve_id") or []
    if isinstance(cves, str):
        cves = [cves]
    if not cves:
        cves = re.findall(r"CVE-\d{4}-\d{4,}", template_id.upper())
    clean = sorted({str(c).upper() for c in cves if str(c).strip()})
    return ",".join(clean) if clean else None


def cmd_nuclei(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "nuclei")
    batch = int(os.environ.get("NUCLEI_BATCH", "50"))
    days = int(os.environ.get("NUCLEI_RESCAN_DAYS", "7"))
    excluded_now = ignore_excluded_assets(conn, load_excludes())
    rows = conn.execute(
        """
        SELECT DISTINCT a.* FROM assets a
        JOIN asset_programs ap ON ap.asset_id = a.id
        JOIN programs p ON p.id = ap.program_id
        WHERE p.active = 1 AND a.status = 'live'
          AND (a.last_nuclei_at IS NULL OR a.last_nuclei_at < datetime('now', ?))
        ORDER BY (a.last_nuclei_at IS NOT NULL), a.id
        LIMIT ?
        """,
        (f"-{days} days", batch),
    ).fetchall()
    stats = {
        "candidates": len(rows), "ignored_excluded": excluded_now,
        "findings_seen": 0, "new_findings": 0, "events": 0,
    }
    if not rows:
        finish_run(conn, rid, "ok", stats)
        print(json.dumps(stats))
        return 0
    nuclei_bin = os.environ.get("NUCLEI_BIN", "nuclei")
    by_url: dict[str, int] = {}
    for r in rows:
        url = r["http_url"] or f"https://{r['host']}"
        by_url[url] = int(r["id"])
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write("\n".join(by_url.keys()) + "\n")
        input_file = tf.name
    try:
        cmd = [
            nuclei_bin, "-silent", "-jsonl", "-l", input_file,
            "-severity", "low,medium,high,critical",
            "-etags", os.environ.get("NUCLEI_EXCLUDE_TAGS", "dos,fuzz,intrusive"),
            "-rl", os.environ.get("NUCLEI_RATE_LIMIT", "15"),
            "-c", os.environ.get("NUCLEI_CONCURRENCY", "5"),
            "-timeout", "10", "-retries", "1", "-ni", "-duc",
        ]
        # Curated template set by default so a Pi 4 is not overwhelmed by every
        # template on every live host. Set NUCLEI_TAGS=all to use all low+ templates,
        # or NUCLEI_TEMPLATES=/path/to/templates-or-tag-file for explicit templates.
        nuclei_tags = os.environ.get("NUCLEI_TAGS", "cve,exposure,takeover,config").strip()
        if nuclei_tags and nuclei_tags.lower() not in ("all", "*", "none"):
            cmd += ["-tags", nuclei_tags]
        for template in os.environ.get("NUCLEI_TEMPLATES", "").split(","):
            template = template.strip()
            if template:
                cmd += ["-t", template]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=int(os.environ.get("NUCLEI_TIMEOUT", "2400")))
        if proc.stderr.strip():
            print(proc.stderr[:2000], file=sys.stderr)
    except FileNotFoundError:
        finish_run(conn, rid, "error", {"error": "nuclei not found"})
        print("nuclei not found; check PATH", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        finish_run(conn, rid, "error", {"error": "nuclei timeout"})
        print("nuclei timed out", file=sys.stderr)
        return 1
    finally:
        try:
            os.unlink(input_file)
        except OSError:
            pass
    now = utcnow()
    seen_assets: set[int] = set()
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        matched = str(obj.get("matched-at") or obj.get("url") or obj.get("host") or "")
        matched_host = urllib.parse.urlparse(matched if "://" in matched else "//" + matched).hostname or ""
        matched_host = normalize_host(matched_host)
        if not matched_host:
            continue
        arow = conn.execute("SELECT id FROM assets WHERE host = ?", (matched_host,)).fetchone()
        if not arow:
            # fall back to matching the original input URL's host
            host_guess = normalize_host(urllib.parse.urlparse(matched).hostname or "")
            if host_guess:
                arow = conn.execute("SELECT id FROM assets WHERE host = ?", (host_guess,)).fetchone()
        if not arow:
            continue
        aid = int(arow["id"])
        seen_assets.add(aid)
        template = str(obj.get("template-id") or obj.get("templateID") or "unknown")
        info = obj.get("info") if isinstance(obj.get("info"), dict) else {}
        name = str(info.get("name") or template)
        severity = str(info.get("severity") or "unknown").lower()
        cve_id = extract_cves(info, template)
        extracted = obj.get("extracted-results") or obj.get("matcher-name")
        if not isinstance(extracted, str):
            extracted = json.dumps(extracted) if extracted else None
        matched_at = matched[:1000]
        cur = conn.execute(
            "INSERT OR IGNORE INTO findings(asset_id, template_id, cve_id, name, severity, "
            "matched_at, extracted, first_seen, last_seen, status) VALUES(?,?,?,?,?,?,?,?,?,'new')",
            (aid, template[:200], cve_id, name[:300], severity, matched_at, extracted, now, now),
        )
        stats["findings_seen"] += 1
        if cur.rowcount == 1:
            stats["new_findings"] += 1
            add_event(
                conn, aid, "nuclei_finding", severity,
                f"[{severity.upper()}] {name} on {matched_host}",
                {"template": template, "cve": cve_id, "matched_at": matched_at, "extracted": extracted},
            )
        else:
            conn.execute(
                "UPDATE findings SET last_seen = ? WHERE asset_id = ? AND template_id = ? AND matched_at = ?",
                (now, aid, template[:200], matched_at),
            )
    conn.commit()
    for aid in {int(r["id"]) for r in rows}:
        conn.execute("UPDATE assets SET last_nuclei_at = ? WHERE id = ?", (now, aid))
    conn.commit()
    stats["events"] = stats["new_findings"]
    finish_run(conn, rid, "ok", stats)
    print(json.dumps(stats))
    return 0


# ---------------------------------------------------------------------------
# Notifications and digest
# ---------------------------------------------------------------------------
def send_discord(webhook: str, content: str) -> bool:
    payload = json.dumps({"content": content[:1900], "allowed_mentions": {"parse": []}}).encode()
    for attempt in (1, 2):
        req = urllib.request.Request(
            webhook, data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "bbrecon/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read()
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt == 1:
                wait = 2.0
                try:
                    wait = float(json.loads(exc.read()).get("retry_after", wait))
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(min(wait, 30) + 0.2)
                continue
            print(f"[notify] Discord HTTP {exc.code}: {exc.reason}", file=sys.stderr)
            return False
        except Exception as exc:  # noqa: BLE001
            print(f"[notify] Discord error: {exc}", file=sys.stderr)
            return False
    return False


def send_ntfy(topic_url: str, message: str, title: str, severity: str) -> bool:
    priority = "high" if severity in ("high", "critical") else ("low" if severity in ("info", "low") else "default")
    req = urllib.request.Request(
        topic_url, data=message.encode("utf-8"),
        headers={
            "Title": title[:200],
            "Priority": priority,
            "Tags": "satellite" if severity == "info" else "warning",
            "User-Agent": "bbrecon/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[notify] ntfy error: {exc}", file=sys.stderr)
        return False


def broadcast(message: str, title: str = "BBRecon", severity: str = "info") -> bool:
    webhook = os.environ.get("BBRECON_DISCORD_WEBHOOK", "").strip()
    ntfy = os.environ.get("NTFY_URL", "").strip()
    if not webhook and not ntfy:
        return False
    ok = True
    if webhook:
        ok = send_discord(webhook, message) and ok
    if ntfy:
        ok = send_ntfy(ntfy, message, title, severity) and ok
    return ok


def cmd_notify(args) -> int:
    load_env_file()
    conn = db()
    threshold = SEVERITY_ORDER.get(getattr(args, "min_severity", None) or "info", 0)
    candidates = conn.execute(
        "SELECT * FROM events WHERE notified_at IS NULL ORDER BY id ASC LIMIT 2000"
    ).fetchall()
    candidates = [r for r in candidates if SEVERITY_ORDER.get(str(r["severity"]).lower(), 0) >= threshold]
    candidates.sort(key=lambda r: (-SEVERITY_ORDER.get(str(r["severity"]).lower(), 0), r["id"]))
    rows = candidates[:100]
    if not rows:
        print("no un-notified events")
        return 0
    webhook = os.environ.get("BBRECON_DISCORD_WEBHOOK", "").strip()
    ntfy = os.environ.get("NTFY_URL", "").strip()
    if not webhook and not ntfy:
        print(f"{len(rows)} un-notified events; configure BBRECON_DISCORD_WEBHOOK and/or NTFY_URL")
        return 0
    delay = float(os.environ.get("NOTIFY_DELAY", "1.0"))
    sent = failed = 0
    for ev in rows:
        program = ""
        if ev["program_id"]:
            prow = conn.execute("SELECT name, platform FROM programs WHERE id = ?", (ev["program_id"],)).fetchone()
            if prow:
                program = f" ({prow['name']} / {prow['platform']})"
        detail = ev["detail"] or ""
        if len(detail) > 1500:
            detail = detail[:1500] + "…"
        msg = (
            f"[{str(ev['severity']).upper()}] {ev['title']}{program}\n"
            f"{ev['created_at']} UTC · {ev['event_type']}\n{detail}"
        ).strip()
        ok = broadcast(msg, title=f"BBRecon {ev['event_type']}", severity=str(ev["severity"]))
        if ok:
            conn.execute("UPDATE events SET notified_at = ? WHERE id = ?", (utcnow(), ev["id"]))
            conn.commit()
            sent += 1
        else:
            failed += 1
        if delay:
            time.sleep(delay)
    print(json.dumps({"sent": sent, "failed": failed}))
    return 0 if failed == 0 else 1


def cmd_digest(args) -> int:
    load_env_file()
    conn = db()
    init_schema(conn)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    report_path = BBRECON_HOME / "reports" / f"digest-{today}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    counts = {
        "programs": conn.execute("SELECT COUNT(*) AS c FROM programs").fetchone()["c"],
        "active_programs": conn.execute("SELECT COUNT(*) AS c FROM programs WHERE active = 1").fetchone()["c"],
        "assets": conn.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"],
        "live": conn.execute("SELECT COUNT(*) AS c FROM assets WHERE status = 'live'").fetchone()["c"],
        "findings": conn.execute("SELECT COUNT(*) AS c FROM findings").fetchone()["c"],
        "cves": conn.execute("SELECT COUNT(*) AS c FROM findings WHERE cve_id IS NOT NULL AND cve_id != ''").fetchone()["c"],
    }
    new_assets = conn.execute(
        "SELECT a.host, a.status, a.http_status, a.http_title, "
        "(SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id WHERE ap.asset_id = a.id) AS programs, "
        "(SELECT GROUP_CONCAT(DISTINCT s.source) FROM asset_sources s WHERE s.asset_id = a.id) AS sources "
        "FROM assets a WHERE a.first_seen >= datetime('now', '-24 hours') ORDER BY a.first_seen DESC LIMIT 40"
    ).fetchall()
    new_findings = conn.execute(
        "SELECT f.severity, f.cve_id, f.template_id, f.name, f.matched_at, a.host, "
        "(SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id WHERE ap.asset_id = a.id) AS programs "
        "FROM findings f JOIN assets a ON a.id = f.asset_id "
        "WHERE f.first_seen >= datetime('now', '-24 hours') ORDER BY "
        "CASE f.severity WHEN 'critical' THEN 5 WHEN 'high' THEN 4 WHEN 'medium' THEN 3 WHEN 'low' THEN 2 ELSE 1 END DESC LIMIT 40"
    ).fetchall()
    events_24h = conn.execute(
        "SELECT COUNT(*) AS c FROM events WHERE created_at >= datetime('now', '-24 hours')"
    ).fetchone()["c"]
    runs = conn.execute(
        "SELECT kind, started_at, finished_at, status, stats FROM runs "
        "WHERE started_at >= datetime('now', '-24 hours') ORDER BY id DESC LIMIT 20"
    ).fetchall()
    lines = [
        f"# BBRecon digest — {today}",
        "",
        f"Generated: {utcnow()} UTC",
        "",
        "## Counts",
        "",
        f"- Programs: {counts['programs']} total, {counts['active_programs']} active",
        f"- Assets: {counts['assets']} total, {counts['live']} live",
        f"- Findings: {counts['findings']} total, {counts['cves']} with CVE IDs",
        f"- Events in last 24h: {events_24h}",
        "",
        f"## New assets (last 24h, up to 40)",
        "",
        "| Host | Status | HTTP | Title | Sources | Programs |",
        "|---|---|---|---|---|---|",
    ]
    for r in new_assets:
        title = (r["http_title"] or "").replace("|", "/")[:80]
        lines.append(
            f"| {r['host']} | {r['status']} | {r['http_status'] or ''} | {title} | {r['sources'] or ''} | {(r['programs'] or '')[:100]} |"
        )
    lines += ["", "## New findings (last 24h, up to 40)", ""]
    if new_findings:
        lines += ["| Severity | CVE | Template | Host | Program |", "|---|---|---|---|---|"]
        for f in new_findings:
            lines.append(
                f"| {f['severity']} | {f['cve_id'] or ''} | {f['template_id']} | {f['host']} | {(f['programs'] or '')[:80]} |"
            )
    else:
        lines.append("No new findings.")
    lines += ["", "## Pipeline runs (last 24h)", "", "| Kind | Started | Finished | Status | Stats |", "|---|---|---|---|---|"]
    for r in runs:
        lines.append(
            f"| {r['kind']} | {r['started_at']} | {r['finished_at'] or ''} | {r['status']} | {(r['stats'] or '')[:120]} |"
        )
    text = "\n".join(lines) + "\n"
    report_path.write_text(text)
    print(f"wrote {report_path}")
    if args.send:
        summary = (
            f"BBRecon daily digest {today}: {counts['active_programs']} active programs, "
            f"{counts['assets']} assets ({counts['live']} live), {events_24h} events/24h, "
            f"{len(new_findings)} new findings/24h. Report: {report_path}"
        )
        if broadcast(summary, title="BBRecon daily digest", severity="info"):
            print("digest sent")
        else:
            print("digest not sent (no notification channels configured or send failed)")
    return 0


def cmd_stats(args) -> int:
    conn = db()
    init_schema(conn)
    out = {}
    queries = {
        "programs": "SELECT COUNT(*) AS c FROM programs",
        "active_programs": "SELECT COUNT(*) AS c FROM programs WHERE active = 1",
        "assets": "SELECT COUNT(*) AS c FROM assets",
        "queued": "SELECT COUNT(*) AS c FROM assets WHERE status = 'queued'",
        "live": "SELECT COUNT(*) AS c FROM assets WHERE status = 'live'",
        "resolved": "SELECT COUNT(*) AS c FROM assets WHERE status = 'resolved'",
        "dead": "SELECT COUNT(*) AS c FROM assets WHERE status = 'dead'",
        "findings": "SELECT COUNT(*) AS c FROM findings",
        "cve_findings": "SELECT COUNT(*) AS c FROM findings WHERE cve_id IS NOT NULL AND cve_id != ''",
        "events": "SELECT COUNT(*) AS c FROM events",
        "unnotified_events": "SELECT COUNT(*) AS c FROM events WHERE notified_at IS NULL",
    }
    for name, sql in queries.items():
        out[name] = conn.execute(sql).fetchone()["c"]
    out["sources"] = {
        r["source"]: r["c"]
        for r in conn.execute("SELECT source, COUNT(*) AS c FROM asset_sources GROUP BY source ORDER BY c DESC").fetchall()
    }
    print(json.dumps(out, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="BBRecon pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db").set_defaults(func=cmd_init_db)
    sub.add_parser("sync-programs").set_defaults(func=cmd_sync_programs)
    sp = sub.add_parser("set-active")
    sp.add_argument("pattern")
    sp.add_argument("--off", action="store_true")
    sp.add_argument("--all", action="store_true", help="apply to every matched program")
    sp.set_defaults(func=cmd_set_active)
    sub.add_parser("ingest-ct").set_defaults(func=cmd_ingest_ct)
    sub.add_parser("umbrella").set_defaults(func=cmd_umbrella)
    sub.add_parser("passive").set_defaults(func=cmd_passive)
    sub.add_parser("enrich").set_defaults(func=cmd_enrich)
    sub.add_parser("nuclei").set_defaults(func=cmd_nuclei)
    nt = sub.add_parser("notify")
    nt.add_argument("--min-severity", choices=list(SEVERITY_ORDER), default="info")
    nt.set_defaults(func=cmd_notify)
    dg = sub.add_parser("digest")
    dg.add_argument("--send", action="store_true")
    dg.set_defaults(func=cmd_digest)
    sub.add_parser("stats").set_defaults(func=cmd_stats)
    return p


def main() -> int:
    load_env_file()
    args = build_parser().parse_args()
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
