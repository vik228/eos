#!/usr/bin/python3 -I
"""EXAMPLE, not installed by EOS: an AWS credential_process broker gated by the phone passkey.

The prod write guard is UX: it runs as your user, so a determined agent can find a
way around any static check. This broker is the real boundary. The admin profile has
no usable credentials of its own; its credentials come only from this broker, which:

1. runs as root through one narrow sudo rule, so the agent cannot read its source
   credentials, its ledger or its cache;
2. asks for the same phone passkey approval as the guard, over a challenge bound to
   (profile, role, duration, nonce, expiry);
3. on approval, assumes the admin role with root-only source credentials and returns
   short-lived credentials (default 15 minutes), cached root-only until they expire.

Setup sketch (adjust names; see adr/0008-phone-approval-for-prod-writes.md):

  /usr/local/libexec/eos-prod-guard-broker/          root:wheel 0755
      aws_credential_broker.py  (this file, 0755)    broker.json (0644)
  /var/db/eos-prod-guard-broker/                     root 0700: ledger, cache, aws/config, aws/credentials

  broker.json:
    {"aws_cli": "/usr/local/bin/aws",
     "aws_config_file": "/var/db/eos-prod-guard-broker/aws/config",
     "aws_credentials_file": "/var/db/eos-prod-guard-broker/aws/credentials",
     "profiles": {"example-prod-admin": {"source_profile": "broker-source",
                  "role_arn": "arn:aws:iam::123456789012:role/example-admin",
                  "duration_seconds": 900}}}

  /etc/sudoers.d/eos-prod-guard-broker (visudo -f):
    youruser ALL=(root) NOPASSWD: /usr/local/libexec/eos-prod-guard-broker/aws_credential_broker.py example-prod-admin

  ~/.aws/config:
    [profile example-prod-admin]
    credential_process = sudo -n /usr/local/libexec/eos-prod-guard-broker/aws_credential_broker.py example-prod-admin

Remove every long-lived admin key and SSO admin session from your own user, otherwise
the agent can skip the broker. The role's trust policy should allow only the broker's
source principal.
"""
import json
import os
import pwd
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

GUARD_DIR = Path("/usr/local/libexec/eos-prod-guard")
BROKER_DIR = Path(__file__).resolve().parent
LEDGER = Path("/var/db/eos-prod-guard-broker")
POLL_SECONDS = 180
MIN_CACHE_LEFT = 120


@contextmanager
def as_user(uid: int, gid: int):
    """Touch the user's state dir with the user's identity, so planted symlinks cannot reach root files."""
    if os.geteuid() != 0:
        yield
        return
    os.setegid(gid)
    os.seteuid(uid)
    try:
        yield
    finally:
        os.seteuid(0)
        os.setegid(0)


def credential_call(profile: str, spec: dict) -> tuple:
    return "aws-credential-process", {"profile": profile, "role_arn": spec["role_arn"],
                                      "duration_seconds": int(spec.get("duration_seconds", 900))}


def try_approved(state: Path, ledger: Path, call: tuple, passkey, now: float, io) -> bool:
    """True once when the user's state holds a valid phone approval for this call."""
    from guard_approval import action_id, challenge_for, read_json, record_use, stored_sign_count, valid_request
    from guard_webauthn import WebAuthnError, verify_assertion
    aid = action_id(*call)
    with io():
        entry = read_json(state / "pending" / f"{aid}.json")
    if not valid_request(entry, aid) or now >= entry["expires_at"] or (ledger / entry["nonce"]).exists():
        return False
    with io():
        assertion = read_json(state / "assertions" / f"{entry['nonce']}.json")
    if assertion is None:
        return False
    try:
        count = verify_assertion(passkey, assertion, challenge_for(aid, entry["nonce"], entry["expires_at"]),
                                 stored_sign_count(ledger, passkey))
    except WebAuthnError:
        return False
    if not record_use(ledger, entry["nonce"], passkey, count):
        return False
    with io():
        for path in (state / "assertions" / f"{entry['nonce']}.json", state / "pending" / f"{aid}.json"):
            try:
                path.unlink()
            except OSError:
                pass
    return True


def assume_role(broker: dict, spec: dict, session: str) -> dict:
    env = {"PATH": "/usr/bin:/bin", "AWS_CONFIG_FILE": broker["aws_config_file"],
           "AWS_SHARED_CREDENTIALS_FILE": broker["aws_credentials_file"]}
    out = subprocess.run([broker["aws_cli"], "sts", "assume-role", "--profile", spec["source_profile"],
                          "--role-arn", spec["role_arn"], "--role-session-name", session,
                          "--duration-seconds", str(int(spec.get("duration_seconds", 900))), "--output", "json"],
                         capture_output=True, text=True, env=env, timeout=30, check=True)
    creds = json.loads(out.stdout)["Credentials"]
    return {"Version": 1, "AccessKeyId": creds["AccessKeyId"], "SecretAccessKey": creds["SecretAccessKey"],
            "SessionToken": creds["SessionToken"], "Expiration": creds["Expiration"]}


def main(argv: list) -> int:
    if len(argv) != 1 or os.geteuid() != 0 or "SUDO_UID" not in os.environ:
        print("usage: sudo -n aws_credential_broker.py <profile>  (through the sudoers rule)", file=sys.stderr)
        return 2
    sys.path.insert(0, str(GUARD_DIR))
    from guard_approval import approval_ttl, request_approval, short_id, state_dir
    from guard_config import load_config
    from guard_engine import default_notify, load_passkey
    from guard_integrity import changeable_paths

    uid, gid = int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
    owner_writable = lambda p: (os.lstat(p).st_mode & 0o022) != 0  # noqa: E731 (root view: group/other write)
    problems = changeable_paths([GUARD_DIR, *GUARD_DIR.iterdir(), BROKER_DIR, *BROKER_DIR.iterdir()],
                                uid=uid, writable=owner_writable)
    if problems:
        print("broker refuses: " + "; ".join(problems[:5]), file=sys.stderr)
        return 2
    profile = argv[0]
    broker = json.loads((BROKER_DIR / "broker.json").read_text())
    spec = broker["profiles"].get(profile)
    cfg, passkey = load_config(GUARD_DIR / "config.json"), load_passkey(GUARD_DIR / "passkey.json")
    if spec is None or cfg.approval is None or passkey is None:
        print(f"broker: no approval setup for profile {profile}", file=sys.stderr)
        return 2
    LEDGER.mkdir(mode=0o700, exist_ok=True)
    cache = LEDGER / f"cache-{profile}.json"
    try:
        cached = json.loads(cache.read_text())
        expires = datetime.fromisoformat(cached["Expiration"].replace("Z", "+00:00")).timestamp()
        if expires - time.time() > MIN_CACHE_LEFT:
            print(json.dumps(cached))
            return 0
    except (OSError, ValueError, KeyError):
        pass
    user = pwd.getpwuid(uid)
    state = state_dir({})  # the shared system state dir of the install
    call = credential_call(profile, spec)
    io = lambda: as_user(uid, gid)  # noqa: E731
    if not try_approved(state, LEDGER, call, passkey, time.time(), io):
        with io():
            entry, created = request_approval(state, *call, f"admin credentials for {profile}",
                                              approval_ttl(cfg.approval.ttl_seconds, *call))
        url = f"{cfg.approval.origin}/r/{entry['nonce']}"
        if created:
            try:
                default_notify(cfg, url, short_id(entry["action_id"]), f"admin credentials for {profile}")
            except Exception:  # noqa: BLE001 - the link is also printed below
                pass
        print(f"Approve admin credentials for {profile} on your phone: {url}", file=sys.stderr)
        deadline = time.time() + POLL_SECONDS
        while not try_approved(state, LEDGER, call, passkey, time.time(), io):
            if time.time() > deadline:
                print("broker: not approved in time", file=sys.stderr)
                return 1
            time.sleep(2)
    creds = assume_role(broker, spec, f"eos-broker-{user.pw_name}")
    fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(creds, handle)
    print(json.dumps(creds))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
