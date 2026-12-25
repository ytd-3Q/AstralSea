#!/usr/bin/env python3
"""Generate local random Bearer tokens for every configured seat.

Writes <token_dir>/<role>.token, <token_dir>/tokens.json and, if session
tickets are enabled, <token_dir>/seat.key (32 random bytes). Existing files
are kept unless --force is given. Tokens are never printed. Guest rotation uses the admin API.
"""
import argparse, json, os, secrets, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import board  # noqa: E402


def write_private(path, data, force):
    if os.path.exists(path) and not force:
        return False
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(path, 0o600)
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", help="JSON config (same lookup as board.py)")
    ap.add_argument("--force", action="store_true", help="replace non-guest credentials and signing key")
    ap.add_argument("--guest-days", type=int, default=7, help="initial guest lifetime in days")
    args = ap.parse_args(argv)
    cfg = board.load_config(args.config)
    if not 1 <= args.guest_days <= 365:
        ap.error("guest-days must be 1..365")
    board.apply_config(cfg)
    os.makedirs(os.path.dirname(board.DB_PATH), mode=0o700, exist_ok=True)
    board.init_db()
    tdir = cfg["token_dir"]
    os.makedirs(tdir, mode=0o700, exist_ok=True)
    os.chmod(tdir, 0o700)
    tokens = {}
    tpath = os.path.join(tdir, cfg["tokens_file"])
    if os.path.exists(tpath):
        try:
            with open(tpath, encoding="utf-8") as f:
                tokens.update(json.load(f))
        except ValueError:
            pass
    for seat in cfg["seats"]:
        role = seat["role"]
        fpath = os.path.join(tdir, seat.get("token_file", role + ".token"))
        guest = seat.get("guest", False)
        force = args.force and not guest
        if guest and os.path.exists(fpath):
            with open(fpath, encoding="utf-8") as f:
                tok = f.read().strip()
        elif role in tokens and not force:
            tok = tokens[role]
        elif os.path.exists(fpath) and not force:
            with open(fpath, encoding="utf-8") as f:
                tok = f.read().strip()
        else:
            tok = secrets.token_urlsafe(32)
        tokens[role] = tok
        state = "written" if write_private(fpath, (tok + "\n").encode(), force) else "kept"
        if guest:
            added = board.enroll_guest(role, tok, board.now() + args.guest_days * 86400)
            state = "enrolled" if added else "registration unchanged"
        print(f"{role}: {fpath} ({state})")
    write_private(tpath, (json.dumps(tokens, indent=2) + "\n").encode(), True)
    print(f"tokens file: {tpath}")
    if (cfg.get("session_tickets") or {}).get("enabled", True):
        kpath = os.path.join(tdir, cfg["seat_key_file"])
        state = "written" if write_private(kpath, secrets.token_bytes(32), args.force) else "kept"
        print(f"session ticket key: {kpath} ({state})")


if __name__ == "__main__":
    main()
