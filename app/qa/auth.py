"""Sign-in for the Quality Assurance workspace: usernames and sessions.

Username only, by decision of the QA team (no passwords, no Google sign-in
until hosting is decided). It identifies who is working, so scores and edits
are saved under the right name; it does not prove identity, since anyone who
knows a username can use it.

- Usernames are made from staff names: "Raphael Junior Mensah" -> "raphael.mensah".
- A session is a random token in an HttpOnly cookie; only its SHA-256 hash is
  stored, so a copy of the database can't be used to take over a session.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import unicodedata

SESSION_COOKIE = "qa_session"
SESSION_HOURS = 12          # one working day; then sign in again


def make_username(name: str, taken: set[str]) -> str:
    """firstname.lastname in plain lowercase letters, numbered if already taken."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z0-9]+", plain)
    if not words:
        raise ValueError("A username needs letters in the name.")
    base = ".".join([words[0], words[-1]] if len(words) > 1 else words)
    username, n = base, 2
    while username in taken:
        username, n = f"{base}{n}", n + 1
    return username


def new_session_token() -> tuple[str, str]:
    """(token for the cookie, hash to store)."""
    token = secrets.token_urlsafe(32)
    return token, token_hash(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
