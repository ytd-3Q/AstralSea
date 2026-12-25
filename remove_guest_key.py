#!/usr/bin/env python3
"""Remove only public keys with an exact, single-word comment. Dry run by default."""
import argparse
import os
from pathlib import Path
import re
import shlex
import stat
import tempfile


def matches(raw, marker):
    if raw.lstrip().startswith(b"#"):
        return False
    try:
        fields = shlex.split(raw.decode())
    except (UnicodeError, ValueError):
        return False
    return (len(fields) in (3, 4) and fields[-1] == marker and
            fields[-3].startswith(("ssh-", "ecdsa-", "sk-")) and
            bool(re.fullmatch("[a-zA-Z0-9+/]+=*", fields[-2])))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("marker")
    parser.add_argument("--file", type=Path, default=Path.home()/".ssh/authorized_keys")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    path = args.file
    if not re.fullmatch(r"[A-Za-z0-9_.@+-]+", args.marker):
        parser.error("expected a single comment marker")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        parser.error("run as owner of a regular file")
    original = path.read_bytes()
    lines = original.splitlines(keepends=True)
    keep = [line for line in lines if not matches(line, args.marker)]
    count = len(lines) - len(keep)
    print("matched:", count)
    if not args.apply or not count:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name+".bak-", delete=False) as backup:
        backup.write(original)
        backup.flush()
        os.fsync(backup.fileno())
        print("backup:", backup.name)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.writelines(keep)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        if not os.path.samestat(path.lstat(), info) or path.read_bytes() != original:
            parser.error("file changed, retry")
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
