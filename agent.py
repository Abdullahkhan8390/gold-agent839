#!/usr/bin/env python3
import os, requests, datetime

def send_tg(text):
    token = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TG_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("TG_CHAT")
    if not token or not chat:
        print("No Telegram creds")
        return
    requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                  data={"chat_id": chat, "text": text}, timeout=15)

if __name__ == "__main__":
    now = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    send_tg(f"✅ Gold Agent test — {now}\nBot is working! Secrets loaded correctly.")
    print("Test sent")
