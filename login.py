"""One-time Telegram login. Run this yourself, in your own terminal (it asks for a login code):

    pip install telethon        (or: uv run --with telethon python login.py)
    python login.py

It asks for api_id and api_hash (from https://my.telegram.org -> API development tools) unless
TG_API_ID / TG_API_HASH are set, then your phone number, the code Telegram sends you, and your
2FA password if you have one.

If the GitHub CLI (gh) is logged in, the session string goes straight into the repo secret TG_SESSION
and is never shown. Otherwise it is printed once for you to paste into that secret yourself.
The session is a full login to your Telegram: revoke it any time in Telegram -> Settings -> Devices.
"""
import os
import shutil
import subprocess

from telethon.sync import TelegramClient
from telethon.sessions import StringSession

REPO = os.environ.get("AGENT_REPO", "23f2001665/tds-telegram-agent")

api_id = int(os.environ.get("TG_API_ID") or input("api_id: ").strip())
api_hash = os.environ.get("TG_API_HASH") or input("api_hash: ").strip()

with TelegramClient(StringSession(), api_id, api_hash, device_model="tds-telegram-agent") as client:
    me = client.get_me()
    session = client.session.save()

print(f"\nLogged in as {me.first_name}.")
if shutil.which("gh"):
    r = subprocess.run(["gh", "secret", "set", "TG_SESSION", "--repo", REPO], input=session, text=True)
    if r.returncode == 0:
        print(f"Saved the session as the GitHub secret TG_SESSION in {REPO}. Nothing to copy.")
        raise SystemExit
    print("gh could not save the secret; showing the session string instead.")
print("\nYour session string (copy everything on the next line into the GitHub secret TG_SESSION):\n")
print(session)
print("\nDo not share it.")
