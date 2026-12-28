#!/usr/bin/env python3
"""Pack the extension folder into a zip that Mozilla can sign.

    python3 tools/build-extension.py            ->  dist/jcast-<version>.zip

The zip is not installable on a normal Firefox as it is: Firefox only installs
extensions Mozilla has signed. See the README for the (free, automatic) signing step.
"""
import json
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "extension")


def main() -> int:
    with open(os.path.join(SRC, "manifest.json"), "r", encoding="utf-8") as f:
        version = json.load(f)["version"]
    out_dir = os.path.join(ROOT, "dist")
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, "jcast-%s.zip" % version)
    count = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for folder, dirs, files in os.walk(SRC):
            dirs.sort()
            for name in sorted(files):
                if name.startswith(".") or name.endswith("~"):
                    continue
                full = os.path.join(folder, name)
                info = zipfile.ZipInfo(os.path.relpath(full, SRC), date_time=(2020, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                with open(full, "rb") as f:
                    z.writestr(info, f.read())
                count += 1
    print("Wrote %s (%d files, %d KB)" % (os.path.relpath(out, os.getcwd()), count, os.path.getsize(out) // 1024))
    return 0


if __name__ == "__main__":
    sys.exit(main())
