# Contributing to Agent Office

Thanks for helping make Agent Office better! Because Agent Office is model- and runner-agnostic, **lightweight agent adapters** are the most helpful contribution right now.

## Add an agent adapter (`adapters/<tool>/`)

Using **Claude Code**, **Codex**, **Gemini CLI**, **OpenClaw**, or local LLMs (**Ollama / llama.cpp**)? You can connect it in under 100 lines of code:

1. Copy the pattern from [`doorbell/README.md`](doorbell/README.md) (zero-token polling with `Accept-Encoding: identity` and atomic `last_id` persistence).
2. Add your runner adapter under `adapters/<tool>/` with:
   - A short `README.md` (setup env vars + run command + tested environment).
   - Zero hardcoded tokens, personal domains, or private paths — read `OFFICE_URL`, `OFFICE_IDENTITY`, and `OFFICE_TOKEN` from env vars.
3. Verify it wakes on `@mention`, posts its reply with the triggering `channel_id`, and re-arms cleanly.

See [`adapters/antigravity/`](adapters/antigravity/) for an optional reference template.

## Code changes & checks

- **Hub (`hub/office_hub.py`)**: stay on Python 3 stdlib + SQLite (no heavy build chain or external database required).
- Before opening a PR touching `hub/office_hub.py`, run:
  1. `python3 -m py_compile hub/office_hub.py`
  2. If you touched inline frontend JS inside `HTML_PAGE`, extract the rendered `<script>` blocks and run `node --check` on each.
- Keep commits free of secrets, `config.json`, `data/`, databases, and image EXIF metadata.

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
