#!/usr/bin/env python3
"""
Labyrinth — a small web app that loads the `bike_thefts` table from Supabase
and answers questions about it with a local LLM (Ollama).

Run:  python app.py   then open http://localhost:8000
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import os
import statistics
import threading
import time
from pathlib import Path

import anthropic
import requests
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_from_directory

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

CFG = {
    "supabase_url": os.getenv("SUPABASE_URL", "https://xfdoezzxibmdqhqitttz.supabase.co"),
    "supabase_key": os.getenv("SUPABASE_KEY") or os.getenv("SUPABASE_ANON_KEY", ""),
    "table": os.getenv("SUPABASE_TABLE", "bike_thefts"),
    "ollama_url": os.getenv("OLLAMA_URL", "http://localhost:11434"),
    "anthropic_key": os.getenv("ANTHROPIC_API_KEY", ""),
    "claude_models": [m.strip() for m in os.getenv(
        "CLAUDE_MODELS", "claude-sonnet-5-5,claude-opus-5-5,claude-haiku-5-5").split(",") if m.strip()],
    "claude_max_tokens": int(os.getenv("CLAUDE_MAX_TOKENS", "4096")),
    "ollama_model": os.getenv("OLLAMA_MODEL", "gpt-oss:20b"),
    "max_rows": int(os.getenv("MAX_ROWS", "2000")),
    "context_chars": int(os.getenv("CONTEXT_CHARS", "24000")),
}
# On Vercel there is no Ollama next to the server, so local models are off unless OLLAMA_URL is set.
CFG["ollama_enabled"] = bool(os.getenv("OLLAMA_URL")) or not os.getenv("VERCEL")
CFG["app_password"] = os.getenv("APP_PASSWORD", "")
CFG["data_ttl"] = int(os.getenv("DATA_TTL_SECONDS", "600"))

CFG["model"] = os.getenv("DEFAULT_MODEL") or (
    CFG["claude_models"][0] if CFG["anthropic_key"] and CFG["claude_models"] else CFG["ollama_model"])


def is_claude(model: str) -> bool:
    return model.startswith("claude-")

SYSTEM_PROMPT = """You are Labyrinth (running on the {model} model), a data analyst helping a user understand bike theft records.
Answer ONLY from the data below. Be concise and concrete: cite counts, places, times.
Use short markdown (bullets, small tables) when it helps.
If the data cannot answer the question, say so plainly. Do not invent rows.

{context}
"""


# --------------------------------------------------------------------------- supabase
def fetch_rows(cfg: dict) -> list[dict]:
    base = cfg["supabase_url"].rstrip("/")
    if base.endswith("/rest/v1"):
        base = base[: -len("/rest/v1")]
    url = f"{base}/rest/v1/{cfg['table']}"
    key = cfg["supabase_key"]
    if not key:
        raise RuntimeError("No Supabase key. Add SUPABASE_KEY=<your anon key> to the .env file and restart.")
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Accept": "application/json"}

    rows: list[dict] = []
    max_rows = cfg["max_rows"]
    while len(rows) < max_rows:
        limit = min(1000, max_rows - len(rows))
        r = requests.get(url, headers=headers,
                         params={"select": "*", "limit": limit, "offset": len(rows)}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Supabase error {r.status_code}: {r.text[:300]}")
        batch = r.json()
        rows.extend(batch)
        if len(batch) < limit:
            break
    return rows


# --------------------------------------------------------------------------- data context
def _as_number(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v))
    except (TypeError, ValueError):
        return None


def build_context(rows: list[dict], table: str, char_budget: int) -> str:
    if not rows:
        return f"The table `{table}` is empty (or row-level security hides all rows)."

    columns = list({k: None for row in rows for k in row}.keys())
    lines = [f"Table `{table}`: {len(rows)} rows loaded. Columns: {', '.join(columns)}.", "", "Column summaries:"]

    for col in columns:
        values = [row.get(col) for row in rows if row.get(col) not in (None, "")]
        missing = len(rows) - len(values)
        if not values:
            lines.append(f"- {col}: all empty")
            continue
        nums = [n for n in (_as_number(v) for v in values) if n is not None]
        if len(nums) == len(values) and not col.lower().endswith("id"):
            lines.append(f"- {col}: numeric, min {min(nums):g}, max {max(nums):g}, "
                         f"mean {statistics.fmean(nums):.2f}, missing {missing}")
            continue
        counts: dict[str, int] = {}
        for v in values:
            s = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
            counts[s] = counts.get(s, 0) + 1
        unique = len(counts)
        if unique == len(values) and unique > 20:
            ordered = [f"{n:g}" for n in sorted(nums)] if len(nums) == len(values) else sorted(counts)
            lines.append(f"- {col}: {unique} unique values, range '{ordered[0][:40]}' to "
                         f"'{ordered[-1][:40]}', missing {missing}")
        else:
            top = sorted(counts.items(), key=lambda kv: -kv[1])[:8]
            top_s = "; ".join(f"{k[:40]} ({c})" for k, c in top)
            lines.append(f"- {col}: {unique} distinct, top: {top_s}, missing {missing}")

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    included = 0
    for row in rows:
        before = buf.tell()
        writer.writerow({k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in row.items()})
        if buf.tell() > char_budget:
            buf.seek(before)
            buf.truncate()
            break
        included += 1

    lines.append("")
    if included < len(rows):
        lines.append(f"Raw rows (first {included} of {len(rows)} — use the column summaries above for totals):")
    else:
        lines.append("Raw rows (all):")
    lines.append(buf.getvalue())
    return "\n".join(lines)


class DataStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows: list[dict] = []
        self.context = ""
        self.error: str | None = None
        self.loaded_at: float | None = None
        self.failed_at: float | None = None

    def reload(self):
        try:
            rows = fetch_rows(CFG)
            ctx = build_context(rows, CFG["table"], CFG["context_chars"])
        except Exception as e:  # keep the old data if a reload fails
            with self.lock:
                self.error, self.failed_at = str(e), time.time()
            return
        with self.lock:
            self.rows, self.context, self.error, self.loaded_at = rows, ctx, None, time.time()

    def ensure_loaded(self):
        """Load on first use, and refresh when the data is older than DATA_TTL_SECONDS.
        (On Vercel, main() never runs, so this is what loads the data.)"""
        with self.lock:
            fresh = self.loaded_at and time.time() - self.loaded_at < CFG["data_ttl"]
            recent_fail = self.error and self.failed_at and time.time() - self.failed_at < 15
        if not fresh and not recent_fail:
            self.reload()

    def snapshot(self):
        with self.lock:
            return len(self.rows), self.context, self.error, self.loaded_at


store = DataStore()


# --------------------------------------------------------------------------- ollama
def ollama_models() -> list[str]:
    r = requests.get(f"{CFG['ollama_url'].rstrip('/')}/api/tags", timeout=5)
    r.raise_for_status()
    return [m["name"] for m in r.json().get("models", [])]


def ollama_chat_stream(model: str, messages: list[dict], num_ctx: int):
    with requests.post(
        f"{CFG['ollama_url'].rstrip('/')}/api/chat",
        json={"model": model, "messages": messages, "stream": True, "options": {"num_ctx": num_ctx}},
        stream=True,
        timeout=(5, 600),
    ) as r:
        if r.status_code != 200:
            raise RuntimeError(f"Ollama error {r.status_code}: {r.text[:300]}")
        for line in r.iter_lines():
            if not line:
                continue
            chunk = json.loads(line)
            if "error" in chunk:
                raise RuntimeError(chunk["error"])
            msg = chunk.get("message", {})
            if msg.get("thinking"):
                yield "thinking", msg["thinking"]
            if msg.get("content"):
                yield "token", msg["content"]
            if chunk.get("done"):
                break


# --------------------------------------------------------------------------- claude
_claude_client = None


def claude_chat_stream(model: str, system: str, history: list[dict]):
    global _claude_client
    if not CFG["anthropic_key"]:
        raise RuntimeError("No Claude API key. Add ANTHROPIC_API_KEY=<your key> to .env and restart.")
    if _claude_client is None:
        _claude_client = anthropic.Anthropic(api_key=CFG["anthropic_key"])
    try:
        with _claude_client.messages.stream(
            model=model,
            max_tokens=CFG["claude_max_tokens"],
            # The data block is identical on every question, so cache it (cheaper + faster follow-ups)
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=history,
        ) as stream:
            for text in stream.text_stream:
                yield "token", text
    except anthropic.AuthenticationError:
        raise RuntimeError("Claude rejected the API key. Check ANTHROPIC_API_KEY in .env.")
    except anthropic.NotFoundError:
        raise RuntimeError(f"Claude model '{model}' not found. Check CLAUDE_MODELS in .env.")
    except anthropic.RateLimitError:
        raise RuntimeError("Claude rate limit hit — wait a moment and try again.")
    except anthropic.APIConnectionError:
        raise RuntimeError("Can't reach the Claude API. Check your internet connection.")
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Claude API error {e.status_code}: {getattr(e, 'message', e)}")


# --------------------------------------------------------------------------- web
# Locally Flask serves public/; on Vercel the CDN serves public/ directly.
app = Flask(__name__, static_folder=str(BASE_DIR / "public"), static_url_path="")


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.before_request
def require_password():
    """If APP_PASSWORD is set, every /api call must send it (header X-Labyrinth-Password)."""
    if not CFG["app_password"] or not request.path.startswith("/api/"):
        return None
    given = request.headers.get("X-Labyrinth-Password", "")
    if hmac.compare_digest(given.encode(), CFG["app_password"].encode()):
        return None
    return jsonify(error="Password required", auth=True), 401


@app.get("/api/status")
def status():
    store.ensure_loaded()
    count, _, error, loaded_at = store.snapshot()
    local, ollama_error = [], None
    if CFG["ollama_enabled"]:
        try:
            local = ollama_models()
        except Exception:
            ollama_error = f"Can't reach Ollama at {CFG['ollama_url']}. Start it with: ollama serve"
    claude = CFG["claude_models"] if CFG["anthropic_key"] else []
    return jsonify(
        table=CFG["table"], rows=count, data_error=error, loaded_at=loaded_at,
        claude_models=claude, local_models=local, default_model=CFG["model"],
        ollama_error=ollama_error, ollama_enabled=CFG["ollama_enabled"],
        has_claude_key=bool(CFG["anthropic_key"]),
    )


@app.post("/api/reload")
def reload_data():
    store.reload()
    return status()


@app.post("/api/chat")
def chat():
    body = request.get_json(silent=True) or {}
    model = str(body.get("model") or CFG["model"])
    history = [
        {"role": m["role"], "content": str(m["content"])[:8000]}
        for m in body.get("messages", [])
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")
    ][-12:]
    while history and history[0]["role"] != "user":  # must start with a user turn
        history.pop(0)
    if not history or history[-1]["role"] != "user":
        return jsonify(error="Send a question."), 400

    store.ensure_loaded()
    count, context, error, _ = store.snapshot()
    if not count:
        return jsonify(error=error or "No data loaded yet."), 400

    system = SYSTEM_PROMPT.format(model=model, context=context)

    if not is_claude(model) and not CFG["ollama_enabled"]:
        return jsonify(error="Local models aren't available on this server. Pick a Claude model."), 400
    if is_claude(model):
        stream = claude_chat_stream(model, system, history)
    else:
        num_ctx = max(8192, min(32768, len(context) // 3 + 4096))
        stream = ollama_chat_stream(model, [{"role": "system", "content": system}] + history, num_ctx)

    def generate():
        try:
            for kind, text in stream:
                yield json.dumps({"type": kind, "text": text}) + "\n"
            yield json.dumps({"type": "done"}) + "\n"
        except requests.ConnectionError:
            yield json.dumps({"type": "error", "text": "Can't reach Ollama. Start it with: ollama serve"}) + "\n"
        except Exception as e:
            yield json.dumps({"type": "error", "text": str(e)}) + "\n"

    return Response(generate(), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def main():
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    print(f"Loading {CFG['table']} from Supabase…")
    store.reload()
    count, _, error, _ = store.snapshot()
    print(f"  ⚠️  {error}" if error else f"  {count} rows loaded")
    print(f"  Default model: {CFG['model']}" + ("" if CFG["anthropic_key"] else "  (no ANTHROPIC_API_KEY — local models only)"))
    print(f"\n  Labyrinth is running →  http://localhost:{port}\n  (Ctrl+C to stop)\n")
    app.run(host=host, port=port, threaded=True, debug=False)


if __name__ == "__main__":
    main()