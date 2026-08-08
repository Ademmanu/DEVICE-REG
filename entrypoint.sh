#!/usr/bin/env bash
set -e

AVD_NAME="${AVD_NAME:-TestDevice}"
SYSTEM_IMAGE="system-images;android-34;google_apis_playstore;x86_64"

# The emulator's virtual modem tries to resolve ::1 (IPv6 loopback) on
# startup. Minimal container images often lack this entry in /etc/hosts,
# which crashes the emulator immediately with:
#   "Unable to connect character device modem: address resolution failed
#    for ::1:<port>: Name or service not known"
if ! grep -q "^::1" /etc/hosts 2>/dev/null; then
    echo "Adding IPv6 loopback entry to /etc/hosts..."
    echo "::1 localhost ip6-localhost ip6-loopback" >> /etc/hosts
fi

if [ ! -d "/root/.android/avd/${AVD_NAME}.avd" ]; then
    echo "Creating AVD '${AVD_NAME}'..."
    echo "no" | avdmanager create avd \
        -n "${AVD_NAME}" \
        -k "${SYSTEM_IMAGE}" \
        -d pixel_3a
else
    echo "AVD '${AVD_NAME}' already exists, reusing it."
fi

# The AVD directory lives in a persistent volume, so lock files left behind
# by a crashed emulator from a previous container run can survive restarts
# and block future launches. Clear them out on every container start too
# (the bot also does this before each individual run, but this covers the
# case where locks are already sitting there before the bot even starts).
AVD_DIR="/root/.android/avd/${AVD_NAME}.avd"
if [ -d "$AVD_DIR" ]; then
    find "$AVD_DIR" -iname "*lock*" -exec rm -f {} \;
fi

# --- Fetch the APK from a GitHub Release asset, if configured ------------
APK_PATH="${APK_PATH:-/data/app.apk}"
mkdir -p "$(dirname "$APK_PATH")"

if [ -n "${APK_DOWNLOAD_URL:-}" ]; then
    echo "Downloading APK from APK_DOWNLOAD_URL..."
    if [ -n "${GITHUB_TOKEN:-}" ]; then
        # Needed for private repos, or the GitHub API asset endpoint.
        curl -fL \
            -H "Authorization: Bearer ${GITHUB_TOKEN}" \
            -H "Accept: application/octet-stream" \
            -o "$APK_PATH" \
            "$APK_DOWNLOAD_URL"
    else
        curl -fL -o "$APK_PATH" "$APK_DOWNLOAD_URL"
    fi
    echo "APK downloaded to ${APK_PATH} ($(du -h "$APK_PATH" | cut -f1))."
elif [ -f "$APK_PATH" ]; then
    echo "APK_DOWNLOAD_URL not set, using existing file at ${APK_PATH}."
else
    echo "WARNING: no APK_DOWNLOAD_URL set and no file at ${APK_PATH}. Install step will fail until one is provided."
fi

# Start the adb server once up front so `adb devices` behaves predictably.
adb start-server

echo "Launching bot..."
exec python3 /app/bot.py
