#!/usr/bin/env python3
"""
24Six OTA Update Packager, Server & Uploader

Usage:
  1. Package an APK / split-APK folder / .xapk / .zip into dist/ with manifest.json:
     python ota/upload_ota.py build extracted_24six --version-code 360 --version-name 66.3.49 --base-url http://192.168.1.100:8080

  2. Serve dist/ over LAN so the Diofox M9 auto-updates:
     python ota/upload_ota.py serve --port 8080

  3. Build + upload to a remote server endpoint (HTTP PUT/POST):
     python ota/upload_ota.py upload extracted_24six --version-code 360 --version-name 66.3.49 --base-url https://example.com/ota --upload-url https://example.com/ota/upload
"""
import argparse
import functools
import hashlib
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def get_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def package_update(src: Path, version_code: int, version_name: str, base_url: str, pkg: str, out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_name = f"update_{pkg}_{version_code}.zip"
    zip_path = out_dir / zip_name

    if src.is_dir():
        apks = sorted(src.glob("*.apk"))
        if not apks:
            raise SystemExit(f"ERROR: No .apk files found in {src}")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for apk in apks:
                print(f"  + {apk.name} ({apk.stat().st_size:,} bytes)")
                zf.write(apk, arcname=apk.name)
    elif src.suffix.lower() in (".zip", ".xapk"):
        # Always extract and repackage flat .apk entries so OtaUpdater's PackageInstaller receives real APKs
        with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zout:
            apk_members = [m for m in zin.namelist() if m.lower().endswith(".apk")]
            if not apk_members:
                raise SystemExit(f"ERROR: No .apk files found inside {src}")
            for member in sorted(apk_members):
                name = Path(member).name
                data = zin.read(member)
                print(f"  + {name} ({len(data):,} bytes)")
                zout.writestr(name, data)
    elif src.suffix.lower() == ".apk":
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.write(src, arcname=src.name)
    else:
        raise SystemExit(f"ERROR: Unsupported input: {src}")

    digest = sha256_file(zip_path)
    size = zip_path.stat().st_size
    base = base_url.rstrip("/")
    manifest = {
        "package_name": pkg,
        "version_code": version_code,
        "version_name": version_name,
        "type": "app",
        "zip_url": f"{base}/{zip_name}",
        "sha256": digest,
        "size": size,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"\nBuilt: {zip_path} ({size:,} bytes)")
    print(f"SHA256: {digest}")
    print(f"Manifest: {manifest_path}")
    print(json.dumps(manifest, indent=2))
    return zip_path, manifest_path


def http_upload(file_path: Path, upload_url: str, token: str = None):
    data = file_path.read_bytes()
    headers = {"Content-Type": "application/octet-stream", "X-Filename": file_path.name}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(upload_url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:
        print(f"Uploaded {file_path.name} -> HTTP {resp.status}")


def cmd_build(args):
    base_url = args.base_url or f"http://{get_lan_ip()}:8080"
    package_update(Path(args.input), args.version_code, args.version_name, base_url, args.package, Path(args.out_dir))


def cmd_serve(args):
    out_dir = Path(args.dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ip = get_lan_ip()
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(out_dir))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", args.port), handler)
    url = f"http://{ip}:{args.port}/manifest.json"
    print(f"Serving {out_dir} on http://0.0.0.0:{args.port}")
    print(f"\nPoint device to this OTA server:")
    print(f'  adb shell am broadcast -a com.diofox.otaupdater.SET_URL --es url "{url}"')
    print(f"Force immediate check:")
    print(f"  adb shell am broadcast -a com.diofox.otaupdater.CHECK_NOW")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


def cmd_upload(args):
    zip_path, manifest_path = package_update(
        Path(args.input), args.version_code, args.version_name, args.base_url, args.package, Path(args.out_dir)
    )
    http_upload(zip_path, args.upload_url, args.token)
    http_upload(manifest_path, args.upload_url, args.token)


def cmd_r2(args):
    zip_path, manifest_path = package_update(
        Path(args.input), args.version_code, args.version_name, args.public_url, args.package, Path(args.out_dir)
    )
    prefix = args.prefix.strip("/")
    remote_key = f"{prefix}/{zip_path.name}" if prefix else zip_path.name
    print(f"Uploading {zip_path.name} -> r2://{args.bucket}/{remote_key}")
    subprocess.run([
        "wrangler", "r2", "object", "put",
        f"{args.bucket}/{remote_key}",
        "--file", str(zip_path),
        "--content-type", "application/zip",
        "--remote",
    ], check=True, shell=(os.name == "nt"))

    # Also upload manifest.json to R2 AND deploy to Cloudflare Pages (24sixotaupdateruo.pages.dev)
    pages_dir = ROOT / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(manifest_path, pages_dir / "manifest.json")
    subprocess.run([
        "wrangler", "pages", "deploy", str(pages_dir),
        "--project-name", args.pages_project,
        "--branch", "main",
        "--commit-dirty=true",
    ], check=True, shell=(os.name == "nt"))

    print(f"\nDone! Live manifest URL:\n  https://{args.pages_project}.pages.dev/manifest.json")
    print(f"Zip URL:\n  {args.public_url.rstrip('/')}/{remote_key}")


def main():
    p = argparse.ArgumentParser(description="24Six OTA Update Packager & Server")
    sub = p.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("build", help="Build update zip + manifest.json")
    pb.add_argument("input", help="APK file, directory of split APKs, .xapk, or .zip")
    pb.add_argument("--version-code", type=int, required=True)
    pb.add_argument("--version-name", required=True)
    pb.add_argument("--package", default="app.tfs.prod")
    pb.add_argument("--base-url", default="", help="Base URL where zip will be hosted")
    pb.add_argument("--out-dir", default=str(DIST))
    pb.set_defaults(func=cmd_build)

    ps = sub.add_parser("serve", help="Serve dist/ over HTTP on your LAN")
    ps.add_argument("--port", type=int, default=8080)
    ps.add_argument("--dir", default=str(DIST))
    ps.set_defaults(func=cmd_serve)

    pu = sub.add_parser("upload", help="Build and upload zip + manifest.json to an HTTP server")
    pu.add_argument("input", help="APK file, directory of split APKs, .xapk, or .zip")
    pu.add_argument("--version-code", type=int, required=True)
    pu.add_argument("--version-name", required=True)
    pu.add_argument("--package", default="app.tfs.prod")
    pu.add_argument("--base-url", required=True)
    pu.add_argument("--upload-url", required=True)
    pu.add_argument("--token", default=os.environ.get("OTA_UPLOAD_TOKEN"))
    pu.add_argument("--out-dir", default=str(DIST))
    pu.set_defaults(func=cmd_upload)

    pr = sub.add_parser("r2", help="Build and upload zip to Cloudflare R2 + manifest.json to Pages")
    pr.add_argument("input", help="APK file, directory of split APKs, .xapk, or .zip")
    pr.add_argument("--bucket", default="24sixota", help="Cloudflare R2 bucket name")
    pr.add_argument("--public-url", default="https://pub-c4c52015e03d42498e8409787e5e5742.r2.dev", help="Public R2 URL")
    pr.add_argument("--pages-project", default="24sixotaupdateruo", help="Cloudflare Pages project name")
    pr.add_argument("--prefix", default="", help="Optional folder prefix inside bucket (e.g. 24six)")
    pr.add_argument("--version-code", type=int, required=True)
    pr.add_argument("--version-name", required=True)
    pr.add_argument("--package", default="app.tfs.prod")
    pr.add_argument("--out-dir", default=str(DIST))
    pr.set_defaults(func=cmd_r2)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
