"""GitHub sign-in and disconnect, against a fake GitHub and a fake password store: nothing here reaches github.com
or the store of the computer that runs the tests."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import keyring
import pytest
from playwright.sync_api import sync_playwright
from test_studio import call, studio  # noqa: F401 (the fixture)

from sitetailor import cli, github

TOKENS = ("ghu_FAKEACCESS", "ghr_FAKEREFRESH")


class FakeGitHub:
    def __init__(self):
        self.answers, self.asked, self.revoked, self.down = [], [], [], False  # answers: to the polls, in turn

    def reply(self, path: str, body: bytes):
        self.asked.append(path)
        if path == "/credentials/revoke":
            if not self.down:
                self.revoked += json.loads(body)["credentials"]
            return (500 if self.down else 202), {}
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        assert form["client_id"] == "Iv-test" and "client_secret" not in form
        if path == "/login/device/code":
            return 200, {"device_code": "secret-device-code", "user_code": "WDJB-MJHT", "interval": 0, "expires_in": 900}
        assert (form["device_code"], form["grant_type"]) == ("secret-device-code", "urn:ietf:params:oauth:grant-type:device_code")
        time.sleep(0.01)
        return 200, self.answers.pop(0) if self.answers else {"error": "authorization_pending"}

    def approve(self):
        self.answers.append({"access_token": TOKENS[0], "refresh_token": TOKENS[1], "expires_in": 28800,
                             "refresh_token_expires_in": 15897600, "token_type": "bearer", "scope": ""})


@pytest.fixture
def fake(monkeypatch):
    gh = FakeGitHub()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            status, out = gh.reply(self.path, self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(out).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(github, "WEB", url)
    monkeypatch.setattr(github, "API", url)
    monkeypatch.setenv("SITETAILOR_GITHUB_CLIENT_ID", "Iv-test")
    yield gh
    server.shutdown()
    server.server_close()


class Store:
    def __init__(self):
        self.kept, self.locked = {}, False

    def _open(self):
        if self.locked:
            raise keyring.errors.KeyringLocked("locked")

    def get_password(self, service, name):
        self._open()
        return self.kept.get((service, name))

    def set_password(self, service, name, value):
        self._open()
        self.kept[service, name] = value

    def delete_password(self, service, name):
        self._open()
        del self.kept[service, name]


@pytest.fixture
def store(monkeypatch):
    fake_store = Store()
    monkeypatch.setattr(github, "_store", lambda: fake_store)
    return fake_store


def until(check):
    for _ in range(500):
        if check():
            return
        time.sleep(0.01)
    raise AssertionError("did not happen")


def signed_in(account, gh):
    gh.approve()
    account.connect()
    until(lambda: account.status()["connected"])


def test_without_a_client_id_there_is_no_sign_in_and_the_store_is_not_touched(monkeypatch):
    monkeypatch.delenv("SITETAILOR_GITHUB_CLIENT_ID", raising=False)
    monkeypatch.setattr(github, "CLIENT_ID", "")
    monkeypatch.setattr(github, "_store", lambda: pytest.fail("looked for a password store"))
    assert github.Account().status() == {"available": False}
    with pytest.raises(ValueError, match="not set up"):
        github.Account().connect()


def test_sign_in_waits_for_the_owner_keeps_the_tokens_and_disconnect_removes_them(fake, store):
    account = github.Account()
    assert not account.status()["connected"] and not fake.asked  # nothing is sent until asked
    fake.answers = [{"error": "authorization_pending"}, {"error": "slow_down", "interval": 0}]
    got = account.connect()
    assert got["code"] == "WDJB-MJHT" and not got["connected"] and "secret-device-code" not in json.dumps(got)
    fake.approve()
    until(lambda: account.status()["connected"])
    saved = json.loads(store.kept[github.SERVICE, github.ENTRY])
    assert (saved["access_token"], saved["refresh_token"]) == TOKENS and saved["until"] > time.time()
    assert not any(t in json.dumps(account.status()) for t in TOKENS)
    assert github.Account().status()["connected"]  # still there after the studio is opened again
    got = github.Account().disconnect()
    assert (got["connected"], got["removed"], got["revoked"]) == (False, True, True)
    assert not store.kept and fake.revoked == list(TOKENS)


@pytest.mark.parametrize(("answer", "words"), [("access_denied", "cancelled on GitHub"), ("expired_token", "ran out"),
                                               ("something_new", "refused the sign-in")])
def test_a_refused_sign_in_is_said(fake, store, answer, words):
    account = github.Account()
    fake.answers = [{"error": answer}]
    account.connect()
    until(lambda: not account.status()["code"])
    assert words in account.status()["error"] and not store.kept


def test_cancel_stops_the_waiting(fake, store):
    account = github.Account()
    account.connect()
    got = account.disconnect()
    assert got["code"] is None and "removed" not in got
    fake.approve()
    time.sleep(0.1)
    assert not account.status()["connected"] and not store.kept


def test_without_a_password_store_the_tokens_stay_in_memory(fake, monkeypatch):
    monkeypatch.setattr(github, "_store", lambda: None)
    account = github.Account()
    signed_in(account, fake)
    assert account.status()["memory_only"] and not github.Account().status()["connected"]
    assert account.disconnect()["revoked"] and fake.revoked == list(TOKENS)
    assert not account.status()["connected"]


def test_a_store_that_refuses_and_a_github_that_is_down_are_said(fake, store):
    account = github.Account()
    signed_in(account, fake)
    store.locked, fake.down = True, True
    got = account.disconnect()
    assert (got["removed"], got["revoked"]) == (False, False) and "could not be read" in got["error"]
    store.locked = False
    got = account.disconnect()
    assert (got["removed"], got["revoked"], got["connected"]) == (True, False, False) and not store.kept


def test_only_the_password_stores_of_the_operating_system_are_used(monkeypatch):
    class Backend:
        pass

    def backend(module):
        return type("Keyring", (Backend,), {"__module__": module})()

    plain, system = backend("keyrings.alt.file"), backend("keyring.backends.SecretService")
    chain = backend("keyring.backends.chainer")
    chain.backends = [plain, system]
    for found, used in ((plain, None), (backend("keyring.backends.fail"), None), (backend("keyring.backends.null"), None),
                        (system, system), (chain, system)):
        monkeypatch.setattr(keyring, "get_keyring", lambda found=found: found)
        assert github._store() is used


def test_the_studio_signs_in_by_keyboard_and_keeps_tokens_off_the_page_and_the_disk(studio, fake, store, capsys):  # noqa: F811
    assert call(studio, "POST", "/api/github/connect", {}, Origin="http://evil.example")[0] == 403 and not fake.asked
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        seen = []
        page.on("response", lambda r: "/api/" in r.url and seen.append(r))
        page.goto(f"http://127.0.0.1:{studio.server_address[1]}/")
        page.get_by_role("button", name="Sign in with GitHub").press("Enter")
        page.get_by_text("WDJB-MJHT").wait_for()
        assert page.get_by_role("button", name="Cancel").evaluate("b => b === document.activeElement")
        fake.approve()
        page.get_by_text("Signed in to GitHub.").wait_for()
        page.get_by_role("button", name="Disconnect").press("Enter")
        page.get_by_role("link", name="your installed apps").wait_for()
        assert page.get_by_role("button", name="Sign in with GitHub").evaluate("b => b === document.activeElement")
        bodies = [r.text() for r in seen]
        html = page.content()
        browser.close()
    assert fake.revoked == list(TOKENS) and not store.kept
    written = "".join(f.read_text(errors="ignore") for f in cli.WORKSPACES.rglob("*") if f.is_file())
    assert not any(t in text for t in TOKENS for text in (*bodies, html, written, *capsys.readouterr()))
