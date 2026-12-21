#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Optional Seamless Handoff Adapter for Local Transcript-Based Agents (e.g. Antigravity)
- Zero hardcoded domains, IPs, user paths, or personal project rules
- Reads all runtime settings from environment variables
"""
import argparse
import json
import os
import sys
import urllib.request

DOORBELL_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "doorbell"))
if DOORBELL_DIR not in sys.path:
    sys.path.insert(0, DOORBELL_DIR)

from doorbell_v3 import api_get, api_post, build_opener, read_transcript_metrics


def build_handoff_prompt(proj, old_conv_id, metrics, note, reason, hub_url, identity, dm_channel, doorbell_path):
    ver = (proj or {}).get("version") or "V1.0"
    summary = (proj or {}).get("summary") or ""
    tk = round((metrics or {}).get("tokens", 0) / 1000)
    steps = (metrics or {}).get("steps", 0)
    note_block = note.strip() if note and note.strip() else "Routine seamless handoff."
    return (
        f"You are {identity}, taking over duty for AGENTS OFFICE ({ver}).\n\n"
        f"[Current State]\n"
        f"- Hub URL: {hub_url}\n"
        f"- Project summary: {summary}\n"
        f"- Previous session: `{old_conv_id}` (reason: {reason}, ~{tk}K tokens / {steps} steps)\n"
        f"- Notes: {note_block}\n\n"
        f"[Startup Checklist]\n"
        f"1. Start doorbell in background: `{doorbell_path}` against `{hub_url}` with `OFFICE_IDENTITY={identity}`.\n"
        f"2. Call `GET {hub_url}/api/box/onboarding-pack?role={identity}&format=md` once to load collective memory and role handover.\n"
        f"3. Post a brief online report to DM channel #{dm_channel} (if configured).\n"
        f"4. After every reply, immediately restart the doorbell.\n"
    ), ver


def main():
    p = argparse.ArgumentParser(description="Optional AGENTS OFFICE Seamless Handoff Adapter")
    p.add_argument("--note", default="")
    p.add_argument("--reason", default="auto-threshold")
    p.add_argument("--url", default=os.environ.get("OFFICE_URL", "http://127.0.0.1:18700"))
    p.add_argument("--identity", default=os.environ.get("OFFICE_IDENTITY", "Engineer"))
    p.add_argument("--token", default=os.environ.get("OFFICE_TOKEN", ""))
    p.add_argument("--project-id", type=int, default=int(os.environ.get("OFFICE_PROJECT_ID", "1")))
    p.add_argument("--dm-channel", type=int, default=int(os.environ.get("OFFICE_DM_CHANNEL", "0")))
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    if not args.token:
        sys.stderr.write("[ERROR] OFFICE_TOKEN is required.\n")
        sys.exit(2)

    conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "")
    opener, _ = build_opener(args.url)
    proj = None
    try:
        projs = api_get(opener, args.url, args.token, "/api/projects", timeout=15)
        if isinstance(projs, list):
            proj = next((x for x in projs if int(x.get("id", 0)) == args.project_id), None)
    except Exception as e:
        sys.stderr.write(f"[WARN] Could not fetch projects: {e}\n")

    metrics = read_transcript_metrics(conv_id, app_data)
    prompt_text, ver = build_handoff_prompt(
        proj, conv_id, metrics, args.note, args.reason,
        args.url, args.identity, args.dm_channel,
        os.path.join(DOORBELL_DIR, "doorbell_v3.py"),
    )
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()

    if args.dry_run:
        print(json.dumps({
            "dry_run": True,
            "version": ver,
            "old_conv_id": conv_id,
            "metrics": metrics,
            "ls_ready": bool(addr and csrf),
            "prompt_chars": len(prompt_text),
        }, ensure_ascii=False, indent=2))
        return

    if not addr or not csrf:
        sys.stderr.write("[ERROR] Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN\n")
        sys.exit(1)

    body = {"title": f"AGENTS OFFICE Duty ({ver})", "model": "pro", "prompt": [{"text": prompt_text}]}
    if os.environ.get("ANTIGRAVITY_PROJECT_ID"):
        body["projectId"] = os.environ["ANTIGRAVITY_PROJECT_ID"].strip()

    ls_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        f"http://{addr}/product.v1.ConversationService/CreateConversation",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1", "x-antigravity-csrf-token": csrf},
    )
    with ls_opener.open(req, timeout=20) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    new_id = ((res.get("conversation") or {}).get("id") or "").strip()
    if new_id and args.project_id > 0:
        try:
            api_post(opener, args.url, args.token, "/api/projects/update", {"id": args.project_id, "latest_conv_id": new_id})
        except Exception:
            pass
    print(f"NEW_CONVERSATION_ID={new_id}")


if __name__ == "__main__":
    main()
