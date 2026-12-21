"""Build the Aither Android app with the Android SDK's own tools: no Gradle, no AndroidX.

    python awdk/android/aither/build_llama.py           # once: llama.cpp on-phone engine (NDK)
    python awdk/android/aither/build_awzeal_android.py  # optional: native awzeal PTQ2_A32/PTQ1_0 engine (NDK)
    python awdk/android/aither/build.py [--with-awzeal] [--install SERIAL]
    python awdk/android/aither/build.py --family-shield [--with-awzeal] # Play-Protect-clean Family Shield APK
    python awdk/android/aither/build.py --store --aab [--with-awzeal]   # the Google Play bundle
    python awdk/android/aither/build.py --wear [--out DIR] [--install WATCH]  # the watch app
    python awdk/android/aither/build.py --watchface [--install WATCH]  # the watch face

Needs a JDK (javac, keytool, jarsigner) and an Android SDK with ``platforms;android-36`` and
``build-tools;36.0.0`` (``sdkmanager``); ``--aab`` fetches bundletool (pinned by SHA-256).
``holder.js`` is copied from ``awdk/adk/webui/kvholder/`` at build time, so the app runs the
same engine as the browser page.
Signed with the local debug key (``~/.android/debug.keystore``) unless ``--keystore`` and
``--storepass-file`` name the release key; a release build must carry the release certificate
(SHA-256 ``RELEASE_CERT_SHA256`` below) or the build fails.

``--release`` says the build is a RELEASE: it refuses to run without ``--keystore`` (there is
no debug-key fallback for an APK people download). ``--release-from-secret`` is the same
build with the key fetched from the vault by secret name for this one run
(AITHER_ANDROID_RELEASE_KEYSTORE_B64 and AITHER_ANDROID_RELEASE_KEYSTORE_PASSWORD,
written by ``aither_secret.py --to-file`` into a private temp dir and deleted after);
the signing helper calls back here with ``--release``.

``--store`` is the Google Play build: Flavor.STORE = true (no self-update; Play updates it) and
the manifest without Play-restricted dropper/overlay/screen-capture permissions and components
(STORE_DROPS / STORE_COMPONENT_DROPS). ``--family-shield`` is the Play-Protect-clean Family Shield
flavor (Flavor.FAMILY_SHIELD = true): strips ALL Play Protect dropper/overlay/screen-capture/
accessibility/notification-listener triggers while preserving Hearth, Family Room, DNS-only
ShieldVpnService, BLE/QR zero-account join (aither://family-join), and local AI.
``--with-awzeal`` bundles jniLibs/arm64-v8a/libawzeal_bonsai.so + libawzealrunner.so (16 KB
page-aligned) and sets Flavor.HAS_AWZEAL_ENGINE = true / ModelCatalog.HAS_AWZEAL_ENGINE = true.
``--aab`` writes the App Bundle Play requires, signed with the same key: that key is the Play
UPLOAD key, and Play App Signing should be given the same key as the app signing key (exported
with Google's pepk) so Play installs and GitHub installs carry one certificate and update each
other. Native code must be 16 KB page aligned (Play, target 35+); PAGE_ALIGN is checked here.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIGN_TOOL = HERE.parents[2] / "AitherOS" / "dev" / "tools" / "sign_aither_apk.py"
ENGINE = HERE.parents[1] / "adk" / "webui" / "kvholder" / "holder.js"
API, TOOLS = "36", "36.0.0"
BUNDLETOOL = (
    "1.18.3",
    "a099cfa1543f55593bc2ed16a70a7c67fe54b1747bb7301f37fdfd6d91028e29",
)
PAGE_ALIGN = 16384
ANDROID_NS = "http://schemas.android.com/apk/res/android"
ANDROID_NAME_ATTR = f"{{{ANDROID_NS}}}name"

# Permissions Google Play and Google Play Protect flag as dropper / overlay / screen-capture triggers
STORE_DROPS = (
    "android.permission.SYSTEM_ALERT_WINDOW",
    "android.permission.REQUEST_INSTALL_PACKAGES",
    "android.permission.UPDATE_PACKAGES_WITHOUT_USER_ACTION",
    "android.permission.ENFORCE_UPDATE_OWNERSHIP",
    "android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS",
    "android.permission.FOREGROUND_SERVICE_MEDIA_PROJECTION",
)

# Play-Protect-clean Family Shield drops: zero dropper/overlay/screen-capture permissions
FAMILY_SHIELD_DROPS = (
    "android.permission.REQUEST_INSTALL_PACKAGES",
    "android.permission.UPDATE_PACKAGES_WITHOUT_USER_ACTION",
    "android.permission.ENFORCE_UPDATE_OWNERSHIP",
    "android.permission.SYSTEM_ALERT_WINDOW",
    "android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS",
    "android.permission.FOREGROUND_SERVICE_MEDIA_PROJECTION",
)

# Components stripped in --store (Play policy forbids accessibility remote control, overlay, mediaProjection, self-update)
STORE_COMPONENT_DROPS = (
    ".FairyOverlayService",
    ".PhoneLinkService",
    ".PhoneControlService",
    ".PhoneNoticeBridgeService",
    ".UpdateActivity",
    ".UpdateResult",
    ".UpdateJob",
    ".FamilyInstallResult",
)

# Components stripped in --family-shield (eliminates ALL Play Protect spyware/dropper heuristics
# while keeping MainActivity, Hearth, Family Room, ShieldVpnService, BLE/QR aither://family-join, and LlmService)
FAMILY_SHIELD_COMPONENT_DROPS = (
    ".DeskPairActivity",
    ".FairyOverlayService",
    ".PhoneLinkService",
    ".PhoneControlService",
    ".PhoneNoticeBridgeService",
    ".UpdateActivity",
    ".UpdateResult",
    ".UpdateJob",
    ".FamilyInstallResult",
)

AWZEAL_LIBS = ("libawzeal_bonsai.so", "libawzealrunner.so")


def sdk() -> Path:
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(env):
            return Path(os.environ[env])
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk"
    return local if local.exists() else Path.home() / "Android" / "Sdk"


def tool(bt: Path, name: str) -> str:
    for ext in ("", ".exe", ".bat"):
        p = bt / (name + ext)
        if p.exists():
            return str(p)
    raise SystemExit(f"build: {name} not in {bt} (sdkmanager 'build-tools;{TOOLS}')")


def run(cmd: list[str]) -> None:
    r = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if r.returncode != 0:
        raise SystemExit(f"build: {Path(cmd[0]).name} failed:\n{r.stdout}\n{r.stderr}")


def debug_keystore() -> Path:
    ks = Path.home() / ".android" / "debug.keystore"
    if not ks.exists():
        ks.parent.mkdir(parents=True, exist_ok=True)
        run(
            [
                "keytool",
                "-genkeypair",
                "-keystore",
                str(ks),
                "-storepass",
                "android",
                "-alias",
                "androiddebugkey",
                "-keypass",
                "android",
                "-keyalg",
                "RSA",
                "-keysize",
                "2048",
                "-validity",
                "10000",
                "-dname",
                "CN=Android Debug,O=Android,C=US",
            ]
        )
    return ks


RELEASE_CERT_SHA256 = "A5:5F:DD:95:F1:4C:FA:BE:19:4C:AA:78:A2:98:76:95:61:DC:4A:C5:FE:5E:8D:BB:9E:73:47:27:74:E8:1D:56"


def pins() -> None:
    """The version and the release cert are written in two places each; refuse a drift."""
    src = HERE / "src" / "com" / "aitherium" / "aither"
    manifest = (HERE / "AndroidManifest.xml").read_text(encoding="utf-8")
    name = re.search(r'android:versionName="([^"]+)"', manifest)
    code = re.search(r'VERSION = "([^"]+)"', (src / "Config.java").read_text(encoding="utf-8"))
    if not name or not code or name.group(1) != code.group(1):
        raise SystemExit("build: AndroidManifest versionName and Config.VERSION differ")
    cert = re.search(r'RELEASE_CERT = "([0-9a-f]{64})"', (src / "Updater.java").read_text(encoding="utf-8"))
    if not cert or cert.group(1) != RELEASE_CERT_SHA256.replace(":", "").lower():
        raise SystemExit("build: Updater.RELEASE_CERT and RELEASE_CERT_SHA256 differ")
    # The watch updates itself from the same release (WearUpdater): it looks for
    # aither-wear-<release version>.apk and checks the same certificate.
    wear_src = HERE.parent / "aither-wear" / "src" / "com" / "aitherium" / "aither"
    wear_manifest = HERE.parent / "aither-wear" / "AndroidManifest.xml"
    wear_name = re.search(r'android:versionName="([^"]+)"',
                          wear_manifest.read_text(encoding="utf-8"))
    if not wear_name or wear_name.group(1) != name.group(1):
        raise SystemExit("build: the watch app's versionName must equal the phone app's")
    wear_cert = re.search(r'RELEASE_CERT = "([0-9a-f]{64})"',
                          (wear_src / "WearUpdater.java").read_text(encoding="utf-8"))
    if not wear_cert or wear_cert.group(1) != cert.group(1):
        raise SystemExit("build: WearUpdater.RELEASE_CERT and Updater.RELEASE_CERT differ")


def page_align(so: Path) -> int:
    """The smallest LOAD segment alignment of a 64-bit little-endian ELF file."""
    import struct

    b = so.read_bytes()
    if b[:4] != b"\x7fELF" or b[4] != 2:
        raise SystemExit(f"build: {so.name} is not a 64-bit ELF")
    phoff = struct.unpack_from("<Q", b, 0x20)[0]
    size, num = struct.unpack_from("<HH", b, 0x36)
    aligns = [
        struct.unpack_from("<IIQQQQQQ", b, phoff + i * size)[7]
        for i in range(num)
        if struct.unpack_from("<I", b, phoff + i * size)[0] == 1
    ]
    return min(aligns) if aligns else 0


def _drop_manifest_elements(
    text: str,
    drop_perms: tuple[str, ...],
    drop_components: tuple[str, ...],
    label: str,
) -> str:
    """Parse AndroidManifest.xml cleanly via ElementTree and strip specified permissions & components."""
    ET.register_namespace("android", ANDROID_NS)
    root = ET.fromstring(text)

    for perm in drop_perms:
        matches = [
            el
            for el in list(root)
            if el.tag == "uses-permission" and el.attrib.get(ANDROID_NAME_ATTR) == perm
        ]
        if len(matches) != 1:
            raise SystemExit(
                f"build: {label} expected one {perm} in the manifest, found {len(matches)}"
            )
        root.remove(matches[0])

    app = root.find("application")
    if app is None:
        raise SystemExit(f"build: {label} missing <application> in AndroidManifest.xml")

    for comp in drop_components:
        matches = [
            el
            for el in list(app)
            if el.tag in ("activity", "service", "receiver", "provider")
            and el.attrib.get(ANDROID_NAME_ATTR) == comp
        ]
        if len(matches) != 1:
            raise SystemExit(
                f"build: {label} expected one component {comp} in the manifest, found {len(matches)}"
            )
        app.remove(matches[0])

    ET.indent(root, space="    ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"


def flavor_manifest(out: Path, store: bool = False, family_shield: bool = False) -> Path:
    """Write a Play/Play-Protect-clean manifest for --store and/or --family-shield."""
    if not store and not family_shield:
        return HERE / "AndroidManifest.xml"
    text = (HERE / "AndroidManifest.xml").read_text(encoding="utf-8")
    perms: list[str] = []
    comps: list[str] = []
    if store:
        for p in STORE_DROPS:
            if p not in perms:
                perms.append(p)
        for c in STORE_COMPONENT_DROPS:
            if c not in comps:
                comps.append(c)
    if family_shield:
        for p in FAMILY_SHIELD_DROPS:
            if p not in perms:
                perms.append(p)
        for c in FAMILY_SHIELD_COMPONENT_DROPS:
            if c not in comps:
                comps.append(c)
    label = "--family-shield" if family_shield else "--store"
    cleaned = _drop_manifest_elements(text, tuple(perms), tuple(comps), label)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "AndroidManifest.xml"
    path.write_text(cleaned, encoding="utf-8")
    return path


def store_manifest(out: Path) -> Path:
    """The manifest without STORE_DROPS / STORE_COMPONENT_DROPS; refuses drift."""
    return flavor_manifest(out, store=True, family_shield=False)


def family_shield_manifest(out: Path) -> Path:
    """Play-Protect-clean manifest without dropper/overlay/screen-capture/accessibility triggers."""
    return flavor_manifest(out, store=False, family_shield=True)


def flavor_sources(
    out: Path,
    srcs: list[str],
    store: bool = False,
    family_shield: bool = False,
    with_awzeal: bool = False,
) -> list[str]:
    """Generate Flavor.java (and ModelCatalog.java for --with-awzeal) matching build flags."""
    if not (store or family_shield or with_awzeal):
        return srcs
    src_dir = HERE / "src" / "com" / "aitherium" / "aither"
    gen_dir = out / "gen"
    gen_dir.mkdir(parents=True, exist_ok=True)

    flavor = src_dir / "Flavor.java"
    ftext = flavor.read_text(encoding="utf-8")
    replacements = [
        ("STORE = false;", f"STORE = {'true' if store else 'false'};"),
        ("FAMILY_SHIELD = false;", f"FAMILY_SHIELD = {'true' if family_shield else 'false'};"),
        ("HAS_AWZEAL_ENGINE = false;", f"HAS_AWZEAL_ENGINE = {'true' if with_awzeal else 'false'};"),
    ]
    for old, new in replacements:
        if ftext.count(old) != 1:
            raise SystemExit(f"build: Flavor.java has no single '{old}'")
        ftext = ftext.replace(old, new, 1)
    gen_flavor = gen_dir / "Flavor.java"
    gen_flavor.write_text(ftext, encoding="utf-8")
    replaced = {flavor.resolve(): str(gen_flavor)}

    if with_awzeal:
        catalog = src_dir / "ModelCatalog.java"
        ctext = catalog.read_text(encoding="utf-8")
        if ctext.count("HAS_AWZEAL_ENGINE = false;") != 1:
            raise SystemExit("build: ModelCatalog.java has no single 'HAS_AWZEAL_ENGINE = false;'")
        gen_catalog = gen_dir / "ModelCatalog.java"
        gen_catalog.write_text(
            ctext.replace("HAS_AWZEAL_ENGINE = false;", "HAS_AWZEAL_ENGINE = true;", 1),
            encoding="utf-8",
        )
        replaced[catalog.resolve()] = str(gen_catalog)

    kept = [s for s in srcs if Path(s).resolve() not in replaced]
    return kept + list(replaced.values())


def store_sources(out: Path, srcs: list[str]) -> list[str]:
    """Flavor.java compiled with STORE = true in place of the checked-in one."""
    return flavor_sources(out, srcs, store=True, family_shield=False, with_awzeal=False)


def bundletool() -> Path:
    """bundletool-all-<v>.jar in ~/.android/cache, downloaded once and checked by SHA-256."""
    import hashlib
    import urllib.request

    ver, sha = BUNDLETOOL
    jar = Path.home() / ".android" / "cache" / f"bundletool-all-{ver}.jar"
    if not jar.exists():
        jar.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/google/bundletool/releases/download/{ver}/{jar.name}"
        with urllib.request.urlopen(url, timeout=120) as r:  # noqa: S310 - fixed https URL
            jar.write_bytes(r.read())
    if hashlib.sha256(jar.read_bytes()).hexdigest() != sha:
        jar.unlink()
        raise SystemExit(f"build: {jar.name} does not match its pinned SHA-256; removed")
    return jar


def key_alias(keystore: str, storepass_file: str) -> str:
    r = subprocess.run(
        [
            "keytool",
            "-list",
            "-keystore",
            keystore,
            "-storetype",
            "PKCS12",
            "-storepass:file",
            storepass_file,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    # "<alias>, <date with its own comma>, PrivateKeyEntry,"
    m = re.search(r"^([^,\n]+), .*, PrivateKeyEntry", r.stdout, re.M)
    if r.returncode != 0 or not m:
        raise SystemExit("build: keytool could not list the release keystore")
    return m.group(1)


def bundle(
    out: Path,
    proto: Path,
    engine: Path,
    keystore: str,
    storepass_file: str,
    extra_libs: list[tuple[Path, str]] | tuple[tuple[Path, str], ...] = (),
) -> Path:
    """An Android App Bundle from aapt2's proto-format APK, the dex and the engine, signed."""
    module = out / "base.zip"
    with zipfile.ZipFile(proto) as src, zipfile.ZipFile(
        module, "w", zipfile.ZIP_DEFLATED
    ) as z:
        for name in src.namelist():
            if name == "AndroidManifest.xml":
                z.writestr("manifest/AndroidManifest.xml", src.read(name))
            elif name == "resources.pb" or name.startswith(("res/", "assets/")):
                z.writestr(name, src.read(name))
            else:
                z.writestr(f"root/{name}", src.read(name))
        z.write(out / "dex" / "classes.dex", "dex/classes.dex")
        z.write(engine, "lib/arm64-v8a/libllamaserver.so")
        for lib_path, arc_name in extra_libs:
            z.write(lib_path, arc_name)
    config = out / "BundleConfig.json"
    # llama-server is run as a program from nativeLibraryDir, so it must be extracted on
    # install (extractNativeLibs=true): keep native libraries compressed in the bundle
    config.write_text(
        '{"optimizations": {"uncompressNativeLibraries": {"enabled": false}}}',
        encoding="utf-8",
    )
    aab = out / "aither.aab"
    bt = ["java", "-jar", str(bundletool())]
    run(
        [
            *bt,
            "build-bundle",
            "--modules",
            str(module),
            "--config",
            str(config),
            "--output",
            str(aab),
            "--overwrite",
        ]
    )
    if keystore:
        alias = key_alias(keystore, storepass_file)
        signer = [
            "-keystore",
            keystore,
            "-storetype",
            "PKCS12",
            "-storepass:file",
            storepass_file,
        ]
    else:
        alias = "androiddebugkey"
        signer = ["-keystore", str(debug_keystore()), "-storepass", "android"]
    run(
        [
            "jarsigner",
            "-sigalg",
            "SHA256withRSA",
            "-digestalg",
            "SHA-256",
            *signer,
            str(aab),
            alias,
        ]
    )
    run([*bt, "validate", "--bundle", str(aab)])
    if keystore:
        r = subprocess.run(
            ["keytool", "-printcert", "-jarfile", str(aab)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if RELEASE_CERT_SHA256 not in r.stdout:
            raise SystemExit("build: the bundle is not signed by the Aither release key")
    return aab


MESH_LEND_JAVA = HERE / "src" / "com" / "aitherium" / "aither" / "MeshLend.java"
RPC_BASE = "https://github.com/Aitherium/aitherkvcache/releases/download/"


def rpc_builds() -> tuple[str, list[tuple[str, str, int, str]]]:
    """(release, [(lib name, asset, size, sha256)]) from MeshLend.java -- the one table the
    app checks at run time, so build and phone can never disagree about a byte."""
    src = MESH_LEND_JAVA.read_text(encoding="utf-8")
    rel = re.search(r'RELEASE = "([A-Za-z0-9._-]+)"', src)
    rows = re.findall(
        r'\{"(lib[a-z0-9_]+\.so)", "([A-Za-z0-9._-]+)", "([0-9]+)",\s*"([0-9a-f]{64})"\}', src)
    if not rel or not rows:
        raise SystemExit("build: MeshLend.RELEASE/BUILDS not found")
    return rel.group(1), [(n, a, int(z), h) for n, a, z, h in rows]


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def rpc_servers(fetch=None) -> list[tuple[Path, str]]:
    """The pinned ggml RPC servers (mesh-lend-on), fetched once into jniLibs/arm64-v8a/ and
    checked by size + SHA-256 every build. A mismatch deletes the file and fails the build:
    nothing unverified is ever packed. Returns [(file, lib/arm64-v8a/<name>)]."""
    import urllib.request

    def _get(url: str, dest: Path) -> None:
        req = urllib.request.Request(url, headers={"User-Agent": "aither-android-build/1"})
        with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)

    rel, rows = rpc_builds()
    get = fetch or _get
    out = []
    lib = HERE / "jniLibs" / "arm64-v8a"
    lib.mkdir(parents=True, exist_ok=True)
    for name, asset, size, sha in rows:
        f = lib / name
        if not (f.exists() and f.stat().st_size == size and _sha256(f) == sha):
            part = f.with_suffix(".part")
            get(f"{RPC_BASE}{rel}/{asset}", part)
            if part.stat().st_size != size or _sha256(part) != sha:
                part.unlink()
                raise SystemExit(f"build: {asset} from {rel} does not match its pin; refused")
            os.replace(part, f)
        out.append((f, f"lib/arm64-v8a/{name}"))
    return out


def awzeal_libs() -> list[tuple[Path, str]]:
    """Locate and verify 16 KB page-aligned awzeal Android binaries built by build_awzeal_android.py."""
    lib_dir = HERE / "jniLibs" / "arm64-v8a"
    out: list[tuple[Path, str]] = []
    for name in AWZEAL_LIBS:
        p = lib_dir / name
        if not p.exists():
            raise SystemExit(
                f"build: --with-awzeal requires jniLibs/arm64-v8a/{name} "
                "(run build_awzeal_android.py first)"
            )
        if page_align(p) < PAGE_ALIGN:
            raise SystemExit(
                f"build: {p.name} LOAD segments are aligned to {page_align(p)}, "
                f"Play needs {PAGE_ALIGN}: rebuild it with build_awzeal_android.py"
            )
        out.append((p, f"lib/arm64-v8a/{name}"))
    return out


def build(
    out: Path,
    keystore: str = "",
    storepass_file: str = "",
    store: bool = False,
    aab: bool = False,
    family_shield: bool = False,
    with_awzeal: bool = False,
) -> Path:
    pins()
    root = sdk()
    jar = root / "platforms" / f"android-{API}" / "android.jar"
    bt = root / "build-tools" / TOOLS
    if not jar.exists():
        raise SystemExit(f"build: {jar} missing (sdkmanager 'platforms;android-{API}')")
    shutil.rmtree(out, ignore_errors=True)
    (out / "assets").mkdir(parents=True)
    for f in (HERE / "assets").iterdir():
        shutil.copy2(f, out / "assets" / f.name)
    shutil.copy2(ENGINE, out / "assets" / "holder.js")
    manifest = flavor_manifest(out, store=store, family_shield=family_shield)
    engine = HERE / "jniLibs" / "arm64-v8a" / "libllamaserver.so"
    if keystore and not engine.exists():
        # a RELEASE without the engine shipped 0.3.18-0.3.24 with no on-phone AI at all
        # (measured 2026-10-08: "this build has no local model engine" on the tablet); the
        # warning below was the only signal. No silent fallback: a release needs it.
        raise SystemExit(
            "build: release refused: no jniLibs/arm64-v8a/libllamaserver.so "
            "(run build_llama.py first)")
    if engine.exists() and page_align(engine) < PAGE_ALIGN:
        raise SystemExit(
            f"build: {engine.name} LOAD segments are aligned to {page_align(engine)}, "
            f"Play needs {PAGE_ALIGN}: rebuild it with build_llama.py"
        )
    if (store or aab) and not engine.exists():
        raise SystemExit("build: a store build ships the engine: run build_llama.py first")
    extra_awzeal = awzeal_libs() if with_awzeal else []
    base = out / "base.apk"
    flat = out / "res.zip"
    run([tool(bt, "aapt2"), "compile", "--dir", str(HERE / "res"), "-o", str(flat)])
    link = [tool(bt, "aapt2"), "link", str(flat), "--manifest", str(manifest)]
    if aab:  # a bundle carries the proto-format manifest and resource table
        run(
            [
                *link,
                "--proto-format",
                "-I",
                str(jar),
                "-A",
                str(out / "assets"),
                "-o",
                str(out / "proto.apk"),
            ]
        )
    run(
        [
            *link,
            "-I",
            str(jar),
            "-A",
            str(out / "assets"),
            # R.java, so code names a resource (R.mipmap.ic_shortcut_sprite) and a missing
            # one fails the build instead of a lookup at run time
            "--java",
            str(out / "rgen"),
            "-o",
            str(base),
        ]
    )
    srcs = [str(p) for p in (HERE / "src").rglob("*.java")]
    srcs += [str(p) for p in (out / "rgen").rglob("*.java")]
    srcs = flavor_sources(
        out,
        srcs,
        store=store,
        family_shield=family_shield,
        with_awzeal=with_awzeal,
    )
    run(
        [
            "javac",
            "-source",
            "11",
            "-target",
            "11",
            "-Xlint:-options",
            "-encoding",
            "UTF-8",
            "-classpath",
            str(jar),
            "-d",
            str(out / "classes"),
            *srcs,
        ]
    )
    # one jar, not every .class on the command line: d8 is a .bat on Windows and cmd.exe
    # refuses a line over 8191 characters (hit at ~53 classes under a worktree path)
    classes_jar = out / "classes.jar"
    with zipfile.ZipFile(classes_jar, "w", zipfile.ZIP_STORED) as z:
        for p in sorted((out / "classes").rglob("*.class")):
            z.write(p, p.relative_to(out / "classes").as_posix())
    classes = [str(classes_jar)]
    (out / "dex").mkdir()
    run(
        [
            tool(bt, "d8"),
            "--lib",
            str(jar),
            "--min-api",
            "29",
            "--output",
            str(out / "dex"),
            *classes,
        ]
    )
    if aab:
        return bundle(
            out,
            out / "proto.apk",
            engine,
            keystore,
            storepass_file,
            extra_libs=extra_awzeal,
        )
    with zipfile.ZipFile(base, "a", zipfile.ZIP_DEFLATED) as z:
        z.write(out / "dex" / "classes.dex", "classes.dex")
        # mesh-lend-on: the RPC server is exec'd from nativeLibraryDir (W^X forbids exec of a
        # downloaded file), so it ships here, pinned; a release without it is refused
        try:
            for f, arc in rpc_servers():
                z.write(f, arc)
        except (OSError, SystemExit) as exc:
            if keystore:
                raise SystemExit(f"build: release refused: mesh-lend RPC server: {exc}")
            print(f"build: no mesh-lend RPC server ({exc})", file=sys.stderr)
        if (
            engine.exists()
        ):  # llama-server: Android runs app code only from the native-lib dir
            z.write(engine, "lib/arm64-v8a/libllamaserver.so")
        else:
            print(
                "build: no jniLibs/arm64-v8a/libllamaserver.so (run build_llama.py); "
                "AI on this phone will say the engine is missing",
                file=sys.stderr,
            )
        for f, arc in extra_awzeal:
            z.write(f, arc)
    return sign(bt, base, out / "aither.apk", keystore, storepass_file)


def sign(bt: Path, base: Path, apk: Path, keystore: str, storepass_file: str) -> Path:
    """zipalign + apksigner; a release signature must carry RELEASE_CERT_SHA256."""
    aligned = apk.parent / "aligned.apk"
    run([tool(bt, "zipalign"), "-f", "-p", "4", str(base), str(aligned)])
    if keystore:  # the release key: the password is read from a file, never an argument
        signer = ["--ks", keystore, "--ks-pass", f"file:{storepass_file}"]
    else:
        signer = ["--ks", str(debug_keystore()), "--ks-pass", "pass:android"]
    run([tool(bt, "apksigner"), "sign", *signer, "--out", str(apk), str(aligned)])
    run([tool(bt, "apksigner"), "verify", str(apk)])
    if keystore:
        r = subprocess.run(
            [tool(bt, "apksigner"), "verify", "--print-certs", str(apk)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        got = RELEASE_CERT_SHA256.replace(":", "").lower()
        if got not in r.stdout.replace(":", "").lower():
            raise SystemExit("build: the APK is not signed by the Aither release key")
    return apk


# The watch app (../aither-wear) compiles these phone sources too: one card binding
# (ApprovalCard.decideBody), one listening rule (Talk), one brand kit (Ui), and the
# device-link code + its QR (DeviceLink, Qr), so the watch shows what the phone parses.
WEAR = HERE.parent / "aither-wear"
WEAR_SHARED = ("ApprovalCard.java", "Talk.java", "Speakable.java", "Ui.java", "DeviceLink.java", "Qr.java",
               "BlePair.java", "BleCandidate.java", "Hear.java", "ServerEar.java", "MeshRemote.java",
               "OmniDuplex.java", "MeshThreadClient.java")


# The watch's Tile (WearTile) needs the Jetpack Tiles library: the system binds a tile
# provider over the androidx.wear.tiles AIDL and reads protolayout protos, which nothing in
# the platform SDK speaks. Classes only (none of these carry resources), fetched from
# Google's Maven (Guava's listenablefuture: Maven Central) once and pinned by SHA-256, so a
# changed artifact fails the build.
MAVEN = ("https://dl.google.com/android/maven2/", "https://repo1.maven.org/maven2/")
WEAR_LIBS = (
    ("androidx/wear/tiles/tiles/1.4.1/tiles-1.4.1.aar",
     "c0e7d86f4227edab5ac69b09c48849325d6ea645a26d5d04a7f417383c80ff5c"),
    ("androidx/wear/tiles/tiles-proto/1.4.1/tiles-proto-1.4.1.jar",
     "f60550dfbfa86f8d7e81d45cc694bc3a073dd84f08fba3d7d5daa5011734c288"),
    ("androidx/wear/protolayout/protolayout/1.2.1/protolayout-1.2.1.aar",
     "2baca490363b891c16718fbbc7db9ea3cc648b51909c4ff2285d2525c30e537a"),
    ("androidx/wear/protolayout/protolayout-expression/1.2.1/protolayout-expression-1.2.1.aar",
     "bf152fbce301a66118405b41920c0733a3fa008bda1af46696c5d871020b95d3"),
    ("androidx/wear/protolayout/protolayout-proto/1.2.1/protolayout-proto-1.2.1.jar",
     "9b51b7738a9cc41deaf9a81dcbce7583f55a6abef7a4c1ad72b3852c839fd006"),
    ("androidx/wear/protolayout/protolayout-external-protobuf/1.2.1/protolayout-external-protobuf-1.2.1.jar",
     "3a06ed2dc85ed0edb06579c0fd7bc708717793946b8b810b8b1d062ecc14abf3"),
    ("androidx/collection/collection/1.2.0/collection-1.2.0.jar",
     "16d77e8c443fa55fe9a6074d00445d520ca5c9f913cefdbf4828356255214e42"),
    ("androidx/concurrent/concurrent-futures/1.1.0/concurrent-futures-1.1.0.jar",
     "0ce067c514a0d1049d1bebdf709e344ed3266fe9744275682937cdcb13334e9e"),
    ("com/google/guava/listenablefuture/1.0/listenablefuture-1.0.jar",
     "e4ad7607e5c0477c6f890ef26a49cb8d1bb4dffb650bab4502afee64644e3069"),
    ("androidx/annotation/annotation/1.2.0/annotation-1.2.0.jar",
     "9029262bddce116e6d02be499e4afdba21f24c239087b76b3b57d7e98b490a36"),
)


def wear_libs(out: Path) -> list[Path]:
    """The pinned WEAR_LIBS as class jars (an AAR's classes.jar), cached between builds."""
    import hashlib
    import urllib.request

    default = Path.home() / ".cache" / "aither-android" / "m2"
    cache = Path(os.environ.get("AITHER_ANDROID_M2") or default)
    cache.mkdir(parents=True, exist_ok=True)
    jars = []
    for rel, sha in WEAR_LIBS:
        f = cache / Path(rel).name
        if not f.exists() or hashlib.sha256(f.read_bytes()).hexdigest() != sha:
            data = b""
            for base in MAVEN:
                try:
                    with urllib.request.urlopen(base + rel, timeout=60) as r:
                        data = r.read()
                    break
                except OSError:
                    continue
            if hashlib.sha256(data).hexdigest() != sha:
                raise SystemExit(f"build: {rel} does not match its pinned SHA-256")
            f.write_bytes(data)
        if f.suffix == ".aar":
            jar = out / "libs" / (f.stem + ".jar")
            jar.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(f) as z:
                jar.write_bytes(z.read("classes.jar"))
            f = jar
        jars.append(f)
    return jars


def build_wear(out: Path, keystore: str = "", storepass_file: str = "") -> Path:
    """The Wear OS app: its own manifest and sources, the phone's launcher icons and the
    WEAR_SHARED sources, signed exactly like the phone app (same key, same cert check)."""
    pins()
    root = sdk()
    jar = root / "platforms" / f"android-{API}" / "android.jar"
    bt = root / "build-tools" / TOOLS
    if not jar.exists():
        raise SystemExit(f"build: {jar} missing (sdkmanager 'platforms;android-{API}')")
    shutil.rmtree(out, ignore_errors=True)
    res = out / "res"
    for d in (HERE / "res").glob("mipmap-*"):  # the launcher icon, not the phone's shortcuts
        for f in d.iterdir():
            if f.name.startswith("ic_launcher"):
                (res / d.name).mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, res / d.name / f.name)
    base = out / "base.apk"
    flat = out / "res.zip"
    run([tool(bt, "aapt2"), "compile", "--dir", str(res), "-o", str(flat)])
    run(
        [
            tool(bt, "aapt2"),
            "link",
            str(flat),
            "--manifest",
            str(WEAR / "AndroidManifest.xml"),
            "-I",
            str(jar),
            "--java",
            str(out / "rgen"),
            "-o",
            str(base),
        ]
    )
    src = HERE / "src" / "com" / "aitherium" / "aither"
    srcs = [str(p) for p in (WEAR / "src").rglob("*.java")]
    srcs += [str(src / name) for name in WEAR_SHARED]
    srcs += [str(p) for p in (out / "rgen").rglob("*.java")]
    libs = wear_libs(out)
    run(
        [
            "javac",
            "-source",
            "11",
            "-target",
            "11",
            "-Xlint:-options",
            "-encoding",
            "UTF-8",
            "-classpath",
            os.pathsep.join([str(jar), *map(str, libs)]),
            "-d",
            str(out / "classes"),
            *srcs,
        ]
    )
    classes_jar = out / "classes.jar"
    with zipfile.ZipFile(classes_jar, "w", zipfile.ZIP_STORED) as z:
        for p in sorted((out / "classes").rglob("*.class")):
            z.write(p, p.relative_to(out / "classes").as_posix())
    (out / "dex").mkdir()
    run(
        [
            tool(bt, "d8"),
            "--lib",
            str(jar),
            "--min-api",
            "30",
            "--output",
            str(out / "dex"),
            str(classes_jar),
            *map(str, libs),
        ]
    )
    with zipfile.ZipFile(base, "a", zipfile.ZIP_DEFLATED) as z:
        # the Tiles protos can need a second dex
        for dex in sorted((out / "dex").glob("classes*.dex")):
            z.write(dex, dex.name)
    return sign(bt, base, out / "aither-wear.apk", keystore, storepass_file)


# The watch face (../aither-watchface): Watch Face Format, resources only. Wear OS draws
# res/raw/watchface.xml itself, so there is no javac/d8 step and the APK has no dex.
WATCHFACE = HERE.parent / "aither-watchface"


def build_watchface(out: Path, keystore: str = "", storepass_file: str = "") -> Path:
    """The Aither watch face: aapt2 compile + link of its res, then the same signing (and
    release-certificate check) as the phone and watch apps."""
    root = sdk()
    jar = root / "platforms" / f"android-{API}" / "android.jar"
    bt = root / "build-tools" / TOOLS
    if not jar.exists():
        raise SystemExit(f"build: {jar} missing (sdkmanager 'platforms;android-{API}')")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    base = out / "base.apk"
    flat = out / "res.zip"
    run([tool(bt, "aapt2"), "compile", "--dir", str(WATCHFACE / "res"), "-o", str(flat)])
    run(
        [
            tool(bt, "aapt2"),
            "link",
            str(flat),
            "--manifest",
            str(WATCHFACE / "AndroidManifest.xml"),
            "-I",
            str(jar),
            "-o",
            str(base),
        ]
    )
    with zipfile.ZipFile(base) as z:
        if any(n.endswith(".dex") for n in z.namelist()):
            raise SystemExit("build: a Watch Face Format APK must not carry code")
    return sign(bt, base, out / "aither-watchface.apk", keystore, storepass_file)


def release_from_secret(a: argparse.Namespace) -> int:
    """The vault-keyed release build: sign_aither_apk.py owns the secret fetch (one place),
    and calls this file back with --release --keystore. Its exit code is ours: 2 = the key
    could not be fetched (nothing is built, nothing falls back to the debug key)."""
    cmd = [sys.executable, str(SIGN_TOOL)]
    if a.out != str(HERE / "out"):
        cmd += ["--out", a.out]
    if a.install:
        cmd += ["--install", a.install]
    for flag, on in (
        ("--store", a.store),
        ("--family-shield", a.family_shield),
        ("--with-awzeal", a.with_awzeal),
        ("--aab", a.aab),
        ("--wear", a.wear),
        ("--watchface", a.watchface),
    ):
        if on:
            cmd.append(flag)
    return subprocess.run(cmd).returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(HERE / "out"))
    ap.add_argument(
        "--install", default="", metavar="SERIAL", help="adb install -r to this phone"
    )
    ap.add_argument(
        "--keystore", default="", help="release keystore (PKCS12); default: debug key"
    )
    ap.add_argument(
        "--storepass-file", default="", help="file holding the keystore password"
    )
    ap.add_argument(
        "--store",
        action="store_true",
        help="the Google Play build (Flavor.STORE, STORE_DROPS)",
    )
    ap.add_argument(
        "--family-shield",
        action="store_true",
        help="Play-Protect-clean Family Shield build (strips dropper/overlay/screen-capture/accessibility triggers)",
    )
    ap.add_argument(
        "--with-awzeal",
        action="store_true",
        help="bundle libawzeal_bonsai.so + libawzealrunner.so and enable PTQ2_A32/PTQ1_0 models",
    )
    ap.add_argument("--aab", action="store_true", help="write an App Bundle, not an APK")
    ap.add_argument(
        "--release",
        action="store_true",
        help="a release build: refuse without --keystore (never the debug key)",
    )
    ap.add_argument(
        "--release-from-secret",
        action="store_true",
        help="a release build with the key fetched from the vault by name (sign_aither_apk.py)",
    )
    ap.add_argument(
        "--wear",
        action="store_true",
        help="the Wear OS app (../aither-wear), same signing; --install takes the watch's adb serial",
    )
    ap.add_argument(
        "--watchface",
        action="store_true",
        help="the watch face (../aither-watchface), same signing; --install takes the watch's adb serial",
    )
    a = ap.parse_args(argv)
    if a.release_from_secret:
        if a.keystore or a.storepass_file:
            ap.error("--release-from-secret fetches the key itself; drop --keystore")
        return release_from_secret(a)
    if bool(a.keystore) != bool(a.storepass_file):
        ap.error("--keystore and --storepass-file go together")
    if a.release and not a.keystore:
        ap.error("--release needs --keystore and --storepass-file: a release is never debug-signed")
    if a.aab and a.install:
        ap.error("--install takes an APK; a bundle is uploaded to Google Play")
    if a.wear and a.watchface:
        ap.error("--wear and --watchface are separate APKs; build one at a time")
    if a.watchface:
        if a.store or a.family_shield or a.with_awzeal or a.aab:
            ap.error("--watchface builds the sideload APK; --store/--family-shield/--with-awzeal/--aab are the phone's")
        out = Path(a.out) if a.out != str(HERE / "out") else WATCHFACE / "out"
        apk = build_watchface(out, a.keystore, a.storepass_file)
    elif a.wear:
        if a.store or a.family_shield or a.with_awzeal or a.aab:
            ap.error("--wear builds the sideload APK; --store/--family-shield/--with-awzeal/--aab are the phone's")
        out = Path(a.out) if a.out != str(HERE / "out") else WEAR / "out"
        apk = build_wear(out, a.keystore, a.storepass_file)
    else:
        apk = build(
            Path(a.out),
            a.keystore,
            a.storepass_file,
            a.store,
            a.aab,
            family_shield=a.family_shield,
            with_awzeal=a.with_awzeal,
        )
    print(f"build: {apk} ({apk.stat().st_size // 1024} KB)")
    if a.install:
        run(["adb", "-s", a.install, "install", "-r", str(apk)])
        print(f"build: installed on {a.install}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
