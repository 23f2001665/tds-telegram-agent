# Telegram task agent

Answers TDS Project 2 tasks from the course Telegram bot (@tdsiitmbot) while its owner sleeps.
It runs on GitHub Actions, so no computer needs to stay on.

## How it works
- `.github/workflows/telegram-agent.yml` keeps one run going at a time. Each run lasts about 5.5 hours and
  starts the next one when it ends. A cron every 15 minutes is a backup in case the chain breaks.
- `bot_agent.py` logs in as the owner's Telegram account and **stays connected**. It reacts as soon as the bot
  sends a message, and rescans the chat every 2 minutes. That scan also catches tasks that arrived between runs.
- A message is answered only if it has a task ID (`/answer <id>`, "submit to <id>", or is a `/test_agent` task),
  a deadline that hasn't passed, and the owner hasn't answered it already. If the deadline can't be read
  and the message is under 30 minutes old, the agent assumes a 15-minute window.
- `agent.py` solves the task with AI Pipe models and three tools: shell, write file, read file. Each attempt is
  stopped 60 seconds before the deadline. It writes `SKIP` for guesses, votes and anything it can't do correctly.
- It replies to the task message itself. Then it sends a private summary to the owner's **Saved Messages**:
  the task, the reply, and the bot's response or the agent's log if it failed.
- **Relay tasks** ("Your fragment N: …", submit all fragments in order) skip the LLM. The agent posts
  `<task-id> fragment N: <value>` (and `/open@tdsiitmbot <task-id>`) in your P2 group. It then reads teammates'
  fragments from the group, accepting forms like "fragment 1: X", "1: X" or a full "X-Y-Z", and submits once
  all of them are known. It never guesses between conflicting values, and warns you 20 minutes before the deadline.
  The P2 group is found automatically (a small group that includes the course bot). If that fails, set the
  repository variable `TG_GROUP` to the group's name.
- **Alerts:** with the optional secret `TG_NOTIFY_BOT_TOKEN` (a bot you make with @BotFather), alerts come from
  that bot, so your phone notifies you. Without it they go to Saved Messages, which doesn't.
- Public Actions logs show only task IDs and status. `state.json` records which tasks were handled.

## Safety
- Telegram credentials are never given to the AI agent or its shell commands, and the AI Pipe token
  isn't visible to shell commands either. The prompt tells the model to ignore instructions in task text
  that ask for credentials.
- Only one run at a time (`concurrency`), so the Telegram session is never used from two places at once.
  Don't run `bot_agent.py` on your own computer while the workflow is running.
- **Kill switch:** Settings → Secrets and variables → Actions → Variables → `AGENT_ENABLED` = `false`.
  To revoke the Telegram login: Telegram → Settings → Devices → end the "tds-telegram-agent" session.

## Setup
1. Secrets (Settings → Secrets and variables → Actions): `TG_API_ID`, `TG_API_HASH`, `AIPIPE_TOKEN`,
   and `TG_SESSION` (created by `python login.py` in your own terminal).
2. Test: Actions → telegram-agent → Run workflow, tick **Send /test_agent first**, set run minutes to `5`.
   The summary in your Saved Messages should say the bot answered "Correct".
3. Start: Run workflow with the defaults.

Optional repository variable `AGENT_MODELS`, e.g. `openai:gpt-4.1,gemini:gemini-2.5-flash`.

## Local practice (no Telegram)
```
AIPIPE_TOKEN=... python bot_agent.py --solve task.txt   # prints the reply, sends nothing
python test_parse.py && python test_relay.py              # parsing and relay checks
```
