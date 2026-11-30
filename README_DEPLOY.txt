CLOUD BOT - deploy so Telegram answers even when your laptop is off
=================================================================

No pip install needed - pure Python standard library.

1. Create a free account on https://render.com (or Fly.io / any host).
2. Create a new Web Service from the cloud_bot folder.
   Build command: (none needed)
   Start command:  python main.py
3. Add environment variables in the host dashboard:
     BOT_TOKEN     = your Telegram bot token
     CHAT_ID       = your Telegram chat id
     SHARED_SECRET = a long random password (same one you will paste in the planner)
     WEBHOOK_URL   = https://<your-service>.onrender.com
   Optional:
     DATA_FILE     = /data/study.json  (mount a persistent disk at /data so data survives redeploys)
     PORT          = (Render sets this automatically)
4. Deploy. Then open https://<your-service>.onrender.com/set_webhook in a browser.
   You should see {"ok": true, ...}.
5. In the Study Planner (tab 6), tick "Enable cloud sync", paste the URL and the same
   Shared secret, press Save, then "Sync now".
6. Test: send "help" to your bot on Telegram. It should answer even with the laptop off.

Notes:
- Mutating commands sent while the laptop is off are queued on the cloud and applied
  to your plan when the laptop next syncs (within ~5 minutes, or press Sync now).
- For persistent data across redeploys, mount a disk and set DATA_FILE. On Render free
  tier without a disk, data resets on redeploy but syncs back from the laptop.