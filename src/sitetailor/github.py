"""Optional GitHub sign-in for the studio: GitHub's device flow, and disconnect.

Nothing is sent until the owner presses a button. The tokens are kept in the operating system's password store,
or only in memory where there is none: never in a file, in workspaces/, in a log or on the studio page."""
import json
import os
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import keyring

# the public ID of the project's GitHub App; it is not a secret. Empty until the app exists, and then the studio offers no sign-in
CLIENT_ID = ""
WEB, API = "https://github.com", "https://api.github.com"
SERVICE, ENTRY = "SiteTailor GitHub", "tokens"
# password stores of the operating system. Any other keyring backend may write plain text to a file
STORES = ("keyring.backends.Windows", "keyring.backends.macOS", "keyring.backends.SecretService",
          "keyring.backends.libsecret", "keyring.backends.kwallet")
REFUSALS = {"access_denied": "The sign-in was cancelled on GitHub.",
            "expired_token": "The code ran out before it was used. Please try again.",
            "device_flow_disabled": "The GitHub App does not allow this way of signing in: device flow is off.",
            "incorrect_client_credentials": "GitHub does not know this client ID."}


def client_id() -> str:
    return os.environ.get("SITETAILOR_GITHUB_CLIENT_ID", "").strip() or CLIENT_ID


def _store():
    """The operating system's password store, or None. A chain of backends is not used as a whole:
    when its first one fails to save, it goes on to the next, whatever that is."""
    try:
        found = keyring.get_keyring()
        return next((k for k in getattr(found, "backends", [found]) if type(k).__module__ in STORES), None)
    except Exception:  # noqa: BLE001 (a broken store is the same as no store)
        return None


def _post(url: str, data: bytes, kind: str) -> dict:
    request = Request(url, data, {"Accept": "application/json", "Content-Type": kind, "User-Agent": "SiteTailor"})
    with urlopen(request, timeout=20) as r:
        body = r.read()
    return json.loads(body) if body.strip() else {}


def _oauth(path: str, **fields: str) -> dict:
    return _post(WEB + path, urlencode(fields).encode(), "application/x-www-form-urlencoded")


class _SignIn:
    """One sign-in that waits for the owner to type the code on GitHub."""

    def __init__(self, got: dict):
        self.code, self.device = str(got["user_code"]), str(got["device_code"])
        self.interval, self.ends = int(got.get("interval", 5)), time.monotonic() + int(got.get("expires_in", 900))
        self.cancelled = threading.Event()


class Account:
    def __init__(self):
        self.lock = threading.RLock()
        self.memory: dict | None = None  # the tokens, where there is no password store
        self.waiting: _SignIn | None = None
        self.error = ""

    def _saved(self) -> dict | None:
        """What the password store holds. Raises where the store cannot be read."""
        store = _store()
        text = store and store.get_password(SERVICE, ENTRY)
        if not text:
            return None
        try:
            saved = json.loads(text)
        except ValueError:
            return {}  # not readable, but still there to be removed
        return saved if isinstance(saved, dict) else {}

    def status(self) -> dict:
        """What the studio page may know. Never a token."""
        if not client_id():
            return {"available": False}
        with self.lock:
            try:
                # not while waiting: the page asks every two seconds, and a locked store would ask to be opened each time
                tokens, problem = self.memory or (None if self.waiting else self._saved()), ""
            except Exception:  # noqa: BLE001 (locked or broken store)
                tokens, problem = None, "The password store of this computer could not be read. Is it locked?"
            connected = bool(tokens and tokens.get("access_token") and (tokens.get("until") is None or tokens["until"] > time.time()))
            return {"available": True, "connected": connected, "memory_only": _store() is None or self.memory is not None,
                    "code": self.waiting and self.waiting.code, "url": WEB + "/login/device", "error": self.error or problem}

    def connect(self) -> dict:
        """Ask GitHub for a code for the owner to type there, then wait for it in the background."""
        if not client_id():
            raise ValueError("Signing in to GitHub is not set up yet.")
        try:
            got = _oauth("/login/device/code", client_id=client_id())
            attempt = _SignIn(got)
        except HTTPError as e:
            raise ValueError(f"GitHub did not start the sign-in (error {e.code}). Is the client ID right?") from e
        except (OSError, HTTPException) as e:
            raise ValueError("GitHub could not be reached. Check the internet connection and try again.") from e
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError("GitHub did not start the sign-in. The client ID may be wrong, or device flow is off in the app.") from e
        with self.lock:
            self._cancel()
            self.waiting, self.error = attempt, ""
        threading.Thread(target=self._wait, args=(attempt, client_id()), daemon=True).start()
        return self.status()

    def _cancel(self) -> None:
        if self.waiting:
            self.waiting.cancelled.set()
            self.waiting = None

    def _wait(self, attempt: _SignIn, app: str) -> None:
        error = REFUSALS["expired_token"]
        while time.monotonic() < attempt.ends and not attempt.cancelled.wait(attempt.interval):
            try:
                got = _oauth("/login/oauth/access_token", client_id=app, device_code=attempt.device,
                             grant_type="urn:ietf:params:oauth:grant-type:device_code")
            except (OSError, HTTPException, ValueError):
                continue  # offline for a moment
            if got.get("access_token"):
                return self._keep(attempt, got)
            if got.get("error") == "slow_down":
                attempt.interval = int(got.get("interval", attempt.interval + 5))
            elif got.get("error") != "authorization_pending":
                error = REFUSALS.get(got.get("error"), "GitHub refused the sign-in. Please try again.")
                break
        with self.lock:
            if self.waiting is attempt:
                self.waiting, self.error = None, error

    def _keep(self, attempt: _SignIn, got: dict) -> None:
        lasts = got.get("refresh_token_expires_in") or got.get("expires_in")  # without either, until it is removed
        tokens = {"access_token": got["access_token"], "refresh_token": got.get("refresh_token"),
                  "until": time.time() + int(lasts) if lasts else None}
        with self.lock:
            if self.waiting is not attempt:  # cancelled while GitHub was answering
                self._revoke(tokens)
                return
            self.waiting = None
            try:
                _store().set_password(SERVICE, ENTRY, json.dumps(tokens))
                self.memory = None
            except Exception:  # noqa: BLE001 (no store, or it refused: memory only, never a file)
                self.memory = tokens

    def _revoke(self, *found: dict | None) -> bool:
        """Ask GitHub to make the tokens useless. This call takes no sign-in of its own."""
        tokens = [t for x in found if x for t in (x.get("access_token"), x.get("refresh_token")) if t]
        try:
            if tokens:
                _post(API + "/credentials/revoke", json.dumps({"credentials": tokens}).encode(), "application/json")
        except (OSError, HTTPException, ValueError):
            return False
        return True

    def disconnect(self) -> dict:
        """Stop a waiting sign-in, delete the tokens here, then ask GitHub to revoke them."""
        with self.lock:
            self._cancel()
            memory, self.memory, self.error = self.memory, None, ""
            saved, removed = None, True
            try:
                saved = self._saved()
                if saved is not None:
                    _store().delete_password(SERVICE, ENTRY)
            except Exception:  # noqa: BLE001
                removed = False
        if removed and not (memory or saved is not None):
            return self.status()  # only a waiting sign-in was stopped: there is nothing to report
        # what could not be read could not be revoked either
        revoked = self._revoke(memory, saved) and (removed or saved is not None)
        return self.status() | {"removed": removed, "revoked": revoked}
