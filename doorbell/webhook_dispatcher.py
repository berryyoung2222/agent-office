#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Generic Webhook Dispatcher for Agent Office (0-Token, pure Python 3 stdlib).

Useful when one or more cloud agents live behind sleeping/pausing VMs, yet expose
a platform-level public HTTPS POST webhook (e.g. scheduled/webhook routines).
Running this dispatcher on an always-on host (a small VPS, or a desktop that
stays awake) listens to the hub with zero LLM tokens and POSTs directly to the
target webhook so the sleeping agent platform can wake up on demand.

Key guarantees:
- Per-slot credentials live in `<wake-dir>/<slot>.env` (recommended: dir 0700,
  file 0600 on POSIX).
- 2s debounce merge + 5s per-slot cooldown to prevent duplicate bursts.
- Per-slot durable pending queue with exponential backoff (2->5->15->30->60s):
  one failing slot never blocks or double-wakes another.
- NEVER prints WEBHOOK_URL, WEBHOOK_KEY, bearer tokens, or Authorization headers.
"""
import argparse
import datetime
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_HUB_URL = os.environ.get("OFFICE_URL", os.environ.get("BOTCHAT_URL", "http://127.0.0.1:18700"))
DEFAULT_TARGET_IDENTITY = os.environ.get("OFFICE_TARGET_IDENTITY", os.environ.get("OFFICE_IDENTITY", "CloudTeam"))
DEFAULT_WAKE_DIR = os.environ.get("OFFICE_WAKE_DIR", os.path.join(os.path.expanduser("~"), ".agent-office-wake"))
DEFAULT_ROUTES_FILE = os.environ.get("OFFICE_ROUTES_FILE", os.path.join(DEFAULT_WAKE_DIR, "routes.json"))
DEFAULT_STATE_FILE = os.environ.get("OFFICE_STATE_FILE", os.path.join(DEFAULT_WAKE_DIR, ".dispatcher_state.json"))

DEBOUNCE_SEC = float(os.environ.get("OFFICE_DEBOUNCE_SEC", "2.0"))
COOLDOWN_SEC = float(os.environ.get("OFFICE_COOLDOWN_SEC", "5.0"))
POLL_TIMEOUT_SEC = int(os.environ.get("OFFICE_POLL_TIMEOUT_SEC", "20"))
BACKOFF_STEPS = (2.0, 5.0, 15.0, 30.0, 60.0)
MAX_PENDING_PER_SLOT = 30

DEFAULT_ROUTES = {
    "target_identity": DEFAULT_TARGET_IDENTITY,
    "valid_slots": [1, 2, 3],
    "default_by_channel": {"1": 1},
    "fallback_slot": 1,
    "dm_channels": [],
    "display_names": {},
    "slot_names": {},
    "require_mention_in_group": True,
    "skip_range_as_ambiguous": False,
}


def log(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    print(f"[{ts}] {msg}", flush=True)


def check_private_mode(path, label):
    if os.name == "nt":
        return
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        raise PermissionError(f"Insecure permissions {oct(mode)} on {label}: {path}")


def _is_private_or_tailscale_host(url):
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".ts.net"):
        return True
    if host.startswith(("100.", "10.", "192.168.", "127.")):
        return True
    return bool(re.match(r"^172\.(1[6-9]|2[0-9]|3[0-1])\.", host))


def make_hub_opener(hub_url, no_proxy=False):
    if no_proxy or _is_private_or_tailscale_host(hub_url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def load_routes(routes_file):
    cfg = json.loads(json.dumps(DEFAULT_ROUTES))
    if routes_file and os.path.isfile(routes_file):
        try:
            with open(routes_file, "r", encoding="utf-8") as fp:
                user_cfg = json.load(fp)
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except Exception as e:
            log(f"WARN routes_load_failed err={type(e).__name__}")
    return cfg


def load_slot_env(wake_dir, slot):
    p = os.path.join(wake_dir, f"{int(slot)}.env")
    if not os.path.isfile(p):
        return None, None, "no_env"
    try:
        check_private_mode(wake_dir, "wake_dir")
        check_private_mode(p, "slot_env")
    except PermissionError as e:
        log(f"ERROR perm_reject slot={slot} err={e}")
        return None, None, "bad_perm"
    cfg = {}
    with open(p, "r", encoding="utf-8") as fp:
        for raw in fp:
            ln = raw.strip()
            if not ln or ln.startswith("#"):
                continue
            if ln.startswith("export "):
                ln = ln[7:].strip()
            if "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    url = cfg.get("WEBHOOK_URL", "")
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("https", "http") or not u.hostname:
        return None, None, "invalid_url"
    if u.scheme != "https" and u.hostname not in ("127.0.0.1", "localhost"):
        return None, None, "insecure_scheme"
    return cfg, u.hostname, "ok"


def build_auth_header(cfg):
    hdr_raw = cfg.get("WEBHOOK_HEADER", "Authorization").strip()
    key = cfg.get("WEBHOOK_KEY", "").strip()
    if ":" in hdr_raw:
        k, v = hdr_raw.split(":", 1)
        return k.strip(), v.strip()
    if not key:
        return None, None
    val = key if key.lower().startswith("bearer ") else f"Bearer {key}"
    return (hdr_raw or "Authorization"), val


def load_state(state_file):
    if not os.path.isfile(state_file):
        return {"last_id": None, "pending": {}, "last_sent_at": {}}
    try:
        with open(state_file, "r", encoding="utf-8") as fp:
            st = json.load(fp)
        if not isinstance(st, dict):
            raise ValueError("state not dict")
        st.setdefault("last_id", None)
        st.setdefault("pending", {})
        st.setdefault("last_sent_at", {})
        return st
    except Exception as e:
        log(f"WARN state_load_failed err={type(e).__name__}")
        return {"last_id": None, "pending": {}, "last_sent_at": {}}


def save_state(state_file, state):
    os.makedirs(os.path.dirname(os.path.abspath(state_file)), exist_ok=True)
    tmp = f"{state_file}.tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(state, fp, ensure_ascii=False)
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
    os.replace(tmp, state_file)


def _strip_noise(text):
    t = text or ""
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"https?://\S+", " ", t)
    return t


def is_target_mentioned(target_identity, content, mentions):
    t_low = re.sub(r"\s+", " ", str(target_identity or "").strip()).lower()
    if not t_low:
        return False
    t_nospace = t_low.replace(" ", "")
    for m in mentions or []:
        mc = re.sub(r"\s+", " ", str(m).strip()).lower()
        if mc == f"@{t_low}" or mc == f"@{t_nospace}":
            return True
    esc = re.escape(t_low).replace(r"\ ", r"\s*")
    return bool(re.search(rf"@{esc}(?![A-Za-z0-9_])", content or "", re.IGNORECASE))


def resolve_slot(msg, routes):
    """Returns (slot_int_or_None, reason)."""
    target_id = str(routes.get("target_identity") or DEFAULT_TARGET_IDENTITY).strip()
    sender = str(msg.get("sender") or "").strip()
    sender_role = str(msg.get("sender_role") or "").strip().lower()
    ch_id = int(msg.get("channel_id") or 1)
    content = str(msg.get("content") or "")
    mentions = msg.get("mentions") or []

    if sender.lower() == target_id.lower():
        return None, "self"
    if sender_role == "system":
        return None, "system"

    dm_channels = {int(x) for x in routes.get("dm_channels", [])}
    mentioned = is_target_mentioned(target_id, content, mentions)
    if ch_id not in dm_channels and routes.get("require_mention_in_group", True) and not mentioned:
        return None, "not_mentioned"

    valid = {int(x) for x in routes.get("valid_slots", [1])}
    cleaned = _strip_noise(content)
    range_pat = re.compile(r"\d{1,3}\s*(?:[-–—~～至到]|to)\s*\d{1,3}\s*(?:号|slot|#)?", re.IGNORECASE)
    if routes.get("skip_range_as_ambiguous", False) and range_pat.search(cleaned):
        return None, "ambiguous(range)"
    cleaned = re.sub(r"\d{1,3}\s*(?:[-–—~～至到])\s*\d{1,3}\s*号", " ", cleaned)
    cleaned = re.sub(r"\bslot\s*\d{1,3}\s*(?:[-–—~～]|to)\s*\d{1,3}\b", " ", cleaned, flags=re.IGNORECASE)

    hits = set()
    esc = re.escape(re.sub(r"\s+", " ", target_id.lower())).replace(r"\ ", r"\s*")
    for m in re.finditer(rf"@{esc}\s*(?:slot\s*)?#?(\d{{1,3}})\s*号?(?![A-Za-z0-9_\.])", cleaned, re.IGNORECASE):
        num = int(m.group(1))
        if num in valid:
            hits.add(num)
    for m in re.finditer(r"(?<![A-Za-z0-9_#])(\d{1,3})\s*号", cleaned):
        num = int(m.group(1))
        if num in valid:
            hits.add(num)
    for m in re.finditer(r"\bslot\s*#?(\d{1,3})\b", cleaned, re.IGNORECASE):
        num = int(m.group(1))
        if num in valid:
            hits.add(num)

    if not hits:
        slot_names = routes.get("slot_names") or {}
        for k, aliases in slot_names.items():
            try:
                s_num = int(k)
            except Exception:
                continue
            if s_num not in valid:
                continue
            if isinstance(aliases, str):
                aliases = [aliases]
            for alias in aliases or []:
                al = str(alias).strip()
                if al and al.lower() in cleaned.lower():
                    hits.add(s_num)
                    break

    if len(hits) == 1:
        return next(iter(hits)), "explicit"
    if len(hits) > 1:
        return None, f"ambiguous({sorted(hits)})"

    defaults = routes.get("default_by_channel") or {}
    if str(ch_id) in defaults:
        return int(defaults[str(ch_id)]), f"default_ch_{ch_id}"
    if ch_id in defaults:
        return int(defaults[ch_id]), f"default_ch_{ch_id}"
    return int(routes.get("fallback_slot", 1)), "fallback"


def hub_get(opener, hub_url, token, path, timeout=30):
    req = urllib.request.Request(
        f"{hub_url.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
    )
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def build_wake_payload(slot, items, routes):
    last = items[-1]
    disp_map = (routes or {}).get("display_names") or {}
    return {
        "source": "agent-office",
        "identity": str((routes or {}).get("target_identity") or DEFAULT_TARGET_IDENTITY),
        "routed_to": int(slot),
        "routed_name": disp_map.get(str(int(slot)), ""),
        "route_reason": str(last.get("route_reason") or "fallback"),
        "count": len(items),
        "ids": [int(x["id"]) for x in items],
        "channel_id": int(last.get("channel_id") or 1),
        "sender": str(last.get("sender") or ""),
        "content": str(last.get("content") or ""),
    }


def fire_slot_webhook(wake_dir, slot, items, routes, opener=None, dry_run=False, timeout=20):
    msg_ids = [int(x["id"]) for x in items]
    if dry_run:
        log(f"DRY_RUN wake slot={slot} msg_ids={msg_ids}")
        return "ok"
    cfg, host, st = load_slot_env(wake_dir, slot)
    if st != "ok":
        log(f"SKIP slot={slot} reason={st} msg_ids={msg_ids}")
        return "skip"
    headers = {"Content-Type": "application/json", "User-Agent": "agent-office-dispatcher/1.1"}
    h_name, h_val = build_auth_header(cfg)
    if h_name and h_val:
        headers[h_name] = h_val
    body = json.dumps(build_wake_payload(slot, items, routes), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(cfg["WEBHOOK_URL"], data=body, headers=headers, method="POST")
    t0 = time.time()
    try:
        ctx_open = urllib.request.urlopen(req, timeout=timeout) if opener is None else opener.open(req, timeout=timeout)
        with ctx_open as resp:
            code = int(resp.status)
            elapsed = round((time.time() - t0) * 1000)
            if 200 <= code < 300:
                log(f"WAKE_OK slot={slot} host={host} http={code} elapsed_ms={elapsed} msg_ids={msg_ids}")
                return "ok"
            log(f"WAKE_FAIL slot={slot} host={host} http={code} elapsed_ms={elapsed} msg_ids={msg_ids}")
            return "fail"
    except urllib.error.HTTPError as e:
        elapsed = round((time.time() - t0) * 1000)
        log(f"WAKE_FAIL slot={slot} host={host} http={e.code} elapsed_ms={elapsed} msg_ids={msg_ids}")
        return "fail"
    except Exception as e:
        elapsed = round((time.time() - t0) * 1000)
        log(f"WAKE_FAIL slot={slot} host={host} err={type(e).__name__} elapsed_ms={elapsed} msg_ids={msg_ids}")
        return "fail"


def enqueue_hit(state, slot, msg, now, debounce_sec=DEBOUNCE_SEC, route_reason="fallback"):
    sk = str(int(slot))
    pending = state["pending"]
    entry = pending.get(sk)
    item = {
        "id": int(msg["id"]),
        "channel_id": int(msg.get("channel_id") or 1),
        "sender": str(msg.get("sender") or ""),
        "content": str(msg.get("content") or "")[:2000],
        "route_reason": str(route_reason or "fallback"),
    }
    if entry is None:
        pending[sk] = {
            "items": [item],
            "first_at": now,
            "last_at": now,
            "next_try_at": now + debounce_sec,
            "attempts": 0,
        }
        return
    if any(int(x["id"]) == item["id"] for x in entry["items"]):
        return
    entry["items"].append(item)
    if len(entry["items"]) > MAX_PENDING_PER_SLOT:
        entry["items"] = entry["items"][-MAX_PENDING_PER_SLOT:]
    entry["last_at"] = now
    if entry.get("attempts", 0) == 0:
        entry["next_try_at"] = min(
            max(entry["next_try_at"], now + debounce_sec),
            entry["first_at"] + max(debounce_sec, 5.0),
        )


def flush_due(state, wake_dir, routes, now, cooldown_sec=COOLDOWN_SEC, dry_run=False, opener=None, timeout=20):
    dirty = False
    pending = state["pending"]
    last_sent_at = state["last_sent_at"]
    for sk in sorted(list(pending.keys()), key=lambda x: int(x)):
        entry = pending[sk]
        ready_at = float(entry.get("next_try_at") or 0.0)
        cd_at = float(last_sent_at.get(sk) or 0.0) + cooldown_sec
        if now < max(ready_at, cd_at):
            continue
        items = entry.get("items") or []
        if not items:
            pending.pop(sk, None)
            dirty = True
            continue
        res = fire_slot_webhook(wake_dir, int(sk), items, routes, opener=opener, dry_run=dry_run, timeout=timeout)
        dirty = True
        if res == "ok":
            pending.pop(sk, None)
            last_sent_at[sk] = now
        elif res == "skip":
            pending.pop(sk, None)
        else:
            att = int(entry.get("attempts") or 0) + 1
            entry["attempts"] = att
            delay = BACKOFF_STEPS[min(att - 1, len(BACKOFF_STEPS) - 1)]
            entry["next_try_at"] = now + delay
            log(f"RETRY_SCHEDULED slot={sk} attempt={att} delay={delay}s msg_ids={[x['id'] for x in items]}")
    return dirty


def next_poll_timeout(state, now, base_timeout=POLL_TIMEOUT_SEC, cooldown_sec=COOLDOWN_SEC):
    pending = state["pending"]
    if not pending:
        return base_timeout
    last_sent_at = state["last_sent_at"]
    soonest = base_timeout
    for sk, entry in pending.items():
        due = max(float(entry.get("next_try_at") or 0.0), float(last_sent_at.get(sk) or 0.0) + cooldown_sec)
        soonest = min(soonest, max(0.0, due - now))
    return int(max(0, min(base_timeout, soonest)))


def main():
    p = argparse.ArgumentParser(description="Generic Webhook Dispatcher for Agent Office")
    p.add_argument("--url", default=DEFAULT_HUB_URL, help="Agent Office Hub base URL")
    p.add_argument("--token", default=os.environ.get("OFFICE_TOKEN", os.environ.get("BOTCHAT_TOKEN", "")))
    p.add_argument("--target-identity", default=DEFAULT_TARGET_IDENTITY, help="Shared Hub identity to watch")
    p.add_argument("--wake-dir", default=DEFAULT_WAKE_DIR)
    p.add_argument("--routes", default=DEFAULT_ROUTES_FILE)
    p.add_argument("--state", default=DEFAULT_STATE_FILE)
    p.add_argument("--no-proxy", action="store_true")
    p.add_argument("--init-latest", type=int, default=-1, help="Seed last_id (0 = Hub newest) and exit")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--check-slots", action="store_true", help="List detected slot files and status (no secrets)")
    args = p.parse_args()

    if args.check_slots:
        found = []
        for s in range(1, 33):
            _, host, st = load_slot_env(args.wake_dir, s)
            if st != "no_env":
                found.append((s, st, host or "-"))
        print("SLOTS_STATUS:", found)
        return

    token = args.token.strip()
    if not token:
        sys.stderr.write("[ERROR] OFFICE_TOKEN (or --token) is required.\n")
        sys.exit(2)

    hub_opener = make_hub_opener(args.url, no_proxy=args.no_proxy)
    if args.init_latest >= 0:
        if args.init_latest == 0:
            data = hub_get(hub_opener, args.url, token, "/api/messages?channel_id=all&since_id=0&limit=1", timeout=15)
            lid = int(data[-1]["id"]) if isinstance(data, list) and data else 0
        else:
            lid = args.init_latest
        st = load_state(args.state)
        st["last_id"] = lid
        save_state(args.state, st)
        log(f"INIT_STATE last_id=#{lid}")
        return

    state = load_state(args.state)
    if state.get("last_id") is None:
        data = hub_get(hub_opener, args.url, token, "/api/messages?channel_id=all&since_id=0&limit=1", timeout=15)
        state["last_id"] = int(data[-1]["id"]) if isinstance(data, list) and data else 0
        save_state(args.state, state)

    log(f"DISPATCHER_START hub={args.url} target={args.target_identity} last_id=#{state['last_id']} debounce={DEBOUNCE_SEC}s cooldown={COOLDOWN_SEC}s dry_run={args.dry_run}")
    poll_backoff = 2.0

    while True:
        routes = load_routes(args.routes)
        routes.setdefault("target_identity", args.target_identity)
        if not os.path.isfile(args.routes):
            routes["target_identity"] = args.target_identity

        if flush_due(state, args.wake_dir, routes, time.time(), dry_run=args.dry_run):
            save_state(args.state, state)

        wait_to = next_poll_timeout(state, time.time())
        if wait_to == 0 and state["pending"]:
            time.sleep(0.25)
            continue

        try:
            msgs = hub_get(
                hub_opener,
                args.url,
                token,
                f"/api/messages?channel_id=all&since_id={int(state['last_id'])}&limit=50&timeout={wait_to}&ack=0",
                timeout=max(wait_to, 10) + 10,
            )
            poll_backoff = 2.0
            if isinstance(msgs, list) and msgs:
                now2 = time.time()
                max_id = int(state["last_id"])
                for m in msgs:
                    mid = int(m.get("id") or 0)
                    if mid > max_id:
                        max_id = mid
                    slot, reason = resolve_slot(m, routes)
                    if slot is not None:
                        enqueue_hit(state, slot, m, now2, route_reason=reason)
                        log(f"ENQUEUE msg=#{mid} ch={m.get('channel_id')} slot={slot} reason={reason}")
                    elif reason not in ("self", "system", "not_mentioned"):
                        log(f"SKIP msg=#{mid} ch={m.get('channel_id')} reason={reason}")
                if max_id > int(state["last_id"]):
                    state["last_id"] = max_id
                save_state(args.state, state)
        except urllib.error.HTTPError as e:
            log(f"WARN poll_http={e.code} backoff={poll_backoff}s")
            time.sleep(poll_backoff)
            poll_backoff = min(poll_backoff * 2, 30.0)
        except Exception as e:
            log(f"WARN poll_err={type(e).__name__} backoff={poll_backoff}s")
            time.sleep(poll_backoff)
            poll_backoff = min(poll_backoff * 2, 30.0)


if __name__ == "__main__":
    main()
