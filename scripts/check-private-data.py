#!/usr/bin/env python3
"""Check files without printing private matches. Local terms are literal, one per line."""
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
home = re.compile(r'/(?:Users|home)/(?!you(?:/|\b)|user(?:/|\b)|example(?:/|\b))[^/\s`"\']+')
failed = False
for name in sys.argv[2:]:
    try:
        text = Path(name).read_text()
    except UnicodeError:
        continue
    bad_email = any(not (m[1] in ('example.com', 'example.org', 'example.net') or m[1].endswith('.example'))
                    for m in email.finditer(text))
    if home.search(text) or bad_email or any(word in text.casefold() for word in words):
        print('privacy check: identity data found in ' + str(Path(name).relative_to(root)), file=sys.stderr)
        failed = True
sys.exit(int(failed))
