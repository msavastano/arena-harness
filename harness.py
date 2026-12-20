#!/usr/bin/env python3
"""Arena API harness: list models, ask one prompt, or run a prompt suite
across several models and save the results.

  python harness.py models
  python harness.py ask "Write a haiku about rate limits" --stream
  python harness.py ask "Hi" --model <model-id> --api messages
  python harness.py run prompts/example.jsonl --models arena-auto,<model-id>

Needs ARENA_API_KEY in the environment. Optional ARENA_BASE_URL.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from arena import ArenaClient, ArenaError, Result

APIS = ("chat", "messages", "responses")


def call(client: ArenaClient, api: str, model: str, prompt: str | list, max_tokens: int,
         system: str | None = None, stream: bool = False, on_chunk=None) -> Result:
    messages = prompt if isinstance(prompt, list) else [{"role": "user", "content": prompt}]
    if api == "messages":
        return client.messages(model, messages, max_tokens=max_tokens, system=system,
                               stream=stream, on_chunk=on_chunk)
    if system:
        messages = [{"role": "system", "content": system}] + messages
    if api == "responses":
        return client.responses(model, messages, max_output_tokens=max_tokens)
    return client.chat(model, messages, max_tokens=max_tokens, stream=stream, on_chunk=on_chunk)


# ------------------------------------------------------------------ commands
def cmd_models(client: ArenaClient, args) -> None:
    models = client.models()
    if args.json:
        print(json.dumps(models, indent=2))
        return
    for m in sorted(models, key=lambda m: m.get("id", "")):
        print(m.get("id"), f"  ({m['owned_by']})" if m.get("owned_by") else "")
    print(f"\n{len(models)} models")


def cmd_ask(client: ArenaClient, args) -> None:
    stream = args.stream and args.api != "responses"
    r = call(client, args.api, args.model, args.prompt, args.max_tokens, system=args.system, stream=stream,
             on_chunk=(lambda c: print(c, end="", flush=True)) if stream else None)
    print("" if stream else r.text)
    ttft = f" | first token {r.ttft_s:.2f}s" if r.ttft_s is not None else ""
    print(f"\n[{r.latency_s:.2f}s{ttft} | in {r.input_tokens} / out {r.output_tokens} tokens"
          f" | model {r.routed_model} | trace {r.trace_id}]")


def load_prompts(path: Path) -> list[dict]:
    return parse_prompts(path.read_text(encoding="utf-8"))


def parse_prompts(text: str) -> list[dict]:
    """JSONL, one object per line: {"id": "...", "prompt": "...", "system": "..."}.
    `prompt` may also be a list of chat messages. Blank lines and # comments are skipped.
    A line that isn't JSON is taken as a plain prompt."""
    items = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            obj = {"prompt": line}
        if not isinstance(obj, dict):
            obj = {"prompt": obj}
        obj.setdefault("id", f"p{n}")
        items.append(obj)
    return items


def run_suite(client: ArenaClient, prompts: list[dict], models: list[str], api: str = "chat",
              max_tokens: int = 1024, repeat: int = 1, concurrency: int = 2, stream: bool = False,
              out_dir: str | Path = "runs", cancel=None):
    """Yield ("start", info), then ("row", row) per call, writing each row to a JSONL file."""
    jobs = [(p, m, rep) for p in prompts for m in models for rep in range(repeat)]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"run-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    yield "start", {"total": len(jobs), "prompts": len(prompts), "models": models, "out": str(out_path)}

    def work(p, m, rep):
        base = {"prompt_id": p["id"], "model": m, "repeat": rep, "api": api}
        if cancel is not None and cancel.is_set():
            return {**base, "ok": False, "status": 0, "error": "cancelled", "message": "cancelled", "trace_id": None}
        try:
            r = call(client, api, m, p["prompt"], p.get("max_tokens", max_tokens),
                     system=p.get("system"), stream=stream and api != "responses")
            row = {**base, **r.as_dict(), "ok": True}
            if p.get("expect"):
                row["passed"] = p["expect"].lower() in r.text.lower()
            return row
        except ArenaError as e:
            return {**base, "ok": False, "status": e.status, "error": e.code,
                    "message": e.message, "trace_id": e.trace_id}
        except Exception as e:  # network errors, timeouts
            return {**base, "ok": False, "status": 0, "error": type(e).__name__,
                    "message": str(e), "trace_id": None}

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool, out_path.open("w", encoding="utf-8") as f:
        futures = [pool.submit(work, *j) for j in jobs]
        for fut in as_completed(futures):
            row = fut.result()
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            yield "row", row


def cmd_run(client: ArenaClient, args) -> None:
    prompts = load_prompts(Path(args.prompts))
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    rows = []
    for kind, data in run_suite(client, prompts, models, args.api, args.max_tokens, args.repeat,
                                args.concurrency, args.stream, args.out):
        if kind == "start":
            print(f"{data['prompts']} prompts x {len(models)} models x {args.repeat} = {data['total']} calls"
                  f" via /{args.api}\nwriting {data['out']}\n")
            out_path = data["out"]
            continue
        row = data
        rows.append(row)
        mark = "ok " if row["ok"] else "ERR"
        extra = f"{row['latency_s']:.2f}s" if row["ok"] else f"{row['status']} {row['error']}"
        if "passed" in row:
            extra += " pass" if row["passed"] else " FAIL"
        print(f"  {mark} {row['prompt_id']:<16} {row['model']:<32} {extra}")

    summarize(rows, models)
    print(f"\nresults: {out_path}")


def summary_rows(rows: list[dict], models: list[str]) -> list[dict]:
    out = []
    for m in models:
        mine = [r for r in rows if r["model"] == m]
        ok = [r for r in mine if r["ok"]]
        lat = sorted(r["latency_s"] for r in ok)
        graded = [r for r in ok if "passed" in r]
        out.append({
            "model": m, "ok": len(ok), "errors": len(mine) - len(ok),
            "p50_s": lat[len(lat) // 2] if lat else None, "max_s": lat[-1] if lat else None,
            "output_tokens": sum(r.get("output_tokens") or 0 for r in ok),
            "passed": sum(r["passed"] for r in graded), "graded": len(graded),
        })
    return out


def summarize(rows: list[dict], models: list[str]) -> None:
    print(f"\n{'model':<32} {'ok':>5} {'err':>4} {'p50 s':>7} {'max s':>7} {'out tok':>8} {'pass':>6}")
    nan = float("nan")
    for r in summary_rows(rows, models):
        passed = f"{r['passed']}/{r['graded']}" if r["graded"] else "-"
        print(f"{r['model']:<32} {r['ok']:>5} {r['errors']:>4} {nan if r['p50_s'] is None else r['p50_s']:>7.2f} {nan if r['max_s'] is None else r['max_s']:>7.2f}"
              f" {r['output_tokens']:>8} {passed:>6}")


# ---------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Arena API harness")
    ap.add_argument("--base-url", help="override ARENA_BASE_URL (default https://api.arena.ai)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("models", help="list models your key can call")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("ask", help="send one prompt")
    s.add_argument("prompt")
    s.add_argument("--model", default="arena-auto")
    s.add_argument("--api", choices=APIS, default="chat")
    s.add_argument("--system")
    s.add_argument("--max-tokens", type=int, default=1024)
    s.add_argument("--stream", action="store_true")

    s = sub.add_parser("run", help="run a JSONL prompt suite across models")
    s.add_argument("prompts", help="path to a .jsonl prompt file")
    s.add_argument("--models", default="arena-auto", help="comma-separated model ids")
    s.add_argument("--api", choices=APIS, default="chat")
    s.add_argument("--max-tokens", type=int, default=1024)
    s.add_argument("--repeat", type=int, default=1)
    s.add_argument("--concurrency", type=int, default=2,
                   help="parallel calls (all keys share one workspace rate limit)")
    s.add_argument("--stream", action="store_true", help="stream to measure time to first token")
    s.add_argument("--out", default="runs")

    args = ap.parse_args(argv)
    client = ArenaClient(base_url=args.base_url)
    try:
        {"models": cmd_models, "ask": cmd_ask, "run": cmd_run}[args.cmd](client, args)
    except ArenaError as e:
        print(f"error: {e}", file=sys.stderr)
        if isinstance(e.body, dict) and e.body.get("error", {}).get("billing_url"):
            print(f"add funds: {e.body['error']['billing_url']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
