"""Owner-scoped browser session identifiers shared with the cleanup hook."""
import hashlib
import re


def session_id(owner, request_id, explicit=None):
    raw = str(explicit or "").strip() or str(request_id)[:8]
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", raw):
        raw = "session-" + hashlib.sha256(raw.encode()).hexdigest()[:24]
    if owner:
        scope = hashlib.sha256(str(owner).encode()).hexdigest()[:24]
        return f"jaynet-{scope}-{raw}"
    return raw if explicit else f"jaynet-{raw}"
