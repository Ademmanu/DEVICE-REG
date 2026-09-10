FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
ENV ANDROID_SDK_ROOT=/opt/android-sdk
ENV PATH=$PATH:${ANDROID_SDK_ROOT}/cmdline-tools/latest/bin:${ANDROID_SDK_ROOT}/platform-tools:${ANDROID_SDK_ROOT}/emulator

# --- System deps -------------------------------------------------------
RUN apt-get update && apt-get install -y --no-install-recommends \
        openjdk-17-jre-headless \
        wget unzip curl python3 python3-pip \
        ca-certificates \
        libpulse0 libgl1 libxcomposite1 libxcursor1 libxi6 libxtst6 \
        libnss3 libxrandr2 libasound2 libxdamage1 libxfixes3 \
    && rm -rf /var/lib/apt/lists/*

# --- Android command-line tools + platform-tools + emulator ------------
RUN mkdir -p ${ANDROID_SDK_ROOT}/cmdline-tools \
    && cd ${ANDROID_SDK_ROOT}/cmdline-tools \
    && wget -q https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip -O tools.zip \
    && unzip -q tools.zip \
    && rm tools.zip \
    && mv cmdline-tools latest

RUN yes | sdkmanager --licenses > /dev/null

# Each package is its own layer with retries: if the build fails partway
# through (e.g. a network blip reaching Google's servers), redeploying only
# re-downloads the package that actually failed, not everything before it.
RUN success=false; for i in 1 2 3; do \
        if sdkmanager --verbose "platform-tools"; then success=true; break; fi; \
        echo "platform-tools install failed, retrying ($i/3)..."; sleep 10; \
    done; test "$success" = true

RUN success=false; for i in 1 2 3; do \
        if sdkmanager --verbose "emulator"; then success=true; break; fi; \
        echo "emulator install failed, retrying ($i/3)..."; sleep 10; \
    done; test "$success" = true

ARG ANDROID_SYSTEM_IMAGE="system-images;android-34;google_apis_playstore;x86_64"
RUN success=false; for i in 1 2 3; do \
        if sdkmanager --verbose "${ANDROID_SYSTEM_IMAGE}"; then success=true; break; fi; \
        echo "system image install failed, retrying ($i/3)..."; sleep 10; \
    done; test "$success" = true

# Shrink the image: sdkmanager leaves partial-download/temp cruft behind,
# and apt leaves cached lists even after the earlier rm - clean anything left.
RUN rm -rf ${ANDROID_SDK_ROOT}/.temp \
    && rm -rf /tmp/* /var/tmp/* \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

# --- Python deps ---------------------------------------------------------
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r /app/requirements.txt

# --- App files -----------------------------------------------------------
WORKDIR /app
COPY bot.py pipeline.py entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh

# AVD + adb server state lives here - mount this as a volume so it
# survives redeploys instead of recreating the AVD every time.
VOLUME ["/root/.android"]

ENTRYPOINT ["/app/entrypoint.sh"]
