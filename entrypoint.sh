#!/usr/bin/env bash
set -e

AVD_NAME="${AVD_NAME:-TestDevice}"
SYSTEM_IMAGE="${SYSTEM_IMAGE:-system-images;android-34;google_apis_playstore;x86_64}"
AVD_DEVICE="${AVD_DEVICE:-pixel_3a}"
AVD_RAM_MB="${AVD_RAM_MB:-4096}"
VM_HEAP_MB="${VM_HEAP_MB:-512}"

# The emulator's virtual modem (now disabled - see -feature -ModemSimulator
# in pipeline.py) previously depended on ::1 resolving to "localhost" in
# /etc/hosts. Kept as a defensive backup in case anything else needs it.
# Checks for "localhost" specifically, not just any line starting with ::1 -
# some Docker network configs already add a bare "::1 ip6-localhost" line,
# which would silently satisfy a looser check without fixing the real gap.
if ! grep -qE "^::1\s+.*\blocalhost\b" /etc/hosts 2>/dev/null; then
    if [ -w /etc/hosts ]; then
        echo "Adding IPv6 loopback localhost entry to /etc/hosts..."
        echo "::1 localhost ip6-localhost ip6-loopback" >> /etc/hosts
    else
        echo "WARNING: /etc/hosts is not writable; continuing without the IPv6 localhost entry."
    fi
fi

if [ ! -d "/root/.android/avd/${AVD_NAME}.avd" ]; then
    echo "Creating AVD '${AVD_NAME}'..."
    echo "no" | avdmanager create avd \
        -n "${AVD_NAME}" \
        -k "${SYSTEM_IMAGE}" \
        -d "${AVD_DEVICE}"

    # Default RAM/heap from avdmanager is tight for a Playstore image, which
    # runs Play Services/GMS core alongside the rest of boot. Two back-to-back
    # runs hung indefinitely at the very start of boot with no further
    # progress for a full hour each - undersized RAM causing the guest to
    # thrash/stall is a likely contributor. Bump both explicitly.
    CONFIG_INI="/root/.android/avd/${AVD_NAME}.avd/config.ini"
    if [ -f "$CONFIG_INI" ]; then
        sed -i '/^hw.ramSize/d' "$CONFIG_INI"
        sed -i '/^vm.heapSize/d' "$CONFIG_INI"
        echo "hw.ramSize=${AVD_RAM_MB}" >> "$CONFIG_INI"
        echo "vm.heapSize=${VM_HEAP_MB}" >> "$CONFIG_INI"
        echo "Set hw.ramSize=${AVD_RAM_MB}, vm.heapSize=${VM_HEAP_MB} in ${CONFIG_INI}"
    fi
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
        curl --fail --location --show-error --retry 3 --retry-delay 5 \
            --connect-timeout 15 --max-time 900 \
            -H "Authorization: Bearer ${GITHUB_TOKEN}" \
            -H "Accept: application/octet-stream" \
            -o "$APK_PATH" \
            "$APK_DOWNLOAD_URL"
    else
        curl --fail --location --show-error --retry 3 --retry-delay 5 \
            --connect-timeout 15 --max-time 900 \
            -o "$APK_PATH" "$APK_DOWNLOAD_URL"
    fi
    test -s "$APK_PATH"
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
