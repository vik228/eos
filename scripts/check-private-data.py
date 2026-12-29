#!/usr/bin/env python3
"""Check files without printing private matches. Local terms are literal, one per line."""
import ipaddress
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
private = root / '.privacy-words.local'
try:
    words = [line.strip().casefold() for line in private.read_text().splitlines() if line.strip()]
except FileNotFoundError:
    print('privacy check: .privacy-words.local missing; generic checks still run', file=sys.stderr)
    words = []
except (OSError, UnicodeError):
    sys.exit('privacy check: cannot read .privacy-words.local')
email = re.compile(r'[\w.+-]+@([\w.-]+\.[A-Za-z]{2,})')
home = re.compile(r'/(?:Users|home)/([^/\s`"\\\']+)')
fake_home = re.compile(r'\$(?:[A-Za-z_]\w*|\{[A-Za-z_][\w.]*\})/home(?=/|[\s"\\\']|$)')
cloud = re.compile(r'\b[\w.-]+\.(?:amazonaws\.com|cloudfront\.net|cloudapp\.azure\.com|'
                   r'azurewebsites\.net|compute\.googleusercontent\.com)\b', re.I)
address = re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])|(?<![\w:])[0-9a-fA-F]*:[0-9a-fA-F:]+(?![\w:])')


def public_address(value):
    try:
        ip = ipaddress.ip_address(value)
        return ip.is_global and not ip.is_multicast and not ip.is_reserved
    except ValueError:
        return False


def generic_match(line):
    scan = fake_home.sub('$temporary_home', line)
    bad_home = any(m[1] not in ('you', 'user', 'example') and not re.fullmatch(
        r'(?:<[^<>]+>|\{[A-Za-z_][\w.]*\})[.,:;)]?', m[1]) for m in home.finditer(scan))
    bad_email = any(not (m[1] in ('example.com', 'example.org', 'example.net')
                        or m[1].endswith(('.example', '.invalid', '.test'))
                        or re.fullmatch(r'\d+\.plist', m[1])) for m in email.finditer(line))
    return bad_home or bad_email or cloud.search(line) or any(public_address(m[0]) for m in address.finditer(line))


failed = False
for name in sys.argv[2:]:
    try:
        text = Path(name).read_text()
    except UnicodeError:
        continue
    for number, line in enumerate(text.splitlines(), 1):
        if generic_match(line) or any(word in line.casefold() for word in words):
            location = Path(name).resolve().relative_to(root.resolve())
            print(f'privacy check: {location}:{number}', file=sys.stderr)
            failed = True
sys.exit(int(failed))
