# Telegram Device Bot — Single Device Test Setup (Coolify / Contabo)

Send **"StartUp"** in Telegram → bot boots an Android emulator on your VPS and
installs your APK, reporting progress step by step. Built as a **pipeline**
(see `pipeline.py`) so you can add more steps later (configure app, run a
script, take screenshots, etc.) without restructuring anything.

## ⚠️ No KVM on this VPS

Your Contabo VPS doesn't have nested virtualization, so the emulator runs in
**full software emulation**. Expect:
- Boot time: **5–10+ minutes** per cold start (default timeout is set to 600s —
  raise `BOOT_TIMEOUT_SECONDS` if it's still timing out)
- Noticeably slower APK install and app launch than a normal emulator
- Heavier CPU usage while running — give the container as much CPU as you
  reasonably can in Coolify's resource settings

This is fine for functional testing but won't feel snappy. If this becomes a
blocker later, revisiting a cloud device API (BrowserStack, Genymotion Cloud)
removes the speed problem entirely since those run on real accelerated hardware.

## 1. Repo layout

```
telegram_device_bot/
├── bot.py              # Telegram handlers, walks the pipeline
├── pipeline.py          # The actual step-by-step device logic (extend here)
├── Dockerfile
├── entrypoint.sh        # Creates the AVD on first boot, then starts bot.py
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

## 2. Get a bot token

Message **@BotFather** on Telegram → `/newbot` → copy the token.

## 3. Publish your APK as a GitHub Release asset

Committing a large APK into git bloats the repo and slows every clone/deploy,
so the container instead downloads it at startup from a GitHub Release.

1. On GitHub: **Releases → Draft a new release**, tag it (e.g. `v1.0.0`),
   attach your `.apk` file, publish.
2. Get the asset's direct download URL:
   - **Public repo**: right-click the asset link on the release page → copy
     link. It'll look like:
     `https://github.com/<owner>/<repo>/releases/download/v1.0.0/app.apk`
   - **Private repo**: you need the GitHub API asset endpoint plus a token
     (see below), since the plain download link requires browser auth.
3. Set `APK_DOWNLOAD_URL` (and `GITHUB_TOKEN` if private) in your Coolify
   environment variables — see `.env.example`.

The container re-downloads this URL every time it starts, so publishing a
new release and redeploying the Coolify service is all it takes to update
the app being installed — no repo changes needed.

### Private repos

Generate a GitHub token (classic, `repo` scope, or a fine-grained token with
read access to that repo). Use the **API asset URL** instead of the plain
download link, since private release assets require an `Authorization`
header to fetch:

```
APK_DOWNLOAD_URL=https://api.github.com/repos/<owner>/<repo>/releases/assets/<asset_id>
GITHUB_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxx
```

You can find the numeric `asset_id` by calling
`https://api.github.com/repos/<owner>/<repo>/releases` and looking at the
`assets[].id` field for your file.

## 4. Deploy on Coolify

1. Push this folder to a git repo Coolify can access.
2. In Coolify: **New Resource → Docker Compose** (or Dockerfile-based app),
   point it at this repo.
3. Set environment variables under the service's **Environment Variables**
   tab (copy from `.env.example` — don't commit a real `.env` with your bot
   token to git).
4. **Resources**: bump CPU/RAM limits for this service — the default small
   Coolify allocation will make an already-slow emulator much worse, or get
   OOM-killed outright. Aim for at least 2-4 GB RAM / 2 vCPUs dedicated to it.
5. Deploy. First boot will take longest since it also creates the AVD.
6. Check the container logs in Coolify — `entrypoint.sh` and `bot.py` log
   each step, which is the fastest way to see where it's stuck if boot hangs.

No inbound port needs to be exposed — the bot reaches Telegram via outbound
long-polling.

## 5. Test it

Message your bot **/startdvc**. You should see step-by-step updates:
```
Starting pipeline (8 steps)...
✅ Start device: Emulator cold-booting (first time only)...
✅ Wait for boot: Device finished booting after 3842s.
✅ Save boot snapshot: Snapshot 'boot_ready' saved. Future runs will resume from this instantly.
✅ Install app: APK installed successfully.
✅ Launch app: App launched.
✅ Settle: App should be settled now.
✅ Screenshot: Screenshot captured.
[photo]
✅ Stop device: Stop command sent to device.
🎉 All steps complete.
```

### Why the first boot is so slow (and why later ones aren't)

The Playstore system image ships with many pre-installed Google apps (Play
Store, Play Services, Gmail, YouTube, etc.), and Android optimizes
(dexopts) all of them on the very first cold boot. Without KVM hardware
acceleration, that alone can take well over an hour - this is expected,
not a bug.

To avoid paying that cost on every single `/startdvc`, the bot saves an
emulator snapshot (`boot_ready`) the moment the first boot completes. Every
run after that resumes from the snapshot instead of cold-booting, which
should take well under a minute. If you ever need a truly fresh cold boot
again (e.g. after changing AVD config), use `/resetavd` - it wipes the
snapshot along with everything else.

Given how long the very first boot can take, set `BOOT_TIMEOUT_SECONDS`
generously (e.g. `5400`) for that first run, then you can lower it back
down once the snapshot exists and subsequent boots are fast.

Commands:
- **/start** - what the bot does
- **/startdvc** - runs the full pipeline
- **/dvcstatus** - uptime, run state, adb device state, disk/RAM usage.
  Works even while a pipeline is running, since all the blocking `adb`/
  emulator calls run in a background thread rather than on the bot's main
  event loop.

## 6. Extending the pipeline later

Every step in `pipeline.py` follows the same shape:

```python
async def step_my_new_thing(ctx: PipelineContext) -> StepResult:
    # ctx.serial, ctx.avd_name, ctx.apk_path, etc. are available
    ...
    return StepResult(success=True, message="Did the thing.")
```

Add it to the `PIPELINE` list at the bottom of `pipeline.py` and it
automatically runs in order, with progress reported to the user - no changes
needed in `bot.py`. This is the extension point for whatever "StartUp" should
grow into next.

## Known limitations of this test setup

- **Single device, single user**: `run_in_progress` is a simple in-memory
  guard against overlapping runs. Not safe for concurrent users — that's
  fine for now, but the pool-based design from earlier in this conversation
  is what to bring back when you're ready to scale past one user.
- **No auth**: anyone who messages the bot can trigger it.
- **State lost on restart**: if the bot process restarts mid-pipeline, that
  run is simply gone (no resume). Fine for testing; worth addressing before
  production.
