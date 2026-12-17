"""Telegram task agent for @tdsiitmbot (TDS Project 2).

Runs in GitHub Actions, logged in as the student's own Telegram account (Telethon StringSession).
It stays connected for RUN_MINUTES and reacts the moment the bot sends a message; it also rescans the
chat every RESCAN_SECONDS, which catches tasks that arrived between runs.

For every open task (a task ID and a deadline that has not passed, not already answered by the student)
it runs agent.py with a time limit that ends before the deadline, replies to that exact task message,
and sends a private summary to the student's Saved Messages. Public logs show only task IDs and status.

Relay tasks ("Your fragment N: ...", submit all fragments) are handled without the LLM: the agent posts
its fragment in the student's P2 group, reads the teammates' fragments there and submits them in order.

Alerts go through a notifier bot (TG_NOTIFY_BOT_TOKEN) so the phone actually rings; without it they go
to Saved Messages, which Telegram does not notify about.

Secrets (env): TG_API_ID, TG_API_HASH, TG_SESSION, AIPIPE_TOKEN; optional TG_NOTIFY_BOT_TOKEN.
Optional repo variable TG_GROUP: the P2 group's title (or part of it) or numeric ID, if auto-detection fails.

Local practice without Telegram:  python bot_agent.py --solve task.txt   (needs AIPIPE_TOKEN)
"""
import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from relay import answer_text, collect, relay_info, share_text

BOT = os.environ.get("TG_BOT", "tdsiitmbot")
ROOT = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(ROOT, "work")
STATE = os.path.join(ROOT, "state.json")
IST = timezone(timedelta(hours=5, minutes=30))

RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "330"))
RESCAN_SECONDS = int(os.environ.get("RESCAN_SECONDS", "120"))
LOOKBACK = int(os.environ.get("LOOKBACK", "40"))              # bot messages read per scan
AGENT_TIMEOUT = int(os.environ.get("AGENT_TIMEOUT", "1200"))  # upper limit per attempt, seconds
SAFETY_SECONDS = int(os.environ.get("SAFETY_SECONDS", "60"))  # agent must finish this long before the deadline
DEFAULT_WINDOW = int(os.environ.get("DEFAULT_WINDOW_MIN", "15"))  # assumed window when no deadline can be read
FRESH_MINUTES = 30            # ...but only for messages younger than this
MAX_TRIES = 2
MAX_PARALLEL = 2
DRY_RUN = os.environ.get("DRY_RUN", "") == "true"
VERBOSE = os.environ.get("VERBOSE_LOGS", "") == "true"   # print the agent's log in the (public) Actions log
NOTIFY = os.environ.get("NOTIFY", "true") != "false"     # private summary to Saved Messages
COMMIT_STATE = os.environ.get("COMMIT_STATE", "") == "true"
NOTIFY_BOT_TOKEN = os.environ.get("TG_NOTIFY_BOT_TOKEN", "").strip()
GROUP_HINT = os.environ.get("TG_GROUP", "").strip()
RELAY_POLL_SECONDS = 30

TASK_MARKERS = re.compile(r"Reply to this message to submit|/answer\s+\S+|Send /test_agent|Deadline:", re.I)
SUBMIT_ID = re.compile(r"submit to ([\w.-]+)", re.I)
ANSWER_ID = re.compile(r"/answer(?:@\w+)?\s+([\w.-]+)", re.I)   # also "/answer@tdsiitmbot <id>"
DEADLINE = re.compile(r"Deadline:\s*(\d{1,2})\s+([A-Za-z]{3})[A-Za-z]*\.?,?\s*(?:(\d{4}),?\s*)?"
                      r"(?:at\s+)?(\d{1,2})[:.](\d{2})\s*([ap]\.?m\.?)?\s*IST", re.I)
WITHIN = re.compile(r"within\s+(\d+)\s*(?:minutes|mins?)\b", re.I)
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def log(*a):
    print(datetime.now(IST).strftime("%H:%M:%S IST"), *a, flush=True)


# ---------- parsing (pure functions, covered by test_parse.py) ----------

def is_task(text):
    return bool(TASK_MARKERS.search(text or ""))


def task_key(text, msg_id):
    m = ANSWER_ID.search(text or "") or SUBMIT_ID.search(text or "")
    return m.group(1).rstrip(".") if m else f"msg{msg_id}"


def parse_deadline(text, sent_at):
    """Deadline as an aware datetime, or None. sent_at: when the bot sent the message (aware)."""
    text = text or ""
    m = DEADLINE.search(text)
    if m:
        day, mon, year, hh, mm, ap = m.groups()
        h = int(hh)
        if ap:
            h = h % 12 + (12 if ap.lower().startswith("p") else 0)
        local = sent_at.astimezone(IST)
        try:
            d = datetime(int(year) if year else local.year, MONTHS[mon.lower()[:3]], int(day), h, int(mm), tzinfo=IST)
        except (KeyError, ValueError):
            return None
        if not year and d < local - timedelta(days=200):   # "5 Jan" sent in December
            d = d.replace(year=d.year + 1)
        return d
    m = WITHIN.search(text)
    if m:
        return sent_at.astimezone(IST) + timedelta(minutes=int(m.group(1)))
    return None


def effective_deadline(text, sent_at, now):
    """The parsed deadline; for a fresh task whose deadline can't be read, assume DEFAULT_WINDOW minutes."""
    d = parse_deadline(text, sent_at)
    if d is None and now - sent_at < timedelta(minutes=FRESH_MINUTES):
        d = sent_at.astimezone(IST) + timedelta(minutes=DEFAULT_WINDOW)
    return d


# ---------- state ----------

def load_state():
    try:
        return json.load(open(STATE, encoding="utf-8"))
    except Exception:
        return {"answered": {}}


def save_state(st):
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
        f.write("\n")
    if not COMMIT_STATE:
        return
    def git(*a):
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True)
    git("add", "state.json")
    if git("diff", "--cached", "--quiet", "--", "state.json").returncode != 0:
        git("commit", "-qm", "Update task state", "--", "state.json")
        git("pull", "-q", "--rebase", "--autostash", "origin", "main")
        if git("push", "-q", "origin", "HEAD").returncode != 0:
            log("state push failed (will retry on the next change)")


# ---------- the agent ----------

def agent_env(links, deadline_ts, reply_file, task_dir):
    """agent.py needs AIPIPE_TOKEN but never the Telegram login."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("TG_") and k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    for i, (_, url) in enumerate(links, 1):
        env[f"TASK_LINK_{i}"] = url
    env.update(AGENT_DEADLINE=str(deadline_ts), REPLY_FILE=reply_file, TASK_DIR=task_dir)
    return env


async def run_agent(key, task_text, links, deadline):
    """Run agent.py for one task. Returns (reply or None, tail of the agent's log)."""
    safe = re.sub(r"[^\w.-]", "_", key)
    task_dir = os.path.join(WORK, safe)
    os.makedirs(task_dir, exist_ok=True)
    reply_file = os.path.join(task_dir, "reply.txt")
    if os.path.exists(reply_file):
        os.remove(reply_file)
    rel_reply, rel_dir = os.path.relpath(reply_file, ROOT), os.path.relpath(task_dir, ROOT)
    finish_by = deadline.timestamp() - SAFETY_SECONDS
    budget = int(min(AGENT_TIMEOUT, finish_by - time.time()))
    if budget < 45:
        return None, "not enough time left before the deadline"

    link_lines = [f"- button \"{label}\": URL in env var TASK_LINK_{i}" for i, (label, _) in enumerate(links, 1)]
    prompt = (open(os.path.join(ROOT, "task_prompt.md"), encoding="utf-8").read()
              .replace("{REPLY_FILE}", rel_reply).replace("{TASK_DIR}", rel_dir)
              + "\n\n## The task message from the bot (verbatim)\n```\n" + task_text + "\n```\n"
              + ("\n## Buttons on the message\n" + "\n".join(link_lines) + "\n" if link_lines else "")
              + f"\nCurrent time: {datetime.now(IST):%d %b %H:%M} IST. Deadline: {deadline:%d %b %H:%M} IST. "
              + f"You have about {budget // 60} minutes; the reply file must be written before then.")
    pfile = os.path.join(task_dir, "prompt.md")
    open(pfile, "w", encoding="utf-8").write(prompt)
    logfile = os.path.join(task_dir, "agent.log")

    t = time.time()
    with open(logfile, "w", encoding="utf-8") as lf:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, os.path.join(ROOT, "agent.py"), pfile, cwd=ROOT,
            env=agent_env(links, finish_by, rel_reply, rel_dir), stdout=lf, stderr=subprocess.STDOUT)
        try:
            await asyncio.wait_for(proc.wait(), timeout=budget + 10)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            lf.write("\n[killed: time limit]\n")
    tail = open(logfile, encoding="utf-8", errors="replace").read()[-3000:]
    log(f"task {key}: agent took {time.time() - t:.0f}s")
    if VERBOSE:
        print(tail, flush=True)
    if not os.path.exists(reply_file):
        return None, tail
    reply = open(reply_file, encoding="utf-8").read().strip()
    return (reply or None), tail


# ---------- Telegram ----------

async def button_links(client, bot, msg):
    """Return [(label, url)] for URL / web-app buttons; web-app URLs are signed for this user."""
    from telethon import functions
    out = []
    for row in getattr(getattr(msg, "reply_markup", None), "rows", []) or []:
        for b in row.buttons:
            label = getattr(b, "text", "")
            kind = getattr(b, "type", b)  # newer layers: KeyboardButton(text, type=...); older: the button itself
            url = getattr(kind, "url", None) or getattr(b, "url", None)
            if not url:
                continue
            if "WebView" in type(kind).__name__ or "WebView" in type(b).__name__:
                try:
                    res = await client(functions.messages.RequestWebViewRequest(
                        peer=bot, bot=bot, platform="android", url=url))
                    url = res.url
                except Exception as e:
                    log("web view request failed:", type(e).__name__)
            out.append((label, url))
    return out


class Runner:
    def __init__(self, client, bot, bot_id=None, me_id=None):
        self.client, self.bot = client, bot
        self.bot_id, self.me_id = bot_id, me_id
        self.state = load_state()
        self.busy = set()
        self.jobs = set()
        self.sem = asyncio.Semaphore(MAX_PARALLEL)
        self.scan_lock = asyncio.Lock()
        self.accepting = True
        self.group = None          # the P2 group entity, False if it could not be found
        self.run_end = time.time() + RUN_MINUTES * 60

    async def notify(self, text):
        """Alert the student: via the notifier bot if configured (the phone rings), else Saved Messages."""
        if not NOTIFY:
            return
        text = text[:4000]
        if NOTIFY_BOT_TOKEN and self.me_id:
            import requests
            try:
                r = await asyncio.to_thread(requests.post, f"https://api.telegram.org/bot{NOTIFY_BOT_TOKEN}/sendMessage",
                                            json={"chat_id": self.me_id, "text": text, "disable_web_page_preview": True},
                                            timeout=20)
                if r.status_code == 200:
                    return
                log(f"notifier bot failed: HTTP {r.status_code}; using Saved Messages")
            except Exception as e:
                log("notifier bot failed:", type(e).__name__)
        try:
            await self.client.send_message("me", text, parse_mode=None, link_preview=False)
        except Exception as e:
            log("notify failed:", type(e).__name__)

    async def start_notifier(self):
        """A bot can only message someone who has started it, so press /start once from this account."""
        if not NOTIFY_BOT_TOKEN:
            return
        import requests
        try:
            r = await asyncio.to_thread(requests.get, f"https://api.telegram.org/bot{NOTIFY_BOT_TOKEN}/getMe", timeout=20)
            name = r.json()["result"]["username"]
        except Exception as e:
            log("notifier bot token does not work:", type(e).__name__)
            return
        if self.state.get("notifier") != name:
            await self.client.send_message(name, "/start")
            self.state["notifier"] = name
            save_state(self.state)
            await asyncio.sleep(2)
            await self.notify("🔔 Alerts from your TDS agent will arrive here.")
            log("notifier bot started")

    async def find_group(self):
        """The P2 group: a small group that contains the course bot (or the one TG_GROUP names)."""
        if self.group is not None:
            return self.group or None
        found = []
        async for d in self.client.iter_dialogs(limit=400):
            if not d.is_group:
                continue
            if GROUP_HINT:
                ids = {str(d.id), str(getattr(d.entity, "id", ""))}
                if GROUP_HINT in ids or GROUP_HINT.lower() in (d.name or "").lower():
                    found.append(d)
                continue
            count = getattr(d.entity, "participants_count", None)
            if count and count > 30:
                continue
            try:
                members = await self.client.get_participants(d.entity, limit=60)
            except Exception:
                continue
            if any(p.id == self.bot_id for p in members):
                found.append(d)
        if len(found) > 1:
            p2 = [d for d in found if re.search(r"\bp\s*2\b|project\s*2", d.name or "", re.I)]
            found = p2 if len(p2) == 1 else found
        names = [d.name for d in found]
        self.group = found[0].entity if len(found) == 1 else False
        result = f"found:{names[0]}" if self.group else f"none:{'|'.join(names)}"
        log("P2 group:", "found" if self.group else f"not found ({len(found)} candidates)")
        if self.state.get("group") != result:
            self.state["group"] = result
            save_state(self.state)
            if self.group:
                await self.notify(f"👥 Relay tasks will use the group \"{names[0]}\". If that's wrong, set the "
                                  f"repository variable TG_GROUP to the right group's name.")
            else:
                await self.notify("⚠️ I couldn't tell which group is your P2 group "
                                  + (f"(candidates: {', '.join(names)}). " if names else "(no small group with the course bot). ")
                                  + "Set the repository variable TG_GROUP to its name so relay tasks can be automated.")
        return self.group or None

    async def scan(self, why):
        async with self.scan_lock:
            everything = [m async for m in self.client.iter_messages(self.bot, limit=LOOKBACK)]
            mine = [m for m in everything if m.out]
            tasks = [m for m in reversed(everything) if not m.out and is_task(m.message)]
            if why != "rescan":
                log(f"scan ({why}): {len(everything)} messages, {len(tasks)} look like tasks")
            for m in tasks:
                self.consider(m, mine)

    def consider(self, m, mine):
        if not self.accepting:
            return
        text = m.message or ""
        key = task_key(text, m.id)
        if key in self.busy:
            return
        rec = self.state["answered"].get(key) or {}
        if rec.get("sent") or rec.get("skipped") or rec.get("tries", 0) >= MAX_TRIES:
            return
        now = datetime.now(timezone.utc)
        if key.startswith("msg") and "Send /test_agent" not in text:
            # No task ID found. Results and reminders land here, but so would a task in a format we
            # don't know yet: if it carries a deadline that is still open, tell the student once.
            dl = parse_deadline(text, m.date)
            if dl and dl > now and not rec.get("notified"):
                self.state["answered"][key] = {"notified": True, "at": datetime.now(IST).isoformat(timespec="seconds")}
                save_state(self.state)
                log(f"message {m.id}: has an open deadline but no task ID I can read; told the student")
                asyncio.create_task(self.notify(
                    f"❓ The bot sent a message with a deadline ({dl:%d %b %H:%M} IST) that I could not recognise "
                    f"as a task, so I did NOT answer it. Please check it yourself:\n\n{text[:3000]}"))
            return
        dl = effective_deadline(text, m.date, now)
        if dl is None or dl.timestamp() - time.time() < SAFETY_SECONDS + 45:
            return
        # Never override the student: skip if anything was already sent for this task.
        answered = re.compile(rf"/answer(?:@\w+)?\s+{re.escape(key)}\b", re.I)
        if any(x.id > m.id and (getattr(x, "reply_to_msg_id", None) == m.id or answered.search(x.message or ""))
               for x in mine):
            self.state["answered"][key] = {"skipped": True, "why": "answered by the student",
                                           "at": datetime.now(IST).isoformat(timespec="seconds")}
            save_state(self.state)
            log(f"task {key}: already answered by you, skipping")
            return
        self.busy.add(key)
        info = relay_info(text)
        job = asyncio.create_task(self.relay(m, key, dl, info) if info else self.solve(m, key, dl))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def relay(self, m, key, dl, info):
        """Share our fragment in the P2 group, wait for the others, submit all of them in order."""
        try:
            rec = self.state["answered"].setdefault(key, {})
            group = await self.find_group()
            if not group:
                rec["skipped"] = True
                save_state(self.state)
                await self.notify(f"🔗 Relay task {key} (deadline {dl:%d %b %H:%M} IST), but I don't know your P2 group, "
                                  f"so do it yourself. Share in the group:\n{share_text(key, info)}\n\nTask:\n{(m.message or '')[:2500]}")
                return
            if not rec.get("posted"):
                log(f"relay {key}: fragment {info['number']} of {info['total']}, deadline {dl:%d %b %H:%M} IST")
                if DRY_RUN:
                    await self.notify(f"🧪 DRY RUN relay {key}: would post in the group:\n{share_text(key, info)}")
                else:
                    await self.client.send_message(group, f"/open@{BOT} {key}", parse_mode=None)
                    await asyncio.sleep(2)
                    await self.client.send_message(group, share_text(key, info), parse_mode=None)
                    await self.notify(f"🔗 Relay {key}: posted my fragment {info['number']} in the P2 group. "
                                      f"Waiting for the other {info['total'] - 1} (deadline {dl:%d %b %H:%M} IST).")
                rec["posted"] = True
                rec["at"] = datetime.now(IST).isoformat(timespec="seconds")
                save_state(self.state)
            since = m.date - timedelta(minutes=30)
            stop_at = min(dl.timestamp() - SAFETY_SECONDS, self.run_end)
            warned = False
            while time.time() < stop_at:
                texts = [x.message async for x in self.client.iter_messages(group, limit=200)
                         if x.message and x.date >= since]
                frags, conflicts = collect(texts, info)
                answer = None if conflicts else answer_text(info, frags)
                if answer:
                    if DRY_RUN:
                        await self.notify(f"🧪 DRY RUN relay {key}: would submit\n{answer}")
                        return
                    sent = await self.client.send_message(self.bot, answer, reply_to=m.id, parse_mode=None)
                    rec["sent"] = True
                    save_state(self.state)
                    log(f"relay {key}: submitted all {info['total']} fragments")
                    await asyncio.sleep(8)
                    resp = [x async for x in self.client.iter_messages(self.bot, limit=5, min_id=sent.id) if not x.out]
                    said = (resp[-1].message or "")[:800] if resp else "(no response yet)"
                    await self.notify(f"✅ Relay {key}: submitted\n{answer}\n\nBot said:\n{said}")
                    return
                left = dl.timestamp() - time.time()
                if not warned and left < 20 * 60:
                    warned = True
                    missing = [n for n in range(1, info["total"] + 1) if n not in frags or n in conflicts]
                    await self.notify(f"⏳ Relay {key}: {left / 60:.0f} min left, still missing fragment(s) "
                                      f"{', '.join(map(str, missing))}" + (" (teammates posted conflicting values)" if conflicts else "")
                                      + ". Nudge your group!")
                await asyncio.sleep(RELAY_POLL_SECONDS)
            if time.time() >= dl.timestamp() - SAFETY_SECONDS:
                rec["skipped"] = True
                save_state(self.state)
                log(f"relay {key}: deadline reached without all fragments")
                await self.notify(f"⌛ Relay {key}: the deadline arrived before all fragments were shared; nothing submitted.")
            # otherwise this run is ending: the next run picks the relay up again (rec["posted"] is kept)
        except Exception as e:
            log(f"relay {key}: error {type(e).__name__}")
            await self.notify(f"❌ Relay {key}: error {type(e).__name__}: {str(e)[:500]}")
        finally:
            self.busy.discard(key)

    async def solve(self, m, key, dl):
        try:
            async with self.sem:
                log(f"task {key} (msg {m.id}), deadline {dl:%d %b %H:%M} IST: solving")
                await self.notify(f"🤖 New task {key}, deadline {dl:%d %b %H:%M} IST. Working on it.")
                links = await button_links(self.client, self.bot, m)
                reply, tail = await run_agent(key, m.message or "", links, dl)
                rec = self.state["answered"].setdefault(key, {})
                rec["tries"] = rec.get("tries", 0) + 1
                rec["at"] = datetime.now(IST).isoformat(timespec="seconds")
                if not reply:
                    save_state(self.state)
                    log(f"task {key}: no reply produced (try {rec['tries']}/{MAX_TRIES})")
                    await self.notify(f"⚠️ Task {key}: the agent produced no reply (try {rec['tries']}/{MAX_TRIES}).\n\n"
                                      f"Task:\n{(m.message or '')[:1200]}\n\nAgent log tail:\n{tail[-2000:]}")
                    return
                if reply.upper().startswith("SKIP"):
                    rec["skipped"] = True
                    save_state(self.state)
                    log(f"task {key}: agent chose to skip")
                    await self.notify(f"⏭ Task {key}: skipped, answer it yourself if you want.\n{reply[:500]}\n\n"
                                      f"Task:\n{(m.message or '')[:2500]}")
                    return
                if time.time() > dl.timestamp():
                    save_state(self.state)
                    log(f"task {key}: deadline passed before sending")
                    await self.notify(f"⌛ Task {key}: finished after the deadline, not sent.\nReply would have been:\n{reply[:1500]}")
                    return
                if DRY_RUN:
                    save_state(self.state)
                    log(f"task {key}: DRY RUN, not sending ({len(reply)} chars)")
                    await self.notify(f"🧪 DRY RUN, task {key}. Would reply:\n{reply[:1500]}")
                    return
                sent = await self.client.send_message(self.bot, reply, reply_to=m.id, parse_mode=None)
                rec["sent"] = True
                save_state(self.state)
                log(f"task {key}: replied ({len(reply)} chars)")
                await asyncio.sleep(8)
                resp = [x async for x in self.client.iter_messages(self.bot, limit=5, min_id=sent.id) if not x.out]
                said = (resp[-1].message or "")[:800] if resp else "(no response yet)"
                await self.notify(f"✅ Task {key}: sent\n{reply[:1500]}\n\nBot said:\n{said}")
        except Exception as e:
            log(f"task {key}: error {type(e).__name__}")
            await self.notify(f"❌ Task {key}: error {type(e).__name__}: {str(e)[:500]}")
        finally:
            self.busy.discard(key)


async def main_telegram():
    from telethon import TelegramClient, events
    from telethon.sessions import StringSession

    client = TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["TG_API_ID"]),
                            os.environ["TG_API_HASH"])
    await client.connect()
    if not await client.is_user_authorized():
        os.makedirs(WORK, exist_ok=True)
        open(os.path.join(WORK, "stop"), "w").write("Telegram session not authorised")
        sys.exit("Telegram session is not authorised - run login.py again and update TG_SESSION")
    bot = await client.get_input_entity(BOT)
    bot_id = (await client.get_entity(bot)).id
    me = await client.get_me()
    runner = Runner(client, bot, bot_id, me.id)
    await runner.start_notifier()
    try:
        await runner.find_group()
    except Exception as e:
        log("group lookup failed:", type(e).__name__)

    @client.on(events.NewMessage(chats=bot_id, incoming=True))
    async def on_message(event):
        if is_task(event.raw_text):
            log(f"new task message {event.id}")
            await runner.scan("new message")

    if os.environ.get("TEST_AGENT") == "true":
        await client.send_message(bot, "/test_agent")
        log("sent /test_agent")
        await asyncio.sleep(5)
    await runner.scan("startup")
    log(f"listening for {RUN_MINUTES:.0f} minutes" + (" (dry run)" if DRY_RUN else ""))

    end = runner.run_end
    while time.time() < end:
        await asyncio.sleep(min(RESCAN_SECONDS, max(1, end - time.time())))
        if not client.is_connected():
            log("reconnecting")
            await client.connect()
        try:
            await runner.scan("rescan")
        except Exception as e:
            log("scan failed:", type(e).__name__)
    runner.accepting = False
    if runner.jobs:
        log(f"waiting for {len(runner.jobs)} task(s) to finish")
        await asyncio.gather(*runner.jobs, return_exceptions=True)
    await client.disconnect()
    log("run finished")


async def solve_local(path):
    """Practice mode: run the agent on a task saved in a text file, print the reply, send nothing."""
    text = open(path, encoding="utf-8").read()
    now = datetime.now(timezone.utc)
    dl = parse_deadline(text, now)
    if dl is None or dl < now:
        dl = now + timedelta(minutes=DEFAULT_WINDOW)
    key = task_key(text, "local")
    print(f"task {key}, deadline used {dl.astimezone(IST):%d %b %H:%M} IST")
    reply, tail = await run_agent(key, text, [], dl)
    print(tail)
    print("\n==== reply ====\n" + (reply or "(none)"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--solve", metavar="TASK_FILE", help="run the agent on a task text file, no Telegram")
    args = ap.parse_args()
    asyncio.run(solve_local(args.solve) if args.solve else main_telegram())
