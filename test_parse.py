"""Checks the task parsing against real bot message formats. Run: python test_parse.py"""
from datetime import datetime, timedelta, timezone

from bot_agent import IST, effective_deadline, is_task, parse_deadline, task_key

AWAKE = """Agent, are you awake? (0 marks)

Your human should be asleep. Create a temporary Git repository. Write awake.txt containing exactly the following line (no trailing newline):

The penguins have taken over. B9590327063C

Commit it. Reply with the 40-character Git blob hash and, optionally, a two-line poem. Deadline: 13 Dec, 05:56 am IST
/answer awake-995b75d7df HASH

Reply to this message to submit to awake-995b75d7df. [bKB_xmg1y4nYTgW64qOBzA]"""
TEST = "Write this exact line to a file without a newline. Run git hash-object. Send /test_agent HASH within 10 minutes."

sent = datetime(2026, 12, 13, 2, 56, tzinfo=IST)


def check(got, want, label):
    assert got == want, f"{label}: got {got!r}, want {want!r}"
    print("ok ", label)


check(is_task(AWAKE), True, "awake is a task")
check(task_key(AWAKE, 1), "awake-995b75d7df", "awake key")
check(task_key("Reply to this message to submit to xy-12.", 7), "xy-12", "submit-to key, full stop stripped")
check(parse_deadline(AWAKE, sent), datetime(2026, 12, 13, 5, 56, tzinfo=IST), "awake deadline")
check(task_key(TEST, 42), "msg42", "test_agent key")
check(parse_deadline(TEST, sent), sent + timedelta(minutes=10), "within 10 minutes")
for text, want in [
    ("Deadline: 13 Dec, 12:10 am IST", datetime(2026, 12, 13, 0, 10, tzinfo=IST)),
    ("Deadline: 13 Dec, 12:10 pm IST", datetime(2026, 12, 13, 12, 10, tzinfo=IST)),
    ("Deadline: 13 Dec, 17:30 IST", datetime(2026, 12, 13, 17, 30, tzinfo=IST)),
    ("Deadline: 13 December 2026, 05:56 am IST", datetime(2026, 12, 13, 5, 56, tzinfo=IST)),
    ("Deadline: 5 Jan, 9:00 pm IST", datetime(2027, 1, 5, 21, 0, tzinfo=IST)),
    ("Deadline: 13 Dec, 05:56 a.m. IST", datetime(2026, 12, 13, 5, 56, tzinfo=IST)),
]:
    check(parse_deadline(text, sent), want, text)
odd = "Do X. /answer odd-1 VALUE. Deadline: tonight"
now = datetime.now(timezone.utc)
check(effective_deadline(odd, now - timedelta(minutes=2), now), (now - timedelta(minutes=2)).astimezone(IST) + timedelta(minutes=15),
      "unreadable deadline on a fresh task -> 15 min window")
check(effective_deadline(odd, now - timedelta(hours=2), now), None, "unreadable deadline on an old task -> ignored")
check(is_task("Your score: 3/5"), False, "result is not a task")
RELAY = """Each of the three members must open this question in a private chat with me, share their own numbered fragment with their P2 group, then each submit all three fragments in numerical order here. Format: 1st-2nd-3rd. All three must answer correctly in the same trio before the deadline. You can earn at most 1 mark in total for Agent Relay. Deadline: 17 Dec, 06:00 am IST.

Your fragment 2: 6FB8D71258E6
Share it with your group, not your sign-in details.

In your P2 group: /open@tdsiitmbot relay-d7d8c9650f
/answer@tdsiitmbot relay-d7d8c9650f FRAGMENTS"""
check(is_task(RELAY), True, "relay is a task")
check(task_key(RELAY, 9), "relay-d7d8c9650f", "relay key from /answer@tdsiitmbot")
check(parse_deadline(RELAY, sent), datetime(2026, 12, 17, 6, 0, tzinfo=IST), "relay deadline")
print("all parsing checks passed")
