# Labyrinth

A web app that loads your Supabase `bike_thefts` table and answers questions about it with **Claude** (via the Anthropic API) or a local model running in [Ollama](https://ollama.com).

## Run it

```bash
chmod +x build.sh
./build.sh --run
```

The first run creates `.env`. Open it and fill in:

- `SUPABASE_KEY=` your Supabase **anon key**
- `ANTHROPIC_API_KEY=` your Claude API key, from https://console.anthropic.com (API keys)

Then run `./build.sh --run` again. Labyrinth then opens at http://localhost:8000. Press Ctrl+C in Terminal to stop it.

Pick the model in the dropdown at the top: Claude Sonnet 5.5 is the default, with Opus 5.5 and Haiku 5.5 also listed. If Ollama is running, your local models show up too.

**Cost:** every question sends the data summary (about 6–8K tokens) to Claude. The app caches that part, so follow-up questions within a few minutes are cheaper. Usage is billed to your Anthropic account.

## Files

| File | What it is |
|---|---|
| `app.py` | Flask server: Supabase fetch, data summary, Ollama streaming |
| `static/index.html` | The whole web UI |
| `.env` | Your settings and key, **not committed** (see `.env.example`) |
| `build.sh` | Sets up `.venv`, installs dependencies, runs the app |

## Notes

- **0 rows?** Add a Row Level Security policy on the table that allows `SELECT` for the `anon` role.
- The model gets column summaries for every loaded row, plus as many raw rows as fit in `CONTEXT_CHARS`.
- The server listens on `127.0.0.1`, so only your Mac can open it. To try it from your phone on the same Wi-Fi, set `HOST=0.0.0.0` in `.env`. Anyone on that network can then use it, and spend your Claude API credit.
