"""Small tool-using agent for AI Pipe's OpenAI-compatible routes (OpenAI, Gemini, OpenRouter).

Usage: python agent.py <prompt-file>
Env:
  AIPIPE_TOKEN    required; used only for the model calls, never given to shell commands
  AGENT_MODELS    comma list of provider:model, tried in order (optional)
  AGENT_DEADLINE  unix time by which the agent must have finished (optional)
  TASK_LINK_*     private button URLs; masked out of everything the model sees or the log prints

Tools given to the model: run_shell, write_file, read_file. The loop ends when the model answers
without calling a tool, after MAX_TURNS, or when the deadline is close.
"""
import json
import os
import subprocess
import sys
import time

import requests

BASE = os.environ.get("AIPIPE_BASE", "https://aipipe.org")  # overridable for local tests
ROUTES = {
    "openai": f"{BASE}/openai/v1/chat/completions",
    "gemini": f"{BASE}/geminiv1beta/openai/chat/completions",
    "openrouter": f"{BASE}/openrouter/v1/chat/completions",
}
DEFAULT_MODELS = "openai:gpt-4.1,openai:gpt-4.1-mini,gemini:gemini-2.5-flash,openai:gpt-4o-mini"
MAX_TURNS = int(os.environ.get("AGENT_MAX_TURNS", "45"))
TOKEN = os.environ.get("AIPIPE_TOKEN", "")
DEADLINE = float(os.environ.get("AGENT_DEADLINE") or 0) or None

SECRET_NAMES = ("AIPIPE_TOKEN", "TG_SESSION", "TG_API_HASH", "TG_API_ID", "GH_TOKEN", "GITHUB_TOKEN")
SECRETS = sorted({v for k, v in os.environ.items()
                  if v and len(v) >= 6 and (k in SECRET_NAMES or k.startswith("TASK_LINK_"))}, key=len, reverse=True)


def shell_env():
    """Environment for the model's shell commands: no API tokens or Telegram credentials.
    TASK_LINK_* stay, because the task may need to open those pages."""
    env = {}
    for k, v in os.environ.items():
        if k in SECRET_NAMES or k.startswith("TG_"):
            continue
        if ("TOKEN" in k or "SECRET" in k) and not k.startswith("TASK_LINK_"):
            continue
        env[k] = v
    return env


TOOLS = [
    {"type": "function", "function": {
        "name": "run_shell",
        "description": "Run a bash command in the repo directory (Python 3 with playwright, requests, pandas, numpy is available; "
                       "Chromium is installed for Playwright). Returns exit code, stdout and stderr (truncated).",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"},
            "timeout": {"type": "integer", "description": "seconds, default 180"}},
            "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Create or overwrite a text file exactly as given (path relative to the repo directory). "
                       "No newline is added at the end.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a text file. Use offset/limit (characters) for large files.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
            "required": ["path"]}}},
]


def mask(text):
    for s in SECRETS:
        text = text.replace(s, "***")
    return text


def clip(text, n=12000):
    return text if len(text) <= n else text[:n // 2] + f"\n...[{len(text) - n} chars cut]...\n" + text[-n // 2:]


def time_left():
    return DEADLINE - time.time() if DEADLINE else float("inf")


def run_tool(name, args):
    try:
        if name == "run_shell":
            limit = int(args.get("timeout") or 180)
            limit = max(5, min(limit, int(time_left() - 15))) if DEADLINE else limit
            r = subprocess.run(["bash", "-lc", args["command"]], capture_output=True, text=True,
                               timeout=limit, env=shell_env())
            return f"exit {r.returncode}\nSTDOUT:\n{clip(r.stdout)}\nSTDERR:\n{clip(r.stderr, 4000)}"
        if name == "write_file":
            p = args["path"]
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(args["content"])
            return f"wrote {len(args['content'])} chars to {p}"
        if name == "read_file":
            text = open(args["path"], encoding="utf-8", errors="replace").read()
            off = int(args.get("offset") or 0)
            lim = int(args.get("limit") or 12000)
            return f"[{len(text)} chars total]\n" + text[off:off + lim]
        return f"unknown tool {name}"
    except subprocess.TimeoutExpired:
        return "command timed out"
    except Exception as e:
        return f"error: {e}"


def call(provider, model, messages):
    timeout = max(20, min(300, time_left() - 10)) if DEADLINE else 300
    r = requests.post(ROUTES[provider], timeout=timeout,
                      headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
                      json={"model": model, "messages": messages, "tools": TOOLS})
    if r.status_code != 200:
        raise RuntimeError(f"{provider}:{model} HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def main():
    if not TOKEN:
        sys.exit("AIPIPE_TOKEN is not set")
    prompt = open(sys.argv[1], encoding="utf-8").read()
    prompt += ("\n\nYou act only through the tools run_shell, write_file and read_file. "
               "Write Python scripts to files and run them with run_shell. Keep tool output short (print summaries).")
    messages = [{"role": "user", "content": prompt}]
    models = [m.split(":", 1) for m in os.environ.get("AGENT_MODELS", DEFAULT_MODELS).split(",") if ":" in m]
    mi = 0
    failures = 0
    warned = False
    usage = {"prompt": 0, "completion": 0}
    for turn in range(MAX_TURNS):
        if time_left() < 20:
            print("deadline reached; stopping", flush=True)
            break
        if not warned and time_left() < 150:
            warned = True
            messages.append({"role": "user", "content": "Less than 2 minutes left before the deadline. "
                             "If you have a verified answer, write the reply file now and stop."})
        provider, model = models[mi]
        try:
            resp = call(provider, model, messages)
            failures = 0
        except Exception as e:
            print(mask(str(e)), flush=True)
            failures += 1
            if mi + 1 < len(models):
                mi += 1
                print(f"switching to {models[mi][0]}:{models[mi][1]}", flush=True)
                continue
            if failures >= 6:
                print("every model keeps failing; giving up", flush=True)
                break
            time.sleep(5)
            continue
        u = resp.get("usage") or {}
        usage["prompt"] += u.get("prompt_tokens", 0)
        usage["completion"] += u.get("completion_tokens", 0)
        msg = resp["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        keep = {"role": "assistant", "content": msg.get("content") or ""}
        if calls:
            keep["tool_calls"] = calls
        messages.append(keep)
        if msg.get("content"):
            print(f"[{turn}] {model}: {mask(msg['content'])[:500]}", flush=True)
        if not calls:
            break
        for c in calls:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
                out = "error: arguments were not valid JSON; call the tool again"
            else:
                out = run_tool(c["function"]["name"], args)
            out = mask(out)
            print(f"[{turn}] {c['function']['name']} {mask(json.dumps(args))[:200]} -> {out[:200]!r}", flush=True)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": out})
    print(f"model {models[mi][0]}:{models[mi][1]}, tokens in {usage['prompt']}, out {usage['completion']}", flush=True)


if __name__ == "__main__":
    main()
