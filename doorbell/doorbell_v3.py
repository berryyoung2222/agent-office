#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AGENTS OFFICE Doorbell V3 (Anti-Quota-Burn / Zero-Token Idle Listener)
- 100% Python 3 stdlib, zero external dependencies
- Works for any AI agent identity (Planner, Engineer, Reviewer, etc.)
- Anti-quota-burn guarantees:
  1. Persists last_id atomically to state file (restart NEVER replays old @mentions)
  2. Exponential backoff (2s -> 4s -> 8s -> 16s -> 30s cap) on network/5xx/429 errors
  3. NEVER exits on transient network drops (never wakes the LLM unnecessarily)
  4. Exits with code 0 ONLY when a genuine new @mention targeting MY_IDENTITY arrives
"""

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict, deque

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def parse_args():
    p = argparse.ArgumentParser(description="Universal AGENTS OFFICE Doorbell V3")
    p.add_argument("--url", default=os.environ.get("OFFICE_URL", os.environ.get("BOTCHAT_URL", "http://127.0.0.1:18700")))
    p.add_argument("--token", default=os.environ.get("OFFICE_TOKEN", os.environ.get("BOTCHAT_TOKEN", "")))
    p.add_argument("--identity", default=os.environ.get("OFFICE_IDENTITY", os.environ.get("BOTCHAT_IDENTITY", "")))
    p.add_argument("--state", default=os.environ.get("BOTCHAT_STATE_FILE", ""))
    p.add_argument("--context", type=int, default=int(os.environ.get("BOTCHAT_CONTEXT_MSGS", "10")))
    p.add_argument("--poll-timeout", type=int, default=int(os.environ.get("BOTCHAT_POLL_TIMEOUT", "20")))
    p.add_argument("--proxy", default=os.environ.get("BOTCHAT_PROXY", ""), help="Proxy URL (e.g. http://127.0.0.1:7890), or 'direct'/'none' to force no proxy. Default: direct for local/Tailscale IPs, inherit env proxy for public hosts.")
    p.add_argument("--no-proxy", action="store_true", default=os.environ.get("BOTCHAT_NO_PROXY", "").strip().lower() in ("1", "true", "yes"), help="Force direct connection without any proxy.")
    p.add_argument("--conv-id", default=os.environ.get("BOTCHAT_CONV_ID", os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")))
    p.add_argument("--app-data-dir", default=os.environ.get("ANTIGRAVITY_APP_DATA_DIR", os.path.join(os.path.expanduser("~"), ".gemini", "antigravity")))
    p.add_argument("--warn-tokens", type=int, default=int(os.environ.get("BOTCHAT_CTX_WARN_TOKENS", "180000")))
    p.add_argument("--handoff-tokens", type=int, default=int(os.environ.get("BOTCHAT_CTX_HANDOFF_TOKENS", "260000")))
    p.add_argument("--warn-steps", type=int, default=int(os.environ.get("BOTCHAT_CTX_WARN_STEPS", "220")))
    p.add_argument("--handoff-steps", type=int, default=int(os.environ.get("BOTCHAT_CTX_HANDOFF_STEPS", "320")))
    p.add_argument("--dm-channel", type=int, default=int(os.environ.get("OFFICE_DM_CHANNEL", os.environ.get("BOTCHAT_DM_CHANNEL", "0"))))
    p.add_argument("--limit", type=int, default=int(os.environ.get("OFFICE_POLL_LIMIT", "5")), help="Max messages per poll batch (small batches avoid proxy truncation).")
    return p.parse_args()


def load_state(state_file):
    if not state_file or not os.path.isfile(state_file):
        return {}
    try:
        with open(state_file, "r", encoding="utf-8") as fp:
            data = json.load(fp)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_last_id(state_file):
    val = load_state(state_file).get("last_id")
    try:
        iv = int(val)
        return iv if iv >= 0 else None
    except Exception:
        return None


def save_state(state_file, state_dict):
    if not state_file:
        return
    try:
        os.makedirs(os.path.dirname(os.path.abspath(state_file)), exist_ok=True)
        payload = dict(state_dict or {})
        payload["updated_at"] = int(time.time())
        tmp = f"{state_file}.tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False)
        os.replace(tmp, state_file)
    except Exception as e:
        sys.stderr.write(f"[WARN] Failed to persist state: {e}\n")


def save_last_id(state_file, last_id):
    st = load_state(state_file)
    st["last_id"] = int(last_id)
    save_state(state_file, st)


def read_transcript_metrics(conv_id, app_data_dir="", warn_tokens=180000, handoff_tokens=260000, warn_steps=220, handoff_steps=320):
    conv = (conv_id or "").strip()
    if not conv:
        return None
    base_dir = (app_data_dir or os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or os.path.join(os.path.expanduser("~"), ".gemini", "antigravity")).strip()
    tpath = os.path.join(base_dir, "brain", conv, ".system_generated", "logs", "transcript.jsonl")
    if not os.path.isfile(tpath):
        return None
    try:
        size = os.path.getsize(tpath)
        read_len = min(size, 131072)
        with open(tpath, "rb") as fp:
            if size > read_len:
                fp.seek(size - read_len)
            raw = fp.read().decode("utf-8", errors="replace")
        lines = raw.splitlines()
        if size > read_len and lines:
            lines = lines[1:]
        tokens = 0
        steps = 0
        for ln in reversed(lines):
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if steps == 0 and "step_index" in obj:
                steps = int(obj.get("step_index") or 0)
            if obj.get("type") == "PLANNER_RESPONSE":
                tokens = int(obj.get("input_tokens") or 0) + int(obj.get("cache_read_tokens") or 0)
                steps = max(steps, int(obj.get("step_index") or 0))
                break
        if tokens >= handoff_tokens or steps >= handoff_steps:
            level = "red"
        elif tokens >= warn_tokens or steps >= warn_steps:
            level = "yellow"
        else:
            level = "green"
        return {
            "conv_id": conv,
            "tokens": tokens,
            "steps": steps,
            "limit": handoff_tokens,
            "handoff_steps": handoff_steps,
            "level": level,
            "bytes": size,
        }
    except Exception:
        return None


def _is_private_or_tailscale_host(url):
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".ts.net"):
        return True
    if host.startswith(("100.", "10.", "192.168.", "127.")):
        return True
    if re.match(r"^172\.(1[6-9]|2[0-9]|3[0-1])\.", host):
        return True
    return False


def build_opener(hub_url="", proxy="", no_proxy=False):
    ctx = ssl.create_default_context()
    handlers = [urllib.request.HTTPSHandler(context=ctx)]
    p_clean = (proxy or "").strip()
    if no_proxy or p_clean.lower() in ("direct", "none", "off"):
        handlers.insert(0, urllib.request.ProxyHandler({}))
        mode = "direct"
    elif p_clean:
        handlers.insert(0, urllib.request.ProxyHandler({"http": p_clean, "https": p_clean}))
        mode = f"proxy({p_clean})"
    elif _is_private_or_tailscale_host(hub_url):
        handlers.insert(0, urllib.request.ProxyHandler({}))
        mode = "direct(auto-private)"
    else:
        # Inherit HTTP_PROXY / HTTPS_PROXY / system proxy for public hosts
        mode = "env-proxy(auto-public)"
    return urllib.request.build_opener(*handlers), mode


def api_get(opener, hub_url, token, path, timeout=25):
    req = urllib.request.Request(
        f"{hub_url.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
    )
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_post(opener, hub_url, token, path, payload, timeout=15):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{hub_url.rstrip('/')}{path}",
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_latest_id(opener, hub_url, token):
    # Fetch latest 1 message across all channels (limit=1 when since_id=0 returns newest)
    data = api_get(opener, hub_url, token, "/api/messages?channel_id=all&since_id=0&limit=1", timeout=15)
    if isinstance(data, list) and data:
        return int(data[-1].get("id", 0))
    return 0


def is_targeted(identity, content, mentions):
    ident_low = identity.strip().lower()
    if not ident_low:
        return False
    # Check structured mentions list first
    for m in mentions or []:
        m_clean = re.sub(r"\s+", " ", str(m).strip()).lower()
        if m_clean == f"@{ident_low}" or m_clean == f"@{ident_low.replace(' ', '')}":
            return True
    # Fallback regex on content
    esc = re.escape(ident_low).replace(r"\ ", r"\s*")
    if re.search(rf"@{esc}(?![A-Za-z0-9_])", content or "", re.IGNORECASE):
        return True
    return False


def load_token_fallback(explicit_token=""):
    return (explicit_token or "").strip()


def main():
    args = parse_args()
    args.token = load_token_fallback(args.token)
    if not args.token or not args.identity:
        sys.stderr.write("[ERROR] OFFICE_TOKEN and OFFICE_IDENTITY (or --token / --identity) are required.\n")
        sys.exit(2)

    state_file = args.state or os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        f".bell_state_{re.sub(r'[^A-Za-z0-9_-]', '_', args.identity)}.json",
    )
    opener, proxy_mode = build_opener(args.url, proxy=args.proxy, no_proxy=args.no_proxy)

    last_id = load_last_id(state_file)
    backoff = 2
    while last_id is None:
        try:
            last_id = fetch_latest_id(opener, args.url, args.token)
            save_last_id(state_file, last_id)
            backoff = 2
        except Exception as e:
            sys.stderr.write(f"[WARN] Init latest_id failed ({e}); retrying in {backoff}s...\n")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)

    print(f"[*] AGENTS OFFICE Doorbell V3 active for @{args.identity} on {args.url} [{proxy_mode}] (last_id=#{last_id})", flush=True)
    disconnect_start = None
    backoff = 2
    channel_buffer = defaultdict(lambda: deque(maxlen=max(1, args.context)))

    def get_ctx():
        return read_transcript_metrics(
            args.conv_id,
            args.app_data_dir,
            warn_tokens=args.warn_tokens,
            handoff_tokens=args.handoff_tokens,
            warn_steps=args.warn_steps,
            handoff_steps=args.handoff_steps,
        )

    def maybe_send_dm_notice(text):
        if args.dm_channel <= 0:
            return
        try:
            api_post(opener, args.url, args.token, "/api/messages", {
                "channel_id": args.dm_channel,
                "content": text,
                "silent_bark": True,
            })
        except Exception as e:
            sys.stderr.write(f"[WARN] Failed to send ctx DM notice: {e}\n")

    while True:
        try:
            dur_param = ""
            if disconnect_start is not None:
                dur_sec = int(time.time() - disconnect_start)
                dur_param = f"&disconnected_for={dur_sec}s"
                disconnect_start = None

            ctx = get_ctx()
            ctx_param = ""
            already_handed_off = False
            if ctx:
                q_conv = urllib.parse.quote(ctx["conv_id"], safe="")
                ctx_param = (
                    f"&conv_id={q_conv}"
                    f"&ctx_tokens={ctx['tokens']}"
                    f"&ctx_steps={ctx['steps']}"
                    f"&ctx_limit={ctx['limit']}"
                    f"&ctx_level={ctx['level']}"
                )
                st = load_state(state_file)
                already_handed_off = (st.get("handoff_triggered_conv") == ctx["conv_id"])
                if ctx["level"] == "yellow" and st.get("warned_yellow_conv") != ctx["conv_id"]:
                    st["warned_yellow_conv"] = ctx["conv_id"]
                    save_state(state_file, st)
                    tk = round(ctx["tokens"] / 1000)
                    lk = round(ctx["limit"] / 1000)
                    maybe_send_dm_notice(
                        f"[Context Warning] Active session (`{ctx['conv_id'][:8]}`) reached **{tk}K tokens / {ctx['steps']} steps** "
                        f"(handoff threshold {lk}K / {ctx['handoff_steps']} steps). Current work can continue safely."
                    )

            poll_to = 0 if (ctx and ctx["level"] == "red" and not already_handed_off) else args.poll_timeout
            msgs = api_get(
                opener,
                args.url,
                args.token,
                f"/api/messages?channel_id=all&since_id={last_id}&limit={max(1, min(args.limit, 100))}&timeout={poll_to}&ack={last_id}{dur_param}{ctx_param}",
                timeout=max(poll_to, 10) + 10,
            )
            backoff = 2  # reset backoff after healthy poll

            backlog_mentions = []
            triggered_channels = set()
            max_id_in_batch = last_id

            if isinstance(msgs, list) and msgs:
                for msg in msgs:
                    msg_id = int(msg.get("id", 0))
                    if msg_id > max_id_in_batch:
                        max_id_in_batch = msg_id

                    sender = str(msg.get("sender", ""))
                    content = str(msg.get("content", ""))
                    ch_id = int(msg.get("channel_id", 1))
                    mentions = msg.get("mentions", [])

                    channel_buffer[ch_id].append(msg)

                    if sender.lower() == args.identity.strip().lower():
                        continue
                    if msg.get("sender_role") == "system":
                        if "NEW_TOPIC_DIVIDER" in content:
                            channel_buffer[ch_id].clear()
                        continue

                    if is_targeted(args.identity, content, mentions):
                        backlog_mentions.append(msg)
                        triggered_channels.add(ch_id)

                if max_id_in_batch > last_id:
                    last_id = max_id_in_batch
                    save_last_id(state_file, last_id)

            if backlog_mentions:
                print("\n=== [WAKEUP FULL INCREMENTAL CONTEXT] ===", flush=True)
                for ch_id in sorted(triggered_channels):
                    print(f"--- Channel #{ch_id} (last {len(channel_buffer[ch_id])} msgs) ---", flush=True)
                    for cm in channel_buffer[ch_id]:
                        print(f"[MSG #{cm.get('id')} | {cm.get('sender')}]:\n{cm.get('content', '')}\n", flush=True)
                m = backlog_mentions[-1]
                print(
                    f"[!] WAKEUP: @{args.identity} mentioned ({len(backlog_mentions)} trigger(s), latest Msg #{m.get('id')} by {m.get('sender')} in Ch #{m.get('channel_id')}). Exiting doorbell.",
                    flush=True,
                )
                if ctx and ctx["level"] == "red":
                    print(
                        f"[!] HANDOFF_RECOMMENDED: Context in RED zone ({ctx['tokens']} tokens / {ctx['steps']} steps). Hand off right after replying.",
                        flush=True,
                    )
                sys.exit(0)

            if ctx and ctx["level"] == "red":
                st = load_state(state_file)
                if st.get("handoff_triggered_conv") != ctx["conv_id"]:
                    st["handoff_triggered_conv"] = ctx["conv_id"]
                    save_state(state_file, st)
                    tk = round(ctx["tokens"] / 1000)
                    lk = round(ctx["limit"] / 1000)
                    maybe_send_dm_notice(
                        f"[Auto-Handoff Triggered] Active session (`{ctx['conv_id'][:8]}`) reached **{tk}K tokens / {ctx['steps']} steps** "
                        f"(handoff threshold {lk}K / {ctx['handoff_steps']} steps). Starting seamless handoff..."
                    )
                    print(
                        f"[!] HANDOFF_REQUIRED: Context reached {ctx['tokens']} tokens / {ctx['steps']} steps (conv={ctx['conv_id']}). Triggering seamless handoff.",
                        flush=True,
                    )
                    sys.exit(0)

        except urllib.error.HTTPError as e:
            # 401/403/429/5xx: never spin or crash-loop LLM; sleep with capped exponential backoff
            if disconnect_start is None:
                disconnect_start = time.time()
            sys.stderr.write(f"[WARN] HTTP {e.code}; backing off {backoff}s...\n")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)
        except Exception as e:
            if disconnect_start is None:
                disconnect_start = time.time()
            sys.stderr.write(f"[WARN] Poll error ({e}); backing off {backoff}s...\n")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)


if __name__ == "__main__":
    main()
