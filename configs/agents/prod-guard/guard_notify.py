"""Approval notifications. A notification is only a pointer to the approval page.

It never carries the approval itself, so a spoofed or leaked notification grants
nothing: the page still needs the phone passkey, and WebAuthn binds the
signature to the configured origin, so a look-alike link cannot collect a
usable approval. By default the message holds only the short id and the link,
not the call or the reason, because the notifier is a third-party service.
"""
from __future__ import annotations

import json
import urllib.request

from guard_config import Notifier

TIMEOUT_SECONDS = 4


def build_message(short: str, url: str, reason: str, include_reason: bool) -> str:
    text = f"Prod write guard: approval requested ({short})."
    if include_reason and reason:
        text += f" {reason}."
    return f"{text} Review and approve with your passkey: {url}"


def send(notifier: Notifier, url: str, short: str, reason: str, opener=urllib.request.urlopen) -> bool:
    """Send one notification. Returns False when no notifier is configured."""
    if notifier.kind == "none":
        return False
    text = build_message(short, url, reason, notifier.include_reason)
    if notifier.kind == "ntfy":
        request = urllib.request.Request(notifier.url, data=text.encode("utf-8"), method="POST", headers={
            "Title": "Prod write approval", "Click": url, "Tags": "warning", "Priority": "high"})
    elif notifier.kind == "slack_webhook":
        body = json.dumps({"text": text}).encode("utf-8")
        request = urllib.request.Request(notifier.url, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
    else:
        raise ValueError(f"unknown notifier {notifier.kind}")
    with opener(request, timeout=TIMEOUT_SECONDS) as response:
        if not 200 <= response.status < 300:
            raise OSError(f"notifier returned HTTP {response.status}")
    return True
