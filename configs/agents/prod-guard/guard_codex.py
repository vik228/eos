"""Lossless Codex hook registration. Only the owned matcher group is edited."""
import json
import os
import shutil
import tempfile
from pathlib import Path


def members(text, start=0):
    decoder = json.JSONDecoder()
    i = start + 1
    while True:
        while text[i].isspace() or text[i] == ',':
            i += 1
        if text[i] == '}':
            return
        key, end = decoder.raw_decode(text, i)
        i = text.index(':', end) + 1
        while text[i].isspace():
            i += 1
        value, end = decoder.raw_decode(text, i)
        yield key, i, end, value
        i = end


def merge(text, entry, remove=False):
    """Keep every unrelated byte, including formatting and entry order."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError('hooks config must be an object')
    root = text.index('{')
    hooks = next((m for m in members(text, root) if m[0] == 'hooks'), None)
    if hooks is None:
        if remove:
            return text
        pos = root + 1
        return text[:pos] + '"hooks":{"PreToolUse":[' + json.dumps(entry) + ']}' + (',' if data else '') + text[pos:]
    if not isinstance(hooks[3], dict):
        raise ValueError('hooks must be an object')
    event = next((m for m in members(text, hooks[1]) if m[0] == 'PreToolUse'), None)
    if event is None:
        if remove:
            return text
        pos = hooks[1] + 1
        return text[:pos] + '"PreToolUse":[' + json.dumps(entry) + ']' + (',' if hooks[3] else '') + text[pos:]
    if not isinstance(event[3], list):
        raise ValueError('PreToolUse must be an array')
    token = json.dumps(entry)
    # Our insertion has a stable serialization. Refuse changed owned entries.
    if entry in event[3]:
        if not remove:
            return text
        start = text.find(token, event[1], event[2])
        if start < 0:
            raise ValueError('guard entry was reformatted; review it before uninstall')
        end = start + len(token)
        if text[end:end+1] == ',':
            end += 1
        elif text[start-1:start] == ',':
            start -= 1
        return text[:start] + text[end:]
    if remove:
        return text
    pos = event[1] + 1
    return text[:pos] + token + (',' if event[3] else '') + text[pos:]


def owned_entries(text, entry):
    """Registered entries that run the same guard command but differ in other settings."""
    data = json.loads(text)
    hooks = data.get('hooks') if isinstance(data, dict) else None
    groups = hooks.get('PreToolUse') if isinstance(hooks, dict) else None
    command = entry['hooks'][0]['command']
    return [g for g in groups if isinstance(g, dict) and g != entry and isinstance(g.get('hooks'), list)
            and len(g['hooks']) == 1 and isinstance(g['hooks'][0], dict)
            and g['hooks'][0].get('command') == command] if isinstance(groups, list) else []


def register(path, entry, remove=False, owner=None):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('refusing symlink hooks file')
    exists = path.exists()
    original = path.read_bytes().decode('utf-8') if exists else '{}\n'
    updated = original
    for old in owned_entries(original, entry):  # an earlier install's entry with other settings
        updated = merge(updated, old, remove=True)
    updated = merge(updated, entry, remove)
    if updated == original:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if exists:
        fd, backup = tempfile.mkstemp(prefix=path.name + '.backup.', dir=path.parent)
        os.close(fd)
        shutil.copy2(path, backup)
    fd, temporary = tempfile.mkstemp(prefix='.hooks-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(updated)
        os.chmod(temporary, path.stat().st_mode & 0o777 if exists else 0o644)
        if owner:
            os.chown(temporary, *owner)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
