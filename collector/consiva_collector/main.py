"""Consiva collector for self-hosted Postgres (Breach Detection, plan Phase 0/1).

Runs next to the client database. Outbound HTTPS only: the client opens no inbound port.

  * every POLL_SECONDS: read new csvlog lines, turn pgaudit/connection lines into
    normalised events, send them with 1-minute aggregates (idempotent batch ids)
  * every 60 s: heartbeat with the audit status; answer any evidence requests
  * every 15 min: snapshot of catalog stats and column-layout hashes (no row data)

Configuration (environment):
  CONSIVA_URL        e.g. https://app.consiva.ai
  CONSIVA_ORG_ID     organisation id shown when the source was registered
  CONSIVA_SOURCE_ID  source id
  CONSIVA_TOKEN      collector token (shown once at registration)
  PG_LOG_DIR         directory of the Postgres csvlog files
  PG_DSN             optional read-only monitoring connection, for audit status and snapshots
  SERVICE_ACCOUNTS   optional comma list of DB users that are services, not people
  STATE_FILE         where read offsets are kept (default ./collector_state.json)
"""

from __future__ import annotations

import csv
import glob
import hashlib
import io
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import UTC, datetime

from consiva_collector import pgaudit

log = logging.getLogger("consiva_collector")

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "10"))
HEARTBEAT_SECONDS = 60
SNAPSHOT_SECONDS = 15 * 60
MAX_BATCH = 2_000
MAX_EVIDENCE_LINES = 5_000


class Config:
    def __init__(self) -> None:
        self.url = os.environ["CONSIVA_URL"].rstrip("/")
        self.org_id = os.environ["CONSIVA_ORG_ID"]
        self.source_id = os.environ["CONSIVA_SOURCE_ID"]
        self.token = os.environ["CONSIVA_TOKEN"]
        self.log_dir = os.environ["PG_LOG_DIR"]
        self.dsn = os.getenv("PG_DSN") or None
        self.services = frozenset(s.strip().lower() for s in os.getenv("SERVICE_ACCOUNTS", "").split(",") if s.strip())
        self.state_file = os.getenv("STATE_FILE", "collector_state.json")
        if not self.url.startswith("https://") and not os.getenv("ALLOW_INSECURE_HTTP"):
            raise SystemExit("CONSIVA_URL must be https:// (set ALLOW_INSECURE_HTTP=1 only for local testing)")


# ── HTTP ─────────────────────────────────────────────────────────────────────────

def call(cfg: Config, method: str, path: str, body: dict | None = None) -> dict | list:
    url = f"{cfg.url}/api/v1/breach-detection/collectors/{cfg.source_id}{path}"
    data = json.dumps(body, default=str).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", "X-Org-Id": cfg.org_id, "X-Collector-Token": cfg.token})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403, 404, 422):
                raise           # retrying will not help
            log.warning("HTTP %s from %s (attempt %d)", exc.code, path, attempt + 1)
        except (urllib.error.URLError, TimeoutError) as exc:
            log.warning("cannot reach Consiva (%s), attempt %d", exc, attempt + 1)
        time.sleep(min(60, 2 ** attempt))
    raise RuntimeError(f"giving up on {path} after 5 attempts")


# ── Log tailing ──────────────────────────────────────────────────────────────────

def load_state(cfg: Config) -> dict:
    try:
        with open(cfg.state_file, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"offsets": {}}


def save_state(cfg: Config, state: dict) -> None:
    tmp = cfg.state_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, cfg.state_file)


def read_new(cfg: Config, state: dict) -> list[dict]:
    """New complete lines from every csvlog file since the stored offset."""
    events: list[dict] = []
    for path in sorted(glob.glob(os.path.join(cfg.log_dir, "*.csv"))):
        offset = state["offsets"].get(path, 0)
        size = os.path.getsize(path)
        if size < offset:
            offset = 0                       # rotated / truncated
        if size == offset:
            continue
        with open(path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read(size - offset)
        cut = chunk.rfind(b"\n")
        if cut < 0:
            continue
        text = chunk[: cut + 1].decode("utf-8", errors="replace")
        events += pgaudit.parse_lines(text, f"{os.path.basename(path)}@{offset}", 0, cfg.services)
        state["offsets"][path] = offset + cut + 1
    return events


def minute_aggregates(events: list[dict]) -> list[dict]:
    agg: dict[tuple, dict] = defaultdict(lambda: {"events": 0, "rows": 0, "files": 0, "query_shapes": []})
    for ev in events:
        obj = (ev.get("object") or {}).get("ref")
        actor = (ev.get("actor") or {}).get("id")
        if not obj or not actor or ev["action"] in ("login", "login_failed"):
            continue
        minute = ev["occurred_at"][:16] + ":00+00:00"
        a = agg[(actor, obj, minute)]
        a["events"] += 1
        shape = ev.get("query_shape")
        if shape and shape not in a["query_shapes"] and len(a["query_shapes"]) < 50:
            a["query_shapes"].append(shape)
    return [{"actor_id": k[0], "object_ref": k[1], "minute": k[2], **v} for k, v in agg.items()]


def send(cfg: Config, events: list[dict]) -> None:
    for i in range(0, len(events), MAX_BATCH):
        part = events[i: i + MAX_BATCH]
        batch_id = hashlib.sha256("".join(e["event_id"] for e in part).encode()).hexdigest()[:32]
        result = call(cfg, "POST", "/events", {"batch_id": batch_id, "events": part,
                                               "aggregates": minute_aggregates(part)})
        if result.get("alerts"):
            log.warning("Consiva raised %d alert(s) from this batch", len(result["alerts"]))


# ── Database checks (optional PG_DSN) ────────────────────────────────────────────

def _connect(cfg: Config):
    import psycopg  # optional dependency, only when PG_DSN is set
    return psycopg.connect(cfg.dsn, autocommit=True, connect_timeout=10)


def audit_status(cfg: Config) -> tuple[str, str]:
    if not cfg.dsn:
        return "unknown", "PG_DSN not set; audit status not checked"
    try:
        with _connect(cfg) as conn:
            libs = conn.execute("show shared_preload_libraries").fetchone()[0] or ""
            if "pgaudit" not in libs:
                return "off", "pgaudit is not in shared_preload_libraries"
            setting = conn.execute("select current_setting('pgaudit.log', true)").fetchone()[0] or "none"
            if setting.strip().lower() in ("", "none"):
                return "off", "pgaudit is loaded but pgaudit.log = none"
            wanted = {"read", "write", "ddl", "role"}
            have = {p.strip().lower() for p in setting.split(",")}
            if "all" in have or wanted <= have:
                return "on", f"pgaudit.log = {setting}"
            return "partial", f"pgaudit.log = {setting}; missing {sorted(wanted - have)}"
    except Exception as exc:  # noqa: BLE001
        return "unknown", f"could not check: {type(exc).__name__}"


def snapshot(cfg: Config) -> dict | None:
    if not cfg.dsn:
        return None
    with _connect(cfg) as conn:
        stats = conn.execute(
            "select schemaname || '.' || relname, n_live_tup, pg_total_relation_size(relid) "
            "from pg_stat_user_tables").fetchall()
        cols = conn.execute(
            "select table_schema || '.' || table_name, string_agg(column_name || ':' || data_type, ',' "
            "order by ordinal_position) from information_schema.columns "
            "where table_schema not in ('pg_catalog','information_schema') group by 1").fetchall()
    layout = {t: hashlib.sha256((c or "").encode()).hexdigest()[:16] for t, c in cols}
    tables = {t: {"row_count": int(n or 0), "size_bytes": int(s or 0), "columns_hash": layout.get(t)}
              for t, n, s in stats}
    return {"taken_at": datetime.now(UTC).isoformat(), "tables": tables}


# ── Evidence pull ────────────────────────────────────────────────────────────────

def evidence_lines(cfg: Config, req: dict) -> list[str]:
    """Raw log lines for ONE user / object / window -- the only time raw text leaves."""
    start = datetime.fromisoformat(req["window_start"])
    end = datetime.fromisoformat(req["window_end"])
    user, obj = (req.get("actor_id") or "").lower(), (req.get("object_ref") or "").lower()
    out: list[str] = []
    for path in sorted(glob.glob(os.path.join(cfg.log_dir, "*.csv"))):
        with open(path, encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.reader(fh):
                if len(row) <= pgaudit.COL_MESSAGE:
                    continue
                when = pgaudit._when(row[pgaudit.COL_TIME])
                if not (start <= when <= end):
                    continue
                if user and (row[pgaudit.COL_USER] or "").lower() != user:
                    continue
                if obj and obj not in row[pgaudit.COL_MESSAGE].lower():
                    continue
                buf = io.StringIO()
                csv.writer(buf).writerow(row[: pgaudit.COL_MESSAGE + 1])
                out.append(buf.getvalue().strip())
                if len(out) >= MAX_EVIDENCE_LINES:
                    return out
    return out


def answer_evidence(cfg: Config, requests: list[dict]) -> None:
    for req in requests or []:
        try:
            body = {"lines": evidence_lines(cfg, req)}
        except Exception as exc:  # noqa: BLE001
            body = {"lines": [], "error": f"{type(exc).__name__}: {exc}"[:500]}
        call(cfg, "POST", f"/evidence-requests/{req['id']}", body)


# ── Main loop ────────────────────────────────────────────────────────────────────

def run_forever(cfg: Config) -> None:
    state = load_state(cfg)
    last_hb = last_snap = 0.0
    while True:
        try:
            events = read_new(cfg, state)
            if events:
                send(cfg, events)
            save_state(cfg, state)          # only after Consiva accepted the batch
            now = time.time()
            if now - last_hb >= HEARTBEAT_SECONDS:
                status, note = audit_status(cfg)
                hb = call(cfg, "POST", "/heartbeat", {"audit_status": status, "audit_note": note,
                                                     "collector_version": "0.1.0"})
                answer_evidence(cfg, hb.get("evidence_requests"))
                last_hb = now
            if cfg.dsn and now - last_snap >= SNAPSHOT_SECONDS:
                snap = snapshot(cfg)
                if snap:
                    call(cfg, "POST", "/snapshots", snap)
                last_snap = now
        except urllib.error.HTTPError as exc:
            log.error("Consiva refused the request: HTTP %s %s", exc.code, exc.read()[:300])
            if exc.code == 401:
                raise SystemExit("collector token rejected; rotate it in Consiva and restart")
        except Exception:  # noqa: BLE001 -- keep collecting; offsets are not advanced on failure
            log.exception("collector cycle failed; will retry")
            state = load_state(cfg)
        time.sleep(POLL_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    run_forever(Config())


if __name__ == "__main__":
    main()
