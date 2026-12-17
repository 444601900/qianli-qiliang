"""Build the Windows x64 RC7 standalone application from a verified local base."""
import argparse
import ast
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parent
BASE_HASH = "7ffca4bd897d6043de1a0f4357a8d9b0338c0c9a772cf4914015383bf472c066"
MODULE = "lines/03-roi3-global/potential_raise/"
ASSETS = ["guide.html", "potential-raise.html", "subpage.js", "subpage.css", "v2-theme.css"]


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

    def source(path):
        text = (ROOT / path).read_text(encoding="utf8")
        for index, term in enumerate(terms):
            text = text.replace(f"__RC7_LOCAL_{index}__", term)
        if "__RC7_LOCAL_" in text:
            raise ValueError(path)
        return text

    assets = {name: source("console/public/" + name) for name in ASSETS}
    ui = gzip.compress(json.dumps(assets, ensure_ascii=False).encode(), mtime=0)
    manifest = []
    with ZipFile(output, "w", ZIP_DEFLATED, compresslevel=3) as bundle:
        # The pinned archive defines the exact list of deployable paths.
        for name in base.namelist():
            if name == "manifest.txt":
                continue
            if name.startswith("runtime/"):
                data = base.read(name)
            elif name == "config/potential-raise.json":
                data = source("config/potential-raise.example.json").encode()
            elif name == "app.mjs":
                app = source(name)
                if app.count("__EMBEDDED_UI_BASE64__") != 1:
                    raise ValueError("Missing UI placeholder")
                data = app.replace("__EMBEDDED_UI_BASE64__", base64.b64encode(ui).decode()).encode()
            else:
                data = source(name).encode()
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
    exe = ROOT / "dist/潜力起量-RC7.exe"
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
                subprocess.run([str(Path(tmp) / "runtime/python.exe"), "-B", "-X", "utf8",
                                str(ROOT / "tests/match.py")], cwd=tmp, check=True)


if __name__ == "__main__":
    main()
