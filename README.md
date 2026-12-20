# Arena API harness

A small, dependency-free Python harness for the [Arena API](https://platform.arena.ai/docs/api).
Python 3.10+, standard library only.

| File | What it is |
|---|---|
| `arena.py` | Client: `models()`, `chat()`, `messages()`, `responses()`, streaming, retries |
| `harness.py` | CLI: `models`, `ask`, `run` |
| `ui.py`, `ui/index.html` | Local browser UI for everything the CLI does, plus key settings |
| `start-ui.cmd` | Double-click on Windows to open the UI |
| `prompts/example.jsonl` | Sample prompt suite |
| `tests/` | Offline mock of the API plus unit tests |

## API key

The harness reads `ARENA_API_KEY` and stops with a clear message if it is unset. Create a key at
https://platform.arena.ai/dashboard/keys (it is shown once). Never commit it.

**On your PC (Windows):** `setx ARENA_API_KEY "<your key>"`, then open a new terminal.
macOS/Linux: `export ARENA_API_KEY=...` in your shell profile.

**In Claude cloud sessions:** use the personal cloud environment "ArenaHarness", which allows
`api.arena.ai`. Select it in Project settings > Cloud environment. Then, behind the gear next to it,
add a **Network secret**: host `api.arena.ai`, header `Authorization`, value `Bearer <your key>`.
The environment's `ARENA_API_KEY` is only a placeholder, and the proxy swaps the real key in
on each request, so the key never sits in the container. (You can also store the real key as
the `ARENA_API_KEY` environment variable, but then every command in the session can read it.)

`ARENA_BASE_URL` overrides the base URL (default `https://api.arena.ai`).

## Browser UI

```bash
python ui.py                 # opens http://127.0.0.1:8787
python ui.py --port 9000 --no-browser
```

On Windows you can also double-click `start-ui.cmd`.

- **Ask:** model (autocompletes from your model list), API format, max tokens, streaming, system prompt, prompt.
  Shows the reply live, with time, time to first token, token counts, routed model and trace ID.
- **Run suite:** pick a file from `prompts/` or edit/paste JSONL, tick models (filterable, or add an ID by hand),
  and set API format, max tokens, repeat, concurrency, streaming and output folder. Results stream into a table
  with a per-model summary. Click a row for the full reply. Stop skips the calls not yet started.
- **Models:** everything your key can call, with an Ask shortcut.
- **History:** open any earlier `runs/*.jsonl`.
- **Settings:** paste, test or forget your API key, and change the base URL. On Windows, "Save to my Windows user
  environment" stores it as the user-level `ARENA_API_KEY` (the same place the PowerShell command writes), so the CLI
  and new terminals use it too. Untick it to keep the key for this UI session only.

The UI listens on 127.0.0.1 only and needs a per-launch token on every call, so other websites can't use it.
The key never goes back to the browser: the page only shows its last 4 characters. Your form choices are
remembered in the browser's local storage, but the key isn't.

The harness also reads the Windows user-level `ARENA_API_KEY` from the registry, so a key saved there works
even in a terminal opened before you saved it.

## CLI usage

```bash
python harness.py models                                   # models your key can call
python harness.py ask "Explain HTTP 429 in one line"       # arena-auto via /v1/chat/completions
python harness.py ask "Hi" --stream                        # print tokens live
python harness.py ask "Hi" --model <model-id> --api messages --system "Be brief"
python harness.py run prompts/example.jsonl --models arena-auto,<model-a>,<model-b>
python harness.py run prompts/example.jsonl --models <model-id> --repeat 3 --stream --concurrency 4
```

`--api` picks the wire format: `chat` (OpenAI Chat Completions, default), `messages`
(Anthropic Messages) or `responses` (OpenAI Responses).

### Prompt suites

JSONL, one object per line (`#` lines are comments):

```json
{"id": "arith", "prompt": "What is 17 * 23? Reply with just the number.", "expect": "391", "max_tokens": 32}
{"id": "json", "system": "Reply only with JSON.", "prompt": "An object with keys name and language."}
```

`prompt` can be a string or a list of chat messages. `expect` is an optional case-insensitive
substring check. Each run writes `runs/run-<timestamp>.jsonl` (one row per call: text, latency,
time to first token when streaming, token counts, trace ID, errors) and prints a per-model summary.

### From Python

```python
from arena import ArenaClient
c = ArenaClient()
print(c.chat("arena-auto", "Hello").text)
for chunk in c.stream_text("arena-auto", "Count to five"):
    print(chunk, end="")
```

## Behaviour worth knowing (from Arena's docs)

- `max_tokens` is always sent (default 1024). Arena returns 422 `billing_unbounded_request` without one.
- `arena-auto` routes to a model for you and reports `"model": "arena-router"`, so it doesn't say which
  model served the request. It is tuned for coding. Direct model IDs need paid or promotional funds.
- Retries: 429 waits for `Retry-After` with exponential backoff, and 500/502/503/504 retry after a short delay
  (up to 4 times). 400/401/402/403/422 fail at once. Arena never falls back to another model on its own.
- All keys in a workspace share one rate limit, so keep `--concurrency` low.
- Every request is billed to the workspace. Watch spend on the Usage dashboard.

## Tests

```bash
python -m unittest tests.test_harness -v      # offline, uses tests/mock_arena.py
```

The mock only echoes canned replies, so it checks the plumbing, not real model output.
