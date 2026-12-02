N.S.P. CLOUD - deploy once, serve every planner
================================================

This folder is the ONE shared service. You (the owner) deploy it once.
Everyone else only creates a Telegram bot and pastes its token into N.S.P.

--------------------------------------------------------------------------
Deploy on Render (recommended, free tier is fine to start)
--------------------------------------------------------------------------
Option A - the service already exists (this is the current setup)
  The live service and its GitHub repo already exist, so you do not need to
  create anything. Pushing to the repo redeploys it. What you MUST do once:
    1. Render dashboard > New > Postgres > free plan, same region as the
       web service. Wait until it is available.
    2. Open the web service (study-planner-cloud-bot) > Environment >
       Add Environment Variable:
           DATABASE_URL = <the Postgres "External Connection String">
       (Use the Internal string if Render offers one and the web service is
        in the same region/account.)
    3. Save and let it redeploy. Open /health and check:
           "storage": "postgres"     -> good, workspaces survive restarts
           "storage": "sqlite"       -> data WILL be lost on the next restart
    4. Optional: add NSP_SECRET = a long random string. Keep it stable.

Option B - start from scratch (new account or new repo)
  1. Put this folder in its own GitHub repository (the folder is self-contained:
     main.py, requirements.txt, Procfile, render.yaml).
  2. In Render: New > Blueprint > pick that repository.
     Render reads render.yaml and creates:
       - the web service "nsp-cloud"
       - a PostgreSQL database "nsp-cloud-db"
  3. Wait for the first deploy to finish. Open
       https://<your-service>.onrender.com/health
     You should see:
       {"status": "ok", "version": "nsp-cloud-2.0", "workspaces": 0,
        "storage": "postgres"}
  4. Copy the service URL (for example https://nsp-cloud.onrender.com).

Optional environment variables (Render dashboard > Environment):
  NSP_SECRET     long random text. Encrypts bot tokens at rest. render.yaml
                 generates one for you. Keep it stable after the first deploy.
  MAX_TENANTS    how many planners may connect (default 250).
  PUBLIC_URL     only if Render's automatic URL is not the one users reach.
  BOT_TOKEN / CHAT_ID / SHARED_SECRET   legacy single-user mode; not needed.

--------------------------------------------------------------------------
Point the app at your service
--------------------------------------------------------------------------
Open brand.py and set:
    CLOUD_SERVICE_URL = "https://<your-service>.onrender.com"
Then rebuild NSP.exe / NSPSetup.exe (build_windows.bat). Every installed copy
now connects with zero server setup. Users never see Render.

Until you set it, users can still connect by filling cloud_url in config.json,
but the normal app has no field for it - set the constant.

--------------------------------------------------------------------------
What each user does (about one minute)
--------------------------------------------------------------------------
1. Telegram > @BotFather > /newbot > copy the token.
2. N.S.P. > Settings > 24/7 cloud > Connect 24/7 > paste token.
3. Open the new bot in Telegram and press Start.
The app registers the bot, claims the chat, sets the webhook, pushes the plan
and turns on 24/7 reminders. Their workspace is private: tenant id + API key,
and each bot has its own unguessable webhook path.

--------------------------------------------------------------------------
Free tier notes
--------------------------------------------------------------------------
- Render free web services sleep after ~15 minutes idle. The first Telegram
  message after sleep can take ~30-50 seconds. The repository includes
  .github/workflows/keepalive.yml, which pings /health every 10 minutes so the
  service stays awake. If GitHub disables scheduled workflows after a long
  period without repo activity, open the Actions tab and enable it again.
- The free PostgreSQL database is fine for a small group. For long-term use,
  move to the cheapest paid database so it does not expire.
- Data is per workspace. A redeploy does not erase it when PostgreSQL is used.
  If you deliberately run without DATABASE_URL, data lives in nsp_cloud.db and
  is lost on hosts with an ephemeral filesystem.

Webhook self-repair
--------------------------------------------------------------------------
Each authenticated sync/status call re-checks the bot's Telegram webhook at
most every 10 minutes and silently repairs it. This is what keeps the bot
answering with the laptop off even if the webhook was cleared. Pressing
"Check now" in the app also triggers it. /api/status returns webhook_ok, so a
refused webhook is reported instead of pretending the setup succeeded.

--------------------------------------------------------------------------
Endpoints (for reference / debugging)
--------------------------------------------------------------------------
GET  /health                     service status + workspace count
GET  /                           small branded status page
POST /api/register               {bot_token} -> tenant_id + api_key
POST /api/claim                  header X-Tenant + X-Api-Key -> find chat, set webhook
POST /api/status                 workspace status
POST /api/sync                   push courses/agenda/stats/settings
POST /api/ack                    acknowledge applied phone actions
POST /api/guardian_status        live study state
POST /api/unregister             delete this workspace and its data
POST /tg/<tenant>/<secret>       Telegram webhook (set automatically)

Old app versions (before the multi-tenant release) keep working:
  /sync, /ack, /guardian_status  authenticate with X-Shared-Secret and map to
                                 the legacy single-user workspace
  /telegram/<secret>             the old webhook path
  /set_webhook, /delete_webhook  compatibility helpers
On first start the service imports the old study_data.json (DATA_FILE) into
that legacy workspace, so an existing deployment keeps its plan.

Copyright (c) 2026 Nathan. All rights reserved.
