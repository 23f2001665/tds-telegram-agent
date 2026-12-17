"""Relay task checks: parsing, and the whole flow against a fake Telegram client. Run: python test_relay.py"""
import asyncio
import os
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from relay import answer_text, collect, relay_info, share_text

RELAY = """Each of the three members must open this question in a private chat with me, share their own numbered fragment with their P2 group, then each submit all three fragments in numerical order here. Format: 1st-2nd-3rd. All three must answer correctly in the same trio before the deadline. You can earn at most 1 mark in total for Agent Relay. Deadline: 17 Dec, 06:00 am IST.

Your fragment 2: 6FB8D71258E6
Share it with your group, not your sign-in details.

Group answers:
Grey: No answer yet
In your P2 group: /open@tdsiitmbot relay-d7d8c9650f
/answer@tdsiitmbot relay-d7d8c9650f FRAGMENTS
GA6: open https://exam.sanand.workers.dev/tds-2026-09-ga6 for the chart challenge."""


def check(got, want, label):
    assert got == want, f"{label}: got {got!r}, want {want!r}"
    print("ok ", label)


info = relay_info(RELAY)
check(info, {"number": 2, "fragment": "6FB8D71258E6", "total": 3, "template": "/answer@tdsiitmbot relay-d7d8c9650f"}, "relay_info")
check(relay_info("Deadline: 17 Dec, 06:00 am IST /answer awake-1 HASH"), None, "not a relay")
check(share_text("relay-d7d8c9650f", info), "relay-d7d8c9650f fragment 2: 6FB8D71258E6", "share text")

cases = [
    (["Your fragment 1: AAAAAAAAAAA1", "my fragment 3 is cccccccccc33"], {1: "AAAAAAAAAAA1", 2: "6FB8D71258E6", 3: "CCCCCCCCCC33"}, "labelled, mixed case"),
    (["1: AAAAAAAAAAA1\n3 - BBBBBBBBBBB3"], {1: "AAAAAAAAAAA1", 2: "6FB8D71258E6", 3: "BBBBBBBBBBB3"}, "short form"),
    (["AAAAAAAAAAA1-6FB8D71258E6-BBBBBBBBBBB3"], {1: "AAAAAAAAAAA1", 2: "6FB8D71258E6", 3: "BBBBBBBBBBB3"}, "joined answer"),
    (["hello", "relay-d7d8c9650f at 05:30", "fragment 1: AAAAAAAAAAA1"], {1: "AAAAAAAAAAA1", 2: "6FB8D71258E6"}, "one missing"),
]
for texts, want, label in cases:
    frags, conflicts = collect(texts, info)
    check((frags, conflicts), (want, set()), label)
frags, conflicts = collect(["fragment 1: AAAAAAAAAAA1", "fragment 1: XXXXXXXXXXX1"], info)
check(conflicts, {1}, "conflicting values are not guessed")
check(answer_text(info, {1: "A", 2: "B"}), None, "no partial answer")
check(answer_text(info, {1: "A", 2: "B", 3: "C"}), "/answer@tdsiitmbot relay-d7d8c9650f A-B-C", "answer text")

# ---- whole flow with a fake client ----
os.environ.update(RUN_MINUTES="1", NOTIFY="true")
import bot_agent  # noqa: E402

bot_agent.STATE = os.path.join(tempfile.mkdtemp(), "state.json")
bot_agent.RELAY_POLL_SECONDS = 0.05


class FakeClient:
    def __init__(self):
        self.sent = []          # (peer, text, reply_to)
        self.group_msgs = []

    async def send_message(self, peer, text, reply_to=None, **kw):
        self.sent.append((peer, text, reply_to))
        if peer == "GROUP":
            self.group_msgs.insert(0, SimpleNamespace(message=text, date=datetime.now(timezone.utc)))
            # teammates answer once they see our fragment
            for t in ("Your fragment 1: AAAAAAAAAAA1", "3: BBBBBBBBBBB3"):
                self.group_msgs.insert(0, SimpleNamespace(message=t, date=datetime.now(timezone.utc)))
        return SimpleNamespace(id=999)

    async def _iter(self, items):
        for x in items:
            yield x

    def iter_messages(self, peer, limit=None, min_id=None):
        if peer == "GROUP":
            return self._iter(list(self.group_msgs))
        return self._iter([SimpleNamespace(message="Correct!", out=False)])


async def flow():
    c = FakeClient()
    r = bot_agent.Runner(c, "BOT", bot_id=1, me_id=2)
    r.group = "GROUP"
    now = datetime.now(timezone.utc)
    m = SimpleNamespace(id=500, message=RELAY, date=now, out=False)
    dl = now + timedelta(minutes=30)
    r.busy.add("relay-d7d8c9650f")
    await r.relay(m, "relay-d7d8c9650f", dl.astimezone(bot_agent.IST), info)
    return c, r


c, r = asyncio.run(flow())
group_posts = [t for p, t, _ in c.sent if p == "GROUP"]
check(group_posts, ["/open@tdsiitmbot relay-d7d8c9650f", "relay-d7d8c9650f fragment 2: 6FB8D71258E6"], "posts /open and the fragment in the group")
check([(t, rt) for p, t, rt in c.sent if p == "BOT"],
      [("/answer@tdsiitmbot relay-d7d8c9650f AAAAAAAAAAA1-6FB8D71258E6-BBBBBBBBBBB3", 500)], "submits all fragments as a reply")
check(r.state["answered"]["relay-d7d8c9650f"].get("sent"), True, "state records it")
check(any("✅ Relay" in t for p, t, _ in c.sent if p == "me"), True, "student notified")
print("all relay checks passed")
