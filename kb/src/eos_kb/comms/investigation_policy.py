"""Cached, administrator-owned investigation policy."""

import json
import re
import stat
import sys
from functools import cache
from pathlib import Path

POLICY_PATH = Path('/etc/eos/investigation-policy.json')


def trusted(path):
    # Only the platform's /etc alias is resolved; all other symlinks are rejected.
    base = Path('/private/etc') if sys.platform == 'darwin' else Path('/etc')
    target = base / path.relative_to('/etc')
    for item in (target, *target.parents):
        info = item.lstat()
        kind = stat.S_ISREG if item == target else stat.S_ISDIR
        if not kind(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return False
    return True


@cache
def load_policy(trust=trusted):
    def strings(items):
        return (isinstance(items, list) and all(isinstance(s, str) and s and not any(c in s for c in '*?[]\n')
                                               for s in items) and len(items) == len(set(items)))

    try:
        if not trust(POLICY_PATH):
            raise ValueError
        data = json.loads(POLICY_PATH.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError
        for profile, entry in data.items():
            if not profile or not isinstance(entry, dict) or set(entry) != {'servers', 'ask_types'}:
                raise ValueError
            if not isinstance(entry['servers'], dict) or not isinstance(entry['ask_types'], dict):
                raise ValueError
            if not all(isinstance(v, str) and v and '\n' not in v for v in entry['ask_types'].values()):
                raise ValueError
            for name, server in entry['servers'].items():
                if not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not isinstance(server, dict) or set(server) != {'tools', 'write_tools', 'kind', 'call_tools'}:
                    raise ValueError
                if (not strings(server['tools']) or not strings(server['write_tools'])
                        or set(server['tools']) & set(server['write_tools'])
                        or server['kind'] not in ('any', 'schema', 'cdc', 'logs', 'pr')
                        or not isinstance(server['call_tools'], dict)):
                    raise ValueError
                for tool, call in server['call_tools'].items():
                    if tool not in server['tools'] or not isinstance(call, dict) or set(call) != {'arg_keys', 'refs'}:
                        raise ValueError
                    if (not strings(call['arg_keys']) or 'ref' not in call['arg_keys']
                            or not isinstance(call['refs'], dict) or not strings(list(call['refs']))
                            or any(k not in ('any', 'schema', 'cdc', 'logs', 'pr') for k in call['refs'].values())):
                        raise ValueError
        return data, ''
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        return {}, 'investigation not checked: policy missing, invalid or untrusted'


def policy(profile='work'):
    data, reason = load_policy()
    entry = data.get(profile)
    return (entry, '') if entry and entry['servers'] else ({'servers': {}, 'ask_types': {}},
             reason or 'investigation not checked: profile has no investigation servers')
