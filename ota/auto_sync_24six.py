#!/usr/bin/env python3
"""
Automated 24Six OTA Sync Script

Checks the latest version of app.tfs.prod, verifies its signing certificate
against the known 24Six cert SHA-256, compares against the live manifest on
https://24sixotaupdateruo.pages.dev/manifest.json, and if newer, packages and
uploads it to Cloudflare R2 (24sixota) + Pages (24sixotaupdateruo).

Usage:
  # Check + auto-download via apkeep (APKPure source) and upload if newer:
  python ota/auto_sync_24six.py

  # Check + upload from a local .xapk/.apk/.zip (e.g. dropped in Downloads):
  python ota/auto_sync_24six.py --local "C:\\Users\\Abraham\\Downloads\\24Six_new.xapk"

  # Dry-run without uploading:
  python ota/auto_sync_24six.py --dry-run
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UPLOAD_SCRIPT = ROOT / "upload_ota.py"
PKG = "app.tfs.prod"
MANIFEST_URL = "https://24sixotaupdateruo.pages.dev/manifest.json"
EXPECTED_CERT_SHA256 = "bac989dcd40d08d4c314f74f8c4dc9b8d25d5c3e26feb0cd9cadbdaaee68bf63"


def get_live_version_code(manifest_url: str) -> int:
    try:
        req = urllib.request.Request(manifest_url, headers={"User-Agent": "24Six-OTA-Sync/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return int(data.get("version_code", 0))
    except Exception as e:
        print(f"Warning: could not fetch live manifest ({e}); assuming 0")
        return 0


def find_apkeep() -> str:
    found = shutil.which("apkeep")
    if found:
        return found
    for cand in [ROOT / "apkeep.exe", ROOT / "apkeep"]:
        if cand.exists():
            return str(cand)
    raise SystemExit(
        "ERROR: 'apkeep' not found. Download it from https://github.com/EFForg/apkeep/releases "
        "and put it in PATH or in the ota/ folder."
    )


def verify_apk_signature(apk_path: Path) -> bool:
    apksigner = shutil.which("apksigner") or shutil.which("apksigner.bat")
    if not apksigner:
        # Check common Windows Android SDK path
        sdk_root = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk" / "build-tools"
        if sdk_root.exists():
            for bt in sorted(sdk_root.iterdir(), reverse=True):
                cand = bt / ("apksigner.bat" if os.name == "nt" else "apksigner")
                if cand.exists():
                    apksigner = str(cand)
                    break
    if not apksigner:
        print("Warning: apksigner not found; skipping local cert check (Android enforces it on install).")
        return True

    out = subprocess.check_output(
        [apksigner, "verify", "--print-certs", str(apk_path)],
        text=True,
        stderr=subprocess.STDOUT,
        shell=(os.name == "nt"),
    )
    m = re.search(r"SHA-256 digest:\s*([0-9a-fA-F]{64})", out)
    if not m:
        print("ERROR: Could not parse SHA-256 cert digest from apksigner output.")
        return False
    digest = m.group(1).lower()
    if digest != EXPECTED_CERT_SHA256:
        print(f"SECURITY ERROR: Cert mismatch! expected={EXPECTED_CERT_SHA256} got={digest}")
        return False
    print(f"Signature verified: {digest}")
    return True


def extract_version_and_verify(bundle_path: Path, work_dir: Path):
    """Extract version_code, version_name, and verify base APK signature."""
    version_code = None
    version_name = None
    verify_target = None

    if bundle_path.suffix.lower() in (".xapk", ".zip"):
        ext_dir = work_dir / "extracted"
        ext_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(bundle_path, "r") as zf:
            zf.extractall(ext_dir)
        mjson = ext_dir / "manifest.json"
        if mjson.exists():
            meta = json.loads(mjson.read_text(encoding="utf-8"))
            version_code = int(meta.get("version_code", 0)) or None
            version_name = str(meta.get("version_name", "")) or None
        apks = sorted(ext_dir.glob("*.apk"))
        if not apks:
            raise SystemExit(f"ERROR: No .apk files inside {bundle_path}")
        # Prefer base apk for signature check
        base = next((a for a in apks if a.name == f"{PKG}.apk" or "base" in a.name.lower()), apks[0])
        verify_target = base
    elif bundle_path.suffix.lower() == ".apk":
        verify_target = bundle_path
    else:
        raise SystemExit(f"ERROR: Unsupported file: {bundle_path}")

    if not verify_apk_signature(verify_target):
        raise SystemExit(1)

    if version_code is None or version_name is None:
        aapt2 = shutil.which("aapt2")
        if not aapt2:
            sdk_root = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk" / "build-tools"
            if sdk_root.exists():
                for bt in sorted(sdk_root.iterdir(), reverse=True):
                    cand = bt / ("aapt2.exe" if os.name == "nt" else "aapt2")
                    if cand.exists():
                        aapt2 = str(cand)
                        break
        if not aapt2:
            raise SystemExit("ERROR: Could not determine version_code/version_name (manifest.json and aapt2 missing).")
        out = subprocess.check_output([aapt2, "dump", "badging", str(verify_target)], text=True, stderr=subprocess.STDOUT)
        mc = re.search(r"versionCode='(\d+)'", out)
        mn = re.search(r"versionName='([^']+)'", out)
        if mc:
            version_code = int(mc.group(1))
        if mn:
            version_name = mn.group(1)

    if not version_code or not version_name:
        raise SystemExit("ERROR: Failed to detect version_code/version_name.")
    return version_code, version_name


def download_via_apkeep(out_dir: Path) -> Path:
    apkeep = find_apkeep()
    print(f"Downloading latest {PKG} via apkeep...")
    subprocess.run(
        [apkeep, "-a", PKG, "-d", "apk-pure", "-o", "acknowledge_dangers=true,arch=arm64-v8a", str(out_dir)],
        check=True,
    )
    files = sorted(
        [p for p in out_dir.iterdir() if p.suffix.lower() in (".xapk", ".apk", ".zip")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not files:
        raise SystemExit("ERROR: apkeep did not download any .xapk/.apk file.")
    return files[0]


def find_sdk_tool(name: str):
    found = shutil.which(name) or (shutil.which(f"{name}.bat") if os.name == "nt" else None)
    if found:
        return found
    for root_cand in [
        Path(os.environ.get("ANDROID_HOME", "")),
        Path(os.environ.get("ANDROID_SDK_ROOT", "")),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk",
        Path("/usr/local/lib/android/sdk"),
    ]:
        bt_dir = root_cand / "build-tools"
        if bt_dir.exists():
            for bt in sorted(bt_dir.iterdir(), reverse=True):
                cand = bt / (f"{name}.bat" if os.name == "nt" and name == "apksigner" else (f"{name}.exe" if os.name == "nt" else name))
                if cand.exists():
                    return str(cand)
    return None


def resign_bundle_if_configured(bundle_path: Path, work_dir: Path) -> Path:
    """If SIGNING_KEYSTORE_PATH/PASS/ALIAS env vars are set, strip old META-INF and re-sign all APKs."""
    ks = os.environ.get("SIGNING_KEYSTORE_PATH", "").strip()
    pw = os.environ.get("SIGNING_KEYSTORE_PASS", "").strip()
    alias = os.environ.get("SIGNING_KEY_ALIAS", "").strip()
    if not (ks and pw and alias and Path(ks).exists()):
        print("No signing keystore configured; uploading original signed APKs.")
        return bundle_path

    apksigner = find_sdk_tool("apksigner")
    zipalign = find_sdk_tool("zipalign")
    if not (apksigner and zipalign):
        print("Warning: apksigner/zipalign not found; cannot re-sign, uploading original APKs.")
        return bundle_path

    in_dir = work_dir / "resign_in"
    out_dir = work_dir / "resign_out"
    in_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    if bundle_path.suffix.lower() in (".xapk", ".zip"):
        with zipfile.ZipFile(bundle_path, "r") as zf:
            for member in zf.namelist():
                if member.lower().endswith(".apk"):
                    zf.extract(member, in_dir)
    else:
        shutil.copy2(bundle_path, in_dir / bundle_path.name)

    for apk in sorted(in_dir.rglob("*.apk")):
        unsigned = out_dir / f"unsigned_{apk.name}"
        aligned = out_dir / apk.name
        with zipfile.ZipFile(apk, "r") as zin, zipfile.ZipFile(unsigned, "w") as zout:
            for item in zin.infolist():
                if item.filename.upper().startswith("META-INF/") and (
                    item.filename.upper().endswith((".SF", ".RSA", ".DSA", ".EC"))
                    or item.filename.upper() == "META-INF/MANIFEST.MF"
                ):
                    continue
                zout.writestr(item, zin.read(item.filename))
        subprocess.run([zipalign, "-f", "-p", "4", str(unsigned), str(aligned)], check=True)
        unsigned.unlink(missing_ok=True)
        subprocess.run([
            apksigner, "sign",
            "--ks", ks,
            "--ks-pass", f"pass:{pw}",
            "--ks-key-alias", alias,
            "--key-pass", f"pass:{pw}",
            "--v1-signing-enabled", "true",
            "--v2-signing-enabled", "true",
            str(aligned),
        ], check=True, shell=(os.name == "nt"))
        print(f"Re-signed: {aligned.name}")

    return out_dir


def main():
    p = argparse.ArgumentParser(description="Auto-sync latest 24Six APK to Cloudflare R2 + Pages")
    p.add_argument("--local", help="Use a local .xapk/.apk/.zip instead of downloading via apkeep")
    p.add_argument("--manifest-url", default=MANIFEST_URL)
    p.add_argument("--bucket", default="24sixota")
    p.add_argument("--public-url", default="https://pub-c4c52015e03d42498e8409787e5e5742.r2.dev")
    p.add_argument("--pages-project", default="24sixotaupdateruo")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    live_ver = get_live_version_code(args.manifest_url)
    print(f"Live OTA version_code: {live_ver}")

    with tempfile.TemporaryDirectory(prefix="24six_sync_") as tmp:
        work = Path(tmp)
        bundle = Path(args.local) if args.local else download_via_apkeep(work)
        print(f"Inspecting: {bundle.name}")
        new_ver, new_name = extract_version_and_verify(bundle, work)
        print(f"Found version: {new_name} (version_code={new_ver})")

        if new_ver <= live_ver:
            print("Already up to date. Nothing to upload.")
            return

        if args.dry_run:
            print(f"[DRY RUN] Would upload {bundle} as version_code={new_ver} ({new_name})")
            return

        upload_target = resign_bundle_if_configured(bundle, work)
        cmd = [
            sys.executable, str(UPLOAD_SCRIPT), "r2", str(upload_target),
            "--bucket", args.bucket,
            "--public-url", args.public_url,
            "--pages-project", args.pages_project,
            "--version-code", str(new_ver),
            "--version-name", new_name,
        ]
        subprocess.run(cmd, check=True)
        print(f"Successfully published 24Six {new_name} ({new_ver})!")


if __name__ == "__main__":
    main()
