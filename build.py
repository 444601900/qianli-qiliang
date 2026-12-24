"""Build the Windows x64 RC8 standalone application from a verified local base."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parent
BASE_HASH = "7ffca4bd897d6043de1a0f4357a8d9b0338c0c9a772cf4914015383bf472c066"
VERSION = json.loads((ROOT / "version.json").read_text("utf8"))
TAG = VERSION["version"]
if not re.fullmatch(r"RC[0-9]+[.][0-9]+(?:[.][0-9]+)?", TAG) or type(VERSION["serial"]) is not int:
    raise ValueError("Invalid version.json")
MODULE = "lines/03-roi3-global/potential_raise/"



def local_terms(base):
    # Keep private channel names and the exclusion rule in the local package only.
    monitor = base.read(MODULE + "active_monitor.py").decode()
    matcher = base.read(MODULE + "matcher.py").decode()
    channels = ast.literal_eval(re.search(r'for kw in (\("[^\r\n]+\)):', monitor)[1])
    excluded = re.findall(r'"([^"\r\n]+)" in comp\b', matcher)
    if len(channels) != 5 or len(excluded) != 3:
        raise ValueError("RC7 local presets or exclusion rule missing")
    return [*channels, *excluded]


def pack(base, output):
    terms = local_terms(base)

    files = {name: (ROOT / name).read_text('utf8') for name in json.loads((ROOT / "module.json").read_text())}
    serial = VERSION["serial"]
    log = (ROOT / 'CHANGELOG.md').read_text('utf8')
    section = log.split(f'## {TAG}\n')
    if len(section) != 2 or not section[1].strip().startswith('- '):
        raise ValueError('Missing release notes')
    notes = section[1].split('\n## ')[0].strip()
    files['app.mjs'] = files['app.mjs'].replace('"__RELEASE_NOTES__"', json.dumps(notes, ensure_ascii=False))
    for name in ("app.mjs", "console/public/guide.html"):
        files[name] = files[name].replace("__RELEASE_VERSION__", TAG)
    base_data = dict(format=1, version=TAG, serial=serial, files=files, terms=terms)
    resources = {"launcher/base.json": json.dumps(base_data, ensure_ascii=False).encode()}
    for file in ["bootstrap.mjs", "protect.py", "public.pem"]:
        resources["launcher/" + file] = (ROOT / "launcher" / file).read_bytes()
    resources["config/potential-raise.json"] = (ROOT / "config/potential-raise.example.json").read_bytes()
    manifest = []
    with ZipFile(output, "w", ZIP_DEFLATED, compresslevel=3) as bundle:
        for name in base.namelist():
            if name.startswith("runtime/"):
                resources[name] = base.read(name)
        for name, data in resources.items():
            bundle.writestr(name, data)
            manifest.append(hashlib.sha256(data).hexdigest() + " " + name + "\n")
        bundle.writestr("manifest.txt", "".join(manifest))
    return "".join(manifest)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", type=Path, default=ROOT / "vendor/潜力起量-RC7.exe")
    parser.add_argument("--test", action="store_true", help="Run isolated loopback matching test")
    args = parser.parse_args()
    if hashlib.sha256(args.base.read_bytes()).hexdigest() != BASE_HASH:
        raise ValueError("Original RC7 SHA-256 mismatch")
    payload = ROOT / "build/payload.zip"
    exe = ROOT / f"dist/潜力起量-{TAG}.exe"
    if args.base.resolve() == exe.resolve():
        raise ValueError("Keep the original RC7 outside dist")
    for path in [payload, exe]:
        path.parent.mkdir(exist_ok=True)
    with ZipFile(args.base) as base:
        manifest = pack(base, payload)
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    subprocess.run([str(csc), "/nologo", "/codepage:65001", "/platform:x64", "/target:exe",
                    "/reference:System.IO.Compression.dll", f"/resource:{payload},bundle",
                    f"/out:{exe}", str(ROOT / "launcher/Launch.cs")], check=True)
    with ZipFile(exe) as archive:
        if archive.read("manifest.txt") != manifest.encode():
            raise ValueError("Manifest mismatch")
        for line in manifest.splitlines():
            digest, name = line.split(" ", 1)
            if hashlib.sha256(archive.read(name)).hexdigest() != digest:
                raise ValueError(name)
        print("Verified", len(manifest.splitlines()), "files", exe, flush=True)
        if args.test:
            import tempfile
            with tempfile.TemporaryDirectory(dir=payload.parent) as tmp:
                archive.extractall(tmp)
                subprocess.run([str(Path(tmp) / "runtime/node.exe"), "launcher/bootstrap.mjs", "--install-test"],
                               cwd=tmp, check=True)
                for name in json.loads((ROOT / "module.json").read_text()):
                    if name.endswith(".mjs"):
                        subprocess.run([str(Path(tmp) / "runtime/node.exe"), "--check", name], cwd=tmp, check=True)
                subprocess.run([str(Path(tmp) / "runtime/node.exe"), str(ROOT / "tests/update.mjs")],
                               cwd=tmp, check=True)
                subprocess.run([str(Path(tmp) / "runtime/python.exe"), "-B", "-X", "utf8",
                                str(ROOT / "tests/match.py")], cwd=tmp, check=True)


if __name__ == "__main__":
    main()
