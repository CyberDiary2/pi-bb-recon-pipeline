#!/usr/bin/env python3
"""BBRecon read-only dashboard (Flask + Jinja2, served by waitress).

Run locally:
  BBRECON_HOME=~/bbrecon python3 ~/bbrecon/dashboard/app.py
Or via waitress (production on the Pi):
  waitress-serve --listen=0.0.0.0:8080 --threads=6 dashboard.app:app

Environment:
  BBRECON_HOME             default ~/bbrecon (DB is $BBRECON_HOME/data/recon.db)
  DASHBOARD_USER           optional HTTP Basic auth username
  DASHBOARD_PASSWORD       optional HTTP Basic auth password (set BOTH to enable)
"""
from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, Response, abort, g, render_template, request, url_for

BASE_DIR = Path(__file__).resolve().parent
BBRECON_HOME = Path(os.environ.get("BBRECON_HOME", Path.home() / "bbrecon"))
DB_PATH = Path(os.environ.get("BBRECON_DB", BBRECON_HOME / "data" / "recon.db"))

SEVERITIES = ("critical", "high", "medium", "low", "info", "unknown")
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4, "unknown": 5}
STATUSES = ("live", "resolved", "dead", "queued", "passive", "new", "ignored")
CVE_RE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.I)

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------
def get_db() -> sqlite3.Connection:
    if "db" not in g:
        if not DB_PATH.exists():
            raise RuntimeError(f"database not found: {DB_PATH}")
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def rows(sql: str, params=()) -> list[sqlite3.Row]:
    return get_db().execute(sql, params).fetchall()


def one(sql: str, params=()):
    return get_db().execute(sql, params).fetchone()


def scalar(sql: str, params=()) -> int:
    row = one(sql, params)
    return int(row[0]) if row and row[0] is not None else 0


def page_args(default_size: int = 100, max_size: int = 500) -> tuple[int, int, int]:
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    try:
        size = int(request.args.get("size", default_size))
    except ValueError:
        size = default_size
    size = max(10, min(max_size, size))
    return page, size, (page - 1) * size


def pagination(total: int, page: int, size: int) -> dict:
    pages = max(1, (total + size - 1) // size)
    args = request.args.to_dict(flat=True)
    args.pop("page", None)

    def page_url(n: int) -> str:
        q = dict(args)
        q["page"] = n
        return url_for(request.endpoint, **(request.view_args or {}), **q)

    return {
        "page": page,
        "pages": pages,
        "size": size,
        "total": total,
        "has_prev": page > 1,
        "has_next": page < pages,
        "prev_url": page_url(page - 1) if page > 1 else None,
        "next_url": page_url(page + 1) if page < pages else None,
    }


# ---------------------------------------------------------------------------
# Templating helpers
# ---------------------------------------------------------------------------
@app.template_filter("sev_class")
def sev_class(value) -> str:
    v = str(value or "unknown").lower()
    return v if v in SEVERITY_ORDER else "unknown"


@app.template_filter("status_class")
def status_class(value) -> str:
    v = str(value or "").lower()
    return v if v in STATUSES else "unknown"


@app.template_filter("json_list")
def json_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value]
    try:
        obj = json.loads(value)
    except (TypeError, ValueError):
        return [str(value)]
    if isinstance(obj, list):
        return [str(x) for x in obj]
    if isinstance(obj, dict):
        return [f"{k}: {v}" for k, v in obj.items()]
    return [str(obj)]


@app.template_filter("pretty_json")
def pretty_json(value) -> str:
    if not value:
        return ""
    try:
        return json.dumps(json.loads(value), indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


@app.context_processor
def inject_globals():
    now = datetime.now(timezone.utc)
    return {"now_utc": now, "DB_PATH_STR": str(DB_PATH), "CVE_RE": CVE_RE}


@app.before_request
def basic_auth():
    user = os.environ.get("DASHBOARD_USER", "")
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not user or not password:
        return None
    auth = request.authorization
    ok = bool(
        auth
        and auth.type == "basic"
        and hmac.compare_digest(str(auth.username or ""), user)
        and hmac.compare_digest(str(auth.password or ""), password)
    )
    if ok:
        return None
    return Response(
        "Authentication required.", 401,
        {"WWW-Authenticate": 'Basic realm="BBRecon Dashboard", charset="UTF-8"'},
    )


@app.after_request
def security_headers(resp: Response) -> Response:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "base-uri 'none'; form-action 'self'",
    )
    return resp


# ---------------------------------------------------------------------------
# Shared search helpers
# ---------------------------------------------------------------------------
def program_search_where(q: str, status: str = "all") -> tuple[str, list, list[str]]:
    """Return (WHERE clause, params, notes). q matches name/url, scope apex, host, CVE, finding."""
    clauses: list[str] = []
    params: list = []
    notes: list[str] = []
    if status == "active":
        clauses.append("p.active = 1")
    elif status == "inactive":
        clauses.append("p.active = 0")
    if q:
        like = f"%{q}%"
        clauses.append(
            "("
            "lower(p.name) LIKE lower(?) OR lower(p.platform) LIKE lower(?) OR lower(p.url) LIKE lower(?) "
            "OR EXISTS (SELECT 1 FROM program_scopes s WHERE s.program_id = p.id AND lower(s.apex) LIKE lower(?)) "
            "OR EXISTS (SELECT 1 FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
            "           WHERE ap.program_id = p.id AND lower(a.host) LIKE lower(?)) "
            "OR EXISTS (SELECT 1 FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
            "           JOIN findings f ON f.asset_id = a.id WHERE ap.program_id = p.id "
            "           AND (lower(f.cve_id) LIKE lower(?) OR lower(f.template_id) LIKE lower(?) "
            "                OR lower(COALESCE(f.name, '')) LIKE lower(?))) "
            "OR EXISTS (SELECT 1 FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
            "           WHERE ap.program_id = p.id AND lower(COALESCE(a.http_tech, '')) LIKE lower(?))"
            ")"
        )
        params += [like] * 9
        if CVE_RE.match(q.strip()):
            notes.append(f"Interpreted as CVE identifier: {q.strip().upper()}")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where, params, notes


def program_rows(q: str, status: str, limit: int, offset: int) -> list[sqlite3.Row]:
    where, params, _ = program_search_where(q, status)
    sql = f"""
        SELECT p.*,
          (SELECT COUNT(*) FROM program_scopes s WHERE s.program_id = p.id) AS scope_count,
          (SELECT COUNT(*) FROM asset_programs ap WHERE ap.program_id = p.id) AS asset_count,
          (SELECT COUNT(*) FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id
            WHERE ap.program_id = p.id AND a.status = 'live') AS live_count,
          (SELECT COUNT(*) FROM asset_programs ap JOIN findings f ON f.asset_id = ap.asset_id
            WHERE ap.program_id = p.id) AS finding_count,
          (SELECT GROUP_CONCAT(apex, ', ') FROM (
              SELECT apex FROM program_scopes s2 WHERE s2.program_id = p.id ORDER BY apex LIMIT 6
          )) AS sample_scopes
        FROM programs p
        {where}
        ORDER BY p.active DESC, p.name COLLATE NOCASE, p.platform, p.id
        LIMIT ? OFFSET ?
    """
    return rows(sql, params + [limit, offset])


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/")
def overview():
    counts = {
        "programs": scalar("SELECT COUNT(*) FROM programs"),
        "active_programs": scalar("SELECT COUNT(*) FROM programs WHERE active = 1"),
        "assets": scalar("SELECT COUNT(*) FROM assets"),
        "live": scalar("SELECT COUNT(*) FROM assets WHERE status = 'live'"),
        "resolved": scalar("SELECT COUNT(*) FROM assets WHERE status = 'resolved'"),
        "dead": scalar("SELECT COUNT(*) FROM assets WHERE status = 'dead'"),
        "queued": scalar("SELECT COUNT(*) FROM assets WHERE status = 'queued'"),
        "findings": scalar("SELECT COUNT(*) FROM findings"),
        "cves": scalar("SELECT COUNT(DISTINCT cve_id) FROM findings WHERE cve_id IS NOT NULL AND cve_id != ''"),
        "events_24h": scalar("SELECT COUNT(*) FROM events WHERE created_at >= datetime('now', '-24 hours')"),
    }
    severity_counts = rows(
        "SELECT severity, COUNT(*) AS c FROM findings GROUP BY severity "
        "ORDER BY CASE lower(severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END"
    )
    source_counts = rows(
        "SELECT source, COUNT(*) AS c FROM asset_sources GROUP BY source ORDER BY c DESC"
    )
    recent_events = rows(
        "SELECT e.*, a.host, p.name AS program_name, p.platform FROM events e "
        "LEFT JOIN assets a ON a.id = e.asset_id LEFT JOIN programs p ON p.id = e.program_id "
        "ORDER BY e.id DESC LIMIT 20"
    )
    top_findings = rows(
        "SELECT f.*, a.host FROM findings f JOIN assets a ON a.id = f.asset_id "
        "ORDER BY CASE lower(f.severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END, f.id DESC LIMIT 10"
    )
    runs = rows("SELECT * FROM runs ORDER BY id DESC LIMIT 12")
    active_programs = rows(
        "SELECT p.*, (SELECT COUNT(*) FROM asset_programs ap WHERE ap.program_id = p.id) AS asset_count "
        "FROM programs p WHERE p.active = 1 ORDER BY p.name COLLATE NOCASE LIMIT 12"
    )
    return render_template(
        "overview.html", counts=counts, severity_counts=severity_counts, source_counts=source_counts,
        recent_events=recent_events, top_findings=top_findings, runs=runs, active_programs=active_programs,
    )


@app.route("/programs")
def programs():
    q = (request.args.get("q") or "").strip()
    status = request.args.get("status") or "all"
    if status not in ("all", "active", "inactive"):
        status = "all"
    page, size, offset = page_args(50, 200)
    where, params, notes = program_search_where(q, status)
    total = scalar(f"SELECT COUNT(*) FROM programs p {where}", params)
    items = program_rows(q, status, size, offset)
    return render_template(
        "programs.html", programs=items, q=q, status=status, notes=notes,
        pagination=pagination(total, page, size),
    )


@app.route("/program/<int:pid>")
def program_detail(pid: int):
    program = one("SELECT * FROM programs WHERE id = ?", (pid,))
    if not program:
        abort(404)
    scopes = rows("SELECT apex FROM program_scopes WHERE program_id = ? ORDER BY apex", (pid,))
    assets = rows(
        "SELECT a.*, "
        "(SELECT GROUP_CONCAT(DISTINCT s.source) FROM asset_sources s WHERE s.asset_id = a.id) AS sources "
        "FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
        "WHERE ap.program_id = ? ORDER BY a.last_seen DESC, a.id DESC LIMIT 500",
        (pid,),
    )
    findings = rows(
        "SELECT f.*, a.host FROM findings f JOIN assets a ON a.id = f.asset_id "
        "JOIN asset_programs ap ON ap.asset_id = a.id WHERE ap.program_id = ? "
        "ORDER BY CASE lower(f.severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END, f.id DESC LIMIT 300",
        (pid,),
    )
    events = rows(
        "SELECT e.*, a.host FROM events e LEFT JOIN assets a ON a.id = e.asset_id "
        "WHERE e.program_id = ? OR e.asset_id IN (SELECT asset_id FROM asset_programs WHERE program_id = ?) "
        "ORDER BY e.id DESC LIMIT 100",
        (pid, pid),
    )
    stats = {
        "scopes": len(scopes),
        "assets": scalar("SELECT COUNT(*) FROM asset_programs WHERE program_id = ?", (pid,)),
        "live": scalar(
            "SELECT COUNT(*) FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
            "WHERE ap.program_id = ? AND a.status = 'live'", (pid,)
        ),
        "findings": scalar(
            "SELECT COUNT(*) FROM findings f JOIN asset_programs ap ON ap.asset_id = f.asset_id "
            "WHERE ap.program_id = ?", (pid,)
        ),
        "cves": scalar(
            "SELECT COUNT(DISTINCT f.cve_id) FROM findings f JOIN asset_programs ap ON ap.asset_id = f.asset_id "
            "WHERE ap.program_id = ? AND f.cve_id IS NOT NULL AND f.cve_id != ''", (pid,)
        ),
    }
    return render_template(
        "program_detail.html", program=program, scopes=scopes, assets=assets, findings=findings,
        events=events, stats=stats,
    )


@app.route("/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return render_template("search.html", q=q, program_results=[], asset_results=[], finding_results=[])
    like = f"%{q}%"
    program_where, program_params, notes = program_search_where(q, "all")
    program_results = rows(
        f"""
        SELECT p.*,
          (SELECT COUNT(*) FROM program_scopes s WHERE s.program_id = p.id) AS scope_count,
          (SELECT COUNT(*) FROM asset_programs ap WHERE ap.program_id = p.id) AS asset_count,
          (SELECT COUNT(*) FROM asset_programs ap WHERE ap.program_id = p.id) AS live_count,
          (SELECT COUNT(*) FROM asset_programs ap JOIN findings f ON f.asset_id = ap.asset_id
            WHERE ap.program_id = p.id) AS finding_count,
          (SELECT GROUP_CONCAT(apex, ', ') FROM (
              SELECT apex FROM program_scopes s2 WHERE s2.program_id = p.id ORDER BY apex LIMIT 6
          )) AS sample_scopes
        FROM programs p {program_where}
        ORDER BY p.active DESC, p.name COLLATE NOCASE LIMIT 60
        """,
        program_params,
    )
    asset_results = rows(
        "SELECT a.*, (SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap "
        "JOIN programs p ON p.id = ap.program_id WHERE ap.asset_id = a.id) AS program_names "
        "FROM assets a WHERE lower(a.host) LIKE lower(?) OR lower(COALESCE(a.http_title, '')) LIKE lower(?) "
        "OR lower(COALESCE(a.http_tech, '')) LIKE lower(?) "
        "ORDER BY CASE a.status WHEN 'live' THEN 0 WHEN 'resolved' THEN 1 ELSE 2 END, a.last_seen DESC LIMIT 80",
        (like, like, like),
    )
    finding_results = rows(
        "SELECT f.*, a.host, "
        "(SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id "
        " WHERE ap.asset_id = a.id) AS program_names "
        "FROM findings f JOIN assets a ON a.id = f.asset_id "
        "WHERE lower(COALESCE(f.cve_id, '')) LIKE lower(?) OR lower(f.template_id) LIKE lower(?) "
        "OR lower(COALESCE(f.name, '')) LIKE lower(?) OR lower(a.host) LIKE lower(?) "
        "ORDER BY CASE lower(f.severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END, f.id DESC LIMIT 80",
        (like, like, like, like),
    )
    return render_template(
        "search.html", q=q, notes=notes, program_results=program_results,
        asset_results=asset_results, finding_results=finding_results,
    )


@app.route("/subdomains")
def subdomains():
    q = (request.args.get("q") or "").strip()
    status = request.args.get("status") or ""
    program_id = request.args.get("program_id") or ""
    source = (request.args.get("source") or "").strip()
    page, size, offset = page_args(100, 500)
    joins: list[str] = []
    clauses: list[str] = []
    params: list = []
    if q:
        clauses.append("lower(a.host) LIKE lower(?)")
        params.append(f"%{q}%")
    if status in STATUSES:
        clauses.append("a.status = ?")
        params.append(status)
    if "program_id" in request.args and program_id:
        try:
            pid = int(program_id)
        except ValueError:
            pid = 0
        joins.append("JOIN asset_programs apf ON apf.asset_id = a.id AND apf.program_id = ?")
        params.append(pid)
    if source:
        joins.append(
            "JOIN (SELECT asset_id FROM asset_sources WHERE lower(source) = lower(?)) asf ON asf.asset_id = a.id"
        )
        params.append(source)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    base_from = " FROM assets a " + " ".join(joins) + where
    total = scalar(f"SELECT COUNT(DISTINCT a.id) {base_from}", params)
    items = rows(
        f"""
        SELECT a.*,
          (SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id
            WHERE ap.asset_id = a.id) AS program_names,
          (SELECT GROUP_CONCAT(DISTINCT s.source) FROM asset_sources s WHERE s.asset_id = a.id) AS sources
        {base_from}
        ORDER BY CASE a.status WHEN 'live' THEN 0 WHEN 'resolved' THEN 1 WHEN 'queued' THEN 2
                  WHEN 'dead' THEN 3 ELSE 4 END, a.last_seen DESC, a.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [size, offset],
    )
    all_programs = rows("SELECT id, name, platform, active FROM programs ORDER BY active DESC, name COLLATE NOCASE")
    sources = rows("SELECT DISTINCT source FROM asset_sources ORDER BY source")
    return render_template(
        "subdomains.html", assets=items, q=q, status=status, program_id=str(program_id),
        source=source, programs=all_programs, sources=[r["source"] for r in sources],
        pagination=pagination(total, page, size),
    )


@app.route("/findings")
@app.route("/cves")
def findings():
    q = (request.args.get("q") or "").strip()
    severity = (request.args.get("severity") or "").lower()
    program_id = request.args.get("program_id") or ""
    page, size, offset = page_args(100, 500)
    clauses: list[str] = []
    params: list = []
    if q:
        like = f"%{q}%"
        clauses.append(
            "(lower(COALESCE(f.cve_id, '')) LIKE lower(?) OR lower(f.template_id) LIKE lower(?) "
            "OR lower(COALESCE(f.name, '')) LIKE lower(?) OR lower(a.host) LIKE lower(?))"
        )
        params += [like, like, like, like]
    if severity in SEVERITIES:
        clauses.append("lower(f.severity) = ?")
        params.append(severity)
    join_program = ""
    if "program_id" in request.args and program_id:
        try:
            pid = int(program_id)
        except ValueError:
            pid = 0
        join_program = "JOIN asset_programs apf ON apf.asset_id = f.asset_id AND apf.program_id = ?"
        params.append(pid)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    base_from = " FROM findings f JOIN assets a ON a.id = f.asset_id " + join_program + where
    total = scalar(f"SELECT COUNT(DISTINCT f.id) {base_from}", params)
    items = rows(
        f"""
        SELECT f.*, a.host, a.status AS asset_status, a.http_url,
          (SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id
            WHERE ap.asset_id = a.id) AS program_names
        {base_from}
        ORDER BY CASE lower(f.severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                 WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END,
                 f.last_seen DESC, f.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [size, offset],
    )
    all_programs = rows("SELECT id, name, platform, active FROM programs ORDER BY active DESC, name COLLATE NOCASE")
    return render_template(
        "findings.html", findings=items, q=q, severity=severity, program_id=str(program_id),
        programs=all_programs, severities=SEVERITIES, pagination=pagination(total, page, size),
    )


@app.route("/asset/<int:aid>")
def asset_detail(aid: int):
    asset = one("SELECT * FROM assets WHERE id = ?", (aid,))
    if not asset:
        abort(404)
    programs_for_asset = rows(
        "SELECT p.* FROM asset_programs ap JOIN programs p ON p.id = ap.program_id "
        "WHERE ap.asset_id = ? ORDER BY p.active DESC, p.name COLLATE NOCASE", (aid,)
    )
    sources = rows("SELECT * FROM asset_sources WHERE asset_id = ? ORDER BY source", (aid,))
    umbrella = one("SELECT * FROM umbrella_meta WHERE asset_id = ?", (aid,))
    dns_records = rows(
        "SELECT * FROM dns_records WHERE asset_id = ? ORDER BY active DESC, rtype, value", (aid,)
    )
    snapshots = rows(
        "SELECT * FROM http_snapshots WHERE asset_id = ? ORDER BY checked_at DESC, id DESC LIMIT 60", (aid,)
    )
    ports = rows("SELECT * FROM ports WHERE asset_id = ? ORDER BY active DESC, port", (aid,))
    asset_findings = rows(
        "SELECT * FROM findings WHERE asset_id = ? ORDER BY CASE lower(severity) WHEN 'critical' THEN 0 "
        "WHEN 'high' THEN 1 WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END, id DESC",
        (aid,),
    )
    asset_events = rows(
        "SELECT e.*, a.host, p.name AS program_name, p.platform FROM events e "
        "LEFT JOIN assets a ON a.id = e.asset_id LEFT JOIN programs p ON p.id = e.program_id "
        "WHERE e.asset_id = ? ORDER BY e.id DESC LIMIT 80", (aid,)
    )
    return render_template(
        "asset_detail.html", asset=asset, programs=programs_for_asset, sources=sources,
        umbrella=umbrella, dns_records=dns_records, snapshots=snapshots, ports=ports,
        findings=asset_findings, events=asset_events,
    )


@app.route("/events")
def events():
    severity = (request.args.get("severity") or "").lower()
    event_type = (request.args.get("event_type") or "").strip()
    q = (request.args.get("q") or "").strip()
    unnotified = request.args.get("unnotified") == "1"
    page, size, offset = page_args(100, 500)
    clauses: list[str] = []
    params: list = []
    if severity in SEVERITIES:
        clauses.append("lower(e.severity) = ?")
        params.append(severity)
    if event_type:
        clauses.append("e.event_type = ?")
        params.append(event_type)
    if q:
        like = f"%{q}%"
        clauses.append("(lower(e.title) LIKE lower(?) OR lower(COALESCE(e.detail, '')) LIKE lower(?) "
                       "OR lower(COALESCE(a.host, '')) LIKE lower(?))")
        params += [like, like, like]
    if unnotified:
        clauses.append("e.notified_at IS NULL")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    base_from = " FROM events e LEFT JOIN assets a ON a.id = e.asset_id LEFT JOIN programs p ON p.id = e.program_id " + where
    total = scalar(f"SELECT COUNT(*) {base_from}", params)
    items = rows(
        f"""
        SELECT e.*, a.host, p.name AS program_name, p.platform
        {base_from}
        ORDER BY e.id DESC LIMIT ? OFFSET ?
        """,
        params + [size, offset],
    )
    event_types = rows("SELECT DISTINCT event_type FROM events ORDER BY event_type")
    return render_template(
        "events.html", events=items, severity=severity, event_type=event_type, q=q,
        unnotified=unnotified, event_types=[r["event_type"] for r in event_types],
        severities=SEVERITIES, pagination=pagination(total, page, size),
    )


@app.route("/api/health")
def api_health():
    try:
        counts = {
            "ok": True,
            "programs": scalar("SELECT COUNT(*) FROM programs"),
            "active_programs": scalar("SELECT COUNT(*) FROM programs WHERE active = 1"),
            "assets": scalar("SELECT COUNT(*) FROM assets"),
            "live": scalar("SELECT COUNT(*) FROM assets WHERE status = 'live'"),
            "findings": scalar("SELECT COUNT(*) FROM findings"),
            "events": scalar("SELECT COUNT(*) FROM events"),
        }
        return app.response_class(json.dumps(counts), mimetype="application/json")
    except Exception as exc:  # noqa: BLE001
        return app.response_class(
            json.dumps({"ok": False, "error": str(exc)}), status=503, mimetype="application/json"
        )


@app.errorhandler(404)
def not_found(_exc):
    return render_template("error.html", code=404, message="Not found"), 404


@app.errorhandler(500)
def server_error(_exc):
    return render_template("error.html", code=500, message="Server error"), 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8080, debug=False)
