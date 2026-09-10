# Telegram Android Device Bot — one-device test mode

This service boots one headless Android emulator, installs an APK, optionally
launches it, captures a screenshot, and shuts the emulator down again.

It supports both:

- `/startdvc`
- a plain `StartUp` message

The bot is intentionally single-device. A second request is rejected while
the first one is running.

## What was improved

- Detects the actual ADB state (`device`, `offline`, or missing) instead of
  treating any serial-number match as a healthy device.
- Stops waiting early if the emulator process exits.
- Adds timeouts to ADB install, launch, screenshot, and stop operations.
- Records the emulator PID and terminates only this AVD instead of using a
  broad `pkill` pattern.
- Cleans up the emulator after pipeline exceptions as well as normal failures.
- Sends a boot heartbeat to Telegram approximately every minute.
- Adds `/dev/shm` capacity in Docker Compose.
- Makes the AVD RAM, heap, image, GPU, acceleration, snapshot, and timeout
  settings configurable.
- Adds an optional Telegram user allowlist.
- Makes APK downloads retryable and verifies that the resulting file is not
  empty.
- Makes failed Android SDK package downloads fail the Docker build instead of
  silently continuing with a partial image.

## Important hardware limitation

If the VPS does not expose `/dev/kvm`, the emulator runs in software
emulation. The bot automatically chooses:

- hardware acceleration when `/dev/kvm` exists
- software acceleration otherwise

The first boot of a Play Store image can take a long time without KVM because
Android optimizes the bundled Google applications. The `boot_ready` snapshot is
saved only after the first successful boot. Later runs should resume much
faster.

Check the VPS from inside the container or host:

```bash
ls -l /dev/kvm
emulator -accel-check
docker stats
free -h
df -h
```

If the application does not need the Play Store itself, use the lighter
`google_apis` image instead of `google_apis_playstore`. The Docker image must
be rebuilt with the same image selected in the Dockerfile build argument, and
the `SYSTEM_IMAGE` environment variable must match it.

## Configuration

Copy `.env.example` to `.env` for local Compose use. In Coolify, add the same
values as service environment variables.

Required:

```text
TELEGRAM_BOT_TOKEN=...
APK_DOWNLOAD_URL=https://github.com/<owner>/<repo>/releases/download/<tag>/<file>.apk
```

Useful settings:

```text
AVD_NAME=TestDevice
EMULATOR_SERIAL=emulator-5554
SYSTEM_IMAGE=system-images;android-34;google_apis_playstore;x86_64
AVD_DEVICE=pixel_3a
AVD_RAM_MB=4096
VM_HEAP_MB=512
EMULATOR_ACCEL=auto
EMULATOR_GPU=swiftshader_indirect
USE_SNAPSHOT=true
BOOT_TIMEOUT_SECONDS=1800
ADB_TIMEOUT_SECONDS=120
```

For a private GitHub Release asset, set `GITHUB_TOKEN` and use the GitHub API
asset URL as described in `.env.example`. Do not commit the token.

Restrict the bot before exposing it beyond private testing:

```text
ALLOWED_TELEGRAM_USER_IDS=123456789,987654321
```

When that setting is empty, every Telegram user who finds the bot can run,
stop, or reset the device.

## Deploying with Docker Compose

```bash
cp .env.example .env
# edit .env
docker compose build
docker compose up -d
docker compose logs -f device-bot
```

No inbound port is required because the bot uses Telegram long polling.

The two named volumes persist the AVD and APK:

- `android-data` → `/root/.android`
- `apk-data` → `/data`

Do not delete `android-data` unless a complete cold rebuild is intended.

## Commands

- `/start` — display available commands.
- `/startdvc` or `StartUp` — run the full pipeline.
- `/dvcstatus` — show run state, ADB state, emulator PID, log tail, disk, RAM,
  and whether KVM is visible.
- `/stopdvc` — request cancellation and stop the emulator.
- `/resetavd` — delete the AVD. Restart the service afterward so
  `entrypoint.sh` recreates it.

If boot fails, run `/dvcstatus` while it is waiting. The response includes the
last emulator log lines and the ADB state. The service also writes the complete
emulator log to `/tmp/emulator.log` inside the container.

## Pipeline steps

The default sequence is:

1. Start device.
2. Wait for verified boot completion.
3. Save or reuse the `boot_ready` snapshot.
4. Install the APK.
5. Launch the configured activity, if `APP_PACKAGE` and `APP_ACTIVITY` are set.
6. Let the app settle for 15 seconds.
7. Capture and send a screenshot.
8. Stop and clean up the emulator.

To add a new operation, create another async step in `pipeline.py` and append
it to `PIPELINE`.

## Current scope and limits

This is reliable one-device test mode, not a multi-user service. State is
in-memory and is lost when the bot restarts. The AVD is shared by every
request, so it must not be used for concurrent users or for tests that require
private persistent data.

For multiple users, keep this bot as a coordinator and add a queue plus
isolated workers. Each worker should own one emulator and one AVD. Scale those
workers across KVM-enabled machines rather than putting many software
emulators on this VPS.