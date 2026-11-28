---
name: aither-android-release
description: >-
  Develop, test, sign, and publish OTA updates for the native Aither Android phone app
  (awdk/android/aither), Wear OS watch app (awdk/android/aither-wear), and watch face
  (awdk/android/aither-watchface). Use whenever editing awdk/android/, bumping Android
  versions, building APKs from WSL2, or shipping aither-android-v* OTA releases.
---

# Aither Android & Wear OS — Build, Test & OTA Release

Run every command from the monorepo root. `$APP` is the monorepo's `AitherOS` app tree;
set it once per shell: `APP=AitherOS`.

## 1. Non-Negotiable Architecture & Invariants
- **No Gradle, no AndroidX, no Play Services:** Plain Android Views compiled directly by `awdk/android/aither/build.py` against `platforms;android-36` and `build-tools;36.0.0` with `javac -source 11 -target 11`.
- **Shared phone/watch sources:** Pure-Java files shared between phone and watch live in `awdk/android/aither/src/com/aitherium/aither/` and MUST be listed in `WEAR_SHARED` inside `awdk/android/aither/build.py`.
- **Strict Aither-only voice rule (NO FALLBACKS):** Never import or call Android `TextToSpeech` (`android.speech.tts`) or Google's cloud `createSpeechRecognizer` in either app. Only Aither's voice (`AitherSay` / `WearVoice` / `local:aither` audio) and on-device or Aither STT (`/api/voice/hear`).
- **Component declarations (`ACM001–ACM003`):** Every new `Activity`, `Service`, `JobService`, `BroadcastReceiver`, or `ContentProvider` MUST be declared in `AndroidManifest.xml` (verified by `check_android_components.py`).
- **Version parity (`build.py pins()`):**
  - Phone `awdk/android/aither/AndroidManifest.xml` `android:versionName` == `Config.java` `VERSION` == Watch `awdk/android/aither-wear/AndroidManifest.xml` `android:versionName`.
  - Increment `android:versionCode` independently on phone and watch (they track separate sequences).
  - Keep the version pin in `$APP/dev/tests/test_android_app_shell.py` in sync.

## 2. Verification Gates (Run Before Building Release)
1. **Component manifest check:**
   ```bash
   python3 "$APP/dev/tools/check_android_components.py"
   ```
2. **Pure-Java unit tests (`--release 11`) via Windows JDK 21 from WSL2:**
   Always redirect stdin (`< /dev/null`) when invoking Windows `.exe` binaries from WSL2 so interop never hangs, and **never** put `PATH/u` in `WSLENV`.
   ```bash
   JAVAC="/var/mnt/c/Program Files/Microsoft/jdk-21.0.9.10-hotspot/bin/javac.exe"
   JAVA="/var/mnt/c/Program Files/Microsoft/jdk-21.0.9.10-hotspot/bin/java.exe"
   REPO_WIN="$(wslpath -w "$(git rev-parse --show-toplevel)")"   # the checkout, as a Windows path
   "$JAVAC" --release 11 -encoding UTF-8 -d "$REPO_WIN\\.tmp-java-check" \
     "$REPO_WIN\\awdk\\android\\aither\\src\\com\\aitherium\\aither\\MeshRemote.java" \
     "$REPO_WIN\\awdk\\android\\aither\\test\\MeshRemoteCheck.java" < /dev/null
   "$JAVA" -cp "$REPO_WIN\\.tmp-java-check" com.aitherium.aither.MeshRemoteCheck < /dev/null
   ```
3. **Python test suites (use Python 3.11+ for `test_release_aither_android.py`):**
   ```bash
   python3 -m pytest "$APP/dev/tests/test_android_app_shell.py" \
     "$APP/dev/tests/test_android_components.py" \
     awdk/android/aither/test/test_build_release.py -q
   /usr/bin/python3.11 -m pytest "$APP/dev/tests/test_release_aither_android.py" -q
   ```

## 3. Official Signed OTA Release Lane (NEVER Raw `gh release create`)
Phones (`Updater.java`) and Wear OS watches (`WearUpdater.java`) self-update from **`Aitherium/awdk`** GitHub Releases tagged **`aither-android-v<version>`** (NOT `Aitherium/AitherOS`).

Run the official release tool through Windows Python 3.12 with JDK 21, Android SDK 36, and `gh` on `PATH` (resolving `%LOCALAPPDATA%` dynamically — never hardcode a username):
```bash
WIN_USER=$(cmd.exe /c "echo %USERNAME%" < /dev/null 2>/dev/null | tr -d '\r\n')
"/var/mnt/c/Users/${WIN_USER}/AppData/Local/Programs/Python/Python312/python.exe" -c '
import glob, os, subprocess, sys
local_app = os.environ["LOCALAPPDATA"]
jdk = sorted(glob.glob(r"C:\Program Files\Microsoft\jdk-21*") + [os.environ.get("JAVA_HOME", "")])[-1]
sdk = os.environ.get("ANDROID_HOME") or os.path.join(local_app, "Android", "Sdk")
build_tools = sorted(glob.glob(os.path.join(sdk, "build-tools", "*")))[-1]
os.environ["JAVA_HOME"] = jdk
os.environ["ANDROID_HOME"] = os.environ["ANDROID_SDK_ROOT"] = sdk
os.environ["PATH"] = ";".join([
    os.path.join(jdk, "bin"),
    build_tools,
    os.path.join(sdk, "platform-tools"),
    r"C:\Program Files\GitHub CLI",
    os.environ.get("PATH", ""),
])
sys.exit(subprocess.run([
    sys.executable,
    os.path.join(os.environ.get("AITHEROS_ROOT", os.getcwd()), "AitherOS", "dev", "tools", "release_aither_android.py"),
    "--publish",
    "--notes", "<release notes>",
]).returncode)
' < /dev/null
```

This single lane:
1. Fetches the signing keystore from `AitherSecrets` via `sign_aither_apk.py` (deleted immediately after).
2. Builds and verifies `RELEASE_CERT_SHA256` on `aither-<v>.apk`, `aither-wear-<v>.apk`, `aither-watchface-<fv>.apk`, and `SHA256SUMS`.
3. Publishes `aither-android-v<v>` to `Aitherium/awdk` and confirms every asset uploaded.
4. Updates `$APP/apps/AitherVeil/public/aither-android.json` (commit this in the same `awgit blob-commit` PR).

## 4. Post-Publish Verification
```bash
gh release view aither-android-v<v> --repo Aitherium/awdk --json tagName,assets --jq '{tag:.tagName,assets:[.assets[]|{name:.name,size:.size,downloads:.downloadCount}]}'
/usr/bin/python3.11 -m pytest "$APP/dev/tests/test_release_aither_android.py" -q
```

## 5. Zero-ADB Phone Link & Network Security Invariant

- **Keep `cleartextTrafficPermitted="false"` intact**: Never relax `res/xml/network_security_config.xml` to allow arbitrary cleartext HTTP. Direct LAN (`10/8`, `172.16/12`, `192.168/16`) and Tailscale (`100.64.0.0/10`) calls to `awdesk` (`:47938`) must validate the target via `PhoneLinkProtocol.validDirectHost()` and use raw `java.net.Socket` (`httpPostDirect` / RFC 6455 WS); remote traffic uses `https://` / `wss://tunnel.aitherium.com` with Cloudflare Access cookies.
- **Zero-ADB pairing & control stack**: Pair via standard camera `aither://pair` intent (`DeskPairActivity`), stream video via `MediaProjection` + `MediaCodec` (`PhoneLinkService`), inject input via `AccessibilityService` (`PhoneControlService`), and bridge notifications/direct-reply via `NotificationListenerService` (`PhoneNoticeBridgeService`) — reusing the process-wide off-screen Ed25519 signer (`DeskLinkBridge.signForService`).
- **Concurrent worktree safety**: If another agent or `/teamwork` run is actively verifying the main checkout, develop and compile Android changes in an isolated sparse worktree (`awgit wt new <name> --sparse awdk/android/aither awdk/android/aither-wear awdk/adk/webui/kvholder AitherOS/dev/tools AitherOS/dev/tests`).
