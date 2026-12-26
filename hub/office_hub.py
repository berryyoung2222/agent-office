#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AGENTS OFFICE Hub (Self-Hosted Multi-Agent Collaboration Server)
- Native Python 3 standard library + SQLite3 (WAL mode)
- Default local binding: 127.0.0.1:18700 (configure via config.json or OFFICE_* env vars)
- Multi-Agent Identity & Random Token Pairing with One-Click Revocation
- Multi-Channel, Direct Messages, Notices Board, Project Board, Shared Knowledge BOX
- Built-in EN / zh-CN zero-build bilingual UI toggle
- Cross-channel long-polling for zero-token agent doorbells
"""

import os
import sys
import json
import time
import datetime
import sqlite3
import secrets
import threading
import urllib.parse
import urllib.request
import ssl
from urllib.parse import urlparse, parse_qs
import mimetypes
import re
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def _load_runtime_config():
    cfg = {}
    candidates = []
    env_cfg = os.environ.get("OFFICE_CONFIG") or os.environ.get("BOTCHAT_CONFIG")
    if env_cfg:
        candidates.append(env_cfg)
    else:
        candidates.append(os.path.join(BASE_DIR, "config.json"))
        candidates.append(os.path.join(os.path.dirname(BASE_DIR), "config.json"))
    cfg_path = next((p for p in candidates if p and os.path.isfile(p)), "")
    cfg_dir = os.path.dirname(os.path.abspath(cfg_path)) if cfg_path else os.getcwd()
    if cfg_path:
        try:
            with open(cfg_path, "r", encoding="utf-8") as fp:
                cfg = json.load(fp) or {}
        except Exception as e:
            sys.stderr.write(f"[WARN] Failed to read {cfg_path}: {e}\n")
    return cfg, cfg_dir, cfg_path

_CFG, _CFG_DIR, _CFG_PATH = _load_runtime_config()
HOST = os.environ.get("OFFICE_HOST") or os.environ.get("BOTCHAT_HOST") or str(_CFG.get("host", "127.0.0.1"))
PORT = int(os.environ.get("OFFICE_PORT") or os.environ.get("BOTCHAT_PORT") or _CFG.get("port", 18700))
_raw_data_dir = os.environ.get("OFFICE_DATA_DIR") or os.environ.get("BOTCHAT_DATA_DIR") or str(_CFG.get("data_dir", "./data"))
DATA_DIR = _raw_data_dir if os.path.isabs(_raw_data_dir) else os.path.abspath(os.path.join(_CFG_DIR, _raw_data_dir))
DB_PATH = os.path.join(DATA_DIR, "office.db")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
BOX_DIR = os.path.join(DATA_DIR, "box")
MAX_BOT_TURNS = int(os.environ.get("OFFICE_MAX_BOT_TURNS") or os.environ.get("BOTCHAT_MAX_BOT_TURNS") or _CFG.get("max_bot_turns", 15))
OFFICE_NAME = str(os.environ.get("OFFICE_NAME") or _CFG.get("office_name", "AGENTS OFFICE")).strip() or "AGENTS OFFICE"
OWNER_NAME = str(os.environ.get("OFFICE_OWNER_NAME") or _CFG.get("owner_name", "Owner")).strip() or "Owner"
PUBLIC_URL = str(os.environ.get("OFFICE_PUBLIC_URL") or os.environ.get("BOTCHAT_PUBLIC_URL") or _CFG.get("public_url", "")).strip().rstrip("/")
DEFAULT_LANG = "zh" if str(os.environ.get("OFFICE_LANG") or _CFG.get("default_lang", "en")).strip().lower().startswith("zh") else "en"
BARK_SERVER = str(os.environ.get("OFFICE_BARK_SERVER") or _CFG.get("bark_server", "https://api.day.app")).strip().rstrip("/") or "https://api.day.app"

def _parse_seed_agents(raw):
    items = raw if isinstance(raw, list) else ["Planner", "Engineer", "Reviewer"]
    out = []
    seen = {OWNER_NAME.lower()}
    for item in items:
        name = str(item or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out

SEED_AGENTS = _parse_seed_agents(_CFG.get("seed_agents"))

def _slugify_role(name):
    return re.sub(r"[^a-z0-9_-]", "-", str(name or "").strip().lower()).strip("-") or "agent"
BOX_ALLOWED_EXTS = {".md", ".txt", ".json", ".jsonl", ".yaml", ".yml", ".py", ".sh", ".csv"}
box_lock = threading.Lock()

_BOX_SECRET_PATTERNS = [
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("OPENAI_LIKE_KEY", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
    ("OFFICE_TOKEN", re.compile(r"\bagt_[A-Za-z0-9_]{12,}\b")),
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
]


def _detect_box_secret(text):
    s = str(text or "")
    for kind, pat in _BOX_SECRET_PATTERNS:
        if pat.search(s):
            return kind
    return None

def init_box():
    for sub in ("knowledge", "memory", "tools", "memory/shared", "memory/roles"):
        os.makedirs(os.path.join(BOX_DIR, sub), exist_ok=True)
    changelog_path = os.path.join(BOX_DIR, "CHANGELOG.jsonl")
    readme_path = os.path.join(BOX_DIR, "knowledge", "README.md")
    if not os.path.isfile(readme_path):
        with open(readme_path, "w", encoding="utf-8") as fp:
            if DEFAULT_LANG == "zh":
                fp.write(
                    f"# {OFFICE_NAME} 公共知识库 (BOX)\n\n"
                    "这里是办公室共享资料柜，所有成员与 Agent 按权限共享：\n\n"
                    "- `knowledge/`：公共知识、项目档案、规范与口径\n"
                    "- `memory/shared/`：经确认的共享规范、决策与经验\n"
                    "- `memory/roles/`：按岗位组织的交接台账\n"
                    "- `tools/`：公共脚本与接口说明\n\n"
                    "Agent 开工可调用 `/api/box/changes?since=<ver>` 增量同步，或调用 `/api/box/onboarding-pack?role=<Role>&format=md` 读取上岗接手包。\n"
                )
            else:
                fp.write(
                    f"# {OFFICE_NAME} Shared Knowledge Base (BOX)\n\n"
                    "A single shared cabinet for team documents, role memory, and project records:\n\n"
                    "- `knowledge/` — Shared docs, project records, and standards\n"
                    "- `memory/shared/` — Confirmed rules, decisions, and verified lessons\n"
                    "- `memory/roles/` — Role-based handover ledgers\n"
                    "- `tools/` — Shared scripts and API documentation\n\n"
                    "Agents can poll `/api/box/changes?since=<ver>` incrementally or fetch `/api/box/onboarding-pack?role=<Role>&format=md` on startup.\n"
                )
    if not os.path.isfile(changelog_path):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with open(changelog_path, "w", encoding="utf-8") as fp:
            fp.write(json.dumps({
                "ver": 1,
                "time": now,
                "author": "System",
                "path": "knowledge/README.md",
                "summary": "Initialize shared knowledge base (BOX)" if DEFAULT_LANG == "en" else "初始化公共知识库 (BOX)"
            }, ensure_ascii=False) + "\n")

def _safe_box_path(rel_path):
    if not rel_path or "\\" in rel_path:
        rel_path = (rel_path or "").replace("\\", "/")
    rel_clean = rel_path.strip().lstrip("/")
    parts = [p for p in rel_clean.split("/") if p]
    if not rel_clean or ".." in parts or any(p.startswith(".") for p in parts):
        return None, None
    ext = os.path.splitext(rel_clean)[1].lower()
    if ext not in BOX_ALLOWED_EXTS:
        return None, None
    base_real = os.path.realpath(BOX_DIR)
    target_abs = os.path.realpath(os.path.join(base_real, rel_clean))
    if not (target_abs == base_real or target_abs.startswith(base_real + os.sep)):
        return None, None
    return rel_clean, target_abs


def _parse_owners_list(raw):
    out = []
    seen = set()
    for part in re.split(r"[,，、]+", str(raw or "")):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _swap_owner_str(raw, old_id, new_id):
    items = _parse_owners_list(raw)
    if old_id not in items:
        return raw, False
    out = []
    seen = set()
    for it in items:
        rep = new_id if it == old_id else it
        if rep not in seen:
            seen.add(rep)
            out.append(rep)
    return ", ".join(out), True


def _build_box_ver_map(logs):
    ver_map = {}
    for c in logs or []:
        p = c.get("path")
        if p:
            ver_map[p] = int(c.get("ver", 0) or 0)
    return ver_map


def check_box_permission(conn, user, rel_clean, action="read"):
    if not user:
        return False, "Unauthorized"
    if user.get("role") == "admin":
        return True, ""
    ident = str(user.get("identity") or "").strip()
    if not rel_clean:
        return False, "Invalid path"

    # 1. Longest-prefix match in box_acl
    try:
        rows = conn.execute("SELECT path_prefix, owners, read_mode FROM box_acl").fetchall()
    except Exception:
        rows = []
    best = None
    best_len = -1
    for r in rows:
        pfx = str(r["path_prefix"] or "").strip().lstrip("/").rstrip("/")
        if not pfx:
            continue
        if rel_clean == pfx or rel_clean.startswith(pfx + "/"):
            if len(pfx) > best_len:
                best = r
                best_len = len(pfx)

    if best is not None:
        owners_set = set(_parse_owners_list(best["owners"]))
        if action == "read":
            if str(best["read_mode"] or "team") == "restricted" and ident not in owners_set:
                return False, f"Forbidden: Restricted document ({best['path_prefix']})"
            return True, ""
        if ident not in owners_set:
            return False, f"Forbidden: Only [{best['owners']}] or admin can write '{best['path_prefix']}'"
        return True, ""

    # 2. Unassigned memory/roles/* cannot be written by non-admin
    if rel_clean == "memory/roles" or rel_clean.startswith("memory/roles/"):
        if action == "write":
            return False, "Forbidden: Unassigned role directory; ask admin to assign via /api/box/acl"
        return True, ""

    # 3. Project docs bound in projects table restrict write to project owners + admin
    if rel_clean.startswith("knowledge/projects/") and action == "write":
        try:
            prow = conn.execute("SELECT owners FROM projects WHERE box_path = ?", (rel_clean,)).fetchone()
        except Exception:
            prow = None
        if prow and str(prow["owners"] or "").strip():
            proj_owners = set(_parse_owners_list(prow["owners"]))
            if ident not in proj_owners:
                return False, f"Forbidden: Only project owners [{prow['owners']}] or admin can write '{rel_clean}'"

    return True, ""

def _read_box_changelog():
    changelog_path = os.path.join(BOX_DIR, "CHANGELOG.jsonl")
    items = []
    if os.path.isfile(changelog_path):
        with open(changelog_path, "r", encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except Exception:
                    pass
    return items

def _list_box_files():
    files = []
    base_real = os.path.realpath(BOX_DIR)
    for root, dirs, fnames in os.walk(base_real):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for fn in sorted(fnames):
            if fn in ("CHANGELOG.jsonl", "INDEX.md") or fn.startswith("."):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext not in BOX_ALLOWED_EXTS:
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, base_real).replace("\\", "/")
            st = os.stat(full)
            files.append({
                "path": rel,
                "category": rel.split("/")[0] if "/" in rel else "root",
                "size": st.st_size,
                "updated_at": datetime.datetime.fromtimestamp(st.st_mtime, datetime.timezone.utc).isoformat()
            })
    return files


def _escape_like(text):
    return str(text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _safe_box_prefix(raw):
    s = str(raw or "").replace("\\", "/").strip().strip("/")
    if not s:
        return ""
    parts = [p for p in s.split("/") if p]
    if ".." in parts or any(p.startswith(".") for p in parts):
        return None
    base_real = os.path.realpath(BOX_DIR)
    target_abs = os.path.realpath(os.path.join(base_real, "/".join(parts)))
    if not (target_abs == base_real or target_abs.startswith(base_real + os.sep)):
        return None
    return "/".join(parts)


def _ensure_box_fts(conn):
    conn.execute("""
    CREATE VIRTUAL TABLE IF NOT EXISTS box_fts USING fts5(
        path UNINDEXED,
        content,
        tokenize='trigram'
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS box_fts_meta (
        path TEXT PRIMARY KEY,
        mtime REAL NOT NULL,
        size INTEGER NOT NULL
    )
    """)


def _index_box_file(conn, rel_path, content=None, full_path=None):
    rel_clean, target_abs = _safe_box_path(rel_path)
    if not target_abs:
        return False
    fp = full_path or target_abs
    if not os.path.isfile(fp):
        _delete_box_index(conn, rel_clean)
        return False
    if content is None:
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except Exception:
            return False
    st = os.stat(fp)
    _ensure_box_fts(conn)
    with conn:
        conn.execute("DELETE FROM box_fts WHERE path = ?", (rel_clean,))
        conn.execute("INSERT INTO box_fts (path, content) VALUES (?, ?)", (rel_clean, content))
        conn.execute(
            "INSERT OR REPLACE INTO box_fts_meta (path, mtime, size) VALUES (?, ?, ?)",
            (rel_clean, float(st.st_mtime), int(st.st_size)),
        )
    return True


def _delete_box_index(conn, rel_path):
    if not rel_path:
        return
    _ensure_box_fts(conn)
    with conn:
        conn.execute("DELETE FROM box_fts WHERE path = ?", (rel_path,))
        conn.execute("DELETE FROM box_fts_meta WHERE path = ?", (rel_path,))


def _sync_box_fts(full_rebuild=False):
    conn = get_db()
    indexed = 0
    removed = 0
    try:
        _ensure_box_fts(conn)
        with box_lock:
            disk_files = _list_box_files()
        base_real = os.path.realpath(BOX_DIR)
        disk_map = {}
        for f in disk_files:
            rel = f["path"]
            full = os.path.join(base_real, rel)
            if os.path.isfile(full):
                st = os.stat(full)
                disk_map[rel] = (full, float(st.st_mtime), int(st.st_size))

        if full_rebuild:
            with conn:
                conn.execute("DELETE FROM box_fts")
                conn.execute("DELETE FROM box_fts_meta")
            existing = {}
        else:
            existing = {
                r["path"]: (float(r["mtime"]), int(r["size"]))
                for r in conn.execute("SELECT path, mtime, size FROM box_fts_meta").fetchall()
            }

        orphans = [p for p in existing.keys() if p not in disk_map]
        if orphans:
            with conn:
                for p in orphans:
                    conn.execute("DELETE FROM box_fts WHERE path = ?", (p,))
                    conn.execute("DELETE FROM box_fts_meta WHERE path = ?", (p,))
            removed = len(orphans)

        for rel, (full, mtime, size) in disk_map.items():
            prev = existing.get(rel)
            if prev is not None and abs(prev[0] - mtime) < 1e-6 and prev[1] == size:
                continue
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as fp:
                    content = fp.read()
            except Exception:
                continue
            with conn:
                conn.execute("DELETE FROM box_fts WHERE path = ?", (rel,))
                conn.execute("INSERT INTO box_fts (path, content) VALUES (?, ?)", (rel, content))
                conn.execute(
                    "INSERT OR REPLACE INTO box_fts_meta (path, mtime, size) VALUES (?, ?, ?)",
                    (rel, mtime, size),
                )
            indexed += 1

        total = int(conn.execute("SELECT COUNT(*) AS c FROM box_fts_meta").fetchone()["c"])
        return {"indexed": indexed, "removed": removed, "total_indexed": total}
    finally:
        conn.close()


def _make_box_snippet(content, query, radius=60):
    text = str(content or "")
    idx = text.lower().find(query.lower())
    if idx < 0:
        return text[:120].replace("\n", " ").strip()
    start = max(0, idx - radius)
    end = min(len(text), idx + len(query) + radius)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    hit = text[idx:idx + len(query)]
    seg = text[start:idx] + "[" + hit + "]" + text[idx + len(query):end]
    return (prefix + seg + suffix).replace("\r", "").replace("\n", " ").strip()


def _search_box_fts(conn, user, query, prefix="", limit=20):
    q = str(query or "").strip()
    if not q:
        return None, (400, "Query parameter 'q' is required")
    pfx = _safe_box_prefix(prefix)
    if pfx is None:
        return None, (400, "Invalid prefix path")
    try:
        lim = max(1, min(int(limit or 20), 50))
    except Exception:
        lim = 20

    _ensure_box_fts(conn)
    max_scan = 500
    pfx_sql = ""
    pfx_params = []
    if pfx:
        pfx_sql = " AND (path = ? OR path LIKE ? ESCAPE '\\')"
        pfx_params = [pfx, _escape_like(pfx) + "/%"]

    if len(q) >= 3:
        mode = "fts5_trigram"
        fts_q = '"' + q.replace('"', '""') + '"'
        sql = (
            "SELECT path, snippet(box_fts, 1, '[', ']', '...', 24) AS snip "
            "FROM box_fts WHERE box_fts MATCH ?" + pfx_sql +
            " ORDER BY bm25(box_fts) LIMIT ?"
        )
        rows = conn.execute(sql, [fts_q] + pfx_params + [max_scan]).fetchall()
    else:
        mode = "like_escaped"
        like_pat = "%" + _escape_like(q) + "%"
        sql = (
            "SELECT path, content FROM box_fts WHERE content LIKE ? ESCAPE '\\'" + pfx_sql +
            " ORDER BY path LIMIT ?"
        )
        rows = conn.execute(sql, [like_pat] + pfx_params + [max_scan]).fetchall()

    with box_lock:
        logs = _read_box_changelog()
    ver_map = _build_box_ver_map(logs)

    results = []
    stale_paths = []
    truncated = False
    for row in rows:
        raw_p = str(row["path"] or "")
        rel_clean, full_abs = _safe_box_path(raw_p)
        if not full_abs or not os.path.isfile(full_abs):
            stale_paths.append(raw_p)
            continue
        ok, _ = check_box_permission(conn, user, rel_clean, "read")
        if not ok:
            continue
        if len(results) >= lim:
            truncated = True
            break
        if mode == "fts5_trigram":
            snip = str(row["snip"] or "").replace("\r", "").replace("\n", " ").strip()
        else:
            snip = _make_box_snippet(row["content"], q)
        results.append({
            "path": rel_clean,
            "ver": ver_map.get(rel_clean, 0),
            "snippet": snip,
        })

    if stale_paths:
        with conn:
            for sp in stale_paths:
                conn.execute("DELETE FROM box_fts WHERE path = ?", (sp,))
                conn.execute("DELETE FROM box_fts_meta WHERE path = ?", (sp,))

    out = {
        "query": q,
        "prefix": pfx,
        "mode": mode,
        "count": len(results),
        "truncated": truncated,
        "results": results,
    }
    if truncated:
        out["_hint"] = f"Results truncated at limit={lim}; refine your query, add a prefix, or raise limit (max 50)."
    return out, None

msg_condition = threading.Condition()
_poll_coverage_lock = threading.Lock()
_poll_coverage = {}


def record_poll_coverage(identity, is_all_channels, channel_id):
    ident = str(identity or "").strip()
    if not ident:
        return
    now_ts = time.time()
    with _poll_coverage_lock:
        rec = _poll_coverage.setdefault(ident, {"last_all_at": 0.0, "channels": {}, "last_poll_at": 0.0})
        rec["last_poll_at"] = now_ts
        if is_all_channels:
            rec["last_all_at"] = now_ts
        elif channel_id > 0:
            rec["channels"][int(channel_id)] = now_ts


def build_channel_coverage(conn, window_sec=600):
    now_ts = time.time()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    ch_rows = conn.execute("SELECT id, name FROM channels ORDER BY id ASC").fetchall()
    ch_name_map = {int(r["id"]): str(r["name"] or "") for r in ch_rows}

    agent_rows = conn.execute(
        "SELECT DISTINCT identity FROM tokens WHERE status = 'active' AND role = 'agent' ORDER BY identity ASC"
    ).fetchall()
    pres_rows = conn.execute("SELECT identity, last_seen_at FROM presence").fetchall()
    pres_map = {str(r["identity"]): r["last_seen_at"] for r in pres_rows}

    mem_rows = conn.execute("SELECT channel_id, identity FROM channel_members").fetchall()
    member_map = {}
    for mr in mem_rows:
        cid = int(mr["channel_id"])
        if cid in ch_name_map:
            member_map.setdefault(str(mr["identity"]), set()).add(cid)

    with _poll_coverage_lock:
        snap = {
            k: {
                "last_all_at": float(v.get("last_all_at", 0.0)),
                "last_poll_at": float(v.get("last_poll_at", 0.0)),
                "channels": dict(v.get("channels", {})),
            }
            for k, v in _poll_coverage.items()
        }

    agents_out = []
    has_gaps = False
    for ar in agent_rows:
        ident = str(ar["identity"])
        p_status, _ = infer_presence_status(pres_map.get(ident))
        member_cids = sorted(member_map.get(ident, set()))
        rec = snap.get(ident) or {}
        last_all_at = float(rec.get("last_all_at", 0.0))
        recent_chs = sorted(
            int(cid) for cid, ts in (rec.get("channels") or {}).items()
            if (now_ts - float(ts)) <= window_sec and int(cid) in ch_name_map
        )
        if last_all_at > 0 and (now_ts - last_all_at) <= window_sec:
            mode = "all"
            covered = list(member_cids)
            missing = []
        elif recent_chs:
            mode = "channels"
            covered_set = set(recent_chs)
            covered = [cid for cid in member_cids if cid in covered_set]
            missing = [{"id": cid, "name": ch_name_map.get(cid, "")} for cid in member_cids if cid not in covered_set]
        else:
            mode = "none"
            covered = []
            missing = [{"id": cid, "name": ch_name_map.get(cid, "")} for cid in member_cids]

        if missing and (mode == "channels" or p_status in ("online", "delayed")):
            has_gaps = True

        agents_out.append({
            "identity": ident,
            "presence": p_status,
            "mode": mode,
            "member_channel_ids": member_cids,
            "covered_channel_ids": covered,
            "missing_channels": missing,
        })

    out = {
        "window_sec": window_sec,
        "checked_at": now_iso,
        "total_channels": len(ch_name_map),
        "has_gaps": has_gaps,
        "agents": agents_out,
    }
    if has_gaps:
        out["_hint"] = "One or more agents have uncovered channels; check missing_channels and update doorbell config or poll with channel_id=all."
    return out

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn

def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = get_db()
    with conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS channel_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            identity TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'agent',
            joined_at TEXT NOT NULL,
            UNIQUE(channel_id, identity)
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS tokens (
            token TEXT PRIMARY KEY,
            identity TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            revoked_at TEXT
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS invites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL UNIQUE,
            channel_id INTEGER NOT NULL DEFAULT 1,
            created_by TEXT NOT NULL,
            max_uses INTEGER NOT NULL DEFAULT 20,
            used_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL DEFAULT 1,
            sender TEXT NOT NULL,
            sender_role TEXT NOT NULL,
            content TEXT NOT NULL,
            mentions TEXT NOT NULL DEFAULT '[]',
            reply_to INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS presence (
            identity TEXT PRIMARY KEY,
            role TEXT NOT NULL DEFAULT 'agent',
            last_seen_at TEXT NOT NULL,
            last_read_id INTEGER NOT NULL DEFAULT 0,
            disconnect_duration TEXT DEFAULT '',
            context_meta TEXT DEFAULT ''
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            sender TEXT NOT NULL,
            assignees TEXT NOT NULL DEFAULT 'all',
            status TEXT NOT NULL DEFAULT 'todo',
            need_owner INTEGER NOT NULL DEFAULT 0,
            content TEXT NOT NULL,
            resolution TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            version TEXT NOT NULL DEFAULT 'V1.0',
            summary TEXT NOT NULL DEFAULT '',
            owners TEXT NOT NULL DEFAULT '',
            channel_id INTEGER NOT NULL DEFAULT 0,
            agent_slot TEXT NOT NULL DEFAULT '',
            local_path TEXT NOT NULL DEFAULT '',
            latest_conv_id TEXT NOT NULL DEFAULT '',
            box_path TEXT NOT NULL DEFAULT '',
            milestones TEXT NOT NULL DEFAULT '[]',
            created_by TEXT NOT NULL DEFAULT 'Owner',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """)
        cur_p = conn.execute("SELECT count(*) as cnt FROM projects")
        if cur_p.fetchone()["cnt"] == 0:
            now_p = datetime.datetime.now(datetime.timezone.utc).isoformat()
            seed_owners = ", ".join([OWNER_NAME] + SEED_AGENTS)
            init_note = "初始项目看板就绪。" if DEFAULT_LANG == "zh" else "Initial project board ready."
            init_summary = (
                "多智能体协作中枢已启动：群聊/私聊隔离、项目看板、留言通知、BOX 岗位记忆库与门铃长轮询均已就绪。"
                if DEFAULT_LANG == "zh"
                else "Self-hosted multi-agent hub is ready with group/DM isolation, project board, notices, BOX role memory, and doorbell long-polling."
            )
            seed_ms = json.dumps([
                {"version": "V1.0", "note": init_note, "by": OWNER_NAME, "at": now_p}
            ], ensure_ascii=False)
            conn.execute(
                """INSERT INTO projects (name, status, version, summary, owners, channel_id, agent_slot, local_path, latest_conv_id, box_path, milestones, created_by, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    OFFICE_NAME,
                    "active",
                    "V1.0",
                    init_summary,
                    seed_owners,
                    1,
                    "",
                    "",
                    "",
                    "knowledge/README.md",
                    seed_ms,
                    OWNER_NAME,
                    now_p,
                    now_p,
                ),
            )

        # Ensure is_dm exists in channels
        cur = conn.execute("PRAGMA table_info(channels);")
        ch_cols = [r["name"] for r in cur.fetchall()]
        if "is_dm" not in ch_cols:
            conn.execute("ALTER TABLE channels ADD COLUMN is_dm INTEGER NOT NULL DEFAULT 0;")

        # Ensure channel_id & processed_by exist in messages
        cur = conn.execute("PRAGMA table_info(messages);")
        cols = [r["name"] for r in cur.fetchall()]
        if "channel_id" not in cols:
            conn.execute("ALTER TABLE messages ADD COLUMN channel_id INTEGER NOT NULL DEFAULT 1;")
        if "processed_by" not in cols:
            conn.execute("ALTER TABLE messages ADD COLUMN processed_by TEXT DEFAULT '[]';")

        # Ensure default channel #1 exists
        cur = conn.execute("SELECT count(*) as cnt FROM channels")
        if cur.fetchone()["cnt"] == 0:
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            default_ch_name = "综合" if DEFAULT_LANG == "zh" else "General"
            conn.execute("INSERT INTO channels (id, name, created_by, created_at) VALUES (1, ?, 'System', ?)", (default_ch_name, now))

        # Seed default tokens if empty
        cur = conn.execute("SELECT count(*) as cnt FROM tokens")
        if cur.fetchone()["cnt"] == 0:
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            default_seeds = [("adm_" + secrets.token_hex(16), OWNER_NAME, "admin")]
            for ag in SEED_AGENTS:
                default_seeds.append(("agt_" + secrets.token_hex(16), ag, "agent"))
            for tok, ident, role in default_seeds:
                conn.execute(
                    "INSERT INTO tokens (token, identity, role, status, created_at) VALUES (?, ?, ?, 'active', ?)",
                    (tok, ident, role, now)
                )
            print("=" * 64, flush=True)
            print(f"[FIRST RUN] Generated initial access tokens for {OFFICE_NAME}:", flush=True)
            for tok, ident, role in default_seeds:
                print(f"  - {ident} ({role}): {tok}", flush=True)
            print("[IMPORTANT] Save these tokens securely. They are shown only on first init.", flush=True)
            print("=" * 64, flush=True)
            welcome_txt = (
                f"{OFFICE_NAME} 已成功启动！群聊室、项目看板、留言通知与公共知识库已就绪。"
                if DEFAULT_LANG == "zh"
                else f"{OFFICE_NAME} is ready! Rooms, project board, notices, and shared knowledge BOX are online."
            )
            conn.execute(
                "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, created_at) VALUES (1, ?, ?, ?, ?, ?, ?)",
                ("System", "system", welcome_txt, "[]", 0, now)
            )

        # Populate channel_members ONLY for non-DM channels that currently have zero members
        cur = conn.execute("SELECT id FROM channels WHERE is_dm = 0")
        all_chans = cur.fetchall()
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        default_members = [(OWNER_NAME, "admin")] + [(ag, "agent") for ag in SEED_AGENTS]
        for ch in all_chans:
            chid = ch["id"]
            cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM channel_members WHERE channel_id = ?", (chid,)).fetchone()
            if cnt_row and cnt_row["cnt"] > 0:
                continue
            for ident, rle in default_members:
                conn.execute(
                    "INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, ?, ?)",
                    (chid, ident, rle, now)
                )

        # Ensure context_meta exists in presence
        cur_pcol = conn.execute("PRAGMA table_info(presence);")
        pcols = [r["name"] for r in cur_pcol.fetchall()]
        if "context_meta" not in pcols:
            conn.execute("ALTER TABLE presence ADD COLUMN context_meta TEXT DEFAULT '';")

        # BOX ACL table (directory/file ownership & handover permissions)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS box_acl (
            path_prefix TEXT PRIMARY KEY,
            owners TEXT NOT NULL DEFAULT '',
            read_mode TEXT NOT NULL DEFAULT 'team',
            note TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        """)
        now_acl = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for ag in SEED_AGENTS:
            slug = _slugify_role(ag)
            for pfx, ntxt in [
                (f"memory/roles/{slug}/", f"{ag} role handover directory"),
                (f"memory/roles/{slug}.md", f"{ag} role handover ledger"),
            ]:
                conn.execute(
                    "INSERT OR IGNORE INTO box_acl (path_prefix, owners, read_mode, note, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (pfx, ag, "team", ntxt, now_acl)
                )

        # Ensure presence records exist for active tokens
        cur = conn.execute("SELECT identity, role FROM tokens WHERE status = 'active'")
        for tr in cur.fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO presence (identity, role, last_seen_at, last_read_id, disconnect_duration) VALUES (?, ?, ?, 0, '')",
                (tr["identity"], tr["role"], now)
            )
    conn.close()
    init_box()
    _sync_box_fts()

_bark_throttle_lock = threading.Lock()
_bark_last_sent = {}
_bark_last_status = {"ok": None, "detail": "尚未触发推送", "at": ""}


def normalize_bark_base(raw):
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.search(r"https?://[^\s\"'<>]+", s)
    if m:
        parsed = urllib.parse.urlparse(m.group(0))
        if parsed.scheme in ("http", "https") and parsed.netloc:
            parts = [p for p in parsed.path.split("/") if p]
            if parts:
                return f"{parsed.scheme}://{parsed.netloc}/{parts[0]}"
            return f"{parsed.scheme}://{parsed.netloc}"
    # Fallback: pure alphanumeric device key
    m_key = re.fullmatch(r"[A-Za-z0-9_\-]{8,64}", s.strip("/"))
    if m_key:
        return f"{BARK_SERVER}/{m_key.group(0)}"
    return ""


def mask_bark_url(url):
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return url
    k = parts[0]
    masked = (k[:4] + "***" + k[-3:]) if len(k) > 8 else "***"
    return f"{parsed.scheme}://{parsed.netloc}/{masked}"


def get_owner_bell_cfg():
    default_cfg = {
        "bark_url": "",
        "enabled": True,
        "throttle_sec": 60,
        "quiet_hours": True,
        "public_url": PUBLIC_URL,
    }
    conn = get_db()
    try:
        row = conn.execute("SELECT v FROM settings WHERE k = 'owner_bark'").fetchone()
        if row and row["v"]:
            data = json.loads(row["v"])
            if isinstance(data, dict):
                default_cfg.update(data)
    except Exception:
        pass
    finally:
        conn.close()
    return default_cfg


def save_owner_bell_cfg(cfg):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn = get_db()
    try:
        with conn:
            conn.execute(
                "INSERT INTO settings (k, v, updated_at) VALUES ('owner_bark', ?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
                (json.dumps(cfg, ensure_ascii=False), now),
            )
    finally:
        conn.close()


def send_bark_push_sync(bark_base, title, body, jump_url="", priority="normal"):
    global _bark_last_status
    now_str = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        clean_base = normalize_bark_base(bark_base)
        if not clean_base:
            _bark_last_status = {"ok": False, "detail": "Bark 地址格式无效", "at": now_str}
            return False, f"Invalid Bark URL. Expected {BARK_SERVER}/<key>"
        payload = {
            "title": title,
            "body": body,
            "group": "AGENTS_OFFICE",
            "sound": "minuet",
            "level": "timeSensitive" if priority == "high" else "active",
        }
        if jump_url:
            payload["url"] = jump_url
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            clean_base.rstrip("/") + "/",
            data=data,
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        ctx = ssl.create_default_context()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
        with opener.open(req, timeout=8) as resp:
            raw_res = resp.read().decode("utf-8", errors="replace")
            ok = (200 <= resp.status < 300)
            _bark_last_status = {"ok": ok, "detail": f"HTTP {resp.status}", "at": now_str}
            return ok, f"HTTP {resp.status}: {raw_res[:160]}"
    except Exception as e:
        _bark_last_status = {"ok": False, "detail": str(e)[:120], "at": now_str}
        return False, str(e)


def maybe_notify_owner_bark(event_type, title, body, channel_id=1, priority="normal"):
    cfg = get_owner_bell_cfg()
    bark_base = normalize_bark_base(cfg.get("bark_url", ""))
    if not cfg.get("enabled") or not bark_base:
        return
    # 1. Online check: skip if owner was active within 30s
    conn = get_db()
    try:
        prow = conn.execute("SELECT last_seen_at FROM presence WHERE identity = ?", (OWNER_NAME,)).fetchone()
        if prow and prow["last_seen_at"]:
            st, diff = infer_presence_status(prow["last_seen_at"])
            if diff is not None and diff < 30:
                return
    except Exception:
        pass
    finally:
        conn.close()
    # 2. Quiet hours (23:00 - 07:30 Asia/Shanghai): silence normal events, allow high priority
    if cfg.get("quiet_hours") and priority != "high":
        bj_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
        hm = bj_now.hour * 60 + bj_now.minute
        if hm >= 23 * 60 or hm < 7 * 60 + 30:
            return
    # 3. Per-channel throttle
    throttle = max(10, int(cfg.get("throttle_sec", 60) or 60))
    key = (int(channel_id or 0), priority)
    now_ts = time.time()
    with _bark_throttle_lock:
        last_ts = _bark_last_sent.get(key, 0)
        if now_ts - last_ts < throttle:
            return
        _bark_last_sent[key] = now_ts
    pub = str(cfg.get("public_url") or PUBLIC_URL).rstrip("/")
    jump_url = (f"{pub}/?ch={int(channel_id)}" if channel_id else pub) if pub else ""
    threading.Thread(
        target=send_bark_push_sync,
        args=(bark_base, title, body, jump_url, priority),
        daemon=True,
    ).start()


def parse_context_meta(raw):
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def update_presence(identity, role, ack_id=None, disconnect_duration=None, context_meta=None):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    ctx_json = json.dumps(context_meta, ensure_ascii=False) if isinstance(context_meta, dict) else None
    conn = get_db()
    try:
        with conn:
            cur = conn.execute("SELECT last_read_id FROM presence WHERE identity = ?", (identity,))
            row = cur.fetchone()
            if not row:
                init_ack = ack_id if (ack_id is not None and ack_id > 0) else 0
                dur = disconnect_duration or ""
                conn.execute(
                    "INSERT INTO presence (identity, role, last_seen_at, last_read_id, disconnect_duration, context_meta) VALUES (?, ?, ?, ?, ?, ?)",
                    (identity, role, now, init_ack, dur, ctx_json or "")
                )
            else:
                cur_ack = row["last_read_id"]
                new_ack = max(cur_ack, ack_id) if (ack_id is not None and ack_id > 0) else cur_ack
                sets = ["last_seen_at = ?", "last_read_id = ?"]
                params = [now, new_ack]
                if disconnect_duration:
                    sets.append("disconnect_duration = ?")
                    params.append(disconnect_duration)
                if ctx_json is not None:
                    sets.append("context_meta = ?")
                    params.append(ctx_json)
                params.append(identity)
                conn.execute(f"UPDATE presence SET {', '.join(sets)} WHERE identity = ?", tuple(params))
    except Exception as e:
        sys.stderr.write(f"[WARN] update_presence failed: {e}\n")
    finally:
        conn.close()

def infer_presence_status(last_seen_at):
    if not last_seen_at:
        return "offline", 999999
    try:
        dt = datetime.datetime.fromisoformat(last_seen_at.replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        diff_sec = (now - dt).total_seconds()
        if diff_sec < 30:
            return "online", int(diff_sec)
        elif diff_sec <= 120:
            return "delayed", int(diff_sec)
        else:
            return "offline", int(diff_sec)
    except Exception:
        return "offline", 999999

def authenticate_token(token_header):
    if not token_header:
        return None
    token = token_header.replace("Bearer ", "").strip()
    conn = get_db()
    try:
        cur = conn.execute("SELECT token, identity, role, status FROM tokens WHERE token = ?", (token,))
        row = cur.fetchone()
        if row and row["status"] == "active":
            return dict(row)
        return None
    finally:
        conn.close()

HTML_PAGE = """<!DOCTYPE html>
<html lang="__OFFICE_LANG__">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
  <title>__OFFICE_NAME__</title>
  <script>window.__OFFICE_CONFIG__ = __OFFICE_CONFIG_JSON__;</script>
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
  <link id="dynamicFavicon" rel="icon" type="image/png" href="/apple-touch-icon.png?v=2">
  <link rel="manifest" href="/manifest.json">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="__OFFICE_NAME__">
  <meta name="apple-mobile-web-app-status-bar-style" content="default">
  <meta name="theme-color" content="#2563eb">
  <style>
    :root {
      --bg-page: #f0f4f9;
      --bg-card: #ffffff;
      --bg-subtle: #f8fafc;
      --primary: #2563eb;
      --primary-hover: #1d4ed8;
      --primary-light: #eff6ff;
      --accent-coral: #ff6b6b;
      --accent-yellow: #feca57;
      --accent-green: #10b981;
      --text-main: #1e293b;
      --text-muted: #64748b;
      --text-light: #94a3b8;
      --border: #e2e8f0;
      --border-focus: #3b82f6;
      --shadow-sm: 0 2px 8px rgba(0, 0, 0, 0.04);
      --shadow-md: 0 8px 24px rgba(0, 0, 0, 0.07);
      --shadow-lg: 0 16px 36px rgba(0, 0, 0, 0.1);
      --radius-sm: 10px;
      --radius-md: 16px;
      --radius-lg: 24px;
      --radius-full: 9999px;
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      background-color: var(--bg-page);
      color: var(--text-main);
      display: flex;
      flex-direction: column;
      height: 100vh;
      overflow: hidden;
      -webkit-font-smoothing: antialiased;
    }

    /* Top Navbar */
    .app-navbar {
      height: 60px;
      background: #ffffff;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0 24px;
      flex-shrink: 0;
      box-shadow: 0 1px 3px rgba(0,0,0,0.03);
    }
    .brand-logo-area {
      display: flex;
      align-items: center;
      gap: 12px;
      cursor: pointer;
    }
    .brand-icon-circle {
      width: 36px;
      height: 36px;
      border-radius: 50%;
      background: linear-gradient(135deg, #ff7675, #fab1a0);
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 2px 6px rgba(255,118,117,0.4);
      overflow: hidden;
    }
    .brand-title {
      font-size: 1.22rem;
      font-weight: 800;
      color: #0f172a;
      letter-spacing: -0.3px;
    }
    .navbar-center-tabs {
      display: flex;
      gap: 8px;
      background: var(--bg-subtle);
      padding: 4px;
      border-radius: var(--radius-full);
      border: 1px solid var(--border);
    }
    .nav-tab-pill {
      padding: 6px 18px;
      border-radius: var(--radius-full);
      font-size: 0.88rem;
      font-weight: 600;
      color: var(--text-muted);
      cursor: pointer;
      transition: all 0.2s ease;
      border: none;
      background: transparent;
    }
    .nav-tab-pill.active {
      background: #ffffff;
      color: var(--text-main);
      box-shadow: 0 2px 6px rgba(0,0,0,0.06);
    }
    .nav-user-area {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .top-user-avatar {
      width: 38px;
      height: 38px;
      border-radius: 50%;
      overflow: hidden;
      box-shadow: 0 2px 8px rgba(0,0,0,0.1);
      border: 2px solid #ffffff;
      cursor: pointer;
      flex-shrink: 0;
      background: #ffffff;
    }
    .top-user-avatar img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }

    /* Layout Workspace */
    .workspace-container {
      display: flex;
      flex: 1;
      min-height: 0;
      padding: 16px 24px;
      gap: 16px;
      overflow: hidden;
    }

    /* 1. Left Dock */
    .agent-dock {
      width: 64px;
      background: #ffffff;
      border-radius: var(--radius-lg);
      box-shadow: var(--shadow-sm);
      border: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      align-items: center;
      padding: 16px 0;
      gap: 16px;
      flex-shrink: 0;
    }
    .dock-avatar-btn {
      position: relative;
      background: none;
      border: none;
      cursor: pointer;
      outline: none;
      transition: transform 0.2s ease;
    }
    .dock-avatar-btn:hover {
      transform: scale(1.08);
    }
    .dock-avatar {
      width: 44px;
      height: 44px;
      border-radius: 50%;
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 3px 8px rgba(0,0,0,0.08);
      border: 2px solid #ffffff;
      overflow: hidden;
      background: #ffffff;
    }
    .dock-avatar img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .dock-status-dot {
      position: absolute;
      bottom: 0px;
      right: 0px;
      width: 12px;
      height: 12px;
      border-radius: 50%;
      background: var(--accent-green);
      border: 2px solid #ffffff;
    }
    .dock-divider {
      width: 32px;
      height: 1px;
      background: var(--border);
      margin: 4px 0;
    }

    /* 2. Chat & Contact Sidebar */
    .sidebar-card {
      width: 280px;
      background: #ffffff;
      border-radius: var(--radius-lg);
      box-shadow: var(--shadow-sm);
      border: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      padding: 18px 14px;
      flex-shrink: 0;
    }
    .sidebar-user-header {
      display: flex;
      align-items: center;
      gap: 12px;
      padding-bottom: 14px;
      border-bottom: 1px solid #f1f5f9;
    }
    .user-mini-avatar {
      width: 40px;
      height: 40px;
      border-radius: 50%;
      overflow: hidden;
      border: 2px solid #fff;
      box-shadow: 0 2px 6px rgba(0,0,0,0.08);
      flex-shrink: 0;
      background: #fff;
    }
    .user-mini-avatar img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .user-header-text .name {
      font-size: 0.95rem;
      font-weight: 700;
      color: var(--text-main);
    }
    .user-header-text .tag {
      font-size: 0.75rem;
      color: var(--text-muted);
    }
    .sidebar-tabs {
      display: flex;
      gap: 6px;
      margin: 14px 0 10px 0;
      background: #f8fafc;
      padding: 3px;
      border-radius: 12px;
      border: 1px solid #eef2f6;
    }
    .sidebar-tab-btn {
      flex: 1;
      padding: 7px 0;
      border: none;
      background: transparent;
      border-radius: 10px;
      font-size: 0.82rem;
      font-weight: 600;
      color: var(--text-muted);
      cursor: pointer;
      transition: all 0.2s ease;
    }
    .sidebar-tab-btn.active {
      background: #ffffff;
      color: var(--text-main);
      box-shadow: 0 2px 5px rgba(0,0,0,0.05);
    }
    .sidebar-list-area {
      flex: 1;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 6px;
      margin-top: 6px;
    }
    .chat-item-row {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 10px 12px;
      border-radius: var(--radius-md);
      cursor: pointer;
      transition: all 0.15s ease;
      background: transparent;
      position: relative;
    }
    .chat-item-row:hover {
      background: #f8fafc;
    }
    .chat-item-row.active {
      background: var(--primary-light);
    }
    .chat-list-avatar {
      width: 38px;
      height: 38px;
      border-radius: 12px;
      overflow: hidden;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #e0f2fe;
      color: #0284c7;
      font-weight: 800;
      flex-shrink: 0;
    }
    .chat-item-content {
      flex: 1;
      overflow: hidden;
    }
    .chat-item-title {
      font-size: 0.9rem;
      font-weight: 700;
      color: var(--text-main);
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .chat-item-snippet {
      font-size: 0.78rem;
      color: var(--text-muted);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      margin-top: 2px;
    }
    .contact-item {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 10px 12px;
      border-radius: var(--radius-md);
      background: #f8fafc;
      border: 1px solid #f1f5f9;
    }
    .contact-name {
      font-size: 0.88rem;
      font-weight: 700;
      color: var(--text-main);
    }
    .contact-desc {
      font-size: 0.75rem;
      color: var(--text-muted);
    }
    .presence-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      display: inline-block;
      margin-right: 5px;
      vertical-align: middle;
    }
    .presence-dot.online {
      background-color: #10b981;
      box-shadow: 0 0 6px rgba(16, 185, 129, 0.7);
    }
    .presence-dot.delayed {
      background-color: #f59e0b;
      box-shadow: 0 0 6px rgba(245, 158, 11, 0.7);
    }
    .presence-dot.offline {
      background-color: #94a3b8;
    }
    .msg-ack-pill.delivered {
      font-size: 0.7rem;
      color: #059669;
      background: #ecfdf5;
      padding: 1px 6px;
      border-radius: 4px;
      margin-left: 6px;
      border: 1px solid #a7f3d0;
      font-weight: 500;
    }
    .msg-ack-pill.processed {
      font-size: 0.7rem;
      color: #2563eb;
      background: #eff6ff;
      padding: 1px 6px;
      border-radius: 4px;
      margin-left: 6px;
      border: 1px solid #bfdbfe;
      font-weight: 600;
    }
    .btn-new-group {
      margin-top: 12px;
      height: 40px;
      border-radius: var(--radius-md);
      border: 1px dashed #cbd5e1;
      background: #f8fafc;
      color: var(--text-main);
      font-size: 0.88rem;
      font-weight: 700;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      transition: all 0.2s ease;
    }
    .btn-new-group:hover {
      background: #f1f5f9;
      border-color: var(--primary);
      color: var(--primary);
    }

    /* 3. Main Chat Card */
    .chat-main-card {
      flex: 1;
      min-width: 0;
      background: #ffffff;
      border-radius: var(--radius-lg);
      box-shadow: var(--shadow-sm);
      border: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .main-chat-header {
      height: 64px;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 0 20px;
      background: #ffffff;
      flex-shrink: 0;
    }
    .header-info-left {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
      flex: 1;
    }
    .header-chat-name {
      font-size: 1.08rem;
      font-weight: 800;
      color: var(--text-main);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .header-chat-sub {
      font-size: 0.78rem;
      color: var(--text-muted);
      white-space: nowrap;
      flex-shrink: 0;
    }
    .ctx-pill {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 0.74rem;
      font-weight: 700;
      padding: 3px 9px;
      border-radius: var(--radius-full);
      white-space: nowrap;
      border: 1px solid transparent;
    }
    .ctx-pill.green {
      color: #065f46;
      background: #ecfdf5;
      border-color: #a7f3d0;
    }
    .ctx-pill.yellow {
      color: #92400e;
      background: #fffbeb;
      border-color: #fde68a;
    }
    .ctx-pill.red {
      color: #991b1b;
      background: #fef2f2;
      border-color: #fecaca;
      animation: ctxPulse 1.5s infinite;
    }
    @keyframes ctxPulse {
      0%, 100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.35); }
      50% { box-shadow: 0 0 0 4px rgba(239, 68, 68, 0); }
    }
    .header-info-right {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
      white-space: nowrap;
    }
    /* Member Avatar Pills */
    .members-avatars-row {
      display: flex;
      align-items: center;
      margin-right: 4px;
    }
    .member-mini-pill {
      width: 28px;
      height: 28px;
      border-radius: 50%;
      border: 2px solid #ffffff;
      overflow: hidden;
      margin-left: -8px;
      box-shadow: 0 1px 4px rgba(0,0,0,0.1);
      background: #ffffff;
      cursor: pointer;
      transition: transform 0.15s ease;
    }
    .member-mini-pill:first-child {
      margin-left: 0;
    }
    .member-mini-pill:hover {
      transform: scale(1.15) translateY(-2px);
      z-index: 10;
    }
    .member-mini-pill img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .members-stat {
      font-size: 0.82rem;
      color: var(--text-muted);
      font-weight: 600;
      background: #f1f5f9;
      padding: 5px 12px;
      border-radius: var(--radius-full);
    }
    .btn-invite-pill {
      background: linear-gradient(135deg, #3b82f6, #2563eb);
      color: #ffffff;
      border: none;
      padding: 6px 14px;
      border-radius: var(--radius-full);
      font-size: 0.82rem;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 2px 6px rgba(37,99,235,0.25);
      transition: all 0.2s ease;
      display: flex;
      align-items: center;
      gap: 4px;
    }
    .btn-invite-pill:hover {
      transform: translateY(-1px);
      box-shadow: 0 4px 10px rgba(37,99,235,0.35);
    }
    .btn-token-link {
      background: transparent;
      border: 1px solid #cbd5e1;
      color: var(--text-muted);
      padding: 5px 12px;
      border-radius: var(--radius-full);
      font-size: 0.8rem;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.2s ease;
    }
    .btn-token-link:hover {
      background: #f8fafc;
      color: var(--text-main);
    }

    /* Message Stream */
    .messages-stage {
      position: relative;
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .messages-flow {
      flex: 1;
      min-height: 0;
      overflow-y: auto;
      padding: 24px;
      display: flex;
      flex-direction: column;
      gap: 18px;
      background: #fdfefe;
    }
    .scroll-bottom-btn {
      position: absolute;
      right: 22px;
      bottom: 14px;
      z-index: 20;
      display: none;
      align-items: center;
      gap: 5px;
      padding: 6px 12px;
      border-radius: 999px;
      border: 1px solid #cbd5e1;
      background: rgba(255, 255, 255, 0.96);
      color: #0f172a;
      font-size: 0.78rem;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 4px 14px rgba(15, 23, 42, 0.12);
      transition: transform 0.15s ease, border-color 0.15s ease, background 0.15s ease;
    }
    .scroll-bottom-btn:hover { background: #f8fafc; border-color: #0f172a; transform: translateY(-1px); }
    .scroll-bottom-btn.show { display: inline-flex; }
    .scroll-bottom-btn.has-new { background: #0f172a; color: #ffffff; border-color: #0f172a; }
    .scroll-bottom-btn.has-new:hover { background: #1e293b; }
    @media (max-width: 1280px) { .header-chat-sub { display: none; } }
    .msg-group-row {
      display: flex;
      gap: 12px;
      max-width: 82%;
    }
    .msg-group-row.outgoing {
      align-self: flex-end;
      flex-direction: row-reverse;
    }
    .msg-avatar-round {
      width: 42px;
      height: 42px;
      border-radius: 50%;
      overflow: hidden;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
      box-shadow: 0 2px 6px rgba(0,0,0,0.08);
      border: 2px solid #ffffff;
      background: #ffffff;
    }
    .msg-avatar-round img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .msg-body-col {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .msg-meta-row {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .msg-sender-name {
      font-size: 0.84rem;
      font-weight: 700;
      color: var(--text-main);
    }
    .msg-role-tag {
      font-size: 0.7rem;
      padding: 2px 6px;
      border-radius: 6px;
      font-weight: 600;
      text-transform: uppercase;
    }
    .role-admin { background: #fee2e2; color: #dc2626; }
    .role-agent { background: #e0f2fe; color: #0284c7; }
    .role-system { background: #f1f5f9; color: #64748b; }
    .msg-time-label {
      font-size: 0.72rem;
      color: var(--text-light);
    }
    .msg-bubble-card {
      background: #ffffff;
      border: 1px solid #edf2f7;
      padding: 12px 16px;
      border-radius: 4px 18px 18px 18px;
      box-shadow: 0 2px 8px rgba(0,0,0,0.03);
      font-size: 0.92rem;
      line-height: 1.55;
      color: #1e293b;
      word-break: break-word;
    }
    .msg-group-row.outgoing .msg-bubble-card {
      background: linear-gradient(135deg, #e0f2fe, #eff6ff);
      border-color: #bfdbfe;
      border-radius: 18px 4px 18px 18px;
    }
    .msg-mention-tag {
      display: inline-block;
      background: #eff6ff;
      color: #1d4ed8;
      font-weight: 700;
      padding: 1px 6px;
      border-radius: 6px;
      font-size: 0.85rem;
      margin: 0 2px;
      border: 1px solid #dbeafe;
    }
    .sys-notice-center {
      align-self: center;
      background: #f1f5f9;
      color: #64748b;
      font-size: 0.78rem;
      padding: 4px 14px;
      border-radius: 12px;
      margin: 8px 0;
      box-shadow: 0 1px 2px rgba(0,0,0,0.03);
    }
    .msg-img-preview {
      max-width: 320px;
      max-height: 240px;
      border-radius: 12px;
      margin-top: 8px;
      cursor: pointer;
      box-shadow: 0 4px 12px rgba(0,0,0,0.08);
      display: block;
      transition: transform 0.2s ease;
    }
    .msg-img-preview:hover {
      transform: scale(1.02);
    }
    .file-attachment-card {
      display: flex;
      align-items: center;
      gap: 12px;
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      padding: 8px 14px;
      border-radius: 12px;
      margin-top: 8px;
      text-decoration: none;
      color: var(--text-main);
      transition: all 0.2s ease;
    }
    .file-attachment-card:hover {
      background: #f1f5f9;
      border-color: #cbd5e1;
    }

    /* Input Floating Area */
    .input-floating-card {
      background: #ffffff;
      border-top: 1px solid var(--border);
      padding: 14px 24px 18px 24px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      flex-shrink: 0;
    }
    .input-speaker-pill {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 0.78rem;
      color: var(--text-muted);
      font-weight: 600;
    }
    .speaker-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--accent-green);
    }
    .input-container {
      background: #f8fafc;
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      padding: 10px 14px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      box-shadow: inset 0 1px 3px rgba(0,0,0,0.02);
      transition: border-color 0.2s ease;
    }
    .input-container:focus-within {
      border-color: var(--border-focus);
      background: #ffffff;
    }
    #txtContent {
      width: 100%;
      min-height: 48px;
      max-height: 140px;
      background: transparent;
      border: none;
      outline: none;
      resize: none;
      font-family: inherit;
      font-size: 0.92rem;
      color: var(--text-main);
      line-height: 1.5;
    }
    .input-actions-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .input-tools {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .tool-btn {
      background: #ffffff;
      border: 1px solid #e2e8f0;
      border-radius: 8px;
      width: 32px;
      height: 32px;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      font-size: 1rem;
      transition: all 0.15s ease;
    }
    .quick-avatar-chip {
      width: 30px;
      height: 30px;
      padding: 0;
      border-radius: 50%;
      border: 2px solid #e2e8f0;
      background: #ffffff;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
      flex-shrink: 0;
      transition: transform 0.14s ease, border-color 0.14s ease, box-shadow 0.14s ease;
    }
    .quick-avatar-chip:hover, .quick-avatar-chip:active {
      transform: scale(1.1);
      border-color: var(--primary);
      box-shadow: 0 2px 8px rgba(37, 99, 235, 0.25);
    }
    .quick-avatar-chip img, .quick-avatar-chip svg {
      width: 100%;
      height: 100%;
      object-fit: cover;
      border-radius: 50%;
    }
    .pending-attach-bar {
      display: none;
      flex-wrap: nowrap;
      gap: 8px;
      padding: 4px 2px 8px 2px;
      overflow-x: auto;
      align-items: center;
      border-bottom: 1px dashed #e2e8f0;
      margin-bottom: 6px;
    }
    .pending-attach-bar.has-items { display: flex; }
    .pending-attach-item {
      position: relative;
      flex-shrink: 0;
      border-radius: 10px;
      border: 1px solid #cbd5e1;
      background: #f8fafc;
      overflow: visible;
    }
    .pending-attach-thumb {
      width: 56px;
      height: 56px;
      object-fit: cover;
      border-radius: 9px;
      display: block;
      cursor: pointer;
    }
    .pending-attach-file {
      padding: 8px 10px;
      font-size: 0.76rem;
      color: var(--text-main);
      max-width: 150px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .pending-attach-del {
      position: absolute;
      top: -6px;
      right: -6px;
      width: 18px;
      height: 18px;
      border-radius: 50%;
      border: none;
      background: #ef4444;
      color: #ffffff;
      font-size: 0.68rem;
      font-weight: 800;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 1px 4px rgba(0,0,0,0.25);
    }
    .tool-btn:hover {
      background: #f1f5f9;
      transform: translateY(-1px);
    }
    .quick-chip {
      background: #ffffff;
      border: 1px solid #e2e8f0;
      padding: 4px 10px;
      border-radius: var(--radius-full);
      font-size: 0.78rem;
      font-weight: 600;
      color: var(--text-muted);
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .quick-chip:hover {
      background: #eff6ff;
      color: var(--primary);
      border-color: #bfdbfe;
    }
    .btn-send-round {
      width: 36px;
      height: 36px;
      border-radius: 50%;
      background: linear-gradient(135deg, #3b82f6, #2563eb);
      color: #ffffff;
      border: none;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      box-shadow: 0 2px 6px rgba(37,99,235,0.3);
      font-size: 0.95rem;
      transition: all 0.2s ease;
    }
    .btn-send-round:hover {
      transform: scale(1.08);
      box-shadow: 0 4px 10px rgba(37,99,235,0.4);
    }
    .upload-progress {
      font-size: 0.75rem;
      color: var(--primary);
      font-weight: 600;
      display: none;
    }

    /* Modals */
    .modal-mask {
      position: fixed;
      top: 0; left: 0; right: 0; bottom: 0;
      background: rgba(15, 23, 42, 0.4);
      backdrop-filter: blur(4px);
      display: none;
      align-items: center;
      justify-content: center;
      z-index: 1000;
    }
    .modal-box {
      background: #ffffff;
      border-radius: var(--radius-lg);
      width: 90%;
      max-width: 500px;
      padding: 24px;
      box-shadow: var(--shadow-lg);
      display: flex;
      flex-direction: column;
      gap: 16px;
    }
    .modal-title-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .modal-title-row h3 {
      font-size: 1.15rem;
      font-weight: 800;
      color: var(--text-main);
    }
    .btn-close-modal {
      border: none;
      background: none;
      font-size: 1.2rem;
      color: var(--text-muted);
      cursor: pointer;
    }
    .member-select-grid {
      display: flex;
      flex-direction: column;
      gap: 8px;
      max-height: 240px;
      overflow-y: auto;
      margin: 8px 0;
    }
    .member-select-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 10px 14px;
      border-radius: 12px;
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .member-select-item:hover {
      background: #f1f5f9;
      border-color: #cbd5e1;
    }
    .member-select-left {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .member-select-avatar {
      width: 34px;
      height: 34px;
      border-radius: 50%;
      overflow: hidden;
      border: 1.5px solid #fff;
      box-shadow: 0 1px 3px rgba(0,0,0,0.1);
      background: #fff;
    }
    .member-select-avatar img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .member-select-name {
      font-size: 0.9rem;
      font-weight: 700;
      color: var(--text-main);
    }
    .member-select-tag {
      font-size: 0.72rem;
      color: var(--text-muted);
    }
    .modal-btn-primary {
      height: 42px;
      background: linear-gradient(135deg, #3b82f6, #2563eb);
      color: #ffffff;
      border: none;
      border-radius: 12px;
      font-size: 0.95rem;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 2px 6px rgba(37,99,235,0.3);
      transition: all 0.2s ease;
    }
    .modal-btn-primary:hover {
      transform: translateY(-1px);
      box-shadow: 0 4px 10px rgba(37,99,235,0.4);
    }

    /* Auth Screen */
    .auth-overlay {
      position: fixed;
      top: 0; left: 0; right: 0; bottom: 0;
      background: var(--bg-page);
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 2000;
    }
    .auth-card {
      background: #ffffff;
      padding: 36px 32px;
      border-radius: var(--radius-lg);
      box-shadow: var(--shadow-md);
      width: 100%;
      max-width: 420px;
      display: flex;
      flex-direction: column;
      gap: 20px;
      border: 1px solid var(--border);
    }
    .auth-title {
      font-size: 1.4rem;
      font-weight: 800;
      color: #0f172a;
      text-align: center;
    }
    .auth-sub {
      font-size: 0.88rem;
      color: var(--text-muted);
      text-align: center;
      line-height: 1.5;
    }
    .auth-input {
      background: #f8fafc;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 14px;
      font-size: 0.95rem;
      outline: none;
      transition: border-color 0.2s;
    }
    .auth-input:focus {
      border-color: var(--primary);
      background: #ffffff;
    }

    
    .btn-del-channel {
      background: transparent;
      border: none;
      font-size: 0.75rem;
      cursor: pointer;
      opacity: 0.5;
      padding: 2px 4px;
      border-radius: 4px;
      transition: all 0.15s ease;
    }
    .btn-del-channel:hover {
      opacity: 1;
      background: #fee2e2;
      transform: scale(1.1);
    }
    .btn-del-room-pill {
      background: #fee2e2;
      color: #dc2626;
      border: 1px solid #fecaca;
      padding: 5px 12px;
      border-radius: var(--radius-full);
      font-size: 0.8rem;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.2s ease;
      display: none;
      align-items: center;
      gap: 4px;
    }
    .btn-del-room-pill:hover {
      background: #fca5a5;
      color: #991b1b;
    }
    .contact-actions {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .btn-action-chat {
      background: #eff6ff;
      border: 1px solid #bfdbfe;
      color: var(--primary);
      border-radius: 8px;
      width: 28px;
      height: 28px;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      font-size: 0.85rem;
      transition: all 0.15s ease;
    }
    .btn-action-chat:hover {
      background: #dbeafe;
    }
    .btn-action-del {
      background: #fee2e2;
      border: 1px solid #fecaca;
      color: #dc2626;
      border-radius: 8px;
      width: 28px;
      height: 28px;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      font-size: 0.82rem;
      transition: all 0.15s ease;
    }
    .btn-action-del:hover {
      background: #fca5a5;
      color: #991b1b;
    }

    /* Lightbox */
    .lightbox-mask {
      position: fixed;
      top: 0; left: 0; right: 0; bottom: 0;
      background: rgba(0,0,0,0.85);
      backdrop-filter: blur(8px);
      display: none;
      align-items: center;
      justify-content: center;
      z-index: 3000;
      cursor: zoom-out;
    }
    .lightbox-img {
      max-width: 90vw;
      max-height: 90vh;
      border-radius: 12px;
      box-shadow: 0 10px 40px rgba(0,0,0,0.5);
    }

    /* Mobile & Circuit Reset Controls */
    .mobile-menu-btn {
      display: none;
      background: var(--bg-subtle);
      border: 1px solid var(--border);
      border-radius: 10px;
      width: 36px;
      height: 36px;
      font-size: 1.15rem;
      cursor: pointer;
      align-items: center;
      justify-content: center;
      color: var(--text-main);
    }
    .mobile-drawer-mask {
      display: none;
      position: fixed;
      top: 52px; left: 0; right: 0; bottom: 0;
      background: rgba(15, 23, 42, 0.35);
      z-index: 900;
    }
    .mobile-drawer-mask.open { display: block; }
    .btn-reset-circuit {
      background: #fef3c7;
      color: #b45309;
      border: 1px solid #fde68a;
      padding: 5px 10px;
      border-radius: var(--radius-full);
      font-size: 0.78rem;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.2s ease;
    }
    .btn-reset-circuit:hover {
      background: #fde68a;
      color: #92400e;
    }

    /* Office Panel Views (Notices & BOX) */
    .office-panel-view {
      display: none;
      flex: 1;
      min-height: 0;
      padding: 18px 24px;
      overflow-y: auto;
    }
    .office-panel-inner {
      max-width: 1120px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }
    .panel-toolbar {
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      padding: 14px 18px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      box-shadow: var(--shadow-sm);
    }
    .panel-seg-tabs {
      display: flex;
      gap: 6px;
      background: var(--bg-subtle);
      padding: 4px;
      border-radius: var(--radius-full);
      border: 1px solid var(--border);
    }
    .panel-seg-btn {
      padding: 6px 14px;
      border-radius: var(--radius-full);
      border: none;
      background: transparent;
      font-size: 0.84rem;
      font-weight: 700;
      color: var(--text-muted);
      cursor: pointer;
    }
    .panel-seg-btn.active {
      background: #ffffff;
      color: var(--primary);
      box-shadow: 0 1px 4px rgba(0,0,0,0.08);
    }
    .notice-card {
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      padding: 16px 20px;
      box-shadow: var(--shadow-sm);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .notice-card-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }
    .notice-title {
      font-size: 1.02rem;
      font-weight: 800;
      color: #0f172a;
    }
    .notice-badges {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .badge-pill {
      padding: 3px 10px;
      border-radius: var(--radius-full);
      font-size: 0.74rem;
      font-weight: 700;
    }
    .badge-todo { background: #e0f2fe; color: #0369a1; }
    .badge-progress { background: #fef3c7; color: #b45309; }
    .badge-done { background: #dcfce7; color: #15803d; }
    .badge-archived { background: #f1f5f9; color: #64748b; }
    .badge-owner { background: #fee2e2; color: #dc2626; }
    .notice-meta {
      font-size: 0.78rem;
      color: var(--text-muted);
    }
    .notice-body {
      font-size: 0.9rem;
      color: var(--text-main);
      white-space: pre-wrap;
      line-height: 1.6;
      background: #f8fafc;
      padding: 10px 14px;
      border-radius: 10px;
      border: 1px solid #f1f5f9;
    }
    .notice-resolution {
      font-size: 0.86rem;
      color: #166534;
      background: #f0fdf4;
      border: 1px solid #bbf7d0;
      padding: 8px 12px;
      border-radius: 10px;
      white-space: pre-wrap;
    }
    .notice-actions {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      justify-content: flex-end;
    }
    .btn-mini {
      padding: 5px 12px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: #ffffff;
      color: var(--text-main);
      font-size: 0.78rem;
      font-weight: 600;
      cursor: pointer;
    }
    .btn-mini:hover { background: #f1f5f9; }
    .btn-mini-primary {
      background: var(--primary);
      color: #ffffff;
      border-color: var(--primary);
    }
    .btn-mini-primary:hover { background: var(--primary-hover); }
    .notice-compose-box {
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      padding: 16px 20px;
      display: none;
      flex-direction: column;
      gap: 10px;
      box-shadow: var(--shadow-sm);
    }
    .box-layout {
      display: grid;
      grid-template-columns: 300px 1fr;
      gap: 16px;
      min-height: calc(100vh - 180px);
    }
    .box-sidebar {
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      padding: 14px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      box-shadow: var(--shadow-sm);
      max-height: calc(100vh - 170px);
      overflow-y: auto;
    }
    .box-file-item {
      padding: 8px 10px;
      border-radius: 10px;
      cursor: pointer;
      border: 1px solid transparent;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .box-file-item:hover { background: #f8fafc; border-color: var(--border); }
    .box-file-item.active { background: var(--primary-light); border-color: #bfdbfe; }
    .box-editor-card {
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      padding: 16px 20px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      box-shadow: var(--shadow-sm);
    }
    .box-textarea {
      width: 100%;
      min-height: 420px;
      font-family: Consolas, Menlo, Monaco, monospace;
      font-size: 0.88rem;
      line-height: 1.6;
      padding: 14px;
      border: 1px solid var(--border);
      border-radius: 12px;
      background: #f8fafc;
      resize: vertical;
      outline: none;
    }
    .box-textarea:focus { border-color: var(--primary); background: #ffffff; }
    .box-preview {
      min-height: 420px;
      padding: 16px 20px;
      border: 1px solid var(--border);
      border-radius: 12px;
      background: #ffffff;
      line-height: 1.7;
      font-size: 0.92rem;
      color: var(--text-main);
      overflow-y: auto;
    }
    .box-preview h1, .box-preview h2, .box-preview h3 { margin: 12px 0 6px; color: #0f172a; }
    .box-preview h1 { font-size: 1.35rem; border-bottom: 1px solid var(--border); padding-bottom: 6px; }
    .box-preview h2 { font-size: 1.12rem; }
    .box-preview h3 { font-size: 1rem; }
    .box-preview code { background: #f1f5f9; padding: 2px 6px; border-radius: 5px; font-family: Consolas, monospace; font-size: 0.85em; }
    .box-preview pre { background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 10px; overflow-x: auto; margin: 8px 0; }
    .box-preview pre code { background: transparent; color: inherit; padding: 0; }
    .box-preview ul { padding-left: 20px; margin: 6px 0; }
    .assignee-chips-wrap {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      padding: 6px 10px;
      border: 1px solid var(--border);
      border-radius: 10px;
      background: #f8fafc;
    }
    .assignee-chip {
      padding: 4px 10px;
      border-radius: var(--radius-full);
      border: 1px solid #cbd5e1;
      background: #ffffff;
      color: var(--text-muted);
      font-size: 0.8rem;
      font-weight: 600;
      cursor: pointer;
      user-select: none;
      transition: all 0.15s ease;
    }
    .assignee-chip.selected {
      background: var(--primary);
      color: #ffffff;
      border-color: var(--primary);
    }
    .sidebar-group-label {
      font-size: 0.72rem;
      font-weight: 800;
      color: var(--text-light);
      padding: 6px 10px 2px;
      letter-spacing: 0.3px;
    }
    .projects-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
      gap: 16px;
    }
    .project-card {
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 18px 20px;
      box-shadow: var(--shadow-sm);
      display: flex;
      flex-direction: column;
      gap: 12px;
      transition: transform 0.15s ease, box-shadow 0.15s ease, border-color 0.15s ease;
    }
    .project-card:hover {
      transform: translateY(-2px);
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.08);
      border-color: #cbd5e1;
    }
    .proj-card-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 10px;
    }
    .proj-title {
      font-size: 1.04rem;
      font-weight: 800;
      color: var(--text-main);
      line-height: 1.35;
    }
    .proj-badges {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-shrink: 0;
    }
    .proj-ver-pill {
      padding: 2px 9px;
      border-radius: var(--radius-full);
      background: #eff6ff;
      color: #1d4ed8;
      border: 1px solid #bfdbfe;
      font-size: 0.74rem;
      font-weight: 800;
    }
    .proj-st-active { background: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; }
    .proj-st-paused { background: #fffbeb; color: #b45309; border: 1px solid #fde68a; }
    .proj-st-done { background: #eef2ff; color: #4338ca; border: 1px solid #c7d2fe; }
    .proj-st-archived { background: #f1f5f9; color: #475569; border: 1px solid #cbd5e1; }
    .proj-summary {
      font-size: 0.88rem;
      color: #334155;
      line-height: 1.55;
      min-height: 40px;
    }
    .proj-meta-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 0.78rem;
      color: var(--text-muted);
    }
    .proj-owners-wrap {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }
    .proj-owner-tag {
      padding: 2px 8px;
      border-radius: var(--radius-full);
      background: #f8fafc;
      border: 1px solid var(--border);
      font-size: 0.74rem;
      font-weight: 600;
      color: #475569;
    }
    .proj-actions {
      display: flex;
      gap: 8px;
      padding-top: 10px;
      border-top: 1px solid #f1f5f9;
    }
    .proj-actions button {
      flex: 1;
      padding: 8px 10px;
      border-radius: 10px;
      font-size: 0.82rem;
      font-weight: 700;
      cursor: pointer;
    }
    .project-drawer-mask {
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.38);
      z-index: 2000;
      display: none;
      justify-content: flex-end;
    }
    .project-drawer-mask.open { display: flex; }
    .project-drawer {
      width: 520px;
      max-width: 100vw;
      height: 100%;
      background: #ffffff;
      box-shadow: -8px 0 32px rgba(15, 23, 42, 0.16);
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .project-drawer-head {
      padding: 16px 20px;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      background: #f8fafc;
    }
    .project-drawer-body {
      padding: 18px 20px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 16px;
      flex: 1;
    }
    .drawer-section {
      background: #f8fafc;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .drawer-section-title {
      font-size: 0.84rem;
      font-weight: 800;
      color: var(--text-main);
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .milestone-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .milestone-item {
      background: #ffffff;
      border: 1px solid var(--border);
      border-left: 3px solid var(--primary);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 0.83rem;
      line-height: 1.45;
    }
    .proj-tech-details summary {
      cursor: pointer;
      font-size: 0.82rem;
      font-weight: 700;
      color: var(--text-muted);
      user-select: none;
    }
    .web-bell-btn {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 5px 10px;
      border-radius: var(--radius-full);
      border: 1px solid var(--border);
      background: #ffffff;
      color: var(--text-main);
      font-size: 0.78rem;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.15s ease;
      white-space: nowrap;
    }
    .web-bell-btn:hover { background: #f1f5f9; }
    .web-bell-btn.bell-on { background: #ecfdf5; color: #047857; border-color: #a7f3d0; }
    .web-bell-btn.bell-need { background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }
    .web-bell-btn.bell-muted { background: #f1f5f9; color: #64748b; border-color: #cbd5e1; }
    .ch-unread-badge {
      min-width: 18px;
      height: 18px;
      padding: 0 5px;
      border-radius: 999px;
      background: #ef4444;
      color: #ffffff;
      font-size: 0.68rem;
      font-weight: 800;
      display: inline-flex;
      align-items: center;
      justify-content: center;
    }
    .chat-item-row.has-unread {
      background: #fff1f2 !important;
      border-left: 4px solid #ef4444 !important;
    }
    .chat-item-row.has-unread .chat-item-title span {
      color: #be123c;
      font-weight: 800;
    }
    @keyframes bellPulse {
      0% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.55); }
      70% { box-shadow: 0 0 0 8px rgba(239, 68, 68, 0); }
      100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0); }
    }
    .web-bell-btn.bell-alert {
      background: #ef4444 !important;
      color: #ffffff !important;
      border-color: #dc2626 !important;
      animation: bellPulse 1.5s infinite;
    }
    .nav-tab-badge {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 18px;
      height: 18px;
      padding: 0 5px;
      margin-left: 4px;
      border-radius: 999px;
      background: #ef4444;
      color: #ffffff;
      font-size: 0.7rem;
      font-weight: 800;
      vertical-align: middle;
    }
    .web-toast-card {
      position: fixed;
      right: 20px;
      bottom: 20px;
      z-index: 3000;
      max-width: 340px;
      background: linear-gradient(135deg, #1d4ed8, #0f766e);
      color: #ffffff;
      border-radius: 14px;
      padding: 12px 16px;
      box-shadow: 0 12px 30px rgba(15, 23, 42, 0.28);
      display: none;
      flex-direction: column;
      gap: 4px;
      cursor: pointer;
      border: 1px solid rgba(255,255,255,0.22);
    }
    .web-toast-card.show { display: flex; }

    /* Needs You Slim Strip (Monochrome Minimal, Admin Only) */
    .needs-you-bar {
      flex-shrink: 0;
      position: relative;
      z-index: 95;
      background: #f8fafc;
      border-bottom: 1px solid #e2e8f0;
      padding: 5px 24px;
      color: #0f172a;
    }
    .needs-you-row { display: flex; align-items: center; gap: 10px; width: 100%; min-width: 0; min-height: 24px; overflow: hidden; }
    .needs-you-summary { display: inline-flex; align-items: center; gap: 6px; border: none; background: transparent; color: #0f172a; font-size: 0.78rem; font-weight: 700; cursor: pointer; white-space: nowrap; flex-shrink: 0; padding: 2px 0; }
    .needs-you-dot { width: 6px; height: 6px; border-radius: 50%; background: #0f172a; display: inline-block; flex-shrink: 0; }
    .needs-you-chips { display: flex; align-items: center; gap: 6px; flex: 1; min-width: 0; overflow-x: auto; scrollbar-width: none; }
    .needs-you-chips::-webkit-scrollbar { display: none; }
    .needs-you-chip { display: inline-flex; align-items: center; gap: 5px; padding: 2px 8px; border-radius: 999px; border: 1px solid #cbd5e1; background: #ffffff; color: #1e293b; font-size: 0.74rem; font-weight: 600; cursor: pointer; white-space: nowrap; flex-shrink: 0; transition: border-color 0.15s ease, background 0.15s ease; }
    .needs-you-chip:hover { background: #f1f5f9; border-color: #0f172a; }
    .needs-you-chip-cnt { color: #64748b; font-weight: 500; }
    .needs-you-chip-x { border: none; background: transparent; color: #64748b; font-size: 0.78rem; line-height: 1; padding: 0 0 0 2px; cursor: pointer; }
    .needs-you-chip-x:hover { color: #0f172a; }
    .needs-you-actions { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
    .needs-you-btn { border: 1px solid #cbd5e1; background: #ffffff; color: #475569; border-radius: 999px; padding: 2px 8px; font-size: 0.72rem; font-weight: 600; cursor: pointer; white-space: nowrap; }
    .needs-you-btn:hover { color: #0f172a; border-color: #0f172a; }
    .needs-you-panel { position: absolute; left: 24px; right: 24px; top: 100%; margin-top: 2px; background: #ffffff; border: 1px solid #cbd5e1; border-radius: 10px; box-shadow: 0 8px 24px rgba(15, 23, 42, 0.08); max-height: 280px; overflow-y: auto; z-index: 950; }
    .needs-you-item { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 8px 12px; border-bottom: 1px solid #f1f5f9; cursor: pointer; }
    .needs-you-item:last-child { border-bottom: none; }
    .needs-you-item:hover { background: #f8fafc; }
    .needs-you-item-main { min-width: 0; flex: 1; }
    .needs-you-item-title { font-size: 0.78rem; font-weight: 700; color: #0f172a; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .needs-you-item-snippet { font-size: 0.73rem; color: #64748b; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 2px; }
    @keyframes msgJumpPulse { 0% { box-shadow: 0 0 0 2px #0f172a; background: #f1f5f9; } 70% { box-shadow: 0 0 0 2px #64748b; background: #f8fafc; } 100% { box-shadow: none; background: transparent; } }
    .msg-jump-focus { border-radius: 12px; animation: msgJumpPulse 2.4s ease-out 1; }

    @media (max-width: 768px) {
      .needs-you-bar { padding: 5px 10px; }
      .needs-you-panel { left: 8px; right: 8px; }
      body {
        height: 100dvh;
        display: flex;
        flex-direction: column;
        overflow: hidden;
      }
      .app-navbar {
        height: auto !important;
        min-height: 52px;
        padding: max(8px, env(safe-area-inset-top)) 10px 6px 10px !important;
        flex-wrap: wrap;
        gap: 6px;
        flex-shrink: 0;
        position: relative;
        z-index: 100;
      }
      .mobile-menu-btn { display: inline-flex; flex-shrink: 0; }
      .brand-title { font-size: 0.86rem; white-space: nowrap; }
      .brand-icon-circle { width: 26px; height: 26px; }
      .web-bell-btn { padding: 3px 7px; font-size: 0.7rem; max-width: 82px; overflow: hidden; text-overflow: ellipsis; }
      .top-user-avatar { width: 30px; height: 30px; }
      .msg-header-row { flex-wrap: wrap; gap: 4px; }
      .msg-timestamp { font-size: 0.7rem !important; }
      .receipt-badge { font-size: 0.66rem !important; padding: 1px 5px !important; }
      .navbar-center-tabs {
        order: 3;
        width: 100%;
        justify-content: space-between;
        padding: 3px;
        gap: 2px;
      }
      .nav-tab-pill {
        padding: 6px 4px;
        font-size: 0.72rem;
        flex: 1;
        text-align: center;
        white-space: nowrap;
      }
      .workspace-container, .office-panel-view {
        flex: 1;
        height: auto !important;
        min-height: 0;
        padding: 0;
        gap: 0;
        position: relative;
        overflow: hidden;
      }
      .office-panel-view { padding: 10px; overflow-y: auto; }
      .projects-grid { grid-template-columns: 1fr; }
      .box-layout { grid-template-columns: 1fr; }
      .box-sidebar { max-height: 220px; }
      .agent-dock { display: none !important; }
      .sidebar-card {
        position: fixed !important;
        top: max(56px, calc(env(safe-area-inset-top) + 48px));
        left: 0;
        bottom: 0;
        width: 82vw !important;
        max-width: 300px;
        z-index: 1000;
        border-radius: 0 16px 16px 0 !important;
        transform: translateX(-105%);
        transition: transform 0.22s ease;
        box-shadow: 0 12px 32px rgba(15, 23, 42, 0.22);
      }
      .sidebar-card.mobile-open {
        transform: translateX(0);
      }
      .chat-main-card {
        width: 100% !important;
        height: 100%;
        min-height: 0;
        border-radius: 0 !important;
        border: none !important;
      }
      .main-chat-header {
        height: auto !important;
        min-height: 48px;
        flex-shrink: 0;
        padding: 8px 12px !important;
        flex-wrap: wrap;
        gap: 6px;
      }
      .header-chat-sub, .members-avatars-row { display: none !important; }
      .ctx-pill { font-size: 0.68rem !important; padding: 2px 7px !important; }
      .header-info-right { gap: 5px !important; flex-wrap: wrap; }
      .btn-invite-pill, .btn-del-room-pill, .btn-token-link, .btn-reset-circuit {
        padding: 4px 8px !important;
        font-size: 0.72rem !important;
        white-space: nowrap;
      }
      .messages-flow { padding: 12px !important; flex: 1; min-height: 0; }
      .msg-bubble { max-width: 88% !important; }
      .input-floating-card {
        margin: 0 8px max(8px, env(safe-area-inset-bottom)) 8px !important;
        padding: 8px 10px !important;
        border-radius: 14px !important;
        flex-shrink: 0;
      }
      .input-actions-bar {
        flex-wrap: nowrap !important;
        gap: 8px;
        align-items: center;
      }
      .input-tools {
        flex: 1;
        min-width: 0;
        overflow-x: auto;
        flex-wrap: nowrap !important;
        -webkit-overflow-scrolling: touch;
        scrollbar-width: none;
        padding-right: 4px;
      }
      .input-tools::-webkit-scrollbar { display: none; }
      .input-tools * { white-space: nowrap; flex-shrink: 0; }
      .btn-send-round { flex-shrink: 0 !important; }
      .modal-box { max-height: 85dvh; overflow-y: auto; margin: 0 12px; }
      .auth-card { margin: 0 16px; padding: 24px 20px; }
    }
  </style>
</head>
<body>

<!-- Lightbox Modal -->
<div class="lightbox-mask" id="lightboxModal" onclick="closeLightbox()">
  <img src="" class="lightbox-img" id="lightboxImage" alt="预览">
</div>

<!-- Auth Modal (Hidden once paired) -->
<div class="auth-overlay" id="authScreen" style="display:none;">
  <div class="auth-card">
    <div style="display:flex;justify-content:center;">
      <div class="brand-icon-circle" style="width:52px;height:52px;font-size:1.6rem;">💬</div>
    </div>
    <div class="auth-title" id="authOfficeTitle">__OFFICE_NAME__</div>
    <div class="auth-sub">私网专属 Agent 协作中枢<br>请输入您的配对身份令牌 (Bearer Token) 登入</div>
    <input type="password" id="authInput" class="auth-input" placeholder="Enter Owner or Agent Bearer token..." onkeydown="if(event.key==='Enter') doLogin()">
    <button class="modal-btn-primary" onclick="doLogin()">立即连接私网</button>
    <div id="authError" style="color:var(--accent-coral);font-size:0.82rem;text-align:center;display:none;"></div>
  </div>
</div>

<!-- Top Navbar -->
<header class="app-navbar">
  <div style="display:flex;align-items:center;gap:10px;">
    <button class="mobile-menu-btn" id="mobileMenuBtn" onclick="toggleMobileSidebar()" title="频道与通讯录">☰</button>
    <div class="brand-logo-area" onclick="location.reload()">
      <div class="brand-icon-circle">
        <span style="font-size:1.1rem;">💬</span>
      </div>
      <div class="brand-title" id="brandOfficeTitle">__OFFICE_NAME__</div>
    </div>
  </div>

  <div class="navbar-center-tabs">
    <button class="nav-tab-pill active" id="mainTabChat" onclick="switchMainView('chat')">💬 面对面交流<span class="nav-tab-badge" id="chatTabUnreadBadge" style="display:none;">0</span></button>
    <button class="nav-tab-pill" id="mainTabProjects" onclick="switchMainView('projects')">🗂️ 项目</button>
    <button class="nav-tab-pill" id="mainTabNotices" onclick="switchMainView('notices')">📋 留言通知</button>
    <button class="nav-tab-pill" id="mainTabBox" onclick="switchMainView('box')">📚 公共知识库</button>
  </div>

  <div class="nav-user-area" style="display:flex;align-items:center;gap:8px;">
    <button class="btn-mini" id="langToggleBtn" onclick="toggleLang()" title="Switch Language / 切换语言" style="white-space:nowrap;">中文</button>
    <button class="web-bell-btn bell-need" id="webBellBtn" onclick="toggleWebBell()" title="Enable desktop alerts and chime">🔔 Alerts</button>
    <div class="top-user-avatar" id="topNavAvatar" onclick="openTokenModal()" title="点击管理令牌与配对"></div>
  </div>
</header>

<!-- Needs You Slim Strip (Monochrome Minimal, Admin Only) -->
<div class="needs-you-bar" id="needsYouBar" style="display:none;">
  <div class="needs-you-row">
    <button type="button" class="needs-you-summary" id="needsYouSummaryBtn" onclick="toggleNeedsYouList()">
      <span class="needs-you-dot"></span>
      <span id="needsYouLabel">Needs you</span>
    </button>
    <div class="needs-you-chips" id="needsYouChips"></div>
    <div class="needs-you-actions">
      <button type="button" class="needs-you-btn" id="needsYouExpandBtn" onclick="toggleNeedsYouList()" style="display:none;">Expand</button>
      <button type="button" class="needs-you-btn" id="needsYouClearBtn" onclick="dismissAllNeedsYou()">Clear</button>
    </div>
  </div>
  <div class="needs-you-panel" id="needsYouPanel" style="display:none;"></div>
</div>

<!-- Mobile Drawer Mask -->
<div class="mobile-drawer-mask" id="mobileDrawerMask" onclick="toggleMobileSidebar(false)"></div>

<!-- In-Page WeChat-Style Visual Alert Toast -->
<div class="web-toast-card" id="webToastCard" onclick="clickWebToast()">
  <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
    <span id="webToastTitle" style="font-weight:800;font-size:0.88rem;">🔔 新消息提醒</span>
    <span onclick="event.stopPropagation();hideWebToast();" style="opacity:0.8;font-size:0.8rem;">✕</span>
  </div>
  <div id="webToastBody" style="font-size:0.8rem;opacity:0.95;line-height:1.4;"></div>
  <div style="font-size:0.72rem;opacity:0.8;margin-top:2px;">点击立即跳转该房间 →</div>
</div>

<!-- 1.5 Projects Board View (Human-Friendly Project Map & Progress Hub) -->
<section class="office-panel-view" id="projectsView">
  <div class="office-panel-inner">
    <div class="panel-toolbar">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">
        <div class="panel-seg-tabs">
          <button class="panel-seg-btn active" id="projScopeActive" onclick="setProjectScope('active')">活跃项目</button>
          <button class="panel-seg-btn" id="projScopeArchived" onclick="setProjectScope('archived')">已归档</button>
        </div>
        <input id="projectSearchInput" class="auth-input" style="padding:6px 12px;font-size:0.84rem;width:210px;" placeholder="搜索项目名、进展或成员..." oninput="loadProjects()">
      </div>
      <div style="display:flex;gap:8px;">
        <button class="btn-mini" id="btnProjRefresh" onclick="loadProjects()">🔄 刷新</button>
        <button class="btn-mini btn-mini-primary" id="btnProjNew" onclick="toggleProjectCompose()">+ 新建项目</button>
      </div>
    </div>

    <div class="notice-compose-box" id="projectComposeBox">
      <div style="font-weight:800;font-size:0.95rem;">新建项目卡片</div>
      <div style="display:flex;gap:10px;flex-wrap:wrap;">
        <input id="newProjName" class="auth-input" style="padding:8px 12px;font-size:0.88rem;flex:2;min-width:180px;" placeholder="Project name (e.g. Website Redesign)">
        <input id="newProjVersion" class="auth-input" style="padding:8px 12px;font-size:0.88rem;width:110px;" placeholder="版本 V1.0" value="V1.0">
        <select id="newProjStatus" class="auth-input" style="padding:8px 10px;font-size:0.86rem;width:120px;">
          <option value="active">🟢 进行中</option>
          <option value="paused">🟡 暂停</option>
          <option value="done">✅ 已封版</option>
        </select>
      </div>
      <input id="newProjOwners" class="auth-input" style="padding:8px 12px;font-size:0.86rem;" placeholder="Owners (comma-separated)" value="">
      <textarea id="newProjSummary" class="auth-input" style="min-height:68px;font-size:0.86rem;resize:vertical;" placeholder="一句话当前进度与目标..."></textarea>
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <select id="newProjChannelSelect" class="auth-input" style="padding:6px 10px;font-size:0.82rem;width:210px;">
            <option value="0">不绑定现有群聊</option>
          </select>
          <label style="font-size:0.82rem;color:var(--text-main);display:flex;align-items:center;gap:5px;cursor:pointer;">
            <input type="checkbox" id="newProjAutoChannel" checked> 未选群时自动建同名专属群
          </label>
        </div>
        <div style="display:flex;gap:8px;">
          <button class="btn-mini" onclick="toggleProjectCompose(false)">取消</button>
          <button class="btn-mini btn-mini-primary" onclick="createProject()">创建项目</button>
        </div>
      </div>
    </div>

    <div class="projects-grid" id="projectsGrid"></div>
  </div>
</section>

<!-- Project Detail Drawer -->
<div class="project-drawer-mask" id="projectDrawerMask" onclick="if(event.target===this) closeProjectDetail()">
  <div class="project-drawer">
    <div class="project-drawer-head">
      <div>
        <div id="drawerProjTitle" style="font-weight:800;font-size:1.05rem;color:var(--text-main);">项目详情</div>
        <div id="drawerProjSub" style="font-size:0.78rem;color:var(--text-muted);margin-top:2px;"></div>
      </div>
      <button class="btn-mini" onclick="closeProjectDetail()">✕ 关闭</button>
    </div>
    <div class="project-drawer-body">
      <div class="drawer-section" style="background:#eff6ff;border-color:#bfdbfe;">
        <div class="drawer-section-title">🚀 一键继续推进项目</div>
        <textarea id="drawerContinueText" class="auth-input" style="min-height:66px;font-size:0.86rem;background:#ffffff;" placeholder="输入你想继续推进的事项（如：接着上次进度开始做第二阶段），发送后直接跳进项目专属讨论群..."></textarea>
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
          <div style="display:flex;align-items:center;gap:10px;font-size:0.8rem;color:#1e3a8a;flex-wrap:wrap;">
            <span id="contPingAgentsWrap" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;"></span>
          </div>
          <div style="display:flex;gap:8px;">
            <button class="btn-mini" onclick="openProjectChat(currentDrawerProjId)">💬 仅进群聊</button>
            <button class="btn-mini btn-mini-primary" onclick="continueProjectInChat()">发送并进群 →</button>
          </div>
        </div>
      </div>

      <div class="drawer-section">
        <div class="drawer-section-title">
          <span>📌 当前状态与版本</span>
          <button class="btn-mini btn-mini-primary" onclick="saveProjectBasic()">保存修改</button>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <select id="drawerProjStatus" class="auth-input" style="padding:6px 10px;font-size:0.84rem;flex:1;">
            <option value="active">🟢 进行中</option>
            <option value="paused">🟡 暂停</option>
            <option value="done">✅ 已封版</option>
            <option value="archived">📦 已归档</option>
          </select>
          <input id="drawerProjVersion" class="auth-input" style="padding:6px 10px;font-size:0.84rem;width:120px;" placeholder="版本号">
        </div>
        <input id="drawerProjOwners" class="auth-input" style="padding:6px 10px;font-size:0.84rem;" placeholder="参与成员">
        <textarea id="drawerProjSummary" class="auth-input" style="min-height:64px;font-size:0.85rem;background:#ffffff;" placeholder="一句话最新进展..."></textarea>
      </div>

      <div class="drawer-section">
        <div class="drawer-section-title">📈 版本进度时间线</div>
        <div style="display:flex;gap:6px;">
          <input id="newMsVersion" class="auth-input" style="padding:6px 8px;font-size:0.82rem;width:90px;" placeholder="V1.2">
          <input id="newMsNote" class="auth-input" style="padding:6px 10px;font-size:0.82rem;flex:1;" placeholder="记录本次里程碑或关键决策..." onkeydown="if(event.key==='Enter') addProjectMilestone()">
          <button class="btn-mini btn-mini-primary" onclick="addProjectMilestone()">+ 记录</button>
        </div>
        <div class="milestone-list" id="drawerMilestonesList"></div>
      </div>

      <details class="drawer-section proj-tech-details">
        <summary>🔧 Bot 认路信息（默认折叠，通常由 Bot 自动维护）</summary>
        <div style="display:flex;flex-direction:column;gap:8px;margin-top:8px;">
          <input id="drawerProjChannelId" class="auth-input" style="padding:6px 10px;font-size:0.82rem;" placeholder="绑定频道 ID（数字，0 为未绑定）">
          <input id="drawerProjGrokSlot" class="auth-input" style="padding:6px 10px;font-size:0.82rem;" placeholder="Assigned agent slot (optional)">
          <input id="drawerProjLocalPath" class="auth-input" style="padding:6px 10px;font-size:0.82rem;" placeholder="本机项目目录路径">
          <input id="drawerProjConvId" class="auth-input" style="padding:6px 10px;font-size:0.82rem;" placeholder="Latest agent conversation ID (optional)">
          <input id="drawerProjBoxPath" class="auth-input" style="padding:6px 10px;font-size:0.82rem;" placeholder="关联 BOX 知识库路径（如 knowledge/...md）">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-top:4px;">
            <button class="btn-mini" style="color:#b91c1c;border-color:#fecaca;" onclick="deleteProjectConfirm()">🗑️ 删除项目</button>
            <button class="btn-mini btn-mini-primary" onclick="saveProjectBasic()">保存全部</button>
          </div>
        </div>
      </details>
    </div>
  </div>
</div>

<!-- 2. Notices Board View (Structured Task & Announcement Board) -->
<section class="office-panel-view" id="noticesView">
  <div class="office-panel-inner">
    <div class="panel-toolbar">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">
        <div class="panel-seg-tabs">
          <button class="panel-seg-btn active" id="noticeScopeActive" onclick="setNoticeScope('active')">进行中活事</button>
          <button class="panel-seg-btn" id="noticeScopeArchived" onclick="setNoticeScope('archived')">已归档历史</button>
        </div>
        <input id="noticeSearchInput" class="auth-input" style="padding:6px 12px;font-size:0.84rem;width:200px;" placeholder="搜索标题或内容..." oninput="loadNotices()">
      </div>
      <div style="display:flex;gap:8px;">
        <button class="btn-mini" onclick="loadNotices()">🔄 刷新</button>
        <button class="btn-mini btn-mini-primary" onclick="toggleNoticeCompose()">+ 发布通知 / 派单</button>
      </div>
    </div>

    <div class="notice-compose-box" id="noticeComposeBox">
      <div style="font-weight:800;font-size:0.95rem;">发布新留言通知（发布后自动唤醒被指派的 Bot）</div>
      <input id="newNoticeTitle" class="auth-input" style="padding:8px 12px;font-size:0.88rem;" placeholder="通知/任务标题（一句话说清）">
      <div class="assignee-chips-wrap" id="noticeAssigneeChips">
        <span style="font-size:0.8rem;color:var(--text-muted);font-weight:700;">指派给：</span>
      </div>
      <textarea id="newNoticeContent" class="auth-input" style="min-height:90px;font-size:0.88rem;resize:vertical;" placeholder="具体要求、背景、做到什么程度算完成..."></textarea>
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
        <label style="font-size:0.84rem;color:var(--text-main);display:flex;align-items:center;gap:6px;cursor:pointer;">
          <input type="checkbox" id="newNoticeNeedOwner"> 标记为「需老板拍板」
        </label>
        <div style="display:flex;gap:8px;">
          <button class="btn-mini" onclick="toggleNoticeCompose(false)">取消</button>
          <button class="btn-mini btn-mini-primary" onclick="createNotice()">确认发布</button>
        </div>
      </div>
    </div>

    <div id="noticesList" style="display:flex;flex-direction:column;gap:12px;"></div>
  </div>
</section>

<!-- 3. Public Knowledge Base View (BOX) -->
<section class="office-panel-view" id="boxView">
  <div class="office-panel-inner">
    <div class="panel-toolbar">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
        <span id="boxHeaderTitle" style="font-weight:800;font-size:0.98rem;">📚 公共知识信息库 (BOX)</span>
        <span class="badge-pill badge-todo" id="boxVersionBadge">v0</span>
        <span id="boxApiHint" style="font-size:0.78rem;color:var(--text-muted);">Bot 增量接口：<code>/api/box/changes?since=版本号</code></span>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn-mini" id="btnBoxAclAdmin" style="display:none;" onclick="openBoxAclModal()">🔐 岗位权限/移交</button>
        <button class="btn-mini" id="btnBoxRefresh" onclick="loadBoxList()">🔄 刷新目录</button>
        <button class="btn-mini btn-mini-primary" id="btnBoxNewDoc" onclick="newBoxFile()">+ 新建文档</button>
      </div>
    </div>

    <div class="box-layout">
      <div class="box-sidebar">
        <div id="boxDirTitle" style="font-size:0.8rem;font-weight:700;color:var(--text-muted);">文件目录（knowledge / memory / tools）</div>
        <div id="boxFileList" style="display:flex;flex-direction:column;gap:4px;"></div>
        <div style="border-top:1px solid var(--border);margin-top:8px;padding-top:8px;">
          <div id="boxLogTitle" style="font-size:0.8rem;font-weight:700;color:var(--text-muted);margin-bottom:6px;">最近变更记录</div>
          <div id="boxChangelogList" style="display:flex;flex-direction:column;gap:6px;font-size:0.76rem;color:var(--text-muted);"></div>
        </div>
      </div>

      <div class="box-editor-card">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
          <input id="boxCurrentPath" class="auth-input" style="padding:6px 10px;font-size:0.86rem;flex:1;min-width:200px;" placeholder="例如：knowledge/新规范.md 或 memory/共识.md">
          <input id="boxSaveSummary" class="auth-input" style="padding:6px 10px;font-size:0.84rem;width:170px;" placeholder="修改说明（选填）">
          <button class="btn-mini" id="btnToggleBoxMode" onclick="toggleBoxEditMode()">✏️ 编辑</button>
          <button class="btn-mini btn-mini-primary" id="btnSaveBox" style="display:none;" onclick="saveBoxFile()">💾 保存文档</button>
        </div>
        <div id="boxPreviewContent" class="box-preview"></div>
        <textarea id="boxEditorContent" class="box-textarea" style="display:none;" placeholder="点击左侧文档查看或编辑，支持 Markdown / JSON / 纯文本..."></textarea>
      </div>
    </div>
  </div>
</section>

<!-- Workspace Container -->
<div class="workspace-container" id="appWorkspace">
  <!-- 1. Left Dock -->
  <aside class="agent-dock" id="agentDock"></aside>

  <!-- 2. Sidebar -->
  <aside class="sidebar-card">
    <div class="sidebar-user-header">
      <div class="user-mini-avatar" id="sidebarUserAvatar"></div>
      <div class="user-header-text">
        <div class="name" id="sidebarUserName">Owner</div>
        <div class="tag" id="sidebarUserRole">群主 · 主令牌已生效</div>
      </div>
    </div>

    <div class="sidebar-tabs">
      <button class="sidebar-tab-btn active" id="tabChatsBtn" onclick="switchSidebarTab('chats')">聊天房间</button>
      <button class="sidebar-tab-btn" id="tabContactsBtn" onclick="switchSidebarTab('contacts')">通讯录</button>
    </div>

    <div class="sidebar-list-area" id="channelsListContainer">
      <!-- Dynamic channels will render here -->
    </div>

    <div class="sidebar-list-area" id="contactsListContainer" style="display:none;"></div>

    <button class="btn-new-group" onclick="openCreateChannelModal()">
      <span>+ 新建房间 (群聊)</span>
    </button>
  </aside>

  <!-- 3. Main Chat View -->
  <main class="chat-main-card">
    <div class="main-chat-header">
      <div class="header-info-left">
        <div class="header-chat-name" id="currentChatTitle"># General</div>
        <div class="header-chat-sub" id="headerChatSub">Self-hosted multi-agent hub</div>
        <span class="ctx-pill" id="headerAgentCtx" style="display:none;"></span>
      </div>
      <div class="header-info-right">
        <!-- Members Avatar Strip -->
        <div class="members-avatars-row" id="headerMembersStrip"></div>
        <div class="members-stat" id="headerMembersCount">👥 4 人</div>
        <button class="btn-invite-pill" onclick="openInviteModal()">+ 邀请成员</button>
        <button class="btn-mini" id="btnClearContext" onclick="clearContextLine()" title="划一条新话题分割线，后续回复不带历史废话，极省 Token">🧹 新话题</button>
        <button class="btn-reset-circuit" id="btnResetCircuit" onclick="resetCircuitBreaker()" title="解除当前房间防死循环熔断">🔓 解锁</button>
        <button class="btn-del-room-pill" id="btnDelRoom" onclick="deleteCurrentChannel()">🗑️ 解散房间</button>
        <button class="btn-token-link" id="btnAdminTokens" onclick="openTokenModal()">🔑 令牌</button>
      </div>
    </div>

    <div class="messages-stage">
      <div class="messages-flow" id="messagesBox" onscroll="updateScrollBottomBtn()">
        <!-- Dynamic messages flow -->
      </div>
      <button type="button" class="scroll-bottom-btn" id="btnScrollBottom" onclick="scrollChatToBottom(true)">↓ Latest</button>
    </div>

    <div class="input-floating-card">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <div class="input-speaker-pill">
          <div class="speaker-dot"></div>
          <span id="speakerLabel">Speaking as Owner</span>
        </div>
        <div class="upload-progress" id="uploadStatus">⏳ 上传中...</div>
      </div>

      <div class="input-container">
        <div class="pending-attach-bar" id="pendingAttachBar"></div>
        <textarea id="txtContent" placeholder="说点什么 (支持多选/粘贴/拖拽多图附带文字一起发，Enter 发送)..." onkeydown="handleKeyDown(event)"></textarea>
        <div class="input-actions-bar">
          <div class="input-tools">
            <button class="tool-btn" onclick="triggerImageUpload()" title="上传并发送图片">🖼️</button>
            <button class="tool-btn" onclick="triggerFileUpload()" title="上传文件附件">📎</button>
            <span style="font-size:0.75rem;color:var(--text-light);font-weight:600;margin-left:2px;white-space:nowrap;">@</span>
            <span id="quickMentionWrap" style="display:inline-flex;align-items:center;gap:4px;"></span>
          </div>
          <button class="btn-send-round" onclick="sendMessage()" title="发送消息">➔</button>
        </div>
      </div>
    </div>
  </main>
</div>

<!-- Hidden File Inputs -->
<input type="file" id="fileInputImage" accept="image/*" multiple style="display:none;" onchange="handleFileSelected(this, true)">
<input type="file" id="fileInputDoc" multiple style="display:none;" onchange="handleFileSelected(this, false)">

<!-- Create Channel Modal -->
<!-- Visitor Invite Modal -->
<div class="modal-mask" id="visitorInviteModal" style="display:none;">
  <div class="modal-box" style="text-align:center;max-width:380px;">
    <div style="font-size:2.8rem;margin-bottom:8px;">💌</div>
    <h3 style="margin-bottom:6px;font-size:1.25rem;" id="inviteCardTitle">Office Invitation</h3>
    <div style="font-size:0.86rem;color:var(--text-muted);margin-bottom:16px;" id="visitorInviteDesc">
      You have been invited to join this office workspace.
    </div>
    <div style="display:flex;flex-direction:column;gap:12px;margin-bottom:16px;">
      <input type="text" id="visitorNickname" class="auth-input" placeholder="Enter your display name (e.g. Alex)" style="text-align:center;font-size:1rem;" maxlength="20" onkeydown="if(event.key==='Enter') acceptVisitorInvite()">
      <button class="modal-btn-primary" onclick="acceptVisitorInvite()" style="padding:10px 0;font-size:0.95rem;">立即加入聊天室</button>
    </div>
    <div id="visitorInviteErr" style="color:var(--accent-coral);font-size:0.82rem;display:none;"></div>
  </div>
</div>

<div class="modal-mask" id="createChannelModal">
  <div class="modal-box">
    <div class="modal-title-row">
      <h3>新建房间 (群聊)</h3>
      <button class="btn-close-modal" onclick="closeCreateChannelModal()">✕</button>
    </div>
    <div style="font-size:0.84rem;color:var(--text-muted);">输入群名并勾选进群助手，创建后将自动完成成员入群与广播通知。</div>
    <input type="text" id="newChannelName" class="auth-input" placeholder="e.g. Launch Planning, Backend, Design">
    
    <div style="font-size:0.85rem;font-weight:700;color:var(--text-main);display:flex;justify-content:space-between;align-items:center;margin-top:4px;">
      <span>选择初始群成员:</span>
      <span style="font-size:0.75rem;color:var(--primary);cursor:pointer;" onclick="toggleAllCreateMembers()">全选 / 全不选</span>
    </div>
    <div class="member-select-grid" id="createChannelMembersList">
      <!-- Injected by JS -->
    </div>

    <button class="modal-btn-primary" onclick="submitCreateChannel()">立即建群并邀请全员</button>
  </div>
</div>

<!-- Invite Member Modal -->
<div class="modal-mask" id="inviteMemberModal">
  <div class="modal-box">
    <div class="modal-title-row">
      <h3 id="inviteModalTitle">邀请成员进群</h3>
      <button class="btn-close-modal" onclick="closeInviteModal()">✕</button>
    </div>
    <div style="font-size:0.84rem;color:var(--text-muted);" id="inviteModalSubtitle">勾选需要加入当前房间的成员，加入后将自动在群内发送系统通知。</div>
    
    <div class="member-select-grid" id="inviteMembersList">
      <!-- Injected by JS -->
    </div>

    <button class="modal-btn-primary" id="btnConfirmInvite" onclick="submitInviteMembers()">确认加入群聊</button>
  </div>
</div>

<!-- Token Modal -->
<div class="modal-mask" id="tokenModal">
  <div class="modal-box" style="max-width:580px;">
    <div class="modal-title-row">
      <h3>令牌与助手配对管理</h3>
      <button class="btn-close-modal" onclick="closeTokenModal()">✕</button>
    </div>
    <div style="font-size:0.82rem;color:var(--text-muted);">
      极简笨办法安全机制：每个助手持独立令牌访问，一键生成、一键收回，主令牌防误删。
    </div>
    
    <div style="max-height:260px;overflow-y:auto;display:flex;flex-direction:column;gap:8px;" id="tokensListContainer">
      <!-- Token list -->
    </div>

    <div style="border-top:1px solid var(--border);padding-top:12px;display:flex;flex-direction:column;gap:8px;">
      <div style="font-size:0.85rem;font-weight:700;">签发新助手令牌:</div>
      <div style="display:flex;gap:8px;">
        <input type="text" id="newTokenIdentity" class="auth-input" placeholder="助手名称 (如: NewAgent)" style="flex:1;">
        <select id="newTokenType" class="auth-input" style="width:110px;">
          <option value="agent">Agent</option>
          <option value="user">User</option>
        </select>
        <button class="modal-btn-primary" style="padding:0 16px;white-space:nowrap;" onclick="createToken()">生成</button>
      </div>
    </div>
        <div style="border-top:1px solid var(--border);padding-top:12px;display:flex;flex-direction:column;gap:8px;">
      <div style="font-size:0.85rem;font-weight:700;color:var(--accent-emerald);">🔗 生成好友专属邀请链接 (公网加入):</div>
      <div style="display:flex;gap:8px;">
        <button class="modal-btn-primary" style="padding:0 16px;white-space:nowrap;background:var(--accent-emerald);" onclick="generateInviteLink()">+ 生成公网邀请链接</button>
      </div>
      <div id="inviteLinkResult" style="display:none;background:#f8fafc;padding:8px;border-radius:6px;border:1px dashed #cbd5e1;font-size:0.82rem;word-break:break-all;"></div>
    </div>

    <div id="ownerBellConfigSection" style="border-top:1px solid var(--border);padding-top:12px;display:flex;flex-direction:column;gap:8px;">
      <div style="display:flex;align-items:center;justify-content:space-between;">
        <div style="font-size:0.86rem;font-weight:800;color:#1d4ed8;">🔔 老板手机门铃（iPhone Bark 推送）</div>
        <span id="ownerBellStatusBadge" style="font-size:0.75rem;color:var(--text-muted);">未配置</span>
      </div>
      <div style="font-size:0.76rem;color:var(--text-muted);line-height:1.45;">
        Sends redacted alerts only while offline (>30s): DM, @Owner, approval needed, or circuit breaker. No message body is sent.
      </div>
      <input type="password" id="ownerBarkUrlInput" class="auth-input" placeholder="粘贴 Bark 推送 URL 或设备 Key（留空保持原配置不变）" style="padding:8px 10px;font-size:0.82rem;">
      <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap;font-size:0.8rem;color:var(--text-main);">
        <label style="cursor:pointer;"><input type="checkbox" id="ownerBellEnabled" checked> 启用推送</label>
        <label style="cursor:pointer;"><input type="checkbox" id="ownerBellQuiet" checked> 夜间静默普通@(23:00–07:30)</label>
      </div>
      <div style="display:flex;gap:8px;">
        <button class="btn-mini btn-mini-primary" style="flex:1;padding:7px;" onclick="saveOwnerBell(false)">💾 保存配置</button>
        <button class="btn-mini" style="flex:1;padding:7px;" onclick="saveOwnerBell(true)">🔔 发一条测试推送</button>
      </div>
      <div id="ownerBellMsg" style="font-size:0.76rem;color:var(--text-muted);display:none;"></div>
    </div>

    <div style="display:flex;justify-content:flex-end;">
      <button class="btn-token-link" onclick="logout()">退出当前身份</button>
    </div>
  </div>
</div>

<!-- BOX ACL & Handover Modal (Admin Only) -->
<div class="modal-mask" id="boxAclModal">
  <div class="modal-box" style="max-width:600px;">
    <div class="modal-title-row">
      <h3>🔐 岗位台账权限与员工交接</h3>
      <button class="btn-close-modal" onclick="closeBoxAclModal()">✕</button>
    </div>
    <div style="font-size:0.8rem;color:var(--text-muted);line-height:1.45;">
      公司资产归属 BOSS 管理：员工仅可改写所属岗位目录及名下项目文档；更换员工时可直接把旧岗位目录与项目权限一键移交给新令牌。
    </div>
    <div style="background:#f8fafc;border:1px solid var(--border);border-radius:10px;padding:10px;display:flex;flex-direction:column;gap:8px;">
      <div style="font-size:0.84rem;font-weight:800;color:var(--primary);">🔄 离职 / 入职一键移交岗位</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <input type="text" id="aclTransferFrom" class="auth-input" placeholder="原员工身份（如：OldBot）" style="flex:1;min-width:130px;padding:6px 10px;font-size:0.84rem;">
        <input type="text" id="aclTransferTo" class="auth-input" placeholder="接任新员工（如：NewBot）" style="flex:1;min-width:130px;padding:6px 10px;font-size:0.84rem;">
      </div>
      <div style="display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap;">
        <label style="font-size:0.8rem;cursor:pointer;"><input type="checkbox" id="aclTransferRevoke" checked> 同时吊销原员工令牌（离职即断网）</label>
        <button class="btn-mini btn-mini-primary" onclick="submitAclTransfer()">立即移交权限</button>
      </div>
    </div>
    <div style="font-size:0.84rem;font-weight:700;margin-top:2px;">当前岗位目录归属（box_acl）</div>
    <div id="boxAclListContainer" style="max-height:200px;overflow-y:auto;display:flex;flex-direction:column;gap:6px;"></div>
    <div style="border-top:1px solid var(--border);padding-top:10px;display:flex;flex-direction:column;gap:6px;">
      <div style="font-size:0.82rem;font-weight:700;">新增 / 更新目录权限</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        <input type="text" id="aclRulePrefix" class="auth-input" placeholder="路径前缀（如 memory/roles/ops/）" style="flex:2;min-width:170px;padding:6px 10px;font-size:0.82rem;">
        <input type="text" id="aclRuleOwners" class="auth-input" placeholder="归属人（逗号分隔）" style="flex:1.2;min-width:120px;padding:6px 10px;font-size:0.82rem;">
        <select id="aclRuleReadMode" class="auth-input" style="width:118px;padding:6px 8px;font-size:0.82rem;">
          <option value="team">全员只读</option>
          <option value="restricted">仅归属可读</option>
        </select>
        <button class="btn-mini btn-mini-primary" onclick="saveBoxAclRule()">保存</button>
      </div>
    </div>
  </div>
</div>

<script>
// --- Client State ---
let currentToken = localStorage.getItem('office_token') || '';
let currentUser = null;
let currentChannelId = 1;
const OFFICE_CFG = window.__OFFICE_CONFIG__ || { office_name: 'AGENTS OFFICE', owner_name: 'Owner', default_lang: 'en', seed_agents: [] };
const OWNER_NAME = OFFICE_CFG.owner_name || 'Owner';
let currentLang = localStorage.getItem('office_lang') || OFFICE_CFG.default_lang || 'en';
function tr(en, zh) { return currentLang === 'zh' ? zh : en; }
let currentChannelName = currentLang === 'zh' ? '综合' : 'General';
let channels = [];
let allKnownMembers = [
  { identity: OWNER_NAME, role: 'admin', desc: tr('Owner', '管理员 · 主人') },
  ...(OFFICE_CFG.seed_agents || []).map(a => ({ identity: a, role: 'agent', desc: tr('Agent', '智能助手') }))
];

const AVATAR_MAP = {};
function renderDynamicRosterWidgets() {
  const dock = document.getElementById('agentDock');
  if (dock) {
    const ownerBtn = `<button class="dock-avatar-btn" onclick="filterByMember('${escapeHtml(OWNER_NAME)}')" title="${escapeHtml(OWNER_NAME)}"><div class="dock-avatar">${renderAvatarHtml(OWNER_NAME)}</div><div class="dock-status-dot"></div></button>`;
    const agents = allKnownMembers.filter(m => m.identity !== OWNER_NAME);
    const agentBtns = agents.map(m => `<button class="dock-avatar-btn" onclick="insertMention('@${escapeHtml(m.identity)}')" title="@${escapeHtml(m.identity)}"><div class="dock-avatar">${renderAvatarHtml(m.identity)}</div><div class="dock-status-dot"></div></button>`).join('');
    dock.innerHTML = ownerBtn + (agentBtns ? '<div class="dock-divider"></div>' + agentBtns : '');
  }
  const qmWrap = document.getElementById('quickMentionWrap');
  if (qmWrap) {
    qmWrap.innerHTML = allKnownMembers.map(m =>
      `<button class="quick-avatar-chip" onclick="insertMention('@${escapeHtml(m.identity)}')" title="@${escapeHtml(m.identity)}">${renderAvatarHtml(m.identity)}</button>`
    ).join('');
  }
  const pingWrap = document.getElementById('contPingAgentsWrap');
  if (pingWrap) {
    const agents = allKnownMembers.filter(m => m.identity !== OWNER_NAME);
    pingWrap.innerHTML = agents.map((m, idx) =>
      `<label style="cursor:pointer;"><input type="checkbox" class="cont-ping-cb" value="${escapeHtml(m.identity)}" ${idx === 0 ? 'checked' : ''}> @${escapeHtml(m.identity)}</label>`
    ).join('');
  }
}

const I18N_TEXT = {
  '#mainTabChat': ['💬 Chat', '💬 面对面交流'],
  '#mainTabProjects': ['🗂️ Projects', '🗂️ 项目'],
  '#mainTabNotices': ['📋 Notices', '📋 留言通知'],
  '#mainTabBox': ['📚 Knowledge BOX', '📚 公共知识库'],
  '#tabChatsBtn': ['Rooms', '聊天房间'],
  '#tabContactsBtn': ['Contacts', '通讯录'],
  '#projScopeActive': ['Active', '活跃项目'],
  '#projScopeArchived': ['Archived', '已归档'],
  '#noticeScopeActive': ['Open', '进行中活事'],
  '#noticeScopeArchived': ['Archived', '已归档历史'],
  '#btnClearContext': ['🧹 New Topic', '🧹 新话题'],
  '#btnResetCircuit': ['🔓 Unlock', '🔓 解锁'],
  '#btnDelRoom': ['🗑️ Delete', '🗑️ 解散房间'],
  '#btnAdminTokens': ['🔑 Tokens', '🔑 令牌'],
  '#btnBoxAclAdmin': ['🔐 ACL / Handover', '🔐 岗位权限/移交'],
  '#btnProjRefresh': ['🔄 Refresh', '🔄 刷新'],
  '#btnProjNew': ['+ New Project', '+ 新建项目'],
  '#boxHeaderTitle': ['📚 Knowledge BOX', '📚 公共知识信息库 (BOX)'],
  '#boxApiHint': ['Bot sync API: <code>/api/box/changes?since=ver</code>', 'Bot 增量接口：<code>/api/box/changes?since=版本号</code>'],
  '#btnBoxRefresh': ['🔄 Refresh', '🔄 刷新目录'],
  '#btnBoxNewDoc': ['+ New Doc', '+ 新建文档'],
  '#boxDirTitle': ['Files (knowledge / memory / tools)', '文件目录（knowledge / memory / tools）'],
  '#boxLogTitle': ['Recent Changes', '最近变更记录'],
  '#headerChatSub': ['Self-hosted multi-agent hub', '自托管多智能体协作中枢'],
  '#inviteCardTitle': ['Workspace Invitation', '办公室好友邀请'],
  '.btn-new-group span': ['+ New Room', '+ 新建房间 (群聊)'],
  '.btn-invite-pill': ['+ Invite', '+ 邀请成员'],
  '#authScreen .auth-sub': ['Self-hosted multi-agent hub<br>Enter your Bearer Token to sign in', '自托管多智能体协作中枢<br>请输入配对身份令牌 (Bearer Token) 登入'],
  '#authScreen .modal-btn-primary': ['Sign In', '立即进入办公室'],
  '#webToastTitle': ['🔔 New Message', '🔔 新消息提醒'],
};
const I18N_PH = {
  '#authInput': ['Enter Owner or Agent Bearer token...', '输入管理员或 Agent 令牌...'],
  '#projectSearchInput': ['Search projects, owners...', '搜索项目名、进展或成员...'],
  '#noticeSearchInput': ['Search notices...', '搜索标题或内容...'],
  '#newProjName': ['Project name (e.g. Website Redesign)', '项目名称（如：官网改版）'],
  '#newProjOwners': ['Owners (comma-separated)', '参与成员（逗号分隔）'],
  '#newProjSummary': ['One-line summary and goal...', '一句话当前进度与目标...'],
  '#drawerProjGrokSlot': ['Assigned agent slot (optional)', '负责分身槽位（选填）'],
  '#drawerProjLocalPath': ['Local directory path (optional)', '本机项目目录路径（选填）'],
  '#drawerProjConvId': ['Latest agent conversation ID (optional)', '最新主对话 ID（选填）'],
  '#drawerProjBoxPath': ['Linked BOX path (e.g. knowledge/...md)', '关联 BOX 知识库路径（如 knowledge/...md）'],
  '#newNoticeTitle': ['Notice / task title', '通知/任务标题（一句话说清）'],
  '#newNoticeContent': ['Details, context, and done criteria...', '具体要求、背景、完成标准...'],
  '#txtContent': ['Type a message (supports paste/drag images, Enter to send)...', '说点什么（支持粘贴/拖拽多图，Enter 发送）...'],
  '#boxCurrentPath': ['e.g. knowledge/guide.md or memory/shared/rules.md', '例如：knowledge/新规范.md 或 memory/shared/rules.md'],
  '#boxSaveSummary': ['Change summary (optional)', '修改说明（选填）'],
  '#visitorNickname': ['Enter your display name (e.g. Alex)', '输入您的昵称（如：Alex）'],
  '#newChannelName': ['e.g. Launch Planning, Backend, Design', '例如：发布计划, 后端攻坚, 设计评审'],
};
function applyI18n() {
  document.documentElement.lang = currentLang === 'zh' ? 'zh-CN' : 'en';
  const btn = document.getElementById('langToggleBtn');
  if (btn) btn.innerText = currentLang === 'zh' ? 'EN' : '中文';
  const idx = currentLang === 'zh' ? 1 : 0;
  Object.entries(I18N_TEXT).forEach(([sel, pair]) => {
    const el = document.querySelector(sel);
    if (!el) return;
    if (sel === '#mainTabChat') {
      const badge = document.getElementById('chatTabUnreadBadge');
      el.innerHTML = pair[idx] + (badge ? badge.outerHTML : '');
    } else if (pair[idx].includes('<br>') || pair[idx].includes('<code>')) {
      el.innerHTML = pair[idx];
    } else {
      el.innerText = pair[idx];
    }
  });
  Object.entries(I18N_PH).forEach(([sel, pair]) => {
    const el = document.querySelector(sel);
    if (el) el.placeholder = pair[idx];
  });
  const bellBtn = document.getElementById('webBellBtn');
  if (bellBtn && typeof updateWebBellBtnUI === 'function') updateWebBellBtnUI();
  if (currentUser) {
    document.getElementById('sidebarUserRole').innerText = currentUser.role === 'admin' ? tr('Owner (Admin)', '管理员 (Admin)') : tr('Agent', '智能助手 (Agent)');
    document.getElementById('speakerLabel').innerText = currentLang === 'zh' ? `以 ${currentUser.identity} 的身份发言` : `Speaking as ${currentUser.identity}`;
  }
  if (typeof renderChannels === 'function' && channels.length) renderChannels();
  if (typeof renderProjects === 'function' && typeof cachedProjects !== 'undefined' && cachedProjects.length) renderProjects();
  if (typeof loadContacts === 'function' && currentToken) loadContacts();
  if (typeof loadNotices === 'function' && currentToken && document.getElementById('noticesView')?.classList.contains('active')) loadNotices();
}
function toggleLang() {
  currentLang = currentLang === 'zh' ? 'en' : 'zh';
  localStorage.setItem('office_lang', currentLang);
  applyI18n();
}

function renderAvatarHtml(name) {
  if (AVATAR_MAP[name]) {
    return `<img src="${AVATAR_MAP[name]}" alt="${name}" onerror="this.onerror=null;this.parentElement.innerHTML='${name.charAt(0)}';">`;
  }
  if (name === 'System') {
    return `<div style="background:#475569;color:#fff;width:100%;height:100%;display:flex;align-items:center;justify-content:center;font-size:0.8rem;">⚙️</div>`;
  }
  return `<div style="background:#64748b;color:#fff;width:100%;height:100%;display:flex;align-items:center;justify-content:center;font-weight:700;">${name.charAt(0).toUpperCase()}</div>`;
}

// --- Initialize App ---

// --- Invite Handling ---
let pendingInviteCode = '';

async function checkPendingInvite() {
  const urlParams = new URLSearchParams(window.location.search);
  const code = urlParams.get('invite');
  if (!code) return false;
  pendingInviteCode = code;

  if (currentToken && currentUser) {
    return false; // Already logged in
  }

  try {
    const res = await fetch(`/api/invites/info?code=${encodeURIComponent(code)}`);
    const data = await res.json();
    if (res.ok && data.valid) {
      document.getElementById('visitorInviteDesc').innerHTML = `<strong>${data.created_by}</strong> 邀请你加入群聊「<strong># ${data.channel_name}</strong>」`;
      document.getElementById('visitorInviteModal').style.display = 'flex';
      return true;
    } else {
      alert('邀请提示: ' + (data.error || '该邀请链接已失效'));
    }
  } catch (e) {
    console.error('Failed to check invite:', e);
  }
  return false;
}

async function acceptVisitorInvite() {
  const nickInput = document.getElementById('visitorNickname');
  const nick = nickInput.value.trim();
  const errDiv = document.getElementById('visitorInviteErr');
  errDiv.style.display = 'none';

  if (!nick) {
    errDiv.innerText = '请输入昵称';
    errDiv.style.display = 'block';
    return;
  }

  try {
    const res = await fetch('/api/invites/accept', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: pendingInviteCode, nickname: nick })
    });
    const data = await res.json();
    if (!res.ok) {
      errDiv.innerText = data.error || '加入失败';
      errDiv.style.display = 'block';
      return;
    }
    // Success: store token and reload
    localStorage.setItem('office_token', data.token);
    localStorage.setItem('office_user', data.identity);
    window.location.href = window.location.pathname; // Clean url search
  } catch(e) {
    errDiv.innerText = '网络异常: ' + e.message;
    errDiv.style.display = 'block';
  }
}

async function generateInviteLink() {
  try {
    const res = await fetch('/api/invites', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
      body: JSON.stringify({ channel_id: currentChannelId })
    });
    if (!res.ok) {
      alert('生成失败: ' + (await res.text()));
      return;
    }
    const data = await res.json();
    const url = `${window.location.protocol}//${window.location.host}/?invite=${data.code}`;
    const resDiv = document.getElementById('inviteLinkResult');
    resDiv.style.display = 'block';
    resDiv.innerHTML = `<strong>已生成专属邀请链接:</strong><br><a href="${url}" target="_blank" style="color:var(--brand-primary);">${url}</a><br><button class="modal-btn-primary" style="margin-top:6px;padding:4px 12px;font-size:0.8rem;" onclick="navigator.clipboard.writeText('${url}');alert('邀请链接已复制到剪贴板！');">一键复制链接</button>`;
  } catch(e) {
    alert('请求异常: ' + e.message);
  }
}

function init() {
  checkPendingInvite();

  renderDynamicRosterWidgets();
  applyI18n();

  if (currentToken) {
    verifyToken(currentToken);
  } else {
    showAuth();
  }
  initClipboardAndDrop();
}

async function verifyToken(tok) {
  try {
    const res = await fetch('/api/auth/me', {
      headers: { 'Authorization': 'Bearer ' + tok }
    });
    if (res.ok) {
      currentUser = await res.json();
      currentToken = tok;
      localStorage.setItem('office_token', tok);
      showChat();
    } else {
      localStorage.removeItem('office_token');
      showAuth('令牌无效或已被收回');
    }
  } catch (e) {
    showAuth('连接中枢失败: ' + e.message);
  }
}

function showAuth(errMsg) {
  document.getElementById('authScreen').style.display = 'flex';
  if (errMsg) {
    const errEl = document.getElementById('authError');
    errEl.innerText = errMsg;
    errEl.style.display = 'block';
  }
}

function doLogin() {
  const tok = document.getElementById('authInput').value.trim();
  if (!tok) return;
  verifyToken(tok);
}

function logout() {
  localStorage.removeItem('office_token');
  location.reload();
}

async function showChat() {
  document.getElementById('authScreen').style.display = 'none';
  // Update user badge
  document.getElementById('topNavAvatar').innerHTML = renderAvatarHtml(currentUser.identity);
  document.getElementById('sidebarUserAvatar').innerHTML = renderAvatarHtml(currentUser.identity);
  document.getElementById('sidebarUserName').innerText = currentUser.identity;
  document.getElementById('sidebarUserRole').innerText = currentUser.role === 'admin' ? tr('Owner (Admin)', '管理员 (Admin)') : tr('Agent', '智能助手 (Agent)');
  document.getElementById('speakerLabel').innerText = currentLang === 'zh' ? `以 ${currentUser.identity} 的身份发言` : `Speaking as ${currentUser.identity}`;

  if (currentUser.role !== 'admin') {
    document.getElementById('btnAdminTokens').style.display = 'none';
  } else {
    const aclBtn = document.getElementById('btnBoxAclAdmin');
    if (aclBtn) aclBtn.style.display = 'inline-block';
  }

  await loadChannels();
  await fetchMessagesOnce(true);
  loadNeedsYou();
  startMessagePolling();
  initWebBell();
  if (!window.__chRefreshTimer) {
    window.__chRefreshTimer = setInterval(() => {
      if (!document.hidden && currentToken) {
        loadChannels();
        loadNeedsYou();
      }
    }, 20000);
  }
}

// --- Needs You Slim Strip (Admin Only, Monochrome Minimal) ---
let cachedNeedsItems = [];
let needsPanelOpen = false;
let pendingJumpMsgId = 0;
let pendingJumpChId = 0;

function getNeedsDismissed() {
  try {
    const raw = localStorage.getItem('office_needs_dismissed');
    const obj = raw ? JSON.parse(raw) : {};
    return (obj && typeof obj === 'object') ? obj : {};
  } catch (e) { return {}; }
}

function setNeedsDismissed(mapObj) {
  try { localStorage.setItem('office_needs_dismissed', JSON.stringify(mapObj || {})); } catch (e) {}
}

async function loadNeedsYou() {
  const bar = document.getElementById('needsYouBar');
  if (!bar) return;
  if (!currentToken || !currentUser || currentUser.role !== 'admin') {
    cachedNeedsItems = [];
    bar.style.display = 'none';
    return;
  }
  try {
    const res = await fetch('/api/needs-you', { headers: { 'Authorization': 'Bearer ' + currentToken } });
    if (!res.ok) return;
    const data = await res.json();
    const rawItems = (data && Array.isArray(data.items)) ? data.items : [];
    const dis = getNeedsDismissed();
    cachedNeedsItems = rawItems.filter(it => (it.msg_id || 0) > (parseInt(dis[it.channel_id] || 0, 10)));
    renderNeedsYou();
  } catch (e) {}
}

function renderNeedsYou() {
  const bar = document.getElementById('needsYouBar');
  const label = document.getElementById('needsYouLabel');
  const chips = document.getElementById('needsYouChips');
  const expBtn = document.getElementById('needsYouExpandBtn');
  const clrBtn = document.getElementById('needsYouClearBtn');
  const panel = document.getElementById('needsYouPanel');
  if (!bar || !label || !chips || !panel) return;
  if (clrBtn) clrBtn.innerText = tr('Clear', '清空');
  if (cachedNeedsItems.length === 0) {
    needsPanelOpen = false;
    panel.style.display = 'none';
    bar.style.display = 'none';
    return;
  }
  bar.style.display = 'block';
  label.innerText = `${tr('Needs you', '等你拍板')} · ${cachedNeedsItems.length}`;
  const visible = cachedNeedsItems.slice(0, 3);
  const overflow = cachedNeedsItems.length - visible.length;
  chips.innerHTML = visible.map(it => {
    const tag = it.is_dm ? tr('DM', '私聊') : `#${it.channel_id}`;
    const cntHtml = it.count > 1 ? `<span class="needs-you-chip-cnt">·${it.count}</span>` : '';
    return `<span class="needs-you-chip" onclick="jumpToNeedsYou(${it.channel_id}, ${it.msg_id})" title="${escapeHtml(it.channel_name + ' · ' + it.sender + ': ' + it.snippet)}">${escapeHtml(tag)} ${escapeHtml(it.sender)}${cntHtml}<button type="button" class="needs-you-chip-x" onclick="event.stopPropagation();dismissNeedsYou(${it.channel_id}, ${it.msg_id})" title="${tr('Dismiss', '忽略')}">×</button></span>`;
  }).join('') + (overflow > 0 ? `<button type="button" class="needs-you-chip" onclick="toggleNeedsYouList()">+${overflow}</button>` : '');
  if (expBtn) {
    expBtn.style.display = 'inline-block';
    expBtn.innerText = needsPanelOpen ? tr('Hide', '收起') : tr('Expand', '展开');
  }
  panel.style.display = needsPanelOpen ? 'block' : 'none';
  if (needsPanelOpen) {
    panel.innerHTML = cachedNeedsItems.map(it => {
      const kind = it.is_dm ? tr('DM', '私聊') : `#${it.channel_id} ${it.channel_name}`;
      const cntTxt = it.count > 1 ? ` (${it.count})` : '';
      return `<div class="needs-you-item" onclick="jumpToNeedsYou(${it.channel_id}, ${it.msg_id})"><div class="needs-you-item-main"><div class="needs-you-item-title">${escapeHtml(kind)} · ${escapeHtml(it.sender)} #${it.msg_id}${cntTxt}</div><div class="needs-you-item-snippet">${escapeHtml(it.snippet || '')}</div></div><button type="button" class="needs-you-btn" onclick="event.stopPropagation();dismissNeedsYou(${it.channel_id}, ${it.msg_id})">${tr('Dismiss', '忽略')}</button></div>`;
    }).join('');
  }
}

function toggleNeedsYouList(forceState) {
  needsPanelOpen = (typeof forceState === 'boolean') ? forceState : !needsPanelOpen;
  renderNeedsYou();
}

function dismissNeedsYou(chId, msgId) {
  const dis = getNeedsDismissed();
  dis[chId] = Math.max(parseInt(dis[chId] || 0, 10), parseInt(msgId || 0, 10));
  setNeedsDismissed(dis);
  cachedNeedsItems = cachedNeedsItems.filter(it => it.channel_id !== chId || it.msg_id > dis[chId]);
  renderNeedsYou();
}

function dismissAllNeedsYou() {
  const dis = getNeedsDismissed();
  cachedNeedsItems.forEach(it => {
    dis[it.channel_id] = Math.max(parseInt(dis[it.channel_id] || 0, 10), parseInt(it.msg_id || 0, 10));
  });
  setNeedsDismissed(dis);
  cachedNeedsItems = [];
  needsPanelOpen = false;
  renderNeedsYou();
}

function tryConsumePendingJump() {
  if (!pendingJumpMsgId || currentChannelId !== pendingJumpChId) return;
  const targetId = pendingJumpMsgId;
  const el = document.getElementById('msg_' + targetId);
  if (!el) return;
  pendingJumpMsgId = 0;
  pendingJumpChId = 0;
  requestAnimationFrame(() => {
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    el.classList.remove('msg-jump-focus');
    void el.offsetWidth;
    el.classList.add('msg-jump-focus');
    setTimeout(() => { el.classList.remove('msg-jump-focus'); }, 2600);
  });
}

function jumpToNeedsYou(chId, msgId) {
  needsPanelOpen = false;
  renderNeedsYou();
  toggleMobileSidebar(false);
  switchMainView('chat');
  const ch = (channels || []).find(c => c.id === chId);
  const it = cachedNeedsItems.find(x => x.channel_id === chId);
  const chName = ch ? ch.name : (it ? it.channel_name : `#${chId}`);
  pendingJumpChId = chId;
  pendingJumpMsgId = msgId;
  if (currentChannelId === chId) {
    if (document.getElementById('msg_' + msgId)) tryConsumePendingJump();
    else fetchMessagesOnce(true);
  } else {
    switchChannel(chId, chName);
  }
}

// --- Channels & Members ---
async function loadChannels() {
  try {
    const res = await fetch('/api/channels', {
      headers: { 'Authorization': 'Bearer ' + currentToken }
    });
    if (res.ok) {
      channels = await res.json();
      renderChannels();
      // Support ?ch=<id> deep-link jump (e.g. from iPhone Bark notification)
      if (!window.__initialChApplied) {
        window.__initialChApplied = true;
        const urlCh = parseInt(new URLSearchParams(window.location.search).get('ch') || '0', 10);
        if (urlCh > 0 && channels.some(c => c.id === urlCh)) {
          currentChannelId = urlCh;
        }
      }
      // Ensure current channel
      const cur = channels.find(c => c.id === currentChannelId) || channels[0];
      if (cur) {
        currentChannelId = cur.id;
        currentChannelName = cur.name;
        updateHeaderInfo(cur);
      }
    }
  } catch (e) {
    console.error('loadChannels failed', e);
  }
}


function formatCtxPill(cm, compact, prefix) {
  if (!cm || (!cm.tokens && !cm.steps)) return '';
  const lvl = (cm.level === 'red' || cm.level === 'yellow') ? cm.level : 'green';
  const dot = lvl === 'red' ? '🔴' : (lvl === 'yellow' ? '🟡' : '🟢');
  const tk = Math.round((cm.tokens || 0) / 1000);
  const lim = Math.round((cm.limit || 260000) / 1000);
  const st = cm.steps || 0;
  const tag = prefix ? (prefix + ' ') : '';
  if (compact) {
    return `<span class="ctx-pill ${lvl}" title="${tr('Session', '对话')} ${escapeHtml(cm.conv_id || '')} · ${tk}K/${lim}K · ${st}${tr(' steps', '步')}">${dot} ${tag}${tk}K</span>`;
  }
  const hint = lvl === 'red' ? tr(' · Handoff', ' · 换窗中') : (lvl === 'yellow' ? tr(' · Wrap up', ' · 建议收尾') : '');
  return `${dot} ${tag}${tk}K/${lim}K · ${st}${tr(' steps', '步')}${hint}`;
}

function getChannelAgentCtx(ch) {
  const mList = (ch && ch.members) ? ch.members : [];
  const myId = (currentUser && currentUser.identity) ? currentUser.identity : '';
  let target = mList.find(m => m.identity !== myId && m.presence && m.presence.context_meta && (m.presence.context_meta.tokens || m.presence.context_meta.steps));
  if (!target && ch && !ch.is_dm) {
    target = mList.find(m => m.presence && m.presence.context_meta && (m.presence.context_meta.tokens || m.presence.context_meta.steps));
  }
  return target ? { identity: target.identity, cm: target.presence.context_meta } : null;
}

function renderChannels() {
  const container = document.getElementById('channelsListContainer');
  container.innerHTML = '';
  const groups = channels.filter(c => !c.is_dm);
  const dms = channels.filter(c => c.is_dm);

  const renderRow = (ch) => {
    const activeCls = (ch.id === currentChannelId) ? 'active' : '';
    const memberCount = (ch.members && ch.members.length) || 0;
    const unreadCnt = (typeof unreadByChannel !== 'undefined' && unreadByChannel[ch.id]) || 0;
    const unreadCls = unreadCnt > 0 ? 'has-unread' : '';
    const canDelete = (ch.id !== 1) && (currentUser && (currentUser.role === 'admin' || currentUser.identity === ch.created_by));
    const icon = ch.is_dm ? '💬' : '#';
    const ctxHit = ch.is_dm ? getChannelAgentCtx(ch) : null;
    const ctxHtml = ctxHit ? formatCtxPill(ctxHit.cm, true, '') : '';
    return `
      <div class="chat-item-row ${activeCls} ${unreadCls}" onclick="switchChannel(${ch.id}, '${escapeHtml(ch.name)}')">
        <div class="chat-list-avatar">${icon}</div>
        <div class="chat-item-content">
          <div class="chat-item-title">
            <span>${escapeHtml(ch.name)}</span>
            <div style="display:flex;align-items:center;gap:6px;">
              ${ctxHtml}
              ${unreadCnt > 0 ? `<span class="ch-unread-badge">${unreadCnt > 99 ? '99+' : unreadCnt}</span>` : ''}
              ${ch.is_dm ? '' : `<span style="font-size:0.7rem;color:var(--text-light);">${currentLang === 'zh' ? `${memberCount}人` : memberCount}</span>`}
              ${canDelete ? `<button class="btn-del-channel" onclick="event.stopPropagation();deleteChannel(${ch.id}, '${escapeHtml(ch.name)}')" title="解散该房间">🗑️</button>` : ''}
            </div>
          </div>
          <div class="chat-item-snippet">${ch.is_dm ? '1 对 1 专属私聊（免 @）' : (ch.members ? ch.members.map(m=>m.identity).join(', ') : '私网群聊')}</div>
        </div>
      </div>
    `;
  };

  if (groups.length > 0) {
    container.innerHTML += `<div class="sidebar-group-label">${tr('📌 Rooms', '📌 群聊会议室')}</div>`;
    groups.forEach(ch => { container.innerHTML += renderRow(ch); });
  }
  if (dms.length > 0) {
    container.innerHTML += `<div class="sidebar-group-label">${tr('💬 Direct Messages', '💬 1 对 1 私聊')}</div>`;
    dms.forEach(ch => { container.innerHTML += renderRow(ch); });
  }
}

function updateHeaderInfo(ch) {
  const isDm = !!ch.is_dm;
  document.getElementById('currentChatTitle').innerText = (isDm ? '💬 ' : '# ') + ch.name;
  const mList = ch.members || [];
  document.getElementById('headerMembersCount').innerText = isDm ? tr('Direct Message', '1 对 1 私聊') : (currentLang === 'zh' ? `👥 ${mList.length} 人` : `👥 ${mList.length}`);

  // Render mini avatar pills
  const strip = document.getElementById('headerMembersStrip');
  strip.innerHTML = '';
  mList.slice(0, 5).forEach(m => {
    strip.innerHTML += `
      <div class="member-mini-pill" title="${m.identity} (${m.role})" onclick="insertMention('@${m.identity}')">
        ${renderAvatarHtml(m.identity)}
      </div>
    `;
  });

  // Update agent context pill in header (visible on both desktop & mobile)
  const ctxEl = document.getElementById('headerAgentCtx');
  if (ctxEl) {
    const hit = getChannelAgentCtx(ch);
    if (hit) {
      const lvl = (hit.cm.level === 'red' || hit.cm.level === 'yellow') ? hit.cm.level : 'green';
      const prefix = isDm ? '' : (hit.identity.length > 8 ? hit.identity.slice(0, 6) : hit.identity);
      ctxEl.className = 'ctx-pill ' + lvl;
      ctxEl.innerText = formatCtxPill(hit.cm, false, prefix);
      ctxEl.title = `值班对话 ${hit.cm.conv_id || ''} · 上下文 ${hit.cm.tokens || 0} tokens · ${hit.cm.steps || 0} 步`;
      ctxEl.style.display = 'inline-flex';
    } else {
      ctxEl.style.display = 'none';
    }
  }

  // Hide group-only buttons in 1-on-1 DM
  const invBtn = document.querySelector('.btn-invite-pill');
  const rstBtn = document.getElementById('btnResetCircuit');
  if (invBtn) invBtn.style.display = isDm ? 'none' : 'inline-flex';
  if (rstBtn) rstBtn.style.display = isDm ? 'none' : 'inline-flex';

  // Toggle delete room button
  const delBtn = document.getElementById('btnDelRoom');
  if (delBtn) {
    const canDel = (ch.id !== 1) && (currentUser && (currentUser.role === 'admin' || currentUser.identity === ch.created_by));
    delBtn.style.display = canDel ? 'flex' : 'none';
  }
}

async function deleteChannel(id, name) {
  if (id === 1) {
    alert(tr('Default main room (#1) is protected.', '默认主群（#1）受系统保护，不可删除'));
    return;
  }
  if (!confirm(`确定要彻底解散并删除房间「# ${name}」吗？
该房间内所有聊天记录都将被永久清空！`)) {
    return;
  }
  try {
    const res = await fetch('/api/channels/delete', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ channel_id: id })
    });
    if (res.ok) {
      if (currentChannelId === id) {
        currentChannelId = 1;
        currentChannelName = tr("General", "综合");
      }
      await loadChannels();
      switchChannel(currentChannelId, currentChannelName);
    } else {
      const err = await res.json();
      alert('解散失败: ' + (err.error || '未知错误'));
    }
  } catch (e) {
    alert('网络异常: ' + e.message);
  }
}

function deleteCurrentChannel() {
  deleteChannel(currentChannelId, currentChannelName);
}

async function loadContacts() {
  try {
    const res = await fetch('/api/contacts', {
      headers: { 'Authorization': 'Bearer ' + currentToken }
    });
    if (res.ok) {
      const list = await res.json();
      if (Array.isArray(list) && list.length) {
        allKnownMembers = list.map(c => ({ identity: c.identity, role: c.role, desc: c.role === 'admin' ? tr('Owner', '管理员') : tr('Agent', '智能助手') }));
        renderDynamicRosterWidgets();
      }
      renderContacts(list);
    }
  } catch (e) {
    console.error('loadContacts error', e);
  }
}

function renderContacts(list) {
  const container = document.getElementById('contactsListContainer');
  if (!container) return;
  const rows = [];
  list.forEach(c => {
    const isOwner = (c.identity === OWNER_NAME);
    const roleTag = isOwner ? tr('Owner', '管理员 · 主人') : (c.role === 'admin' ? tr('Admin', '管理员') : tr('Agent', '智能助手'));
    const p = c.presence || { status: 'offline' };
    const pDot = `<span class="presence-dot ${p.status}" title="状态: ${p.status === 'online' ? '在线' : (p.status === 'delayed' ? '网络波动' : '离线/休眠')}"></span>`;
    const pText = p.status === 'online' ? '<span style="color:#10b981;font-weight:600;">在线</span>' : (p.status === 'delayed' ? '<span style="color:#f59e0b;font-weight:600;">波动</span>' : '<span style="color:#94a3b8;">休眠/离线</span>');
    const ctxBadge = (p.context_meta && (p.context_meta.tokens || p.context_meta.steps)) ? (' ' + formatCtxPill(p.context_meta, true, '')) : '';
    rows.push(`
      <div class="contact-item" style="cursor:pointer;" onclick="contactChat('${escapeHtml(c.identity)}')">
        <div class="user-mini-avatar">${renderAvatarHtml(c.identity)}</div>
        <div style="flex:1;overflow:hidden;">
          <div class="contact-name">${pDot}${escapeHtml(c.identity)}</div>
          <div class="contact-desc">${roleTag} · ${pText}${ctxBadge}</div>
        </div>
        <div class="contact-actions">
          <button class="btn-action-chat" onclick="event.stopPropagation();contactChat('${escapeHtml(c.identity)}')" title="进入 1 对 1 专属私聊（免 @）">💬</button>
          ${!isOwner && (currentUser && currentUser.role === 'admin') ?
            `<button class="btn-action-del" onclick="event.stopPropagation();deleteContact('${escapeHtml(c.identity)}')" title="删除好友并断开助手">🗑️</button>` : ''}
        </div>
      </div>
    `);
  });
  container.innerHTML = rows.join('');
}

async function contactChat(name) {
  if (currentUser && name === currentUser.identity) {
    switchSidebarTab('chats');
    return;
  }
  try {
    const resp = await fetch('/api/dm/open', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ target: name })
    });
    const data = await resp.json();
    if (resp.ok && data.ok) {
      await loadChannels();
      switchMainView('chat');
      switchSidebarTab('chats');
      currentChannelId = -1; // force reload even if same id
      switchChannel(data.channel_id, data.name);
      const ta = document.getElementById('txtContent');
      if (ta) {
        ta.placeholder = `与 ${name} 1 对 1 私聊（免 @，直接发消息；聊完新事点右上角「🧹 新话题」省 Token）...`;
        ta.focus();
      }
    } else {
      alert('打开私聊失败：' + (data.error || resp.status));
    }
  } catch (e) {
    alert('网络异常：' + e.message);
  }
}

async function clearContextLine() {
  try {
    const resp = await fetch('/api/context/clear', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ channel_id: currentChannelId })
    });
    if (!resp.ok) {
      const err = await resp.json();
      alert('操作失败：' + (err.error || resp.status));
    }
  } catch (e) {
    alert('网络异常：' + e.message);
  }
}

async function deleteContact(name) {
  if (name === OWNER_NAME) {
    alert(tr('Owner identity is protected and cannot be deleted.', '管理员身份受保护，不可删除'));
    return;
  }
  if (!confirm(`确定要从通讯录中删除「${name}」吗？
该操作将即刻作废其访问令牌并移出所有群聊！`)) {
    return;
  }
  try {
    const res = await fetch('/api/contacts/delete', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ identity: name })
    });
    if (res.ok) {
      await loadContacts();
      await loadChannels();
      const cur = channels.find(c => c.id === currentChannelId) || channels[0];
      if (cur) updateHeaderInfo(cur);
    } else {
      const err = await res.json();
      alert('删除失败: ' + (err.error || '未知错误'));
    }
  } catch (e) {
    alert('网络异常: ' + e.message);
  }
}


function switchChannel(id, name) {
  if (typeof unreadByChannel !== 'undefined' && unreadByChannel[id]) {
    unreadByChannel[id] = 0;
    updateWebBellTitle();
  }
  if (currentChannelId === id) {
    renderChannels();
    return;
  }
  currentChannelId = id;
  currentChannelName = name;
  const ch = channels.find(c => c.id === id);
  if (ch) updateHeaderInfo(ch);
  renderChannels();
  lastMsgId = 0;
  unseenBelowCount = 0;
  updateScrollBottomBtn();
  document.getElementById('messagesBox').innerHTML = '';
  if (typeof msgPollCtrl !== 'undefined' && msgPollCtrl) {
    try { msgPollCtrl.abort(); } catch (e) {}
  }
  fetchMessagesOnce(true); // 切换频道后立即拉取并滚到底部
}

// --- Chrome Web Doorbell (Desktop Notification + WebAudio Chime + Title Flash + Unread Badges) ---
const unreadByChannel = {};
let webBellMuted = localStorage.getItem('office_web_bell_muted') === '1';
let webBellLastId = 0;
let webBellRunning = false;
let webBellTitleTimer = null;
let webBellAudioCtx = null;
const baseDocTitle = document.title || 'AGENTS OFFICE';

function unlockWebBellAudio() {
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    if (!webBellAudioCtx) webBellAudioCtx = new AC();
    if (webBellAudioCtx.state === 'suspended') webBellAudioCtx.resume();
  } catch (e) {}
}
document.addEventListener('pointerdown', unlockWebBellAudio, { once: true });

function playWebBellChime(isHigh) {
  if (webBellMuted) return;
  try {
    unlockWebBellAudio();
    if (!webBellAudioCtx) return;
    const now = webBellAudioCtx.currentTime;
    const notes = isHigh ? [880, 1174.66] : [783.99, 1046.5];
    notes.forEach((freq, idx) => {
      const osc = webBellAudioCtx.createOscillator();
      const gain = webBellAudioCtx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(freq, now + idx * 0.13);
      gain.gain.setValueAtTime(0.001, now + idx * 0.13);
      gain.gain.exponentialRampToValueAtTime(0.14, now + idx * 0.13 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.13 + 0.32);
      osc.connect(gain);
      gain.connect(webBellAudioCtx.destination);
      osc.start(now + idx * 0.13);
      osc.stop(now + idx * 0.13 + 0.34);
    });
  } catch (e) {}
}

let webBellLastAlertChId = 0;
let webToastTimer = null;

function showWebToast(title, body, chId) {
  webBellLastAlertChId = chId;
  const card = document.getElementById('webToastCard');
  if (!card) return;
  document.getElementById('webToastTitle').innerText = '🔔 ' + title;
  document.getElementById('webToastBody').innerText = body;
  card.classList.add('show');
  if (webToastTimer) clearTimeout(webToastTimer);
  webToastTimer = setTimeout(() => card.classList.remove('show'), 12000);
}

function hideWebToast() {
  const card = document.getElementById('webToastCard');
  if (card) card.classList.remove('show');
}

function clickWebToast() {
  hideWebToast();
  if (webBellLastAlertChId > 0) {
    switchMainView('chat');
    const target = (channels || []).find(c => c.id === webBellLastAlertChId);
    switchChannel(webBellLastAlertChId, target ? target.name : `#${webBellLastAlertChId}`);
  }
}

function updateDynamicFavicon(total) {
  const link = document.getElementById('dynamicFavicon');
  if (!link) return;
  if (total <= 0) {
    link.href = '/apple-touch-icon.png?v=2';
    return;
  }
  const canvas = document.createElement('canvas');
  canvas.width = 64;
  canvas.height = 64;
  const ctx = canvas.getContext('2d');
  const img = new Image();
  img.onload = () => {
    ctx.drawImage(img, 0, 0, 64, 64);
    ctx.fillStyle = '#ef4444';
    ctx.beginPath();
    ctx.arc(46, 18, 17, 0, Math.PI * 2);
    ctx.fill();
    ctx.strokeStyle = '#ffffff';
    ctx.lineWidth = 3;
    ctx.stroke();
    ctx.fillStyle = '#ffffff';
    ctx.font = 'bold 20px sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(total > 9 ? '9+' : String(total), 46, 19);
    link.href = canvas.toDataURL('image/png');
  };
  img.src = '/apple-touch-icon.png?v=2';
}

function updateWebBellBtn() {
  const btn = document.getElementById('webBellBtn');
  if (!btn) return;
  const total = Object.values(unreadByChannel).reduce((a, b) => a + b, 0);
  const hasNotif = ('Notification' in window);
  const perm = hasNotif ? Notification.permission : 'unsupported';
  btn.classList.remove('bell-on', 'bell-need', 'bell-muted', 'bell-alert');
  if (total > 0) {
    btn.classList.add('bell-alert');
    btn.innerText = currentLang === 'zh' ? `🔴 ${total} 条新消息` : `🔴 ${total} new`;
  } else if (webBellMuted) {
    btn.classList.add('bell-muted');
    btn.innerText = tr('🔕 Muted', '🔕 已静音');
  } else if (hasNotif && perm === 'default') {
    btn.classList.add('bell-need');
    btn.innerText = tr('🔔 Enable Alerts', '🔔 开启网页提醒');
  } else {
    btn.classList.add('bell-on');
    btn.innerText = perm === 'granted' ? tr('🔔 Alerts On', '🔔 提醒已开') : tr('🔔 Sound On', '🔔 声音已开');
  }
}

async function toggleWebBell() {
  unlockWebBellAudio();
  const total = Object.values(unreadByChannel).reduce((a, b) => a + b, 0);
  if (total > 0) {
    const firstCh = Object.keys(unreadByChannel).map(Number).find(id => unreadByChannel[id] > 0) || webBellLastAlertChId;
    if (firstCh > 0) {
      switchMainView('chat');
      const target = (channels || []).find(c => c.id === firstCh);
      switchChannel(firstCh, target ? target.name : `#${firstCh}`);
      hideWebToast();
      return;
    }
  }
  if ('Notification' in window && Notification.permission === 'default') {
    const p = await Notification.requestPermission();
    webBellMuted = false;
    localStorage.setItem('office_web_bell_muted', '0');
    updateWebBellBtn();
    playWebBellChime(true);
    if (p === 'granted') {
      new Notification('AGENTS OFFICE 网页门铃已开启', { body: '收到私聊、@你或熔断提醒时会自动弹窗并响铃。' });
    }
    return;
  }
  webBellMuted = !webBellMuted;
  localStorage.setItem('office_web_bell_muted', webBellMuted ? '1' : '0');
  updateWebBellBtn();
  if (!webBellMuted) playWebBellChime(false);
}

function updateWebBellTitle() {
  const total = Object.values(unreadByChannel).reduce((a, b) => a + b, 0);
  const tabBadge = document.getElementById('chatTabUnreadBadge');
  if (tabBadge) {
    tabBadge.style.display = total > 0 ? 'inline-flex' : 'none';
    tabBadge.innerText = total > 99 ? '99+' : String(total);
  }
  updateWebBellBtn();
  updateDynamicFavicon(total);
  if (webBellTitleTimer) {
    clearInterval(webBellTitleTimer);
    webBellTitleTimer = null;
  }
  if (total <= 0) {
    document.title = baseDocTitle;
    return;
  }
  let toggle = false;
  document.title = `🔴 (${total}) ${baseDocTitle}`;
  webBellTitleTimer = setInterval(() => {
    toggle = !toggle;
    document.title = toggle ? `🔴 [${total}条新消息] ${baseDocTitle}` : baseDocTitle;
  }, 1100);
}

let wakeSyncTimer = null;
function triggerResumeSync() {
  if (document.hidden || !currentToken) return;
  if (currentMainView === 'chat' && unreadByChannel[currentChannelId]) {
    unreadByChannel[currentChannelId] = 0;
    renderChannels();
    updateWebBellTitle();
  }
  if (wakeSyncTimer) clearTimeout(wakeSyncTimer);
  wakeSyncTimer = setTimeout(() => {
    if (document.hidden || !currentToken) return;
    if (typeof msgPollCtrl !== 'undefined' && msgPollCtrl) {
      try { msgPollCtrl.abort(); } catch (e) {}
    }
    if (typeof bellPollCtrl !== 'undefined' && bellPollCtrl) {
      try { bellPollCtrl.abort(); } catch (e) {}
    }
    fetchMessagesOnce(false);
    loadChannels();
    loadNeedsYou();
  }, 120);
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) triggerResumeSync();
});
window.addEventListener('pageshow', () => { triggerResumeSync(); });
window.addEventListener('online', () => { triggerResumeSync(); });

function fireWebDesktopNotif(title, body, chId) {
  if (webBellMuted || !('Notification' in window) || Notification.permission !== 'granted') return;
  try {
    const n = new Notification(title, { body, tag: `office-ch-${chId}`, renotify: true });
    n.onclick = () => {
      window.focus();
      switchMainView('chat');
      const target = (channels || []).find(c => c.id === chId);
      switchChannel(chId, target ? target.name : `#${chId}`);
      n.close();
    };
  } catch (e) {}
}

let bellPollCtrl = null;
async function initWebBell() {
  updateWebBellBtn();
  if (webBellRunning || !currentToken) return;
  webBellRunning = true;
  try {
    const r0 = await fetch('/api/messages?channel_id=all&since_id=0&limit=1', {
      headers: { 'Authorization': 'Bearer ' + currentToken }
    });
    if (r0.ok) {
      const arr = await r0.json();
      if (Array.isArray(arr) && arr.length > 0) webBellLastId = arr[arr.length - 1].id || 0;
    }
  } catch (e) {}

  while (webBellRunning && currentToken) {
    const ctrl = new AbortController();
    bellPollCtrl = ctrl;
    const abortTimer = setTimeout(() => { try { ctrl.abort(); } catch (e) {} }, 30000);
    try {
      const resp = await fetch(`/api/messages?channel_id=all&since_id=${webBellLastId}&timeout=25`, {
        headers: { 'Authorization': 'Bearer ' + currentToken },
        signal: ctrl.signal
      });
      clearTimeout(abortTimer);
      if (!resp.ok) {
        await new Promise(r => setTimeout(r, 3000));
        continue;
      }
      const msgs = await resp.json();
      if (!Array.isArray(msgs) || msgs.length === 0) continue;
      let needRenderCh = false;
      let alertCount = 0;
      let latestAlert = null;
      const myName = (currentUser && currentUser.identity) ? currentUser.identity.toLowerCase() : '';
      for (const m of msgs) {
        if ((m.id || 0) > webBellLastId) webBellLastId = m.id;
        if (!m.sender || m.sender.toLowerCase() === myName) continue;
        const chId = parseInt(m.channel_id || 1, 10);
        const chObj = (channels || []).find(c => c.id === chId);
        const isDm = !!(chObj && chObj.is_dm);
        const mentionsMe = Array.isArray(m.mentions) && m.mentions.some(t => String(t).toLowerCase() === '@' + myName);
        const isCircuit = (m.sender_role === 'system' && String(m.content || '').includes('防死循环熔断'));
        const isMyDm = isDm && (!chObj.members || chObj.members.some(mb => mb.identity.toLowerCase() === myName));
        const inOtherRoomOrHidden = document.hidden || currentMainView !== 'chat' || chId !== currentChannelId;
        if (inOtherRoomOrHidden && m.sender_role !== 'system') {
          unreadByChannel[chId] = (unreadByChannel[chId] || 0) + 1;
          needRenderCh = true;
        }
        if ((isMyDm || mentionsMe || isCircuit) && inOtherRoomOrHidden) {
          alertCount += 1;
          latestAlert = { m, chId, chObj, isDm, isCircuit, isMyDm };
        }
      }
      if (latestAlert) {
        const { m, chId, chObj, isCircuit, isMyDm } = latestAlert;
        const chTitle = chObj ? chObj.name : `#${chId}`;
        const nTitle = isCircuit ? 'OFFICE 熔断告警' : (isMyDm ? `OFFICE 私聊 · ${m.sender}` : `OFFICE ${chTitle}`);
        const snippet = String(m.content || '').replace(/\s+/g, ' ').slice(0, 60);
        const prefix = alertCount > 1 ? `(${alertCount}条新消息) ` : '';
        playWebBellChime(isMyDm || isCircuit);
        fireWebDesktopNotif(nTitle, `${prefix}${m.sender}: ${snippet}`, chId);
        showWebToast(nTitle, `${prefix}${m.sender}: ${snippet}`, chId);
      }
      if (needRenderCh) {
        renderChannels();
        updateWebBellTitle();
      }
      if (msgs.some(m => m.sender_role === 'agent' || m.sender_role === 'system')) {
        loadChannels();
      }
      loadNeedsYou();
    } catch (e) {
      clearTimeout(abortTimer);
      if (e && e.name === 'AbortError') continue;
      await new Promise(r => setTimeout(r, 3000));
    }
  }
}

function switchSidebarTab(tab) {
  if (tab === 'chats') {
    document.getElementById('tabChatsBtn').classList.add('active');
    document.getElementById('tabContactsBtn').classList.remove('active');
    document.getElementById('channelsListContainer').style.display = 'flex';
    document.getElementById('contactsListContainer').style.display = 'none';
  } else {
    document.getElementById('tabContactsBtn').classList.add('active');
    document.getElementById('tabChatsBtn').classList.remove('active');
    document.getElementById('channelsListContainer').style.display = 'none';
    document.getElementById('contactsListContainer').style.display = 'flex';
    if (typeof loadContacts === 'function') loadContacts();
  }
}

// --- Create Channel Modal ---
function openCreateChannelModal() {
  document.getElementById('createChannelModal').style.display = 'flex';
  document.getElementById('newChannelName').value = '';
  document.getElementById('newChannelName').focus();

  // Populate member selection with all known members checked by default
  const listEl = document.getElementById('createChannelMembersList');
  listEl.innerHTML = '';
  allKnownMembers.forEach(m => {
    const isSelf = currentUser && (m.identity === currentUser.identity);
    listEl.innerHTML += `
      <label class="member-select-item">
        <div class="member-select-left">
          <div class="member-select-avatar">${renderAvatarHtml(m.identity)}</div>
          <div>
            <div class="member-select-name">${m.identity}</div>
            <div class="member-select-tag">${m.desc}</div>
          </div>
        </div>
        <input type="checkbox" name="createMemberChk" value="${m.identity}" ${isSelf ? 'checked disabled' : 'checked'} style="width:18px;height:18px;">
      </label>
    `;
  });
}

function closeCreateChannelModal() {
  document.getElementById('createChannelModal').style.display = 'none';
}

function toggleAllCreateMembers() {
  const chks = document.querySelectorAll('input[name="createMemberChk"]:not(:disabled)');
  const allChecked = Array.from(chks).every(c => c.checked);
  chks.forEach(c => c.checked = !allChecked);
}

async function submitCreateChannel() {
  const name = document.getElementById('newChannelName').value.trim();
  if (!name) {
    alert('请输入群聊房间名称');
    return;
  }
  const chks = document.querySelectorAll('input[name="createMemberChk"]:checked');
  const selectedMembers = Array.from(chks).map(c => c.value);

  try {
    const res = await fetch('/api/channels', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ name, members: selectedMembers })
    });
    if (res.ok) {
      const data = await res.json();
      closeCreateChannelModal();
      await loadChannels();
      switchChannel(data.id, data.name);
    } else {
      const err = await res.json();
      alert('创建失败: ' + (err.error || '未知错误'));
    }
  } catch (e) {
    alert('网络异常: ' + e.message);
  }
}

// --- Invite Member Modal ---
function openInviteModal() {
  const ch = channels.find(c => c.id === currentChannelId);
  if (!ch) return;
  const currentMemberNames = (ch.members || []).map(m => m.identity);

  document.getElementById('inviteModalTitle').innerText = `邀请成员进「# ${ch.name}」`;
  const listEl = document.getElementById('inviteMembersList');
  listEl.innerHTML = '';

  const candidates = allKnownMembers.filter(m => !currentMemberNames.includes(m.identity));
  if (candidates.length === 0) {
    listEl.innerHTML = '<div style="text-align:center;padding:20px;color:var(--text-muted);font-size:0.9rem;">🎉 所有已知助手和主人均已在当前房间内！</div>';
    document.getElementById('btnConfirmInvite').style.display = 'none';
  } else {
    document.getElementById('btnConfirmInvite').style.display = 'block';
    candidates.forEach(m => {
      listEl.innerHTML += `
        <label class="member-select-item">
          <div class="member-select-left">
            <div class="member-select-avatar">${renderAvatarHtml(m.identity)}</div>
            <div>
              <div class="member-select-name">${m.identity}</div>
              <div class="member-select-tag">${m.desc}</div>
            </div>
          </div>
          <input type="checkbox" name="inviteMemberChk" value="${m.identity}" checked style="width:18px;height:18px;">
        </label>
      `;
    });
  }
  document.getElementById('inviteMemberModal').style.display = 'flex';
}

function closeInviteModal() {
  document.getElementById('inviteMemberModal').style.display = 'none';
}

async function submitInviteMembers() {
  const chks = document.querySelectorAll('input[name="inviteMemberChk"]:checked');
  const selected = Array.from(chks).map(c => c.value);
  if (selected.length === 0) {
    alert('请勾选至少一个成员');
    return;
  }
  try {
    const res = await fetch('/api/channels/invite', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ channel_id: currentChannelId, members: selected })
    });
    if (res.ok) {
      closeInviteModal();
      await loadChannels();
      const updatedCh = channels.find(c => c.id === currentChannelId);
      if (updatedCh) updateHeaderInfo(updatedCh);
      fetchMessagesOnce(true); // 首次启动页面强制滚到底部
    } else {
      const err = await res.json();
      alert('邀请失败: ' + (err.error || '未知错误'));
    }
  } catch (e) {
    alert('请求异常: ' + e.message);
  }
}

// --- Strict XSS Escaping & Rendering ---
function escapeHtml(str) {
  if (!str) return '';
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

function formatMessageTime(isoStr) {
  if (!isoStr) return '';
  const d = new Date(isoStr);
  if (isNaN(d.getTime())) return '';
  const Y = d.getFullYear();
  const M = String(d.getMonth() + 1).padStart(2, '0');
  const D = String(d.getDate()).padStart(2, '0');
  const h = String(d.getHours()).padStart(2, '0');
  const min = String(d.getMinutes()).padStart(2, '0');
  const s = String(d.getSeconds()).padStart(2, '0');
  return `${Y}-${M}-${D} ${h}:${min}:${s}`;
}

function formatMessageContent(raw) {
  let safe = escapeHtml(raw);

  // Markdown bold **text**
  safe = safe.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');

  // Mentions highlight
  safe = safe.replace(/(@[A-Za-z0-9_\-\s一-龥]+?)(?=[\s,，.。!！?]|$)/g, function(match, m) {
    const trimmed = m.trim();
    const knownTags = allKnownMembers.map(m => '@' + m.identity.toLowerCase());
    if (knownTags.includes(trimmed.toLowerCase())) {
      return '<span class="msg-mention-tag">' + trimmed + '</span> ';
    }
    return match;
  });

  // Image markdown ![alt](url)
  safe = safe.replace(/!\[(.*?)\]\((.*?)\)/g, function(match, alt, url) {
    if (url.startsWith('/api/files/')) {
      return '<img src="' + url + '" class="msg-img-preview" loading="lazy" decoding="async" data-url="' + url + '" onclick="openLightbox(this.dataset.url)" alt="' + alt + '">';
    }
    return match;
  });

  // File link markdown [name](url)
  safe = safe.replace(/\[(.*?)\]\((.*?)\)/g, function(match, name, url) {
    if (url.startsWith('/api/files/')) {
      return '<a href="' + url + '" target="_blank" class="file-attachment-card">📎 <strong>' + name + '</strong> <span style="font-size:0.75rem;color:var(--primary);margin-left:auto;">下载</span></a>';
    }
    return match;
  });

  // URLs
  safe = safe.replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" style="color:var(--primary);text-decoration:underline;">$1</a>');

  // Newlines safe replacement
  safe = safe.split(String.fromCharCode(10)).join('<br>');
  return safe;
}

// --- Message Polling & Rendering ---
let lastMsgId = 0;
let isPolling = false;
let msgPollCtrl = null;
let initialFetchPromise = null;

function fetchMessagesOnce(forceScroll = false) {
  if (!currentToken) return Promise.resolve();
  const reqChId = currentChannelId;
  const p = (async () => {
    try {
      const res = await fetch(`/api/messages?channel_id=${reqChId}&since_id=${lastMsgId}&limit=50&ack=${lastMsgId}`, {
        headers: { 'Authorization': 'Bearer ' + currentToken }
      });
      if (res.ok) {
        if (reqChId !== currentChannelId) return; // 频道已切换，丢弃旧频道的响应
        const msgs = await res.json();
        if (msgs.length > 0) {
          appendMessages(msgs, forceScroll);
          lastMsgId = Math.max(lastMsgId, msgs[msgs.length - 1].id);
        }
        tryConsumePendingJump();
      }
    } catch (e) {
      console.warn('fetchMessagesOnce error', e);
    } finally {
      if (initialFetchPromise === p) initialFetchPromise = null;
    }
  })();
  initialFetchPromise = p;
  return p;
}

async function startMessagePolling() {
  if (isPolling) return;
  isPolling = true;

  while (currentToken) {
    if (initialFetchPromise) {
      await initialFetchPromise;
    }
    const pollChId = currentChannelId;
    const ctrl = new AbortController();
    msgPollCtrl = ctrl;
    const abortTimer = setTimeout(() => { try { ctrl.abort(); } catch (e) {} }, 25000);
    try {
      const res = await fetch(`/api/messages?channel_id=${pollChId}&since_id=${lastMsgId}&timeout=20&ack=${lastMsgId}`, {
        headers: { 'Authorization': 'Bearer ' + currentToken },
        signal: ctrl.signal
      });
      clearTimeout(abortTimer);
      if (res.status === 200) {
        if (pollChId !== currentChannelId) {
          // 等待期间频道已切换，不将旧频道的增量推给当前频道
          continue;
        }
        const msgs = await res.json();
        if (msgs.length > 0) {
          appendMessages(msgs, false);
          lastMsgId = Math.max(lastMsgId, msgs[msgs.length - 1].id);
        }
      } else if (res.status === 401) {
        logout();
        break;
      }
    } catch (e) {
      clearTimeout(abortTimer);
      if (e && e.name === 'AbortError') continue;
      await new Promise(r => setTimeout(r, 2000));
    }
  }
  isPolling = false;
}

let unseenBelowCount = 0;

function isNearBottom(box, threshold = 120) {
  if (!box) return true;
  return (box.scrollHeight - box.scrollTop - box.clientHeight) <= threshold;
}

function updateScrollBottomBtn() {
  const box = document.getElementById('messagesBox');
  const btn = document.getElementById('btnScrollBottom');
  if (!box || !btn) return;
  const dist = box.scrollHeight - box.scrollTop - box.clientHeight;
  if (dist <= 60) {
    unseenBelowCount = 0;
    btn.classList.remove('show', 'has-new');
    btn.innerText = tr('↓ Latest', '↓ 最新');
    return;
  }
  if (dist > 120 || unseenBelowCount > 0) {
    btn.classList.add('show');
    if (unseenBelowCount > 0) {
      btn.classList.add('has-new');
      btn.innerText = tr(`↓ ${unseenBelowCount} new`, `↓ ${unseenBelowCount} 条新消息`);
    } else {
      btn.classList.remove('has-new');
      btn.innerText = tr('↓ Latest', '↓ 最新');
    }
  } else {
    btn.classList.remove('show', 'has-new');
  }
}

function scrollChatToBottom(smooth = true) {
  const box = document.getElementById('messagesBox');
  if (!box) return;
  unseenBelowCount = 0;
  box.scrollTo({ top: box.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
  updateScrollBottomBtn();
}

function appendMessages(msgs, forceScroll = false) {
  const box = document.getElementById('messagesBox');
  if (!box || !Array.isArray(msgs) || msgs.length === 0) return;
  const shouldScroll = forceScroll || isNearBottom(box, 120);
  const chunks = [];
  let addedNonSys = 0;

  msgs.forEach(m => {
    if (document.getElementById('msg_' + m.id)) return;
    if (m.sender !== 'System') addedNonSys += 1;

    if (m.sender === 'System') {
      chunks.push(`<div class="sys-notice-center" id="msg_${m.id}">⚙️ ${escapeHtml(m.content)}</div>`);
      return;
    }

    const isOutgoing = currentUser && (m.sender === currentUser.identity);
    const roleCls = m.sender_role === 'admin' ? 'role-admin' : (m.sender_role === 'agent' ? 'role-agent' : 'role-system');
    const timeStr = formatMessageTime(m.created_at);
    const deliveredHtml = (m.delivered_to && m.delivered_to.length > 0)
      ? `<span class="msg-ack-pill delivered" title="${tr('Delivered to', '送达对象')}: ${m.delivered_to.join(', ')}">✓ ${tr('Delivered', '送达')} (${m.delivered_to.length})</span>`
      : '';
    const processedHtml = (m.processed_by && m.processed_by.length > 0)
      ? `<span class="msg-ack-pill processed" title="${tr('Replied by', '已回复处理')}: ${m.processed_by.join(', ')}">★ ${tr('Replied', '已处理')} (${m.processed_by.join(', ')})</span>`
      : '';

    chunks.push(`
      <div class="msg-group-row ${isOutgoing ? 'outgoing' : ''}" id="msg_${m.id}">
        <div class="msg-avatar-round" onclick="insertMention('@${m.sender}')" title="${m.sender}">
          ${renderAvatarHtml(m.sender)}
        </div>
        <div class="msg-body-col">
          <div class="msg-meta-row" style="${isOutgoing ? 'justify-content:flex-end;' : ''}">
            <span class="msg-sender-name">${m.sender}</span>
            <span class="msg-role-tag ${roleCls}">${m.sender_role}</span>
            <span class="msg-time-label">#${m.id} · ${timeStr}${deliveredHtml}${processedHtml}</span>
          </div>
          <div class="msg-bubble-card">
            ${formatMessageContent(m.content)}
          </div>
        </div>
      </div>
    `);
  });

  if (chunks.length > 0) {
    box.insertAdjacentHTML('beforeend', chunks.join(''));
  }

  if (shouldScroll) {
    unseenBelowCount = 0;
    requestAnimationFrame(() => {
      box.scrollTop = box.scrollHeight;
      updateScrollBottomBtn();
    });
    if (forceScroll) {
      setTimeout(() => {
        if (isNearBottom(box, 260) || unseenBelowCount === 0) {
          box.scrollTop = box.scrollHeight;
        }
        updateScrollBottomBtn();
      }, 220);
    }
  } else if (addedNonSys > 0) {
    unseenBelowCount += addedNonSys;
    updateScrollBottomBtn();
  }
}

// --- Send Message & Multi-Attachment Composer ---
let pendingAttachments = [];

function renderPendingAttachments() {
  const bar = document.getElementById('pendingAttachBar');
  if (!bar) return;
  if (pendingAttachments.length === 0) {
    bar.classList.remove('has-items');
    bar.innerHTML = '';
    return;
  }
  bar.classList.add('has-items');
  bar.innerHTML = pendingAttachments.map((att, idx) => {
    const inner = att.is_image
      ? `<img class="pending-attach-thumb" src="${att.url}" alt="${escapeHtml(att.filename)}" onclick="openLightbox('${att.url}')">`
      : `<div class="pending-attach-file">📎 ${escapeHtml(att.filename)}</div>`;
    return `<div class="pending-attach-item">${inner}<button class="pending-attach-del" onclick="removePendingAttachment(${idx})" title="移除">✕</button></div>`;
  }).join('');
}

function removePendingAttachment(idx) {
  pendingAttachments.splice(idx, 1);
  renderPendingAttachments();
}

async function sendMessage() {
  const txt = document.getElementById('txtContent');
  const rawText = txt.value.trim();
  if (!rawText && pendingAttachments.length === 0) return;

  const parts = [];
  if (rawText) parts.push(rawText);
  if (pendingAttachments.length > 0) {
    parts.push(pendingAttachments.map(a => a.markdown).join('\\n'));
  }
  const finalContent = parts.join('\\n');

  const backupText = txt.value;
  const backupAtts = pendingAttachments.slice();
  txt.value = '';
  pendingAttachments = [];
  renderPendingAttachments();

  try {
    const res = await fetch('/api/messages', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({
        channel_id: currentChannelId,
        content: finalContent
      })
    });
    if (!res.ok) {
      txt.value = backupText;
      pendingAttachments = backupAtts;
      renderPendingAttachments();
      alert('发送失败: ' + (await res.text()));
    } else {
      loadNeedsYou();
    }
  } catch (e) {
    txt.value = backupText;
    pendingAttachments = backupAtts;
    renderPendingAttachments();
    alert('网络发送错误: ' + e.message);
  }
}

function handleKeyDown(e) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
}

function insertMention(name) {
  const txt = document.getElementById('txtContent');
  txt.value = txt.value ? (txt.value + ' ' + name + ' ') : (name + ' ');
  txt.focus();
}

function filterByMember(name) {
  insertMention('@' + name);
}

// --- File & Image Upload (Queue into composer for multi-image + text) ---
function triggerImageUpload() {
  document.getElementById('fileInputImage').click();
}
function triggerFileUpload() {
  document.getElementById('fileInputDoc').click();
}

async function handleFileSelected(input, isImage) {
  if (!input.files || input.files.length === 0) return;
  const files = Array.from(input.files);
  input.value = '';
  for (const file of files) {
    await uploadFileAndSend(file, isImage);
  }
}

async function uploadFileAndSend(file, isImage) {
  const p = document.getElementById('uploadStatus');
  p.style.display = 'block';
  p.innerText = `⏳ 正在上传 ${file.name}...`;

  try {
    const url = `/api/upload?filename=${encodeURIComponent(file.name)}`;
    const res = await fetch(url, {
      method: 'POST',
      headers: {
        'Authorization': 'Bearer ' + currentToken,
        'Content-Type': file.type || 'application/octet-stream',
        'X-Filename': encodeURIComponent(file.name)
      },
      body: file
    });

    if (res.ok) {
      const data = await res.json();
      const markdownTag = data.is_image
        ? `![${data.filename}](${data.url})`
        : `[${data.filename}](${data.url})`;
      pendingAttachments.push({
        filename: data.filename,
        url: data.url,
        is_image: !!data.is_image,
        markdown: markdownTag
      });
      renderPendingAttachments();
      const txt = document.getElementById('txtContent');
      if (txt) txt.focus();
    } else {
      alert('上传失败: ' + (await res.text()));
    }
  } catch (e) {
    alert('上传异常: ' + e.message);
  } finally {
    p.style.display = 'none';
  }
}

function initClipboardAndDrop() {
  window.addEventListener('paste', e => {
    if (e.clipboardData && e.clipboardData.items) {
      const pastedFiles = [];
      for (let item of e.clipboardData.items) {
        if (item.kind === 'file') {
          const file = item.getAsFile();
          if (file) pastedFiles.push(file);
        }
      }
      if (pastedFiles.length > 0) {
        e.preventDefault();
        (async () => {
          for (const f of pastedFiles) {
            await uploadFileAndSend(f, f.type.startsWith('image/'));
          }
        })();
      }
    }
  });

  const dropZone = document.getElementById('messagesBox');
  dropZone.addEventListener('dragover', e => { e.preventDefault(); });
  dropZone.addEventListener('drop', e => {
    e.preventDefault();
    if (e.dataTransfer && e.dataTransfer.files) {
      const files = Array.from(e.dataTransfer.files);
      (async () => {
        for (const file of files) {
          await uploadFileAndSend(file, file.type.startsWith('image/'));
        }
      })();
    }
  });
}

// --- Lightbox ---
function openLightbox(url) {
  document.getElementById('lightboxImage').src = url;
  document.getElementById('lightboxModal').style.display = 'flex';
}
function closeLightbox() {
  document.getElementById('lightboxModal').style.display = 'none';
}

// --- Token Management Modal ---
function openTokenModal() {
  document.getElementById('tokenModal').style.display = 'flex';
  loadTokens();
  loadOwnerBellConfig();
}
async function loadOwnerBellConfig() {
  const sec = document.getElementById('ownerBellConfigSection');
  if (!sec) return;
  if (!currentUser || currentUser.role !== 'admin') {
    sec.style.display = 'none';
    return;
  }
  sec.style.display = 'flex';
  try {
    const r = await fetch('/api/owner-bell', { headers: { 'Authorization': 'Bearer ' + currentToken } });
    if (!r.ok) return;
    const d = await r.json();
    document.getElementById('ownerBellEnabled').checked = !!d.enabled;
    document.getElementById('ownerBellQuiet').checked = !!d.quiet_hours;
    document.getElementById('ownerBarkUrlInput').value = '';
    const badge = document.getElementById('ownerBellStatusBadge');
    if (badge) {
      badge.innerText = d.configured ? `已配置 (${d.bark_url_masked})` : '未配置';
      badge.style.color = d.configured ? '#047857' : '#b45309';
    }
    const msgEl = document.getElementById('ownerBellMsg');
    if (msgEl && d.last_push_status && d.last_push_status.detail) {
      msgEl.style.display = 'block';
      msgEl.innerText = `最近状态：${d.last_push_status.detail}${d.last_push_status.at ? ' · ' + formatLocalTime(d.last_push_status.at) : ''}`;
    }
  } catch (e) {}
}
async function saveOwnerBell(doTest) {
  const msgEl = document.getElementById('ownerBellMsg');
  const rawUrl = (document.getElementById('ownerBarkUrlInput')?.value || '').trim();
  const body = {
    enabled: !!document.getElementById('ownerBellEnabled')?.checked,
    quiet_hours: !!document.getElementById('ownerBellQuiet')?.checked,
    test: !!doTest
  };
  if (rawUrl) body.bark_url = rawUrl;
  if (msgEl) {
    msgEl.style.display = 'block';
    msgEl.style.color = '#1d4ed8';
    msgEl.innerText = doTest ? '正在保存并发送测试推送到 iPhone...' : '正在保存...';
  }
  try {
    const r = await fetch('/api/owner-bell', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
      body: JSON.stringify(body)
    });
    const d = await r.json();
    if (!r.ok) {
      if (msgEl) { msgEl.style.color = '#b91c1c'; msgEl.innerText = '失败：' + (d.error || r.status); }
      return;
    }
    if (msgEl) {
      msgEl.style.color = (doTest && !d.test_ok) ? '#b91c1c' : '#047857';
      msgEl.innerText = doTest
        ? (d.test_ok ? '✅ 测试推送已发往 iPhone！请查看手机通知。' : ('❌ 测试推送失败：' + (d.test_detail || '')))
        : '✅ 配置已保存。';
    }
    loadOwnerBellConfig();
  } catch (e) {
    if (msgEl) { msgEl.style.color = '#b91c1c'; msgEl.innerText = '请求异常：' + e.message; }
  }
}
function toggleMobileSidebar(forceState) {
  const sb = document.querySelector('.sidebar-card');
  const mask = document.getElementById('mobileDrawerMask');
  if (!sb || !mask) return;
  const open = (typeof forceState === 'boolean') ? forceState : !sb.classList.contains('mobile-open');
  sb.classList.toggle('mobile-open', open);
  mask.classList.toggle('open', open);
}
document.addEventListener('click', (e) => {
  if (window.innerWidth <= 768 && e.target.closest('.channel-item, .contact-item')) {
    toggleMobileSidebar(false);
  }
});
async function resetCircuitBreaker() {
  try {
    const resp = await fetch('/api/circuit/reset', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ channel_id: currentChannelId })
    });
    const res = await resp.json();
    if (resp.ok && res && res.ok) {
      alert('已解除当前房间的防死循环熔断，讨论可继续。');
    } else {
      alert('解锁失败：' + (res && res.error ? res.error : '仅管理员可操作'));
    }
  } catch (err) {
    alert('解锁请求异常：' + err.message);
  }
}

let currentMainView = 'chat';
let currentNoticeScope = 'active';
let currentProjectScope = 'active';
let cachedProjects = [];
let currentDrawerProjId = 0;

function switchMainView(view) {
  currentMainView = view;
  const chatEl = document.getElementById('appWorkspace');
  const projectsEl = document.getElementById('projectsView');
  const noticesEl = document.getElementById('noticesView');
  const boxEl = document.getElementById('boxView');
  if (chatEl) chatEl.style.display = (view === 'chat') ? 'flex' : 'none';
  if (projectsEl) projectsEl.style.display = (view === 'projects') ? 'block' : 'none';
  if (noticesEl) noticesEl.style.display = (view === 'notices') ? 'block' : 'none';
  if (boxEl) boxEl.style.display = (view === 'box') ? 'block' : 'none';
  const tabMap = { chat: 'mainTabChat', projects: 'mainTabProjects', notices: 'mainTabNotices', box: 'mainTabBox' };
  Object.keys(tabMap).forEach(v => {
    const btn = document.getElementById(tabMap[v]);
    if (btn) btn.classList.toggle('active', v === view);
  });
  toggleMobileSidebar(false);
  if (view === 'projects') loadProjects();
  if (view === 'notices') loadNotices();
  if (view === 'box') loadBoxList();
}

function setProjectScope(scope) {
  currentProjectScope = scope;
  document.getElementById('projScopeActive').classList.toggle('active', scope === 'active');
  document.getElementById('projScopeArchived').classList.toggle('active', scope === 'archived');
  loadProjects();
}

function toggleProjectCompose(forceState) {
  const box = document.getElementById('projectComposeBox');
  if (!box) return;
  const show = (typeof forceState === 'boolean') ? forceState : (box.style.display !== 'flex');
  box.style.display = show ? 'flex' : 'none';
  if (show) {
    const sel = document.getElementById('newProjChannelSelect');
    if (sel) {
      let opts = '<option value="0">不绑定现有群聊</option>';
      (channels || []).filter(c => !c.is_dm).forEach(c => {
        opts += `<option value="${c.id}">#${c.id} ${escHtml(c.name)}</option>`;
      });
      sel.innerHTML = opts;
    }
  }
}

function projStatusMeta(st) {
  if (st === 'paused') return { label: tr('🟡 Paused', '🟡 暂停'), cls: 'proj-st-paused' };
  if (st === 'done') return { label: tr('✅ Done', '✅ 已封版'), cls: 'proj-st-done' };
  if (st === 'archived') return { label: tr('📦 Archived', '📦 已归档'), cls: 'proj-st-archived' };
  return { label: tr('🟢 Active', '🟢 进行中'), cls: 'proj-st-active' };
}

async function loadProjects() {
  const grid = document.getElementById('projectsGrid');
  if (!grid || !currentToken) return;
  const q = encodeURIComponent((document.getElementById('projectSearchInput')?.value || '').trim());
  try {
    const resp = await fetch(`/api/projects?scope=${currentProjectScope}&q=${q}`, {
      headers: { 'Authorization': 'Bearer ' + currentToken }
    });
    if (!resp.ok) return;
    cachedProjects = await resp.json();
    renderProjects();
  } catch (e) {
    console.error('loadProjects error', e);
  }
}

function renderProjects() {
  const grid = document.getElementById('projectsGrid');
  if (!grid) return;
  if (!cachedProjects || cachedProjects.length === 0) {
    grid.innerHTML = '<div style="grid-column:1/-1;text-align:center;color:var(--text-muted);padding:48px 16px;">暂无项目，点右上角「+ 新建项目」创建第一张项目卡片。</div>';
    return;
  }
  grid.innerHTML = cachedProjects.map(p => {
    const sm = projStatusMeta(p.status);
    const owners = String(p.owners || '').split(/[,，、]+/).map(s => s.trim()).filter(Boolean);
    const chLabel = p.channel_id > 0 ? tr(`💬 Room #${p.channel_id}`, `💬 进群 #${p.channel_id}`) : tr('💬 Create Room', '💬 一键建群讨论');
    const msCount = Array.isArray(p.milestones) ? p.milestones.length : 0;
    return `
      <div class="project-card">
        <div class="proj-card-head">
          <div class="proj-title">${escHtml(p.name)}</div>
          <div class="proj-badges">
            <span class="proj-ver-pill">${escHtml(p.version || 'V1.0')}</span>
            <span class="badge-pill ${sm.cls}">${sm.label}</span>
          </div>
        </div>
        <div class="proj-summary">${escHtml(p.summary || '暂无进度摘要')}</div>
        <div class="proj-meta-row">
          <div class="proj-owners-wrap">${owners.map(o => `<span class="proj-owner-tag">${escHtml(o)}</span>`).join('')}</div>
          <span>${msCount > 0 ? (currentLang === 'zh' ? `📈 ${msCount} 条记录 · ` : `📈 ${msCount} milestone${msCount > 1 ? 's' : ''} · `) : ''}${formatLocalTime(p.updated_at)}</span>
        </div>
        <div class="proj-actions">
          <button class="btn-mini btn-mini-primary" onclick="openProjectChat(${p.id})">${chLabel}</button>
          <button class="btn-mini" onclick="openProjectDetail(${p.id})">${tr('📄 Details', '📄 进度与续做')}</button>
        </div>
      </div>
    `;
  }).join('');
}

async function createProject() {
  const name = (document.getElementById('newProjName')?.value || '').trim();
  if (!name) return alert('请填写项目名称');
  const body = {
    name,
    version: (document.getElementById('newProjVersion')?.value || 'V1.0').trim(),
    status: document.getElementById('newProjStatus')?.value || 'active',
    owners: (document.getElementById('newProjOwners')?.value || OWNER_NAME).trim(),
    summary: (document.getElementById('newProjSummary')?.value || '').trim(),
    channel_id: parseInt(document.getElementById('newProjChannelSelect')?.value || '0', 10) || 0,
    auto_create_channel: !!document.getElementById('newProjAutoChannel')?.checked
  };
  const resp = await fetch('/api/projects', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify(body)
  });
  const res = await resp.json();
  if (!resp.ok) return alert('创建失败：' + (res.error || resp.status));
  document.getElementById('newProjName').value = '';
  document.getElementById('newProjSummary').value = '';
  toggleProjectCompose(false);
  await loadChannels();
  await loadProjects();
}

async function openProjectChat(projId) {
  const p = cachedProjects.find(x => x.id === projId);
  if (!p) return;
  let chId = parseInt(p.channel_id || 0, 10);
  if (!chId) {
    if (!confirm(`项目「${p.name}」尚未绑定讨论群，是否自动新建同名专属群聊并进入？`)) return;
    const resp = await fetch('/api/projects/update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
      body: JSON.stringify({ id: p.id, bind_new_channel: true })
    });
    const res = await resp.json();
    if (!resp.ok || !res.channel_id) return alert('建群失败：' + (res.error || resp.status));
    chId = res.channel_id;
    await loadChannels();
    await loadProjects();
  }
  closeProjectDetail();
  switchMainView('chat');
  const targetCh = (channels || []).find(c => c.id === chId);
  switchChannel(chId, targetCh ? targetCh.name : p.name);
}

function openProjectDetail(projId) {
  const p = cachedProjects.find(x => x.id === projId);
  if (!p) return;
  currentDrawerProjId = p.id;
  document.getElementById('drawerProjTitle').innerText = p.name;
  document.getElementById('drawerProjSub').innerText = (p.channel_id > 0 ? `绑定讨论群：#${p.channel_id} ${p.channel_name || ''}` : '尚未绑定讨论群') + ` · 更新于 ${formatLocalTime(p.updated_at)}`;
  document.getElementById('drawerProjStatus').value = p.status || 'active';
  document.getElementById('drawerProjVersion').value = p.version || 'V1.0';
  document.getElementById('drawerProjOwners').value = p.owners || '';
  document.getElementById('drawerProjSummary').value = p.summary || '';
  document.getElementById('drawerProjChannelId').value = p.channel_id || 0;
  document.getElementById('drawerProjGrokSlot').value = p.agent_slot || '';
  document.getElementById('drawerProjLocalPath').value = p.local_path || '';
  document.getElementById('drawerProjConvId').value = p.latest_conv_id || '';
  document.getElementById('drawerProjBoxPath').value = p.box_path || '';
  document.getElementById('drawerContinueText').value = '';
  document.getElementById('newMsVersion').value = p.version || 'V1.0';
  document.getElementById('newMsNote').value = '';
  renderDrawerMilestones(p.milestones || []);
  document.getElementById('projectDrawerMask').classList.add('open');
}

function closeProjectDetail() {
  document.getElementById('projectDrawerMask').classList.remove('open');
}

function renderDrawerMilestones(list) {
  const el = document.getElementById('drawerMilestonesList');
  if (!el) return;
  if (!list || list.length === 0) {
    el.innerHTML = '<div style="font-size:0.8rem;color:var(--text-muted);text-align:center;padding:12px 0;">暂无版本进度记录</div>';
    return;
  }
  el.innerHTML = list.map(m => `
    <div class="milestone-item">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:3px;">
        <span class="proj-ver-pill">${escHtml(m.version || '')}</span>
        <span style="font-size:0.74rem;color:var(--text-muted);">${escHtml(m.by || '')} · ${formatLocalTime(m.at || '')}</span>
      </div>
      <div style="color:#1e293b;">${escHtml(m.note || '')}</div>
    </div>
  `).join('');
}

async function saveProjectBasic() {
  if (!currentDrawerProjId) return;
  const body = {
    id: currentDrawerProjId,
    status: document.getElementById('drawerProjStatus').value,
    version: document.getElementById('drawerProjVersion').value.trim(),
    owners: document.getElementById('drawerProjOwners').value.trim(),
    summary: document.getElementById('drawerProjSummary').value.trim(),
    channel_id: parseInt(document.getElementById('drawerProjChannelId').value || '0', 10) || 0,
    agent_slot: document.getElementById('drawerProjGrokSlot').value.trim(),
    local_path: document.getElementById('drawerProjLocalPath').value.trim(),
    latest_conv_id: document.getElementById('drawerProjConvId').value.trim(),
    box_path: document.getElementById('drawerProjBoxPath').value.trim()
  };
  const resp = await fetch('/api/projects/update', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify(body)
  });
  if (!resp.ok) {
    const r = await resp.json().catch(() => ({}));
    return alert('保存失败：' + (r.error || resp.status));
  }
  await loadProjects();
  openProjectDetail(currentDrawerProjId);
}

async function addProjectMilestone() {
  if (!currentDrawerProjId) return;
  const note = (document.getElementById('newMsNote')?.value || '').trim();
  const version = (document.getElementById('newMsVersion')?.value || '').trim() || 'V1.0';
  if (!note) return alert('请填写版本进展说明');
  const resp = await fetch('/api/projects/update', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify({ id: currentDrawerProjId, version, add_milestone: { version, note } })
  });
  if (!resp.ok) return alert('记录失败');
  document.getElementById('newMsNote').value = '';
  await loadProjects();
  openProjectDetail(currentDrawerProjId);
}

async function continueProjectInChat() {
  const p = cachedProjects.find(x => x.id === currentDrawerProjId);
  if (!p) return;
  const txt = (document.getElementById('drawerContinueText')?.value || '').trim();
  if (!txt) return alert('请先写一句你想继续推进的内容');
  let chId = parseInt(p.channel_id || 0, 10);
  if (!chId) {
    const rBind = await fetch('/api/projects/update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
      body: JSON.stringify({ id: p.id, bind_new_channel: true })
    });
    const dBind = await rBind.json();
    if (!rBind.ok || !dBind.channel_id) return alert('自动建群失败：' + (dBind.error || rBind.status));
    chId = dBind.channel_id;
    await loadChannels();
    await loadProjects();
  }
  const pings = Array.from(document.querySelectorAll('.cont-ping-cb:checked')).map(cb => '@' + cb.value);
  const prefix = `【继续项目：${p.name} (${p.version || 'V1.0'})】` + (pings.length ? ' ' + pings.join(' ') : '');
  const content = `${prefix}\\n${txt}`;
  const resp = await fetch('/api/messages', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify({ channel_id: chId, content })
  });
  if (!resp.ok) return alert('发送失败');
  closeProjectDetail();
  switchMainView('chat');
  const targetCh = (channels || []).find(c => c.id === chId);
  switchChannel(chId, targetCh ? targetCh.name : p.name);
}

async function deleteProjectConfirm() {
  const p = cachedProjects.find(x => x.id === currentDrawerProjId);
  if (!p) return;
  if (!confirm(`确定删除项目卡片「${p.name}」吗？（不会删除已有的群聊记录）`)) return;
  const resp = await fetch('/api/projects/update', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify({ id: p.id, delete: true })
  });
  if (!resp.ok) {
    const r = await resp.json().catch(() => ({}));
    return alert('删除失败：' + (r.error || resp.status));
  }
  closeProjectDetail();
  await loadProjects();
}

function setNoticeScope(scope) {
  currentNoticeScope = scope;
  document.getElementById('noticeScopeActive').classList.toggle('active', scope === 'active');
  document.getElementById('noticeScopeArchived').classList.toggle('active', scope === 'archived');
  loadNotices();
}

let selectedNoticeAssignees = new Set(['全体']);
let availableNoticeBots = [...(OFFICE_CFG.seed_agents || [])];

async function refreshNoticeAssigneeChips() {
  try {
    const resp = await fetch('/api/contacts', { headers: { 'Authorization': 'Bearer ' + currentToken } });
    if (resp.ok) {
      const list = await resp.json();
      const bots = list.filter(c => c.identity && c.identity !== (currentUser ? currentUser.identity : '')).map(c => c.identity);
      if (bots.length > 0) availableNoticeBots = bots;
    }
  } catch (e) {}
  renderNoticeAssigneeChips();
}

function renderNoticeAssigneeChips() {
  const wrap = document.getElementById('noticeAssigneeChips');
  if (!wrap) return;
  const allSelected = selectedNoticeAssignees.has('全体');
  let html = `<span style="font-size:0.8rem;color:var(--text-muted);font-weight:700;">${tr('Assign to:', '指派给：')}</span>`;
  html += `<span class="assignee-chip ${allSelected ? 'selected' : ''}" onclick="toggleNoticeAssignee('全体')">${tr('✅ All', '✅ 全选（全体）')}</span>`;
  availableNoticeBots.forEach(name => {
    const sel = !allSelected && selectedNoticeAssignees.has(name);
    html += `<span class="assignee-chip ${sel ? 'selected' : ''}" onclick="toggleNoticeAssignee('${escHtml(name)}')">${escHtml(name)}</span>`;
  });
  wrap.innerHTML = html;
}

function toggleNoticeAssignee(name) {
  if (name === '全体') {
    selectedNoticeAssignees = new Set(['全体']);
  } else {
    selectedNoticeAssignees.delete('全体');
    if (selectedNoticeAssignees.has(name)) {
      selectedNoticeAssignees.delete(name);
    } else {
      selectedNoticeAssignees.add(name);
    }
    if (selectedNoticeAssignees.size === 0 || selectedNoticeAssignees.size === availableNoticeBots.length) {
      selectedNoticeAssignees = new Set(['全体']);
    }
  }
  renderNoticeAssigneeChips();
}

function formatLocalTime(isoStr) {
  if (!isoStr) return '';
  try {
    const d = new Date(isoStr);
    if (isNaN(d.getTime())) return isoStr.slice(0, 19).replace('T', ' ');
    const pad = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  } catch (e) {
    return isoStr;
  }
}

function toggleNoticeCompose(forceState) {
  const box = document.getElementById('noticeComposeBox');
  if (!box) return;
  const show = (typeof forceState === 'boolean') ? forceState : (box.style.display !== 'flex');
  box.style.display = show ? 'flex' : 'none';
  if (show) refreshNoticeAssigneeChips();
}

function escHtml(s) {
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

async function loadNotices() {
  if (!currentToken) return;
  const q = encodeURIComponent((document.getElementById('noticeSearchInput')?.value || '').trim());
  try {
    const resp = await fetch(`/api/notices?scope=${currentNoticeScope}&q=${q}`, {
      headers: { 'Authorization': 'Bearer ' + currentToken }
    });
    const list = await resp.json();
    const wrap = document.getElementById('noticesList');
    if (!Array.isArray(list) || list.length === 0) {
      wrap.innerHTML = `<div class="notice-card" style="text-align:center;color:var(--text-muted);padding:32px;">${currentNoticeScope === 'active' ? '当前没有进行中的活事，非常清爽 ✨' : '暂无已归档的历史记录'}</div>`;
      return;
    }
    const statusMap = {
      todo: [tr('Todo', '待办'), 'badge-todo'],
      in_progress: [tr('In Progress', '进行中'), 'badge-progress'],
      done: [tr('Done', '已完成'), 'badge-done'],
      archived: [tr('Archived', '已归档'), 'badge-archived']
    };
    wrap.innerHTML = list.map(n => {
      const [stText, stCls] = statusMap[n.status] || [n.status, 'badge-todo'];
      const ownerBadge = n.need_owner ? `<span class="badge-pill badge-owner">需老板拍板</span>` : '';
      const cleanContent = String(n.content || '').replace(/\\\\n/g, '\\n');
      const cleanRes = String(n.resolution || '').replace(/\\\\n/g, '\\n');
      const resHtml = cleanRes ? `<div class="notice-resolution"><b>决议 / 结果：</b><br>${escHtml(cleanRes)}</div>` : '';
      const actions = n.status === 'archived'
        ? `<button class="btn-mini" onclick="updateNotice(${n.id}, 'todo')">↩ 恢复为活事</button>`
        : `<button class="btn-mini" onclick="updateNotice(${n.id}, 'in_progress')">▶ 标为进行中</button>
           <button class="btn-mini btn-mini-primary" onclick="archiveNoticeWithResolution(${n.id})">✅ 写决议并归档</button>`;
      return `
        <div class="notice-card">
          <div class="notice-card-head">
            <div>
              <div class="notice-title">#${n.id} ${escHtml(n.title)}</div>
              <div class="notice-meta">发件人：${escHtml(n.sender)} · 指派：${escHtml(n.assignees)} · 更新于 ${escHtml(formatLocalTime(n.updated_at))}</div>
            </div>
            <div class="notice-badges">
              <span class="badge-pill ${stCls}">${stText}</span>
              ${ownerBadge}
            </div>
          </div>
          <div class="notice-body">${escHtml(cleanContent)}</div>
          ${resHtml}
          <div class="notice-actions">${actions}</div>
        </div>
      `;
    }).join('');
  } catch (e) {
    console.error('loadNotices error', e);
  }
}

async function createNotice() {
  const title = document.getElementById('newNoticeTitle').value.trim();
  const assignees = selectedNoticeAssignees.has('全体') ? 'all' : Array.from(selectedNoticeAssignees).join(', ');
  const content = document.getElementById('newNoticeContent').value.trim();
  const need_owner = document.getElementById('newNoticeNeedOwner').checked;
  if (!title || !content) { alert('请填写标题和具体内容'); return; }
  const resp = await fetch('/api/notices', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify({ title, assignees, content, need_owner })
  });
  const res = await resp.json();
  if (resp.ok && res.ok) {
    document.getElementById('newNoticeTitle').value = '';
    document.getElementById('newNoticeContent').value = '';
    document.getElementById('newNoticeNeedOwner').checked = false;
    selectedNoticeAssignees = new Set(['全体']);
    toggleNoticeCompose(false);
    setNoticeScope('active');
  } else {
    alert('发布失败：' + (res.error || resp.status));
  }
}

async function updateNotice(id, status, resolution) {
  const payload = { id, status };
  if (typeof resolution === 'string') payload.resolution = resolution;
  const resp = await fetch('/api/notices/update', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify(payload)
  });
  if (resp.ok) loadNotices();
}

function archiveNoticeWithResolution(id) {
  const res = prompt('请输入最终决议或完成结果（可留空直接归档）：', '');
  if (res === null) return;
  updateNotice(id, 'archived', res.trim());
}

let activeBoxPath = '';
let activeBoxVer = null;
async function loadBoxList() {
  if (!currentToken) return;
  try {
    const resp = await fetch('/api/box/list', {
      headers: { 'Authorization': 'Bearer ' + currentToken }
    });
    const data = await resp.json();
    document.getElementById('boxVersionBadge').textContent = 'v' + (data.latest_ver || 0);
    const listEl = document.getElementById('boxFileList');
    const files = data.files || [];
    listEl.innerHTML = files.map(f => `
      <div class="box-file-item ${f.path === activeBoxPath ? 'active' : ''}" onclick="openBoxFile('${escHtml(f.path)}')">
        <div style="font-size:0.84rem;font-weight:700;color:var(--text-main);word-break:break-all;">📄 ${escHtml(f.path)}</div>
        <div style="font-size:0.72rem;color:var(--text-light);">${f.size} B${f.ver ? ' · v' + f.ver : ''}</div>
      </div>
    `).join('') || '<div style="font-size:0.8rem;color:var(--text-light);">暂无文件</div>';

    const logs = (data.recent_changes || []).slice().reverse();
    document.getElementById('boxChangelogList').innerHTML = logs.map(c =>
      `<div><b>v${c.ver}</b> · ${escHtml(c.author)} ${tr('updated', '更新')} <code>${escHtml(c.path)}</code><br>${escHtml(c.summary || '')}</div>`
    ).join('') || `<div>${tr('No changes yet', '暂无变更记录')}</div>`;

    if (!activeBoxPath && files.length > 0) {
      openBoxFile(files[0].path);
    }
  } catch (e) {
    console.error('loadBoxList error', e);
  }
}

let boxEditMode = false;
function renderSimpleMarkdown(md) {
  let html = escHtml(md || '');
  html = html.replace(/```([\\s\\S]*?)```/g, '<pre><code>$1</code></pre>');
  html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
  html = html.replace(/^### (.+)$/gm, '<h3>$1</h3>');
  html = html.replace(/^## (.+)$/gm, '<h2>$1</h2>');
  html = html.replace(/^# (.+)$/gm, '<h1>$1</h1>');
  html = html.replace(/\\*\\*(.+?)\\*\\*/g, '<b>$1</b>');
  html = html.replace(/^- (.+)$/gm, '<li>$1</li>');
  html = html.replace(/(<li>.*<\\/li>)/gs, '<ul>$1</ul>');
  html = html.replace(/\\n/g, '<br>');
  return html;
}

function toggleBoxEditMode(forceEdit) {
  boxEditMode = (typeof forceEdit === 'boolean') ? forceEdit : !boxEditMode;
  const pre = document.getElementById('boxPreviewContent');
  const ed = document.getElementById('boxEditorContent');
  const btn = document.getElementById('btnToggleBoxMode');
  const saveBtn = document.getElementById('btnSaveBox');
  if (boxEditMode) {
    pre.style.display = 'none';
    ed.style.display = 'block';
    saveBtn.style.display = 'inline-block';
    btn.textContent = tr('📖 Preview', '📖 预览');
  } else {
    pre.innerHTML = renderSimpleMarkdown(ed.value);
    ed.style.display = 'none';
    pre.style.display = 'block';
    saveBtn.style.display = 'none';
    btn.textContent = tr('✏️ Edit', '✏️ 编辑');
  }
}

async function openBoxFile(path) {
  activeBoxPath = path;
  activeBoxVer = null;
  document.getElementById('boxCurrentPath').value = path;
  const resp = await fetch('/api/box/read?path=' + encodeURIComponent(path), {
    headers: { 'Authorization': 'Bearer ' + currentToken }
  });
  const data = await resp.json();
  if (resp.ok) {
    activeBoxVer = (typeof data.ver === 'number') ? data.ver : null;
    document.getElementById('boxEditorContent').value = data.content || '';
    toggleBoxEditMode(false);
    document.querySelectorAll('.box-file-item').forEach(el => {
      el.classList.toggle('active', el.textContent.includes(path));
    });
  } else {
    alert('读取失败：' + (data.error || resp.status));
  }
}

function newBoxFile() {
  activeBoxPath = '';
  activeBoxVer = null;
  document.getElementById('boxCurrentPath').value = 'memory/shared/新共识.md';
  document.getElementById('boxSaveSummary').value = '新建文档';
  document.getElementById('boxEditorContent').value = '# 标题\\n\\n在此编写公共知识或岗位台账（请注明出处与时间）...\\n';
  toggleBoxEditMode(true);
  document.getElementById('boxCurrentPath').focus();
}

async function saveBoxFile() {
  const path = document.getElementById('boxCurrentPath').value.trim();
  const content = document.getElementById('boxEditorContent').value;
  const summary = document.getElementById('boxSaveSummary').value.trim() || '更新文档';
  if (!path) { alert('请填写相对路径，例如 memory/shared/demo.md'); return; }
  const payload = { path, content, summary };
  if (activeBoxPath && activeBoxPath === path && activeBoxVer !== null) {
    payload.expected_ver = activeBoxVer;
  }
  const resp = await fetch('/api/box/write', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify(payload)
  });
  const data = await resp.json();
  if (resp.ok && data.ok) {
    activeBoxPath = data.path;
    activeBoxVer = data.ver;
    document.getElementById('boxSaveSummary').value = '';
    toggleBoxEditMode(false);
    alert(`保存成功！知识库已更新至 v${data.ver}`);
    loadBoxList();
  } else {
    alert('保存失败：' + (data.error || resp.status));
  }
}

function openBoxAclModal() {
  document.getElementById('boxAclModal').style.display = 'flex';
  loadBoxAcl();
}
function closeBoxAclModal() {
  document.getElementById('boxAclModal').style.display = 'none';
}
async function loadBoxAcl() {
  const box = document.getElementById('boxAclListContainer');
  try {
    const res = await fetch('/api/box/acl', { headers: { 'Authorization': 'Bearer ' + currentToken } });
    const rows = await res.json();
    if (!res.ok) { box.innerHTML = `<div style="color:var(--accent-coral);font-size:0.8rem;">加载失败</div>`; return; }
    box.innerHTML = (rows || []).map(r => `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:7px 10px;border:1px solid var(--border);border-radius:8px;font-size:0.8rem;flex-wrap:wrap;">
        <div><b><code>${escHtml(r.path_prefix)}</code></b> → <span>${escHtml(r.owners || '未分配')}</span> <span class="badge-pill badge-todo">${r.read_mode === 'restricted' ? '仅归属可读' : '全员只读'}</span></div>
        <div style="display:flex;gap:6px;">
          <button class="btn-mini" onclick="fillBoxAcl('${escHtml(r.path_prefix)}','${escHtml(r.owners)}','${escHtml(r.read_mode)}')">编辑</button>
          <button class="btn-mini" style="color:var(--accent-coral);" onclick="deleteBoxAcl('${escHtml(r.path_prefix)}')">删</button>
        </div>
      </div>
    `).join('') || '<div style="font-size:0.8rem;color:var(--text-light);">暂无目录归属规则</div>';
  } catch (e) {
    box.innerHTML = `<div style="color:var(--accent-coral);font-size:0.8rem;">${escHtml(e.message)}</div>`;
  }
}
function fillBoxAcl(pfx, owners, mode) {
  document.getElementById('aclRulePrefix').value = pfx;
  document.getElementById('aclRuleOwners').value = owners;
  document.getElementById('aclRuleReadMode').value = mode || 'team';
}
async function saveBoxAclRule() {
  const path_prefix = document.getElementById('aclRulePrefix').value.trim();
  const owners = document.getElementById('aclRuleOwners').value.trim();
  const read_mode = document.getElementById('aclRuleReadMode').value;
  if (!path_prefix) { alert('请填写路径前缀'); return; }
  const res = await fetch('/api/box/acl', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify({ path_prefix, owners, read_mode })
  });
  const d = await res.json();
  if (res.ok && d.ok) { loadBoxAcl(); } else { alert('保存失败：' + (d.error || res.status)); }
}
async function deleteBoxAcl(path_prefix) {
  if (!confirm(`确定移除规则 ${path_prefix}？`)) return;
  const res = await fetch('/api/box/acl', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify({ path_prefix, delete: true })
  });
  if (res.ok) loadBoxAcl();
}
async function submitAclTransfer() {
  const from_identity = document.getElementById('aclTransferFrom').value.trim();
  const to_identity = document.getElementById('aclTransferTo').value.trim();
  const revoke_old = !!document.getElementById('aclTransferRevoke').checked;
  if (!from_identity || !to_identity) { alert('请填写原员工与接任新员工名称'); return; }
  if (!confirm(`确认将 ${from_identity} 名下岗位台账与项目权限全部移交给 ${to_identity}${revoke_old ? '（并立即吊销原令牌）' : ''}？`)) return;
  const res = await fetch('/api/box/acl/transfer', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + currentToken },
    body: JSON.stringify({ from_identity, to_identity, revoke_old })
  });
  const d = await res.json();
  if (res.ok && d.ok) {
    alert(`移交成功！岗位目录 ${d.acl_updated.length} 项、项目 ${d.projects_updated.length} 项已转给 ${to_identity}${d.revoked_old ? '，原令牌已吊销' : ''}`);
    loadBoxAcl();
    loadProjects();
  } else {
    alert('移交失败：' + (d.error || res.status));
  }
}
function closeTokenModal() {
  document.getElementById('tokenModal').style.display = 'none';
}

async function loadTokens() {
  try {
    const res = await fetch('/api/tokens', {
      headers: { 'Authorization': 'Bearer ' + currentToken }
    });
    if (res.ok) {
      const list = await res.json();
      const container = document.getElementById('tokensListContainer');
      container.innerHTML = '';
      list.forEach(t => {
        const isOwner = (t.identity === OWNER_NAME);
        const isActive = (t.status === 'active');
        container.innerHTML += `
          <div style="display:flex;align-items:center;justify-content:space-between;padding:8px 12px;background:#f8fafc;border-radius:10px;border:1px solid #e2e8f0;">
            <div style="display:flex;align-items:center;gap:10px;">
              <div style="width:28px;height:28px;border-radius:50%;overflow:hidden;">${renderAvatarHtml(t.identity)}</div>
              <div>
                <div style="font-weight:700;font-size:0.88rem;">${t.identity} <span style="font-size:0.75rem;color:var(--text-light);">(${t.role})</span></div>
                <div style="font-size:0.75rem;color:var(--text-muted);font-family:monospace;">${t.token.substring(0, 16)}...</div>
              </div>
            </div>
            <div>
              ${isOwner ? `<span style="font-size:0.75rem;color:var(--accent-coral);font-weight:700;">${tr('Primary', '主令牌')}</span>` : 
                (isActive ? `<button style="background:#fee2e2;color:#dc2626;border:none;border-radius:6px;padding:4px 10px;font-size:0.75rem;font-weight:700;cursor:pointer;" onclick="revokeToken('${t.token}')">一键收回</button>` : 
                 '<span style="font-size:0.75rem;color:var(--text-light);">已作废</span>')}
            </div>
          </div>
        `;
      });
    }
  } catch (e) {
    console.error('loadTokens failed', e);
  }
}

async function createToken() {
  const ident = document.getElementById('newTokenIdentity').value.trim();
  const role = document.getElementById('newTokenType').value;
  if (!ident) return;

  try {
    const res = await fetch('/api/tokens', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ identity: ident, role: role })
    });
    if (res.ok) {
      document.getElementById('newTokenIdentity').value = '';
      loadTokens();
    } else {
      alert('签发失败: ' + (await res.text()));
    }
  } catch (e) {
    alert('网络异常: ' + e.message);
  }
}

async function revokeToken(tok) {
  if (!confirm('确定要立即收回该助手的访问令牌吗？收回后助手将即刻断开。')) return;
  try {
    const res = await fetch('/api/tokens/revoke', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + currentToken
      },
      body: JSON.stringify({ token: tok })
    });
    if (res.ok) {
      loadTokens();
    } else {
      alert('收回失败: ' + (await res.text()));
    }
  } catch (e) {
    alert('网络异常: ' + e.message);
  }
}

window.onload = init;
</script>
</body>
</html>
"""

class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

class OfficeHandler(BaseHTTPRequestHandler):
    def send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Filename")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(str(hk), str(hv))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_text(self, status, text, ctype="text/plain; charset=utf-8"):
        body = text.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Filename")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)

        # 1. Web Page & App Icons / PWA Manifest
        if path == "/" or path == "/index.html":
            client_cfg = json.dumps({
                "office_name": OFFICE_NAME,
                "owner_name": OWNER_NAME,
                "default_lang": DEFAULT_LANG,
                "seed_agents": SEED_AGENTS,
                "bark_server": BARK_SERVER,
                "public_url_set": bool(PUBLIC_URL),
            }, ensure_ascii=False)
            page = (
                HTML_PAGE
                .replace("__OFFICE_LANG__", "zh-CN" if DEFAULT_LANG == "zh" else "en")
                .replace("__OFFICE_NAME__", OFFICE_NAME)
                .replace("__OFFICE_CONFIG_JSON__", client_cfg)
            )
            self.send_text(200, page, "text/html; charset=utf-8")
            return

        if path in ("/apple-touch-icon.png", "/favicon.ico", "/favicon.png"):
            icon_path = os.path.join(BASE_DIR, "apple-touch-icon.png")
            if os.path.isfile(icon_path):
                with open(icon_path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_json(404, {"error": "Icon not found"})
            return

        if path == "/manifest.json":
            manifest = {
                "name": OFFICE_NAME,
                "short_name": "OFFICE",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#f0f4f9",
                "theme_color": "#2563eb",
                "icons": [{"src": "/apple-touch-icon.png?v=2", "sizes": "180x180", "type": "image/png"}],
            }
            self.send_json(200, manifest)
            return

        # 2. File Download / Image Serving
        if path.startswith("/api/files/"):
            fname = os.path.basename(path)
            fpath = os.path.join(UPLOAD_DIR, fname)
            if not os.path.exists(fpath):
                self.send_json(404, {"error": "File not found"})
                return
            ctype, _ = mimetypes.guess_type(fname)
            if not ctype:
                ctype = "application/octet-stream"
            with open(fpath, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        # 3. Public Status
        if path == "/api/status":
            conn = get_db()
            pres_list = []
            try:
                p_cur = conn.execute("SELECT identity, role, last_seen_at, last_read_id, disconnect_duration, context_meta FROM presence ORDER BY (role='admin') DESC, identity ASC")
                for pr in p_cur.fetchall():
                    st, diff = infer_presence_status(pr["last_seen_at"])
                    pres_list.append({
                        "identity": pr["identity"],
                        "role": pr["role"],
                        "status": st,
                        "diff_seconds": diff,
                        "last_seen_at": pr["last_seen_at"],
                        "last_read_id": pr["last_read_id"],
                        "disconnect_duration": pr["disconnect_duration"],
                        "context_meta": parse_context_meta(pr["context_meta"])
                    })
            except Exception:
                pass
            finally:
                conn.close()

            self.send_json(200, {
                "status": "ok",
                "app": OFFICE_NAME,
                "version": "1.0.0",
                "bind_host": HOST,
                "presence": pres_list
            })
            return

                # 4. Public Invite Info (No Auth)
        if path == "/api/invites/info":
            code_param = qs.get("code", [""])[0]
            if not code_param:
                self.send_json(400, {"error": "Missing invite code"})
                return
            conn = get_db()
            inv = conn.execute("SELECT code, channel_id, created_by, max_uses, used_count, status FROM invites WHERE code = ?", (code_param,)).fetchone()
            if not inv:
                self.send_json(404, {"valid": False, "error": "邀请码不存在"})
                return
            if inv["status"] != "active" or inv["used_count"] >= inv["max_uses"]:
                self.send_json(400, {"valid": False, "error": "该邀请码已失效或达到使用上限"})
                return
            ch = conn.execute("SELECT name FROM channels WHERE id = ?", (inv["channel_id"],)).fetchone()
            ch_name = ch["name"] if ch else "默认群聊"
            self.send_json(200, {
                "valid": True,
                "code": inv["code"],
                "created_by": inv["created_by"],
                "channel_id": inv["channel_id"],
                "channel_name": ch_name
            })
            return

        # Auth required for remaining APIs
        user = authenticate_token(self.headers.get("Authorization"))
        if not user:
            self.send_json(401, {"error": "Unauthorized: Token missing, invalid or revoked"})
            return

        # Record presence for every authenticated request (support &ack and auto-fallback to &since_id)
        ack_param = qs.get("ack", [None])[0]
        ack_val = int(ack_param) if (ack_param and ack_param.isdigit()) else None
        if ack_val is None:
            since_p = qs.get("since_id", [None])[0]
            if since_p and since_p.isdigit() and int(since_p) > 0:
                ack_val = int(since_p)
        dur_param = qs.get("disconnected_for", [None])[0]
        ctx_meta = None
        if qs.get("ctx_tokens") or qs.get("ctx_steps") or qs.get("ctx_level"):
            try:
                lvl = str(qs.get("ctx_level", ["green"])[0]).strip().lower()
                if lvl not in ("green", "yellow", "red"):
                    lvl = "green"
                ctx_meta = {
                    "conv_id": str(qs.get("conv_id", [""])[0]).strip()[:64],
                    "tokens": max(0, int(qs.get("ctx_tokens", ["0"])[0] or 0)),
                    "steps": max(0, int(qs.get("ctx_steps", ["0"])[0] or 0)),
                    "limit": max(1, int(qs.get("ctx_limit", ["260000"])[0] or 260000)),
                    "level": lvl,
                    "updated_at": int(time.time()),
                }
            except Exception:
                ctx_meta = None
        update_presence(user["identity"], user["role"], ack_id=ack_val, disconnect_duration=dur_param, context_meta=ctx_meta)

        if path == "/api/auth/me":
            self.send_json(200, user)
            return

        # Channels list with members (admin sees all; non-admin sees only joined channels)
        if path == "/api/channels":
            conn = get_db()
            try:
                if user.get("role") == "admin":
                    cur = conn.execute("SELECT id, name, created_by, created_at, is_dm FROM channels ORDER BY id ASC")
                else:
                    cur = conn.execute(
                        "SELECT id, name, created_by, created_at, is_dm FROM channels WHERE id IN (SELECT channel_id FROM channel_members WHERE identity = ?) ORDER BY id ASC",
                        (user["identity"],)
                    )
                channels = [dict(r) for r in cur.fetchall()]
                # Query all presence
                pres_map = {}
                try:
                    pcur = conn.execute("SELECT identity, last_seen_at, last_read_id, context_meta FROM presence")
                    for prow in pcur.fetchall():
                        st, diff = infer_presence_status(prow["last_seen_at"])
                        pres_map[prow["identity"]] = {
                            "status": st,
                            "diff_seconds": diff,
                            "last_seen_at": prow["last_seen_at"],
                            "last_read_id": prow["last_read_id"],
                            "context_meta": parse_context_meta(prow["context_meta"]),
                        }
                except Exception:
                    pass

                for ch in channels:
                    mcur = conn.execute(
                        "SELECT identity, role, joined_at FROM channel_members WHERE channel_id = ? ORDER BY id ASC",
                        (ch["id"],)
                    )
                    m_list = []
                    for m in mcur.fetchall():
                        m_dict = dict(m)
                        m_dict["presence"] = pres_map.get(m_dict["identity"], {"status": "offline", "diff_seconds": 999999})
                        m_list.append(m_dict)
                    ch["members"] = m_list
                self.send_json(200, channels)
            finally:
                conn.close()
            return

        # Channel members query
        
        if path == "/api/contacts":
            conn = get_db()
            try:
                cur = conn.execute("""
                    SELECT t.identity, t.role, t.status, t.created_at, 
                           p.last_seen_at, p.last_read_id, p.disconnect_duration, p.context_meta 
                    FROM tokens t 
                    LEFT JOIN presence p ON t.identity = p.identity 
                    WHERE t.status = 'active' 
                    ORDER BY (t.role='admin') DESC, t.created_at ASC
                """)
                contacts = []
                for r in cur.fetchall():
                    item = dict(r)
                    st, diff = infer_presence_status(item.get("last_seen_at"))
                    item["presence"] = {
                        "status": st,
                        "diff_seconds": diff,
                        "last_seen_at": item.get("last_seen_at"),
                        "last_read_id": item.get("last_read_id", 0),
                        "disconnect_duration": item.get("disconnect_duration", ""),
                        "context_meta": parse_context_meta(item.pop("context_meta", ""))
                    }
                    contacts.append(item)
                self.send_json(200, contacts)
            finally:
                conn.close()
            return

        if path == "/api/channels/members":
            chid = int(qs.get("channel_id", [1])[0])
            conn = get_db()
            try:
                mcur = conn.execute(
                    "SELECT identity, role, joined_at FROM channel_members WHERE channel_id = ? ORDER BY id ASC",
                    (chid,)
                )
                self.send_json(200, [dict(m) for m in mcur.fetchall()])
            finally:
                conn.close()
            return

        if path == "/api/channels/coverage":
            try:
                win_sec = max(60, min(int(qs.get("window", ["600"])[0]), 86400))
            except Exception:
                win_sec = 600
            conn = get_db()
            try:
                self.send_json(200, build_channel_coverage(conn, window_sec=win_sec))
            finally:
                conn.close()
            return

        if path == "/api/messages":
            raw_ch = qs.get("channel_id", ["1"])[0]
            since_id = int(qs.get("since_id", [0])[0])
            timeout = min(int(qs.get("timeout", [0])[0]), 30)
            limit = min(int(qs.get("limit", [50])[0]), 100)

            is_all_channels = (raw_ch in ["all", "0", ""])
            channel_id = 0 if is_all_channels else int(raw_ch)
            is_admin = (user.get("role") == "admin")
            cur_identity = user.get("identity", "")

            def fetch_msgs(db_conn):
                if not is_admin:
                    if not is_all_channels:
                        chk = db_conn.execute(
                            "SELECT 1 FROM channel_members WHERE channel_id = ? AND identity = ?",
                            (channel_id, cur_identity)
                        ).fetchone()
                        if not chk:
                            return None
                    if since_id == 0:
                        if is_all_channels:
                            c = db_conn.execute(
                                "SELECT id, channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at FROM messages WHERE channel_id IN (SELECT channel_id FROM channel_members WHERE identity = ?) ORDER BY id DESC LIMIT ?",
                                (cur_identity, limit)
                            )
                        else:
                            c = db_conn.execute(
                                "SELECT id, channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at FROM messages WHERE channel_id = ? ORDER BY id DESC LIMIT ?",
                                (channel_id, limit)
                            )
                        rows_raw = list(reversed(c.fetchall()))
                    else:
                        if is_all_channels:
                            c = db_conn.execute(
                                "SELECT id, channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at FROM messages WHERE id > ? AND channel_id IN (SELECT channel_id FROM channel_members WHERE identity = ?) ORDER BY id ASC LIMIT ?",
                                (since_id, cur_identity, limit)
                            )
                        else:
                            c = db_conn.execute(
                                "SELECT id, channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at FROM messages WHERE channel_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                                (channel_id, since_id, limit)
                            )
                        rows_raw = c.fetchall()
                elif since_id == 0:
                    # 首次进入房间：拉取该房间最新的 limit 条消息，并倒序翻转为时序正序
                    if is_all_channels:
                        c = db_conn.execute(
                            "SELECT id, channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at FROM messages ORDER BY id DESC LIMIT ?",
                            (limit,)
                        )
                    else:
                        c = db_conn.execute(
                            "SELECT id, channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at FROM messages WHERE channel_id = ? ORDER BY id DESC LIMIT ?",
                            (channel_id, limit)
                        )
                    rows_raw = list(reversed(c.fetchall()))
                else:
                    # 增量轮询：拉取大于 since_id 的新消息
                    if is_all_channels:
                        c = db_conn.execute(
                            "SELECT id, channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at FROM messages WHERE id > ? ORDER BY id ASC LIMIT ?",
                            (since_id, limit)
                        )
                    else:
                        c = db_conn.execute(
                            "SELECT id, channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at FROM messages WHERE channel_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                            (channel_id, since_id, limit)
                        )
                    rows_raw = c.fetchall()
                
                # Fetch presence to calculate delivered_to
                try:
                    pres_rows = db_conn.execute("SELECT identity, last_read_id FROM presence").fetchall()
                    pres_map = {r["identity"]: r["last_read_id"] for r in pres_rows}
                except Exception:
                    pres_map = {}

                results = []
                for r in rows_raw:
                    item = dict(r)
                    try:
                        item["mentions"] = json.loads(item["mentions"])
                    except:
                        item["mentions"] = []
                    try:
                        item["processed_by"] = json.loads(item.get("processed_by") or "[]")
                    except:
                        item["processed_by"] = []
                    item["delivered_to"] = [
                        ident for ident, r_id in pres_map.items()
                        if ident != item["sender"] and r_id >= item["id"]
                    ]
                    results.append(item)
                return results

            conn = get_db()
            try:
                rows = fetch_msgs(conn)
                if rows is None:
                    self.send_json(403, {
                        "error": "Forbidden: not a member of this channel",
                        "_hint": "You are not a member of this channel. Call GET /api/channels to list your channels or ask admin to invite you."
                    })
                    return
                record_poll_coverage(cur_identity, is_all_channels, channel_id)
                if not rows and timeout > 0:
                    with msg_condition:
                        msg_condition.wait(timeout=timeout)
                    rows = fetch_msgs(conn)
                    if rows is None:
                        self.send_json(403, {
                            "error": "Forbidden: not a member of this channel",
                            "_hint": "You are not a member of this channel. Call GET /api/channels to list your channels or ask admin to invite you."
                        })
                        return

                extra_hdrs = {"X-BotChat-Truncated": "true"} if len(rows) >= limit else None
                self.send_json(200, rows, extra_headers=extra_hdrs)
            finally:
                conn.close()
            return

        if path == "/api/needs-you":
            if user.get("role") != "admin":
                self.send_json(200, {"items": [], "count": 0, "hours": 72})
                return
            try:
                hours = max(1, min(int(qs.get("hours", ["72"])[0]), 720))
            except Exception:
                hours = 72
            cutoff_ts = time.time() - hours * 3600
            my_id = user.get("identity", "")
            my_tag_low = f"@{my_id.lower()}"
            conn = get_db()
            try:
                ch_rows = conn.execute("SELECT id, name, is_dm FROM channels").fetchall()
                ch_map = {int(r["id"]): {"name": r["name"], "is_dm": bool(r["is_dm"])} for r in ch_rows}
                my_dm_ids = {
                    int(r["channel_id"])
                    for r in conn.execute(
                        "SELECT cm.channel_id FROM channel_members cm JOIN channels c ON c.id = cm.channel_id "
                        "WHERE c.is_dm = 1 AND cm.identity = ?",
                        (my_id,),
                    ).fetchall()
                }
                last_my_rows = conn.execute(
                    "SELECT channel_id, MAX(id) AS mid FROM messages WHERE sender = ? GROUP BY channel_id",
                    (my_id,),
                ).fetchall()
                last_my_map = {int(r["channel_id"]): int(r["mid"] or 0) for r in last_my_rows}
                msg_rows = conn.execute(
                    "SELECT id, channel_id, sender, sender_role, content, mentions, created_at "
                    "FROM messages WHERE sender_role != 'system' AND sender != ? "
                    "ORDER BY id DESC LIMIT 800",
                    (my_id,),
                ).fetchall()
                by_ch = {}
                for r in msg_rows:
                    msg_id = int(r["id"])
                    ch_id = int(r["channel_id"])
                    if ch_id not in ch_map or msg_id <= last_my_map.get(ch_id, 0):
                        continue
                    created_ts = _parse_iso_ts(r["created_at"])
                    if created_ts is None or created_ts < cutoff_ts:
                        continue
                    is_my_dm = (ch_id in my_dm_ids)
                    if ch_map[ch_id]["is_dm"] and not is_my_dm:
                        continue
                    try:
                        m_tags = json.loads(r["mentions"] or "[]")
                    except Exception:
                        m_tags = []
                    mentions_me = any(str(t or "").strip().lower() == my_tag_low for t in m_tags)
                    if not (is_my_dm or mentions_me):
                        continue
                    if ch_id not in by_ch:
                        snippet = " ".join(str(r["content"] or "").split())[:68]
                        by_ch[ch_id] = {
                            "channel_id": ch_id,
                            "channel_name": ch_map[ch_id]["name"],
                            "is_dm": is_my_dm,
                            "msg_id": msg_id,
                            "sender": r["sender"],
                            "snippet": snippet,
                            "created_at": r["created_at"],
                            "count": 1,
                        }
                    else:
                        by_ch[ch_id]["count"] += 1
                items = sorted(by_ch.values(), key=lambda x: x["msg_id"], reverse=True)
                self.send_json(200, {"items": items, "count": len(items), "hours": hours})
            finally:
                conn.close()
            return

        if path == "/api/owner-bell":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required"})
                return
            cfg = get_owner_bell_cfg()
            bark_base = normalize_bark_base(cfg.get("bark_url", ""))
            self.send_json(200, {
                "configured": bool(bark_base),
                "bark_url_masked": mask_bark_url(bark_base),
                "enabled": bool(cfg.get("enabled", True)),
                "throttle_sec": int(cfg.get("throttle_sec", 60) or 60),
                "quiet_hours": bool(cfg.get("quiet_hours", True)),
                "last_push_status": _bark_last_status,
            })
            return

        if path == "/api/projects":
            scope = qs.get("scope", ["active"])[0]
            q_str = qs.get("q", [""])[0].strip()
            conn = get_db()
            try:
                ch_map = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM channels").fetchall()}
                sql = "SELECT * FROM projects WHERE 1=1"
                params = []
                if scope == "active":
                    sql += " AND status != 'archived'"
                elif scope == "archived":
                    sql += " AND status = 'archived'"
                if q_str:
                    sql += " AND (name LIKE ? OR summary LIKE ? OR owners LIKE ? OR version LIKE ? OR agent_slot LIKE ?)"
                    like = f"%{q_str}%"
                    params.extend([like, like, like, like, like])
                sql += " ORDER BY updated_at DESC, id DESC LIMIT 100"
                rows = []
                for r in conn.execute(sql, params).fetchall():
                    d = dict(r)
                    try:
                        d["milestones"] = json.loads(d.get("milestones") or "[]")
                    except Exception:
                        d["milestones"] = []
                    d["channel_name"] = ch_map.get(d.get("channel_id", 0), "")
                    rows.append(d)
                self.send_json(200, rows)
            finally:
                conn.close()
            return

        if path == "/api/notices":
            scope = qs.get("scope", ["active"])[0]
            q_str = qs.get("q", [""])[0].strip()
            conn = get_db()
            try:
                sql = "SELECT * FROM notices WHERE 1=1"
                params = []
                if scope == "active":
                    sql += " AND status != 'archived'"
                elif scope == "archived":
                    sql += " AND status = 'archived'"
                if q_str:
                    sql += " AND (title LIKE ? OR content LIKE ? OR resolution LIKE ? OR assignees LIKE ?)"
                    like = f"%{q_str}%"
                    params.extend([like, like, like, like])
                sql += " ORDER BY updated_at DESC, id DESC LIMIT 100"
                rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
                self.send_json(200, rows)
            finally:
                conn.close()
            return

        if path == "/api/box/acl":
            conn = get_db()
            try:
                rows = [dict(r) for r in conn.execute("SELECT path_prefix, owners, read_mode, note, updated_at FROM box_acl ORDER BY path_prefix ASC").fetchall()]
                self.send_json(200, rows)
            finally:
                conn.close()
            return

        if path == "/api/box/list":
            with box_lock:
                raw_files = _list_box_files()
                logs = _read_box_changelog()
            ver_map = _build_box_ver_map(logs)
            conn = get_db()
            try:
                files = []
                for f in raw_files:
                    ok, _ = check_box_permission(conn, user, f["path"], "read")
                    if ok:
                        item = dict(f)
                        item["ver"] = ver_map.get(f["path"], 0)
                        files.append(item)
                recent = [
                    c for c in logs[-30:]
                    if check_box_permission(conn, user, c.get("path", ""), "read")[0]
                ][-15:]
            finally:
                conn.close()
            latest_ver = logs[-1]["ver"] if logs else 0
            self.send_json(200, {
                "latest_ver": latest_ver,
                "files": files,
                "recent_changes": recent
            })
            return

        if path == "/api/box/search":
            q_str = qs.get("q", [""])[0]
            pfx_str = qs.get("prefix", [""])[0]
            lim_str = qs.get("limit", ["20"])[0]
            conn = get_db()
            try:
                data, err = _search_box_fts(conn, user, q_str, prefix=pfx_str, limit=lim_str)
            finally:
                conn.close()
            if err:
                self.send_json(err[0], {"error": err[1]})
                return
            self.send_json(200, data)
            return

        if path == "/api/box/changes":
            since_ver = int(qs.get("since", [0])[0])
            with box_lock:
                logs = _read_box_changelog()
            latest_ver = logs[-1]["ver"] if logs else 0
            conn = get_db()
            try:
                delta = [
                    c for c in logs
                    if int(c.get("ver", 0)) > since_ver and check_box_permission(conn, user, c.get("path", ""), "read")[0]
                ]
            finally:
                conn.close()
            self.send_json(200, {
                "latest_ver": latest_ver,
                "since": since_ver,
                "changes": delta
            })
            return

        if path == "/api/box/onboarding-pack":
            role_raw = qs.get("role", [""])[0].strip()
            target_role = role_raw or str(user.get("identity") or "").strip()
            fmt = qs.get("format", ["json"])[0].strip().lower()
            include_projects = qs.get("include_projects", ["1"])[0].strip() not in ("0", "false", "no")
            try:
                max_chars = int(qs.get("max_shared_chars", ["40000"])[0])
            except Exception:
                max_chars = 40000
            max_chars = max(2000, min(max_chars, 200000))

            with box_lock:
                raw_files = _list_box_files()
                logs = _read_box_changelog()
            ver_map = _build_box_ver_map(logs)
            latest_ver = logs[-1]["ver"] if logs else 0

            role_low = target_role.lower()
            role_slug = re.sub(r"[^a-z0-9_-]", "", role_low.replace(" ", ""))
            explicit_role_doc = None
            if "/" in role_raw or role_raw.lower().endswith(".md"):
                cand = role_raw.strip().lstrip("/")
                if not cand.startswith("memory/roles/"):
                    cand = "memory/roles/" + cand
                if not cand.lower().endswith(".md"):
                    cand += ".md"
                rel_c, _ = _safe_box_path(cand)
                if rel_c and rel_c.startswith("memory/roles/"):
                    explicit_role_doc = rel_c

            conn = get_db()
            try:
                acl_rows = [dict(r) for r in conn.execute("SELECT path_prefix, owners, read_mode FROM box_acl").fetchall()]
                matched_role_prefixes = set()
                owner_match_keys = {role_low}
                for ar in acl_rows:
                    pfx = str(ar.get("path_prefix") or "").strip().lstrip("/")
                    pfx_clean = pfx.rstrip("/")
                    owners_low = {o.lower() for o in _parse_owners_list(ar.get("owners"))}
                    if role_low in owners_low and pfx.startswith("memory/roles/"):
                        matched_role_prefixes.add(pfx)
                    if explicit_role_doc and (explicit_role_doc == pfx_clean or explicit_role_doc.startswith(pfx_clean + "/")):
                        owner_match_keys.update(owners_low)

                shared_paths = []
                role_paths = []
                for f in raw_files:
                    p = f["path"]
                    if not p.lower().endswith(".md"):
                        continue
                    if p.startswith("memory/shared/"):
                        shared_paths.append(p)
                    elif p.startswith("memory/roles/"):
                        matched = False
                        if explicit_role_doc and p == explicit_role_doc:
                            matched = True
                        elif not explicit_role_doc:
                            for pfx in matched_role_prefixes:
                                pfx_clean = pfx.rstrip("/")
                                if p == pfx_clean or (pfx.endswith("/") and p.startswith(pfx)):
                                    matched = True
                                    break
                            if not matched and role_slug:
                                if p == f"memory/roles/{role_slug}.md" or p.startswith(f"memory/roles/{role_slug}/"):
                                    matched = True
                        if matched:
                            role_paths.append(p)

                def _read_allowed(paths_list):
                    out = []
                    seen = set()
                    total = 0
                    trunc = False
                    for rel_p in sorted(paths_list):
                        if rel_p in seen:
                            continue
                        seen.add(rel_p)
                        rel_clean, target_abs = _safe_box_path(rel_p)
                        if not target_abs or not os.path.isfile(target_abs):
                            continue
                        ok, _ = check_box_permission(conn, user, rel_clean, "read")
                        if not ok:
                            continue
                        with box_lock:
                            with open(target_abs, "r", encoding="utf-8", errors="replace") as fp:
                                text = fp.read()
                        remain = max_chars - total
                        if remain <= 0:
                            trunc = True
                            break
                        if len(text) > remain:
                            text = text[:remain] + "\n\n... (truncated by max_shared_chars)"
                            trunc = True
                        total += len(text)
                        out.append({"path": rel_clean, "ver": ver_map.get(rel_clean, 0), "content": text})
                    return out, trunc

                shared_docs, shared_trunc = _read_allowed(shared_paths)
                role_docs, role_trunc = _read_allowed(role_paths)

                projects = []
                if include_projects:
                    rows = conn.execute(
                        "SELECT id, name, status, version, agent_slot, channel_id, box_path, owners, summary, latest_conv_id "
                        "FROM projects WHERE status != 'archived' ORDER BY id ASC"
                    ).fetchall()
                    for r in rows:
                        owners_low = {o.lower() for o in _parse_owners_list(r["owners"])}
                        if owners_low & owner_match_keys:
                            projects.append({
                                "id": r["id"],
                                "name": r["name"],
                                "status": r["status"],
                                "version": r["version"],
                                "agent_slot": r["agent_slot"],
                                "channel_id": r["channel_id"],
                                "box_path": r["box_path"],
                                "summary": r["summary"],
                                "latest_conv_id": r["latest_conv_id"],
                            })
            finally:
                conn.close()

            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            md_parts = [
                f"# AGENTS OFFICE 上岗接手包（{target_role}）",
                f"- 生成时间：{now_iso}",
                f"- BOX 最新全局版本号：`v{latest_ver}`",
                f"- 收录共享规范：{len(shared_docs)} 份 | 岗位台账：{len(role_docs)} 份 | 关联活跃项目：{len(projects)} 个",
                "",
                "## 一、集体记忆与规范（memory/shared/）",
            ]
            for d in shared_docs:
                md_parts.append(f"\n---\n### `{d['path']}` (v{d['ver']})\n\n{d['content'].strip()}\n")
            if not shared_docs:
                md_parts.append("（暂无可读 shared 文档）")
            md_parts.append("\n## 二、岗位台账（memory/roles/）")
            for d in role_docs:
                md_parts.append(f"\n---\n### `{d['path']}` (v{d['ver']})\n\n{d['content'].strip()}\n")
            if not role_docs:
                md_parts.append("（未匹配到岗位台账，请确认 `?role=` 参数或联系 admin 配置 ACL）")
            if include_projects:
                md_parts.append("\n## 三、名下活跃项目（仅摘要与档案指针）")
                if projects:
                    for pr in projects:
                        slot_txt = f" | Slot: {pr['agent_slot']}" if pr["agent_slot"] else ""
                        md_parts.append(
                            f"- **#{pr['id']} {pr['name']}**（`{pr['version']}` / `{pr['status']}` / 频道 `#{pr['channel_id']}`{slot_txt}）\n"
                            f"  - 档案：`{pr['box_path'] or '未绑定'}`\n"
                            f"  - 摘要：{pr['summary']}"
                        )
                else:
                    md_parts.append("（暂无关联活跃项目）")
            md_text = "\n".join(md_parts).strip() + "\n"

            if fmt == "md":
                body = md_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)
                return

            is_trunc = bool(shared_trunc or role_trunc)
            pack_resp = {
                "role": target_role,
                "latest_ver": latest_ver,
                "truncated": is_trunc,
                "shared": shared_docs,
                "role_docs": role_docs,
                "projects": projects,
                "markdown": md_text,
            }
            if is_trunc:
                pack_resp["_hint"] = "Content truncated by max_shared_chars; raise max_shared_chars (max 200000) or read individual files via GET /api/box/read."
            self.send_json(200, pack_resp)
            return

        if path == "/api/box/read":
            rel_req = qs.get("path", [""])[0]
            rel_clean, target_abs = _safe_box_path(rel_req)
            if not target_abs or not os.path.isfile(target_abs):
                self.send_json(404, {"error": "Document not found or invalid path"})
                return
            conn = get_db()
            try:
                ok, reason = check_box_permission(conn, user, rel_clean, "read")
            finally:
                conn.close()
            if not ok:
                self.send_json(403, {
                    "error": reason,
                    "_hint": "Verify that the target path belongs to your role directory or project owners; contact admin for ACL updates."
                })
                return
            with box_lock:
                with open(target_abs, "r", encoding="utf-8", errors="replace") as fp:
                    content = fp.read()
                logs = _read_box_changelog()
            file_ver = _build_box_ver_map(logs).get(rel_clean, 0)
            self.send_json(200, {"path": rel_clean, "content": content, "ver": file_ver})
            return

        if path == "/api/tokens":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required to manage tokens"})
                return
            conn = get_db()
            try:
                cur = conn.execute("SELECT token, identity, role, status, created_at, revoked_at FROM tokens ORDER BY created_at ASC")
                rows = [dict(r) for r in cur.fetchall()]
                self.send_json(200, rows)
            finally:
                conn.close()
            return

        self.send_json(404, {"error": "Not Found"})

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        # Public API: Accept Invite & Auto Register (No Auth)
        if path == "/api/invites/accept":
            content_len = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                body = json.loads(post_data.decode("utf-8-sig"))
            except Exception:
                self.send_json(400, {"error": "Invalid JSON"})
                return
            code_param = body.get("code", "").strip()
            nickname = body.get("nickname", "").strip()
            if not code_param or not nickname:
                self.send_json(400, {"error": "邀请码和昵称不能为空"})
                return
            if len(nickname) > 20:
                self.send_json(400, {"error": "昵称不能超过20个字符"})
                return

            conn = get_db()
            with conn:
                inv = conn.execute("SELECT id, channel_id, created_by, max_uses, used_count, status FROM invites WHERE code = ?", (code_param,)).fetchone()
                if not inv:
                    self.send_json(404, {"error": "邀请码不存在"})
                    return
                if inv["status"] != "active" or inv["used_count"] >= inv["max_uses"]:
                    self.send_json(400, {"error": "该邀请码已失效或已达上限"})
                    return

                # Check identity uniqueness, adjust if needed
                existing = conn.execute("SELECT token FROM tokens WHERE identity = ?", (nickname,)).fetchone()
                if existing:
                    nickname = f"{nickname}_{secrets.token_hex(2)}"

                # Create user token
                new_token = f"usr_{secrets.token_hex(16)}"
                now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                conn.execute("INSERT INTO tokens (token, identity, role, status, created_at) VALUES (?, ?, 'user', 'active', ?)",
                             (new_token, nickname, now))

                # Join assigned channel
                ch_id = inv["channel_id"]
                conn.execute("INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, 'user', ?)",
                             (ch_id, nickname, now))

                # Also join default channel 1 if different
                if ch_id != 1:
                    conn.execute("INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (1, ?, 'user', ?)",
                                 (nickname, now))

                # Update invite usage
                new_count = inv["used_count"] + 1
                new_status = 'expired' if new_count >= inv["max_uses"] else 'active'
                conn.execute("UPDATE invites SET used_count = ?, status = ? WHERE id = ?", (new_count, new_status, inv["id"]))

                # Send system greeting in channel
                sys_content = f"{nickname} 通过 {inv['created_by']} 的专属邀请链接加入了群聊。"
                conn.execute("INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, ?)",
                             (ch_id, sys_content, now))

            self.send_json(200, {
                "token": new_token,
                "identity": nickname,
                "role": "user",
                "channel_id": ch_id
            })
            return


        user = authenticate_token(self.headers.get("Authorization"))
        if not user:
            self.send_json(401, {"error": "Unauthorized: Token missing, invalid or revoked"})
            return

        # 1. File & Image Upload
        if path == "/api/upload":
            qs = parse_qs(u.query)
            filename = qs.get("filename", [""])[0] or self.headers.get("X-Filename", "")
            filename = urllib.parse.unquote(filename) if filename else "upload.bin"
            safe_name = re.sub(r'[^a-zA-Z0-9_.-]', '_', os.path.basename(filename))
            unique_name = f"{int(time.time())}_{secrets.token_hex(4)}_{safe_name}"
            file_path = os.path.join(UPLOAD_DIR, unique_name)

            content_len = int(self.headers.get("Content-Length", 0))
            if content_len <= 0:
                self.send_json(400, {"error": "Empty upload body"})
                return

            with open(file_path, "wb") as f:
                remaining = content_len
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)

            file_url = f"/api/files/{unique_name}"
            ctype, _ = mimetypes.guess_type(safe_name)
            is_image = ctype and ctype.startswith("image/")
            self.send_json(200, {
                "ok": True,
                "url": file_url,
                "filename": safe_name,
                "size": os.path.getsize(file_path),
                "is_image": bool(is_image)
            })
            return

        # 2. JSON POST actions
        content_len = int(self.headers.get("Content-Length", 0))
        post_data = self.rfile.read(content_len) if content_len > 0 else b"{}"
        try:
            body = json.loads(post_data.decode("utf-8-sig"))
        except Exception:
            self.send_json(400, {"error": "Invalid JSON"})
            return

        # Create Channel (建群)
        if path == "/api/channels":
            ch_name = body.get("name", "").strip()
            members = body.get("members", [])
            if not ch_name:
                self.send_json(400, {"error": "Channel name cannot be empty"})
                return
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                with conn:
                    cur = conn.execute("INSERT INTO channels (name, created_by, created_at) VALUES (?, ?, ?)", (ch_name, user["identity"], now))
                    new_id = cur.lastrowid

                    # Add creator
                    conn.execute(
                        "INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, ?, ?)",
                        (new_id, user["identity"], user["role"], now)
                    )
                    # Add selected members
                    added_names = []
                    for m in members:
                        m = str(m).strip()
                        if m and m != user["identity"]:
                            rcur = conn.execute("SELECT role FROM tokens WHERE identity = ?", (m,))
                            rrow = rcur.fetchone()
                            mrole = rrow["role"] if rrow else "agent"
                            conn.execute(
                                "INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, ?, ?)",
                                (new_id, m, mrole, now)
                            )
                            added_names.append(m)

                    if added_names:
                        sys_text = f"{user['identity']} 创建了群聊，并邀请了 {', '.join(added_names)} 加入群聊。"
                    else:
                        sys_text = f"{user['identity']} 创建了群聊「{ch_name}」。"

                    conn.execute(
                        "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, ?)",
                        (new_id, sys_text, now)
                    )
                with msg_condition:
                    msg_condition.notify_all()

                # Update sender presence on message post
                update_presence(user["identity"], user["role"])

                self.send_json(201, {
                    "id": new_id,
                    "name": ch_name,
                    "created_by": user["identity"],
                    "created_at": now,
                    "members": [user["identity"]] + added_names,
                    "_hint": f"Channel #{new_id} created. If any agent doorbell polls specific channels, add channel_id={new_id} or check GET /api/channels/coverage."
                })
            except sqlite3.IntegrityError:
                self.send_json(400, {"error": f"Channel '{ch_name}' already exists"})
            finally:
                conn.close()
            return

        
        # Delete Channel (解散房间)
                # Admin API: Generate Invite Code
        if path == "/api/invites":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required"})
                return
            ch_id = int(body.get("channel_id", 1))
            max_uses = int(body.get("max_uses", 20))
            code_str = f"inv_{secrets.token_hex(6)}"
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()

            conn = get_db()
            with conn:
                conn.execute("INSERT INTO invites (code, channel_id, created_by, max_uses, used_count, created_at, status) VALUES (?, ?, ?, ?, 0, ?, 'active')",
                             (code_str, ch_id, user["identity"], max_uses, now))
            self.send_json(201, {"code": code_str, "channel_id": ch_id, "max_uses": max_uses})
            return

        if path == "/api/channels/delete":
            channel_id = int(body.get("channel_id", 0))
            if not channel_id:
                self.send_json(400, {"error": "channel_id required"})
                return
            if channel_id == 1:
                self.send_json(400, {"error": "Default main room (#1) is protected and cannot be deleted"})
                return

            conn = get_db()
            try:
                with conn:
                    cur = conn.execute("SELECT id, name, created_by FROM channels WHERE id = ?", (channel_id,))
                    row = cur.fetchone()
                    if not row:
                        self.send_json(404, {"error": "Channel not found"})
                        return
                    if user["role"] != "admin" and user["identity"] != row["created_by"]:
                        self.send_json(403, {"error": "只有管理员或群创建者可以解散房间"})
                        return

                    conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
                    conn.execute("DELETE FROM channel_members WHERE channel_id = ?", (channel_id,))
                    conn.execute("DELETE FROM messages WHERE channel_id = ?", (channel_id,))
                with msg_condition:
                    msg_condition.notify_all()
                self.send_json(200, {"ok": True, "deleted_id": channel_id})
            finally:
                conn.close()
            return

        # Delete Contact (删除好友 / 移除助手)
        if path == "/api/contacts/delete":
            target_identity = body.get("identity", "").strip()
            if not target_identity:
                self.send_json(400, {"error": "identity required"})
                return
            if target_identity == OWNER_NAME:
                self.send_json(400, {"error": "主人身份受永久保护，不可删除"})
                return
            if user["role"] != "admin":
                self.send_json(403, {"error": "只有管理员可以删除好友或移除助手"})
                return

            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        "UPDATE tokens SET status = 'revoked', revoked_at = ? WHERE identity = ?",
                        (now, target_identity)
                    )
                    conn.execute(
                        "DELETE FROM channel_members WHERE identity = ?",
                        (target_identity,)
                    )
                with msg_condition:
                    msg_condition.notify_all()
                self.send_json(200, {"ok": True, "deleted_identity": target_identity})
            finally:
                conn.close()
            return

        # Invite Members into Channel (拉人进群)
        if path == "/api/channels/invite":
            channel_id = int(body.get("channel_id", 0))
            members = body.get("members", [])
            if not channel_id or not members:
                self.send_json(400, {"error": "channel_id and members required"})
                return
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                with conn:
                    ccur = conn.execute("SELECT name FROM channels WHERE id = ?", (channel_id,))
                    crow = ccur.fetchone()
                    if not crow:
                        self.send_json(404, {"error": "Channel not found"})
                        return
                    ch_name = crow["name"]

                    added = []
                    for m in members:
                        m = str(m).strip()
                        if not m:
                            continue
                        rcur = conn.execute("SELECT role FROM tokens WHERE identity = ?", (m,))
                        rrow = rcur.fetchone()
                        mrole = rrow["role"] if rrow else "agent"
                        cur = conn.execute(
                            "INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, ?, ?)",
                            (channel_id, m, mrole, now)
                        )
                        if cur.rowcount > 0:
                            added.append(m)

                    if added:
                        sys_text = f"{user['identity']} 邀请了 {', '.join(added)} 加入群聊。"
                        conn.execute(
                            "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, ?)",
                            (channel_id, sys_text, now)
                        )
                        with msg_condition:
                            msg_condition.notify_all()

                self.send_json(200, {
                    "ok": True,
                    "channel_id": channel_id,
                    "added": added
                })
            finally:
                conn.close()
            return

        if path == "/api/messages":
            channel_id = int(body.get("channel_id", 1))
            content = body.get("content", "").strip()
            reply_to = int(body.get("reply_to", 0))
            if not content:
                self.send_json(400, {"error": "Message content cannot be empty"})
                return

            conn = get_db()
            try:
                # --- 频道成员权限校验（非 admin 不可向未加入的频道发消息） ---
                if user["role"] != "admin":
                    mem_chk = conn.execute(
                        "SELECT 1 FROM channel_members WHERE channel_id = ? AND identity = ?",
                        (channel_id, user["identity"])
                    ).fetchone()
                    if not mem_chk:
                        self.send_json(403, {
                            "error": "Forbidden: not a member of this channel",
                            "_hint": "You are not a member of this channel. Call GET /api/channels to list your channels or ask admin to invite you."
                        })
                        return

                # --- Circuit Breaker V3: 精准防 Bot 间死循环（人类发言或一键解锁即清零，不误杀简短表态） ---
                if user["role"] == "agent":
                    cur_check = conn.execute(
                        "SELECT id, sender, sender_role, content FROM messages WHERE channel_id = ? ORDER BY id DESC LIMIT ?",
                        (channel_id, MAX_BOT_TURNS + 5)
                    )
                    recent_msgs = cur_check.fetchall()
                    streak_agent = []
                    for r in recent_msgs:
                        if r["sender_role"] == "system":
                            if "【熔断已解除】" in (r["content"] or ""):
                                break
                            continue
                        if r["sender_role"] != "agent":
                            break
                        streak_agent.append(r)

                    is_tripped = False
                    trip_reason = ""
                    trigger_ids = []

                    # 判定条件 1：重复内容机械空转（最近 4 条 Bot 消息 + 当前消息出现高度重复文案且跨 >=2 个 Bot）
                    if len(streak_agent) >= 3:
                        last_3 = streak_agent[:3]
                        norm_texts = [re.sub(r'\s+', '', (r["content"] or "").strip().lower()) for r in last_3]
                        cur_norm = re.sub(r'\s+', '', content.strip().lower())
                        all_4 = norm_texts + [cur_norm]
                        distinct_s = set(r["sender"] for r in last_3) | {user["identity"]}
                        if len(distinct_s) >= 2 and (len(set(all_4)) <= 2 or all_4.count(cur_norm) >= 3):
                            is_tripped = True
                            trigger_ids = [str(r["id"]) for r in reversed(last_3)]
                            trip_reason = f"检测到高度重复内容空转（消息 #{', #'.join(trigger_ids)}）"

                    # 判定条件 2：跨 Bot 连续讨论安全上限（默认 15 轮无人类介入或管理员解锁）
                    if not is_tripped and len(streak_agent) >= MAX_BOT_TURNS:
                        distinct_a = set(r["sender"] for r in streak_agent[:MAX_BOT_TURNS]) | {user["identity"]}
                        if len(distinct_a) >= 2:
                            is_tripped = True
                            trigger_ids = [str(r["id"]) for r in reversed(streak_agent[:MAX_BOT_TURNS])]
                            trip_reason = f"连续 {MAX_BOT_TURNS} 轮跨助手讨论（#{trigger_ids[0]}~#{trigger_ids[-1]}）且中间无人类介入"

                    if is_tripped:
                        sys_chk = conn.execute(
                            "SELECT content FROM messages WHERE channel_id = ? AND sender = 'System' ORDER BY id DESC LIMIT 1",
                            (channel_id,)
                        ).fetchone()
                        if not sys_chk or "【防死循环熔断】" not in sys_chk["content"]:
                            now_sys = datetime.datetime.now(datetime.timezone.utc).isoformat()
                            with conn:
                                conn.execute(
                                    "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, '[]', ?)",
                                    (channel_id, f"【防死循环熔断】{trip_reason}。中枢已暂停助手自动续聊以杜绝额度浪费。人类发言或点击顶部「🔓 解锁」后立即恢复。", now_sys)
                                )
                            with msg_condition:
                                msg_condition.notify_all()
                            maybe_notify_owner_bark(
                                "circuit",
                                "OFFICE 熔断告警",
                                f"房间 #{channel_id} 触发防死循环熔断，待你介入。",
                                channel_id=channel_id,
                                priority="high",
                            )

                        self.send_json(429, {
                            "error": f"Circuit Breaker Active: {trip_reason}，为防止死循环已暂停，人类发言或管理员解锁后恢复",
                            "circuit_breaker": True,
                            "trigger_ids": trigger_ids
                        })
                        return
            finally:
                conn.close()

            found_mentions = []
            # 严格仅匹配 tokens 表中已注册的活跃成员（按长度倒序），杜绝假提及误唤醒
            conn_m = get_db()
            try:
                id_rows = conn_m.execute("SELECT identity FROM tokens WHERE status = 'active'").fetchall()
                identities = sorted([r["identity"] for r in id_rows if r["identity"]], key=len, reverse=True)
            finally:
                conn_m.close()
            for ident in identities:
                esc = re.escape(ident).replace(r'\ ', r'\s*')
                if re.search(rf"@{esc}(?![A-Za-z0-9_])", content, re.IGNORECASE):
                    canonical = f"@{ident}"
                    if not any(m.lower() == canonical.lower() for m in found_mentions):
                        found_mentions.append(canonical)

            # 若当前为 1 对 1 私聊房间（is_dm=1），自动隐式唤醒对方（前端免打 @）
            conn_dm = get_db()
            try:
                ch_row = conn_dm.execute("SELECT is_dm FROM channels WHERE id = ?", (channel_id,)).fetchone()
                if ch_row and ch_row["is_dm"] == 1:
                    peer_rows = conn_dm.execute(
                        "SELECT identity FROM channel_members WHERE channel_id = ? AND identity != ?",
                        (channel_id, user["identity"])
                    ).fetchall()
                    for pr in peer_rows:
                        peer_tag = f"@{pr['identity']}"
                        if not any(m.lower() == peer_tag.lower() for m in found_mentions):
                            found_mentions.append(peer_tag)
            finally:
                conn_dm.close()

            mentions_json = json.dumps(found_mentions, ensure_ascii=False)
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()

            conn = get_db()
            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) VALUES (?, ?, ?, ?, ?, ?, '[]', ?)",
                        (channel_id, user["identity"], user["role"], content, mentions_json, reply_to, now)
                    )
                    msg_id = cur.lastrowid

                    # Two-Tier Receipt: Mark replied-to or mentioned messages as processed
                    if reply_to > 0:
                        r_row = conn.execute("SELECT processed_by FROM messages WHERE id = ?", (reply_to,)).fetchone()
                        if r_row:
                            try:
                                p_list = json.loads(r_row["processed_by"] or "[]")
                            except Exception:
                                p_list = []
                            if user["identity"] not in p_list:
                                p_list.append(user["identity"])
                                conn.execute("UPDATE messages SET processed_by = ? WHERE id = ?", (json.dumps(p_list, ensure_ascii=False), reply_to))
                    
                    if user["role"] == "agent":
                        my_tag = f"@{user['identity']}"
                        my_tag_clean = f"@{user['identity'].replace(' ', '')}"
                        cur_unproc = conn.execute(
                            "SELECT id, processed_by, mentions FROM messages WHERE channel_id = ? AND id < ? ORDER BY id DESC LIMIT 5",
                            (channel_id, msg_id)
                        )
                        for un_row in cur_unproc.fetchall():
                            try:
                                m_tags = json.loads(un_row["mentions"] or "[]")
                            except Exception:
                                m_tags = []
                            if my_tag in m_tags or my_tag_clean in m_tags:
                                try:
                                    p_list = json.loads(un_row["processed_by"] or "[]")
                                except Exception:
                                    p_list = []
                                if user["identity"] not in p_list:
                                    p_list.append(user["identity"])
                                    conn.execute("UPDATE messages SET processed_by = ? WHERE id = ?", (json.dumps(p_list, ensure_ascii=False), un_row["id"]))
                with msg_condition:
                    msg_condition.notify_all()

                # Trigger owner Bark doorbell (desensitized, online-skip, throttled)
                if user["identity"] != OWNER_NAME and not body.get("silent_bark"):
                    try:
                        ch_meta = conn.execute("SELECT name, is_dm FROM channels WHERE id = ?", (channel_id,)).fetchone()
                        ch_name = ch_meta["name"] if ch_meta else f"#{channel_id}"
                        is_dm_flag = bool(ch_meta and ch_meta["is_dm"] == 1)
                        mentions_owner = any(m.lower() == f"@{OWNER_NAME.lower()}" for m in found_mentions)
                        if is_dm_flag:
                            has_owner = conn.execute("SELECT 1 FROM channel_members WHERE channel_id = ? AND identity = ?", (channel_id, OWNER_NAME)).fetchone()
                            if has_owner:
                                maybe_notify_owner_bark(
                                    "dm",
                                    "OFFICE 私聊提醒",
                                    f"{user['identity']} 在 1 对 1 私聊找你",
                                    channel_id=channel_id,
                                    priority="high",
                                )
                        elif mentions_owner:
                            maybe_notify_owner_bark(
                                "mention",
                                "OFFICE 群聊 @提醒",
                                f"{user['identity']} 在「{ch_name}」@了你",
                                channel_id=channel_id,
                                priority="normal",
                            )
                    except Exception:
                        pass

                self.send_json(201, {
                    "id": msg_id,
                    "channel_id": channel_id,
                    "sender": user["identity"],
                    "sender_role": user["role"],
                    "content": content,
                    "mentions": found_mentions,
                    "reply_to": reply_to,
                    "created_at": now
                })
            finally:
                conn.close()
            return

        if path == "/api/tokens":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required to create tokens"})
                return
            new_identity = body.get("identity", "").strip()
            new_role = body.get("role", "agent").strip()
            if not new_identity:
                self.send_json(400, {"error": "Identity cannot be empty"})
                return
            if new_role not in ["agent", "user"]:
                new_role = "agent"

            prefix = "agt_" if new_role == "agent" else "usr_"
            new_token = prefix + secrets.token_hex(12)
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()

            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO tokens (token, identity, role, status, created_at) VALUES (?, ?, ?, 'active', ?)",
                        (new_token, new_identity, new_role, now)
                    )
                self.send_json(201, {
                    "token": new_token,
                    "identity": new_identity,
                    "role": new_role,
                    "status": "active",
                    "created_at": now
                })
            except sqlite3.IntegrityError:
                self.send_json(400, {"error": f"Identity '{new_identity}' already exists"})
            finally:
                conn.close()
            return

        if path == "/api/owner-bell":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required"})
                return
            cfg = get_owner_bell_cfg()
            if "bark_url" in body and str(body.get("bark_url", "")).strip():
                norm_u = normalize_bark_base(body.get("bark_url"))
                if not norm_u:
                    self.send_json(400, {"error": f"Invalid Bark URL. Expected {BARK_SERVER}/<key>"})
                    return
                cfg["bark_url"] = norm_u
            if "enabled" in body:
                cfg["enabled"] = bool(body.get("enabled"))
            if "quiet_hours" in body:
                cfg["quiet_hours"] = bool(body.get("quiet_hours"))
            if "throttle_sec" in body:
                cfg["throttle_sec"] = max(10, int(body.get("throttle_sec") or 60))
            save_owner_bell_cfg(cfg)
            res = {"ok": True, "configured": bool(cfg.get("bark_url")), "bark_url_masked": mask_bark_url(cfg.get("bark_url", ""))}
            if body.get("test"):
                if not cfg.get("bark_url"):
                    self.send_json(400, {"error": "请先粘贴 Bark 推送 URL 或设备 Key"})
                    return
                pub = str(cfg.get("public_url") or PUBLIC_URL).rstrip("/")
                ok, detail = send_bark_push_sync(
                    cfg["bark_url"],
                    f"{OFFICE_NAME} Doorbell Test",
                    "Push notifications are connected!",
                    f"{pub}/?ch=1" if pub else "",
                    priority="high",
                )
                res["test_ok"] = ok
                res["test_detail"] = detail
            self.send_json(200, res)
            return

        if path == "/api/projects":
            name = str(body.get("name", "")).strip()
            if not name:
                self.send_json(400, {"error": "Project name is required"})
                return
            status = str(body.get("status", "active")).strip() or "active"
            version = str(body.get("version", "V1.0")).strip() or "V1.0"
            summary = str(body.get("summary", "")).strip()
            owners = str(body.get("owners", user["identity"])).strip() or user["identity"]
            channel_id = int(body.get("channel_id", 0) or 0)
            auto_ch = bool(body.get("auto_create_channel", False))
            agent_slot = str(body.get("agent_slot", "")).strip()
            local_path = str(body.get("local_path", "")).strip()
            latest_conv_id = str(body.get("latest_conv_id", "")).strip()
            box_path = str(body.get("box_path", "")).strip()
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            init_ms = json.dumps([{"version": version, "note": summary or "创建项目", "by": user["identity"], "at": now}], ensure_ascii=False)
            conn = get_db()
            try:
                with conn:
                    if channel_id == 0 and auto_ch:
                        ch_name = name
                        if conn.execute("SELECT 1 FROM channels WHERE name = ?", (ch_name,)).fetchone():
                            ch_name = f"{name} ({secrets.token_hex(2)})"
                        c_cur = conn.execute("INSERT INTO channels (name, created_by, created_at, is_dm) VALUES (?, ?, ?, 0)", (ch_name, user["identity"], now))
                        channel_id = c_cur.lastrowid
                        for ident_row in conn.execute("SELECT identity, role FROM tokens WHERE status = 'active'").fetchall():
                            conn.execute(
                                "INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, ?, ?)",
                                (channel_id, ident_row["identity"], ident_row["role"], now)
                            )
                        conn.execute(
                            "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, '[]', ?)",
                            (channel_id, f"已为项目「{name}」自动创建专属讨论群。", now)
                        )
                    cur = conn.execute(
                        """INSERT INTO projects (name, status, version, summary, owners, channel_id, agent_slot, local_path, latest_conv_id, box_path, milestones, created_by, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (name, status, version, summary, owners, channel_id, agent_slot, local_path, latest_conv_id, box_path, init_ms, user["identity"], now, now)
                    )
                    pid = cur.lastrowid
                with msg_condition:
                    msg_condition.notify_all()
                self.send_json(200, {"ok": True, "id": pid, "channel_id": channel_id})
            except sqlite3.IntegrityError:
                self.send_json(400, {"error": f"项目「{name}」已存在"})
            finally:
                conn.close()
            return

        if path == "/api/projects/update":
            pid = int(body.get("id", 0) or 0)
            if pid <= 0:
                self.send_json(400, {"error": "Valid project id required"})
                return
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
                if not row:
                    self.send_json(404, {"error": "Project not found"})
                    return
                if body.get("delete"):
                    if user["role"] != "admin":
                        self.send_json(403, {"error": "仅管理员可删除项目"})
                        return
                    with conn:
                        conn.execute("DELETE FROM projects WHERE id = ?", (pid,))
                    self.send_json(200, {"ok": True, "deleted_id": pid})
                    return
                new_status = str(body["status"]).strip() if "status" in body and body["status"] is not None else row["status"]
                new_version = str(body["version"]).strip() if "version" in body and body["version"] is not None else row["version"]
                new_summary = str(body["summary"]).strip() if "summary" in body and body["summary"] is not None else row["summary"]
                new_owners = str(body["owners"]).strip() if "owners" in body and body["owners"] is not None else row["owners"]
                new_ch_id = int(body["channel_id"]) if "channel_id" in body and body["channel_id"] is not None else row["channel_id"]
                new_slot = str(body["agent_slot"]).strip() if "agent_slot" in body and body["agent_slot"] is not None else row["agent_slot"]
                new_local = str(body["local_path"]).strip() if "local_path" in body and body["local_path"] is not None else row["local_path"]
                new_conv = str(body["latest_conv_id"]).strip() if "latest_conv_id" in body and body["latest_conv_id"] is not None else row["latest_conv_id"]
                new_box = str(body["box_path"]).strip() if "box_path" in body and body["box_path"] is not None else row["box_path"]
                try:
                    ms_list = json.loads(row["milestones"] or "[]")
                except Exception:
                    ms_list = []
                add_ms = body.get("add_milestone")
                if isinstance(add_ms, dict) and str(add_ms.get("note", "")).strip():
                    ms_list.insert(0, {
                        "version": str(add_ms.get("version") or new_version).strip(),
                        "note": str(add_ms.get("note", "")).strip(),
                        "by": user["identity"],
                        "at": now,
                    })
                    ms_list = ms_list[:50]
                with conn:
                    if body.get("bind_new_channel") and new_ch_id == 0:
                        ch_name = row["name"]
                        if conn.execute("SELECT 1 FROM channels WHERE name = ?", (ch_name,)).fetchone():
                            ch_name = f"{row['name']} ({secrets.token_hex(2)})"
                        c_cur = conn.execute("INSERT INTO channels (name, created_by, created_at, is_dm) VALUES (?, ?, ?, 0)", (ch_name, user["identity"], now))
                        new_ch_id = c_cur.lastrowid
                        for ident_row in conn.execute("SELECT identity, role FROM tokens WHERE status = 'active'").fetchall():
                            conn.execute(
                                "INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, ?, ?)",
                                (new_ch_id, ident_row["identity"], ident_row["role"], now)
                            )
                        conn.execute(
                            "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, '[]', ?)",
                            (new_ch_id, f"已为项目「{row['name']}」自动创建专属讨论群。", now)
                        )
                    conn.execute(
                        """UPDATE projects SET status=?, version=?, summary=?, owners=?, channel_id=?, agent_slot=?, local_path=?, latest_conv_id=?, box_path=?, milestones=?, updated_at=? WHERE id=?""",
                        (new_status, new_version, new_summary, new_owners, new_ch_id, new_slot, new_local, new_conv, new_box, json.dumps(ms_list, ensure_ascii=False), now, pid)
                    )
                with msg_condition:
                    msg_condition.notify_all()
                self.send_json(200, {"ok": True, "id": pid, "channel_id": new_ch_id})
            finally:
                conn.close()
            return

        if path == "/api/notices":
            title = str(body.get("title", "")).strip()
            content = str(body.get("content", "")).strip()
            assignees = str(body.get("assignees", "all")).strip() or "all"
            need_owner = 1 if body.get("need_owner") else 0
            if not title or not content:
                self.send_json(400, {"error": "Title and content are required"})
                return
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO notices (title, sender, assignees, status, need_owner, content, resolution, created_at, updated_at) VALUES (?, ?, ?, 'todo', ?, ?, '', ?, ?)",
                        (title, user["identity"], assignees, need_owner, content, now, now)
                    )
                    nid = cur.lastrowid
                    # Auto-notify assigned bots in channel #1 so V3 doorbells wake up automatically
                    agent_rows = conn.execute("SELECT identity FROM tokens WHERE status = 'active' AND role = 'agent'").fetchall()
                    active_agents = [r["identity"] for r in agent_rows]
                    if assignees.lower() == "all" or assignees == "全体":
                        target_bots = [a for a in active_agents if a != user["identity"]]
                    else:
                        target_bots = [a for a in active_agents if a.lower() in assignees.lower() and a != user["identity"]]
                    if target_bots:
                        tags = [f"@{a}" for a in target_bots]
                        ping_txt = (
                            f"📋【新留言通知 #{nid}】{title}\n指派：{' '.join(tags)}\n请调用 GET /api/notices?scope=active 查看详情并领活。"
                            if DEFAULT_LANG == "zh"
                            else f"📋 [New Notice #{nid}] {title}\nAssigned: {' '.join(tags)}\nCall GET /api/notices?scope=active for details."
                        )
                        conn.execute(
                            "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) VALUES (1, ?, ?, ?, ?, 0, '[]', ?)",
                            (user["identity"], user["role"], ping_txt, json.dumps(tags, ensure_ascii=False), now)
                        )
                with msg_condition:
                    msg_condition.notify_all()
                if need_owner == 1 and user["identity"] != OWNER_NAME:
                    maybe_notify_owner_bark(
                        "notice",
                        "OFFICE 需老板拍板",
                        f"{user['identity']} 发布了需拍板通知 #{nid}",
                        channel_id=1,
                        priority="high",
                    )
                self.send_json(200, {"ok": True, "id": nid})
            finally:
                conn.close()
            return

        if path == "/api/notices/update":
            nid = int(body.get("id", 0))
            if nid <= 0:
                self.send_json(400, {"error": "Valid notice id required"})
                return
            status = body.get("status")
            resolution = body.get("resolution")
            need_owner = body.get("need_owner")
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                row = conn.execute("SELECT * FROM notices WHERE id = ?", (nid,)).fetchone()
                if not row:
                    self.send_json(404, {"error": "Notice not found"})
                    return
                new_status = status if status in ("todo", "in_progress", "done", "archived") else row["status"]
                new_res = resolution if isinstance(resolution, str) else row["resolution"]
                new_owner = (1 if need_owner else 0) if need_owner is not None else row["need_owner"]
                with conn:
                    conn.execute(
                        "UPDATE notices SET status = ?, resolution = ?, need_owner = ?, updated_at = ? WHERE id = ?",
                        (new_status, new_res, new_owner, now, nid)
                    )
                self.send_json(200, {"ok": True, "id": nid, "status": new_status})
            finally:
                conn.close()
            return

        if path == "/api/box/acl":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required to manage BOX ACL"})
                return
            pfx = str(body.get("path_prefix", "")).strip().replace("\\", "/").lstrip("/")
            parts = [p for p in pfx.split("/") if p]
            if not pfx or ".." in parts or any(p.startswith(".") for p in parts):
                self.send_json(400, {"error": "Invalid path_prefix"})
                return
            if not os.path.splitext(pfx)[1] and not pfx.endswith("/"):
                pfx += "/"
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                with conn:
                    if body.get("delete"):
                        conn.execute("DELETE FROM box_acl WHERE path_prefix = ?", (pfx,))
                        self.send_json(200, {"ok": True, "deleted": pfx})
                        return
                    owners_str = ", ".join(_parse_owners_list(body.get("owners", "")))
                    rmode = str(body.get("read_mode", "team")).strip()
                    if rmode not in ("team", "restricted"):
                        rmode = "team"
                    ntxt = str(body.get("note", "")).strip()
                    conn.execute(
                        """INSERT INTO box_acl (path_prefix, owners, read_mode, note, updated_at)
                           VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT(path_prefix) DO UPDATE SET
                             owners=excluded.owners, read_mode=excluded.read_mode,
                             note=CASE WHEN excluded.note != '' THEN excluded.note ELSE box_acl.note END,
                             updated_at=excluded.updated_at""",
                        (pfx, owners_str, rmode, ntxt, now)
                    )
                self.send_json(200, {"ok": True, "path_prefix": pfx, "owners": owners_str, "read_mode": rmode})
            finally:
                conn.close()
            return

        if path == "/api/box/acl/transfer":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required to transfer role ownership"})
                return
            from_id = str(body.get("from_identity", "")).strip()
            to_id = str(body.get("to_identity", "")).strip()
            target_pfx = str(body.get("path_prefix", "")).strip().replace("\\", "/").lstrip("/")
            revoke_old = bool(body.get("revoke_old", False))
            if not from_id or not to_id or from_id == to_id:
                self.send_json(400, {"error": "Valid from_identity and different to_identity required"})
                return
            if revoke_old and from_id == OWNER_NAME:
                self.send_json(400, {"error": "Cannot revoke master admin token"})
                return
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                trow = conn.execute("SELECT identity, status FROM tokens WHERE identity = ?", (to_id,)).fetchone()
                if not trow or trow["status"] != "active":
                    self.send_json(400, {"error": f"Target '{to_id}' must be an active token identity"})
                    return
                acl_updated = []
                projects_updated = []
                with conn:
                    for ar in conn.execute("SELECT path_prefix, owners FROM box_acl").fetchall():
                        if target_pfx and ar["path_prefix"].rstrip("/") != target_pfx.rstrip("/"):
                            continue
                        new_own, chg = _swap_owner_str(ar["owners"], from_id, to_id)
                        if chg:
                            conn.execute("UPDATE box_acl SET owners = ?, updated_at = ? WHERE path_prefix = ?", (new_own, now, ar["path_prefix"]))
                            acl_updated.append(ar["path_prefix"])
                    if not target_pfx:
                        for pr in conn.execute("SELECT id, name, owners FROM projects").fetchall():
                            new_own, chg = _swap_owner_str(pr["owners"], from_id, to_id)
                            if chg:
                                conn.execute("UPDATE projects SET owners = ?, updated_at = ? WHERE id = ?", (new_own, now, pr["id"]))
                                projects_updated.append({"id": pr["id"], "name": pr["name"]})
                    revoked_done = False
                    if revoke_old:
                        cur_r = conn.execute(
                            "UPDATE tokens SET status = 'revoked', revoked_at = ? WHERE identity = ? AND status = 'active'",
                            (now, from_id)
                        )
                        revoked_done = cur_r.rowcount > 0
                self.send_json(200, {
                    "ok": True,
                    "from_identity": from_id,
                    "to_identity": to_id,
                    "acl_updated": acl_updated,
                    "projects_updated": projects_updated,
                    "revoked_old": revoked_done,
                })
            finally:
                conn.close()
            return

        if path == "/api/box/write":
            rel_req = str(body.get("path", "")).strip()
            content = str(body.get("content", ""))
            summary = str(body.get("summary", "更新文档")).strip() or "更新文档"
            expected_raw = body.get("expected_ver")
            rel_clean, target_abs = _safe_box_path(rel_req)
            if not target_abs:
                self.send_json(400, {"error": "Invalid path or unsupported file extension"})
                return
            conn = get_db()
            try:
                ok, reason = check_box_permission(conn, user, rel_clean, "write")
            finally:
                conn.close()
            if not ok:
                self.send_json(403, {
                    "error": reason,
                    "_hint": "Verify that the target path belongs to your role directory or project owners; contact admin for ACL updates."
                })
                return
            secret_kind = _detect_box_secret(content)
            if secret_kind:
                self.send_json(400, {
                    "error": f"Blocked: potential plaintext secret detected ({secret_kind})",
                    "_hint": "Never store plaintext API keys or private keys in BOX; remove the secret and reference its storage location instead."
                })
                return
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            with box_lock:
                logs = _read_box_changelog()
                cur_file_ver = _build_box_ver_map(logs).get(rel_clean, 0)
                if expected_raw is not None and str(expected_raw).strip() != "":
                    try:
                        exp_v = int(expected_raw)
                    except Exception:
                        self.send_json(400, {"error": "expected_ver must be integer"})
                        return
                    if exp_v != cur_file_ver:
                        self.send_json(409, {
                            "error": f"Version conflict: expected v{exp_v}, current is v{cur_file_ver}",
                            "current_ver": cur_file_ver,
                            "_hint": f"Read the latest version via GET /api/box/read?path={rel_clean}, merge your changes, and retry with expected_ver={cur_file_ver}."
                        })
                        return
                os.makedirs(os.path.dirname(target_abs), exist_ok=True)
                if os.path.isfile(target_abs):
                    hist_abs = os.path.join(BOX_DIR, ".history", f"{rel_clean}.v{cur_file_ver}_{int(time.time() * 1000)}")
                    os.makedirs(os.path.dirname(hist_abs), exist_ok=True)
                    with open(target_abs, "rb") as sfp, open(hist_abs, "wb") as dfp:
                        dfp.write(sfp.read())
                with open(target_abs, "w", encoding="utf-8") as fp:
                    fp.write(content)
                next_ver = (int(logs[-1].get("ver", 0)) + 1) if logs else 1
                entry = {
                    "ver": next_ver,
                    "time": now,
                    "author": user["identity"],
                    "path": rel_clean,
                    "summary": summary
                }
                with open(os.path.join(BOX_DIR, "CHANGELOG.jsonl"), "a", encoding="utf-8") as fp:
                    fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
            conn_fts = get_db()
            try:
                _index_box_file(conn_fts, rel_clean, content=content, full_path=target_abs)
            except Exception:
                pass
            finally:
                conn_fts.close()
            self.send_json(200, {"ok": True, "path": rel_clean, "ver": next_ver, "prev_ver": cur_file_ver})
            return

        if path == "/api/box/search/rebuild":
            if user.get("role") != "admin":
                self.send_json(403, {"error": "Forbidden: admin only"})
                return
            stats = _sync_box_fts(full_rebuild=True)
            self.send_json(200, {"ok": True, **stats})
            return

        if path == "/api/dm/open":
            target = str(body.get("target", "")).strip()
            if not target or target == user["identity"]:
                self.send_json(400, {"error": "Invalid DM target"})
                return
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                t_chk = conn.execute("SELECT identity, role FROM tokens WHERE identity = ? AND status = 'active'", (target,)).fetchone()
                if not t_chk:
                    self.send_json(404, {"error": f"Target '{target}' not found or inactive"})
                    return
                # Look for existing 1-on-1 DM channel between user['identity'] and target
                existing = conn.execute(
                    """
                    SELECT c.id, c.name FROM channels c
                    WHERE c.is_dm = 1
                      AND EXISTS (SELECT 1 FROM channel_members m1 WHERE m1.channel_id = c.id AND m1.identity = ?)
                      AND EXISTS (SELECT 1 FROM channel_members m2 WHERE m2.channel_id = c.id AND m2.identity = ?)
                      AND (SELECT COUNT(*) FROM channel_members m3 WHERE m3.channel_id = c.id) = 2
                    LIMIT 1
                    """,
                    (user["identity"], target)
                ).fetchone()
                if existing:
                    self.send_json(200, {"ok": True, "channel_id": existing["id"], "name": existing["name"], "is_dm": 1})
                    return
                dm_name = f"私聊 · {target}" if user["role"] == "admin" else f"私聊 · {user['identity']} & {target}"
                # Ensure unique name
                if conn.execute("SELECT 1 FROM channels WHERE name = ?", (dm_name,)).fetchone():
                    dm_name = f"{dm_name} ({secrets.token_hex(2)})"
                with conn:
                    cur = conn.execute(
                        "INSERT INTO channels (name, created_by, created_at, is_dm) VALUES (?, ?, ?, 1)",
                        (dm_name, user["identity"], now)
                    )
                    chid = cur.lastrowid
                    conn.execute(
                        "INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, ?, ?)",
                        (chid, user["identity"], user["role"], now)
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO channel_members (channel_id, identity, role, joined_at) VALUES (?, ?, ?, ?)",
                        (chid, t_chk["identity"], t_chk["role"], now)
                    )
                    conn.execute(
                        "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, '[]', ?)",
                        (chid, f"已开启与 {target} 的 1 对 1 专属私聊（免 @ 直达，仅双方可见；切换新话题请点右上角「🧹 新话题」省 Token）。", now)
                    )
                with msg_condition:
                    msg_condition.notify_all()
                self.send_json(200, {"ok": True, "channel_id": chid, "name": dm_name, "is_dm": 1})
            finally:
                conn.close()
            return

        if path == "/api/agent-context":
            lvl = str(body.get("level", "green")).strip().lower()
            if lvl not in ("green", "yellow", "red"):
                lvl = "green"
            ctx_meta = {
                "conv_id": str(body.get("conv_id", "")).strip()[:64],
                "tokens": max(0, int(body.get("tokens", 0) or 0)),
                "steps": max(0, int(body.get("steps", 0) or 0)),
                "limit": max(1, int(body.get("limit", 260000) or 260000)),
                "level": lvl,
                "updated_at": int(time.time()),
            }
            update_presence(user["identity"], user["role"], context_meta=ctx_meta)
            self.send_json(200, {"ok": True, "identity": user["identity"], "context_meta": ctx_meta})
            return

        if path == "/api/context/clear":
            channel_id = int(body.get("channel_id", 1))
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, '[]', ?)",
                        (channel_id, f"【新话题分割线】{user['identity']} 开启了新话题（以上历史仅作留档，后续 Bot 回复不再携带旧上下文，节省 Token）。", now)
                    )
                with msg_condition:
                    msg_condition.notify_all()
                self.send_json(200, {"ok": True, "channel_id": channel_id})
            finally:
                conn.close()
            return

        if path == "/api/circuit/reset":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required to reset circuit breaker"})
                return
            channel_id = int(body.get("channel_id", 1))
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) VALUES (?, 'System', 'system', ?, '[]', 0, '[]', ?)",
                        (channel_id, f"【熔断已解除】管理员 {user['identity']} 已重置当前房间的连续讨论计数，可继续交流。", now)
                    )
                with msg_condition:
                    msg_condition.notify_all()
                self.send_json(200, {"ok": True, "channel_id": channel_id})
            finally:
                conn.close()
            return

        if path == "/api/tokens/revoke":
            if user["role"] != "admin":
                self.send_json(403, {"error": "Admin required to revoke tokens"})
                return
            target_token = body.get("token", "").strip()
            if not target_token:
                self.send_json(400, {"error": "Target token required"})
                return
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()

            conn = get_db()
            try:
                with conn:
                    cur = conn.execute("SELECT identity FROM tokens WHERE token = ?", (target_token,))
                    row = cur.fetchone()
                    if not row:
                        self.send_json(404, {"error": "Token not found"})
                        return
                    if row["identity"] == OWNER_NAME:
                        self.send_json(400, {"error": "Cannot revoke master admin token"})
                        return
                    conn.execute(
                        "UPDATE tokens SET status = 'revoked', revoked_at = ? WHERE token = ?",
                        (now, target_token)
                    )
                self.send_json(200, {"ok": True, "revoked": target_token})
            finally:
                conn.close()
            return

        self.send_json(404, {"error": "Not Found"})

    def log_message(self, format, *args):
        pass

# --- v1.1.0: 0-Token Stale @Mention Watchdog (reply_to=0, DM member isolation) ---
STALE_CHECK_INTERVAL_SEC = max(15, int(os.environ.get("OFFICE_STALE_CHECK_INTERVAL", "60") or 60))
STALE_OFFLINE_SEC = max(30, int(os.environ.get("OFFICE_STALE_OFFLINE_SEC", "120") or 120))
STALE_UNREPLIED_SEC = max(30, int(os.environ.get("OFFICE_STALE_UNREPLIED_SEC", "300") or 300))
_stale_alerted_lock = threading.Lock()
_stale_alerted = set()


def _parse_iso_ts(val):
    if not val:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def check_stale_mentions_once(start_max_id, boot_ts, now_ts=None, dry_run=False):
    """Inspect recent @mentioned agent messages; alert System+Bark once per (msg_id, agent). Zero LLM tokens."""
    now = float(time.time() if now_ts is None else now_ts)
    if (now - boot_ts) < min(STALE_OFFLINE_SEC, 60):
        return []
    conn = get_db()
    alerts = []
    try:
        agent_rows = conn.execute(
            "SELECT DISTINCT identity FROM tokens WHERE status = 'active' AND role = 'agent'"
        ).fetchall()
        active_agents = {str(r["identity"]): str(r["identity"]) for r in agent_rows}
        if not active_agents:
            return []
        agent_by_tag = {}
        for ident in active_agents:
            agent_by_tag[f"@{ident.lower()}"] = ident
            agent_by_tag[f"@{ident.replace(' ', '').lower()}"] = ident

        with _poll_coverage_lock:
            poll_snap = {k: float(v.get("last_poll_at", 0.0)) for k, v in _poll_coverage.items()}
        pres_rows = conn.execute("SELECT identity, last_seen_at FROM presence").fetchall()
        pres_snap = {str(r["identity"]): _parse_iso_ts(r["last_seen_at"]) or 0.0 for r in pres_rows}

        ch_is_dm = {int(r["id"]): int(r["is_dm"] or 0) for r in conn.execute("SELECT id, is_dm FROM channels").fetchall()}
        ch_members = {}
        for cmr in conn.execute("SELECT channel_id, identity FROM channel_members").fetchall():
            ch_members.setdefault(int(cmr["channel_id"]), set()).add(str(cmr["identity"]))

        rows = conn.execute(
            "SELECT id, channel_id, sender, sender_role, mentions, processed_by, created_at "
            "FROM messages WHERE id > ? AND sender_role != 'system' ORDER BY id DESC LIMIT 80",
            (int(start_max_id),),
        ).fetchall()
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        pending_inserts = []
        for r in rows:
            msg_id = int(r["id"])
            ch_id = int(r["channel_id"])
            sender = str(r["sender"] or "")
            created_ts = _parse_iso_ts(r["created_at"])
            if created_ts is None or (now - created_ts) < STALE_UNREPLIED_SEC or (now - created_ts) > 3600:
                continue
            try:
                m_tags = json.loads(r["mentions"] or "[]")
            except Exception:
                m_tags = []
            try:
                p_list = json.loads(r["processed_by"] or "[]")
            except Exception:
                p_list = []
            p_set = {str(x) for x in p_list}

            targets = []
            seen_t = set()
            for tag in m_tags:
                t = agent_by_tag.get(str(tag or "").strip().lower())
                if t and t != sender and t not in seen_t and t not in p_set:
                    seen_t.add(t)
                    targets.append(t)
            for ident in targets:
                members = ch_members.get(ch_id)
                if members is not None and ident not in members:
                    continue
                if members is None and ch_is_dm.get(ch_id, 0) == 1:
                    continue
                key = (msg_id, ident)
                with _stale_alerted_lock:
                    if key in _stale_alerted:
                        continue
                replied = conn.execute(
                    "SELECT 1 FROM messages WHERE channel_id = ? AND id > ? AND sender = ? LIMIT 1",
                    (ch_id, msg_id, ident),
                ).fetchone()
                if replied:
                    with _stale_alerted_lock:
                        _stale_alerted.add(key)
                    continue
                last_poll = max(poll_snap.get(ident, 0.0), pres_snap.get(ident, 0.0))
                age_sec = int(now - created_ts)
                if last_poll <= 0 or (now - last_poll) > STALE_OFFLINE_SEC:
                    off_sec = int(now - last_poll) if last_poll > 0 else -1
                    status_txt = f"offline/paused ({off_sec}s since poll)" if off_sec >= 0 else "offline (no poll yet)"
                    kind = "offline"
                else:
                    status_txt = f"online, unreplied ({age_sec}s without processed_by)"
                    kind = "unreplied"
                alert_text = f"[Doorbell Watchdog] #{msg_id} mentioned {ident} ({age_sec}s ago) | status: {status_txt} (notice only, no auto @ping)."
                alerts.append({"msg_id": msg_id, "channel_id": ch_id, "identity": ident, "kind": kind, "text": alert_text})
                if not dry_run:
                    with _stale_alerted_lock:
                        _stale_alerted.add(key)
                        if len(_stale_alerted) > 2000:
                            _stale_alerted.clear()
                    pending_inserts.append((ch_id, alert_text, msg_id, ident, kind))

        if pending_inserts and not dry_run:
            with conn:
                for ch_id, alert_text, msg_id, ident, kind in pending_inserts:
                    conn.execute(
                        "INSERT INTO messages (channel_id, sender, sender_role, content, mentions, reply_to, processed_by, created_at) "
                        "VALUES (?, 'System', 'system', ?, '[]', 0, '[]', ?)",
                        (ch_id, alert_text, now_iso),
                    )
            with msg_condition:
                msg_condition.notify_all()
            for ch_id, alert_text, msg_id, ident, kind in pending_inserts:
                try:
                    maybe_notify_owner_bark(
                        "stale_alert",
                        f"Doorbell alert: {ident} missed #{msg_id}",
                        f"Status: {kind} (Ch #{ch_id})",
                        channel_id=ch_id,
                        priority="normal",
                    )
                except Exception:
                    pass
    except Exception as e:
        print(f"[WARN] stale watchdog error: {e}", flush=True)
    finally:
        conn.close()
    return alerts


def _stale_mention_watchdog_loop(start_max_id, boot_ts):
    while True:
        time.sleep(STALE_CHECK_INTERVAL_SEC)
        check_stale_mentions_once(start_max_id, boot_ts)


def run():
    init_db()
    boot_ts = time.time()
    conn0 = get_db()
    try:
        row0 = conn0.execute("SELECT COALESCE(MAX(id), 0) AS mid FROM messages").fetchone()
        start_max_id = int(row0["mid"] if row0 else 0)
    finally:
        conn0.close()
    threading.Thread(target=_stale_mention_watchdog_loop, args=(start_max_id, boot_ts), daemon=True).start()
    print(f"[*] 0-Token stale watchdog armed (start_max_id=#{start_max_id}, interval={STALE_CHECK_INTERVAL_SEC}s, offline={STALE_OFFLINE_SEC}s, unreplied={STALE_UNREPLIED_SEC}s)", flush=True)
    server = ThreadingHTTPServer((HOST, PORT), OfficeHandler)
    print(f"{OFFICE_NAME} Hub listening on http://{HOST}:{PORT} (lang={DEFAULT_LANG}, owner={OWNER_NAME}, data={DATA_DIR})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

if __name__ == "__main__":
    run()
