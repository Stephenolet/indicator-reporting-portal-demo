"""Indicator reporting portal: weekly entry, review and approval, and monthly to end-of-cycle summaries.

    python app.py --init-db           # create the database (add --demo to load fictional reports)
    python app.py                     # serve on http://127.0.0.1:8096

Weekly figures move from draft to submitted to approved. Only approved figures enter the
summaries. Nobody can approve their own submission, every status change is logged, and a
week that would take an indicator past its target by more than the allowed margin is refused.
End-of-cycle figures (unique people reached per sector) are entered once per site and are
capped by the end-of-cycle targets, because weekly contacts cannot simply be added up into
a count of people.
"""

import argparse
import json
import os
import sqlite3
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from flask import Flask, g, jsonify, request, send_from_directory

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("PORTAL_DB", ROOT / "instance" / "portal.db"))
PROJECT_START = date.fromisoformat(os.getenv("PROJECT_START", "2026-01-05"))
OVER_TARGET_LIMIT = float(os.getenv("OVER_TARGET_LIMIT", "1.2"))  # 1.2 allows up to 120% of target
GROUPS = ["w", "g", "m", "b"]

INDICATORS = {i["id"]: i for i in json.loads((ROOT / "config" / "indicators.json").read_text(encoding="utf-8"))}
TARGETS = json.loads((ROOT / "config" / "targets.json").read_text(encoding="utf-8"))
app = Flask(__name__, static_folder=None)

SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions (
  id TEXT PRIMARY KEY, site TEXT NOT NULL, week INTEGER NOT NULL, week_start TEXT NOT NULL,
  month TEXT NOT NULL, quarter TEXT NOT NULL, status TEXT NOT NULL, submitted_by TEXT NOT NULL,
  approved_by TEXT, note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (site, week)
);
CREATE TABLE IF NOT EXISTS submission_values (
  submission_id TEXT NOT NULL REFERENCES submissions(id), indicator TEXT NOT NULL,
  w INTEGER DEFAULT 0, g INTEGER DEFAULT 0, m INTEGER DEFAULT 0, b INTEGER DEFAULT 0, total INTEGER NOT NULL,
  PRIMARY KEY (submission_id, indicator)
);
CREATE TABLE IF NOT EXISTS end_cycle (
  site TEXT NOT NULL, sector TEXT NOT NULL, w INTEGER DEFAULT 0, g INTEGER DEFAULT 0, m INTEGER DEFAULT 0,
  b INTEGER DEFAULT 0, total INTEGER NOT NULL, entered_by TEXT NOT NULL, entered_at TEXT NOT NULL,
  PRIMARY KEY (site, sector)
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
  submission_id TEXT, detail TEXT
);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def week_info(week: int):
    start = PROJECT_START + timedelta(days=7 * (week - 1))
    months = (start.year - PROJECT_START.year) * 12 + start.month - PROJECT_START.month
    return start.isoformat(), f"{start.year}-{start.month:02d}", f"Q{months // 3 + 1}"


def target_total(site: str, ind: str) -> int:
    return sum(TARGETS["sites"][site]["indicators"].get(ind, {}).values())


def approved_total(conn, site: str, ind: str, exclude: str = "") -> int:
    row = conn.execute("""SELECT COALESCE(SUM(v.total), 0) FROM submission_values v JOIN submissions s ON s.id = v.submission_id
                          WHERE s.site = ? AND v.indicator = ? AND s.status IN ('submitted', 'approved') AND s.id != ?""",
                       (site, ind, exclude)).fetchone()
    return int(row[0])


def log(conn, actor, action, submission_id="", detail=""):
    conn.execute("INSERT INTO audit_log (at, actor, action, submission_id, detail) VALUES (?, ?, ?, ?, ?)",
                 (now(), actor, action, submission_id, detail))


def clean_values(ind_id: str, raw: dict):
    ind = INDICATORS[ind_id]
    out = {}
    keys = GROUPS if ind["type"] == "wgmb" else ["total"]
    for k in keys:
        value = raw.get(k, 0)
        if value in ("", None):
            value = 0
        if not str(value).isdigit():
            raise ValueError(f"{ind['code']}: '{value}' is not a whole number of zero or more")
        out[k] = int(value)
    out["total"] = sum(out[k] for k in GROUPS) if ind["type"] == "wgmb" else out["total"]
    return out


# ---------- API ----------

@app.route("/")
def index():
    return send_from_directory(ROOT / "static", "index.html")


@app.route("/api/config")
def config():
    return jsonify({"indicators": list(INDICATORS.values()), "sectors": TARGETS["sectors"],
                    "sites": {k: v["label"] for k, v in TARGETS["sites"].items()},
                    "project_start": PROJECT_START.isoformat(), "over_target_limit": OVER_TARGET_LIMIT})


@app.route("/api/targets/<site>")
def targets(site):
    if site not in TARGETS["sites"]:
        return jsonify({"error": "Unknown site"}), 404
    conn = db()
    rows = []
    for ind_id, t in TARGETS["sites"][site]["indicators"].items():
        tot = sum(t.values())
        done = approved_total(conn, site, ind_id)
        rows.append({"indicator": ind_id, "target": t, "target_total": tot, "reported_total": done,
                     "remaining": max(tot - done, 0)})
    return jsonify({"site": site, "indicators": rows, "end_cycle": TARGETS["sites"][site]["end_cycle"]})


@app.route("/api/submissions")
def list_submissions():
    rows = db().execute("SELECT * FROM submissions ORDER BY site, week").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/submissions/<sid>")
def get_submission(sid):
    conn = db()
    s = conn.execute("SELECT * FROM submissions WHERE id = ?", (sid,)).fetchone()
    if not s:
        return jsonify({"error": "Not found"}), 404
    values = [dict(v) for v in conn.execute("SELECT * FROM submission_values WHERE submission_id = ?", (sid,))]
    return jsonify({**dict(s), "values": values})


@app.route("/api/weekly", methods=["POST"])
def save_weekly():
    body = request.get_json(force=True, silent=True) or {}
    site, by = body.get("site"), (body.get("submitted_by") or "").strip()
    try:
        week = int(body.get("week"))
    except (TypeError, ValueError):
        return jsonify({"error": "Week must be a number"}), 400
    action = body.get("action", "draft")
    if site not in TARGETS["sites"] or week < 1 or not by or action not in {"draft", "submit"}:
        return jsonify({"error": "Site, a week of 1 or more, your name and an action (draft or submit) are required"}), 400
    conn = db()
    existing = conn.execute("SELECT * FROM submissions WHERE site = ? AND week = ?", (site, week)).fetchone()
    if existing and existing["status"] in ("submitted", "approved"):
        return jsonify({"error": f"Week {week} for this site is already {existing['status']}"}), 409
    try:
        values = {i: clean_values(i, v) for i, v in (body.get("values") or {}).items() if i in INDICATORS}
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    sid = existing["id"] if existing else uuid.uuid4().hex[:12]
    problems = []
    for ind_id, v in values.items():
        limit = target_total(site, ind_id) * OVER_TARGET_LIMIT
        after = approved_total(conn, site, ind_id, exclude=sid) + v["total"]
        if limit and after > limit:
            problems.append(f"{INDICATORS[ind_id]['code']}: {after} would pass {OVER_TARGET_LIMIT:.0%} of the target "
                            f"({target_total(site, ind_id)})")
        elif not limit and v["total"]:
            problems.append(f"{INDICATORS[ind_id]['code']}: this site has no target for the indicator")
    if problems and action == "submit":
        return jsonify({"error": "Not submitted", "problems": problems}), 422

    ws, month, quarter = week_info(week)
    status = "submitted" if action == "submit" else "draft"
    if existing:
        conn.execute("UPDATE submissions SET status = ?, submitted_by = ?, note = ?, updated_at = ? WHERE id = ?",
                     (status, by, body.get("note", ""), now(), sid))
        conn.execute("DELETE FROM submission_values WHERE submission_id = ?", (sid,))
    else:
        conn.execute("""INSERT INTO submissions (id, site, week, week_start, month, quarter, status, submitted_by, note,
                        created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     (sid, site, week, ws, month, quarter, status, by, body.get("note", ""), now(), now()))
    for ind_id, v in values.items():
        conn.execute("INSERT INTO submission_values VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (sid, ind_id, v.get("w", 0), v.get("g", 0), v.get("m", 0), v.get("b", 0), v["total"]))
    log(conn, by, f"saved as {status}", sid, f"{len(values)} indicators")
    conn.commit()
    return jsonify({"id": sid, "status": status, "warnings": problems})


@app.route("/api/review/<sid>", methods=["POST"])
def review(sid):
    body = request.get_json(force=True, silent=True) or {}
    by, decision = (body.get("reviewer") or "").strip(), body.get("decision")
    conn = db()
    s = conn.execute("SELECT * FROM submissions WHERE id = ?", (sid,)).fetchone()
    if not s:
        return jsonify({"error": "Not found"}), 404
    if not by or decision not in {"approve", "return"}:
        return jsonify({"error": "Reviewer name and a decision (approve or return) are required"}), 400
    if s["status"] != "submitted":
        return jsonify({"error": f"Only submitted reports can be reviewed; this one is {s['status']}"}), 409
    if by.lower() == s["submitted_by"].lower():
        return jsonify({"error": "A report cannot be approved or returned by the person who submitted it"}), 403
    if decision == "approve":
        conn.execute("UPDATE submissions SET status = 'approved', approved_by = ?, updated_at = ? WHERE id = ?", (by, now(), sid))
    else:
        if not body.get("comment"):
            return jsonify({"error": "Say why the report is being returned"}), 400
        conn.execute("UPDATE submissions SET status = 'draft', note = ?, updated_at = ? WHERE id = ?",
                     (f"Returned: {body['comment']}", now(), sid))
    log(conn, by, "approved" if decision == "approve" else "returned", sid, body.get("comment", ""))
    conn.commit()
    return jsonify({"id": sid, "status": "approved" if decision == "approve" else "draft"})


def summary(group_col: str, site: str = ""):
    sql = f"""SELECT s.{group_col} AS period, s.site, v.indicator, SUM(v.w) w, SUM(v.g) g, SUM(v.m) m, SUM(v.b) b,
              SUM(v.total) total FROM submission_values v JOIN submissions s ON s.id = v.submission_id
              WHERE s.status = 'approved' {"AND s.site = ?" if site else ""}
              GROUP BY s.{group_col}, s.site, v.indicator ORDER BY s.{group_col}, s.site, v.indicator"""
    return [dict(r) for r in db().execute(sql, (site,) if site else ())]


@app.route("/api/summary/<period>")
def summary_route(period):
    col = {"weekly": "week", "monthly": "month", "quarterly": "quarter"}.get(period)
    if not col:
        return jsonify({"error": "Use weekly, monthly or quarterly"}), 400
    return jsonify(summary(col, request.args.get("site", "")))


@app.route("/api/end-cycle", methods=["GET", "POST"])
def end_cycle():
    conn = db()
    if request.method == "GET":
        return jsonify([dict(r) for r in conn.execute("SELECT * FROM end_cycle ORDER BY site, sector")])
    body = request.get_json(force=True, silent=True) or {}
    site, sector, by = body.get("site"), body.get("sector"), (body.get("entered_by") or "").strip()
    if site not in TARGETS["sites"] or sector not in TARGETS["sectors"] or not by:
        return jsonify({"error": "Site, sector and your name are required"}), 400
    target = TARGETS["sites"][site]["end_cycle"].get(sector, {})
    vals = {}
    for k in target:
        v = str(body.get(k, 0) or 0)
        if not v.isdigit():
            return jsonify({"error": f"'{v}' is not a whole number"}), 400
        vals[k] = int(v)
        if vals[k] > target[k]:
            return jsonify({"error": f"{k}: {vals[k]} is above the end-of-cycle target of {target[k]}"}), 422
    total = vals.get("total", sum(vals.get(k, 0) for k in GROUPS))
    conn.execute("INSERT OR REPLACE INTO end_cycle VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (site, sector, vals.get("w", 0), vals.get("g", 0), vals.get("m", 0), vals.get("b", 0), total, by, now()))
    log(conn, by, "end-cycle figures saved", "", f"{site} {sector} total {total}")
    conn.commit()
    return jsonify({"site": site, "sector": sector, "total": total})


@app.route("/api/audit")
def audit():
    return jsonify([dict(r) for r in db().execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 200")])


@app.route("/api/export/<sid>.xml")
def export_xml(sid):
    """An XML preview of one approved report, laid out like a form submission for another system."""
    conn = db()
    s = conn.execute("SELECT * FROM submissions WHERE id = ? AND status = 'approved'", (sid,)).fetchone()
    if not s:
        return jsonify({"error": "Only approved reports can be exported"}), 404
    parts = [f'<data xmlns="http://example.org/indicator-report" version="1">',
             f"<site>{escape(s['site'])}</site><project_week>{s['week']}</project_week>",
             f"<week_start>{s['week_start']}</week_start><approved_by>{escape(s['approved_by'] or '')}</approved_by>"]
    for v in conn.execute("SELECT * FROM submission_values WHERE submission_id = ?", (sid,)):
        parts.append(f"<{v['indicator']}><w>{v['w']}</w><g>{v['g']}</g><m>{v['m']}</m><b>{v['b']}</b>"
                     f"<total>{v['total']}</total></{v['indicator']}>")
    parts.append("</data>")
    return app.response_class("".join(parts), mimetype="application/xml")


# ---------- set-up ----------

def init_db(demo: bool):
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with app.app_context():
        conn = db()
        conn.executescript(SCHEMA)
        conn.commit()
        if demo:
            load_demo()
    print(f"Database ready at {DB_PATH}")


def load_demo():
    """Fictional reports: six approved weeks per site, one submitted week waiting for review, one draft."""
    import random

    rng = random.Random(4)
    client = app.test_client()
    for site in TARGETS["sites"]:
        for week in range(1, 9):
            values = {}
            for ind_id, t in TARGETS["sites"][site]["indicators"].items():
                values[ind_id] = {k: (rng.randint(0, max(1, v // 14)) if v else 0) for k, v in t.items()}
            action = "draft" if week == 8 else "submit"
            r = client.post("/api/weekly", json={"site": site, "week": week, "submitted_by": f"Officer {site[-1].upper()}",
                                                 "action": action, "values": values})
            sid = r.get_json()["id"]
            if week <= 6:
                client.post(f"/api/review/{sid}", json={"reviewer": "Coordinator", "decision": "approve"})
    client.post("/api/end-cycle", json={"site": "site_a", "sector": "sh", "total": 140, "entered_by": "Coordinator"})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-db", action="store_true")
    ap.add_argument("--demo", action="store_true", help="with --init-db, load fictional reports")
    args = ap.parse_args()
    if args.init_db:
        init_db(args.demo)
    else:
        if not DB_PATH.exists():
            init_db(False)
        app.run(host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8096")))
