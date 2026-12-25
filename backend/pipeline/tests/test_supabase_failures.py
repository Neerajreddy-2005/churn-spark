"""Supabase calls that go wrong: no half-created users, no half-applied migrations, no leaked keys."""
import io
import urllib.error

import pytest

from src.config import supabase as cfg
from src.integration import supabase_admin as admin
from src.integration import supabase_api as api
from src.integration import supabase_migrate as migrate
from tests.test_worker_failures import FakeConnection, never


@pytest.fixture
def accounts(monkeypatch):
    """Sign-in accounts created and deleted through the admin API."""
    log = []
    monkeypatch.setattr(admin, "admin_create_user", lambda email, password: log.append("created") or "u1")
    monkeypatch.setattr(admin, "admin_delete_user", lambda user_id: log.append(f"deleted {user_id}"))
    return log


@pytest.mark.parametrize("create, found", [
    (lambda: admin.create_user(None, "a@example.com", "org"), [["1"]]),   # the organisation exists
    (lambda: admin.create_platform_admin(None, "a@example.com"), []),     # the email is free
])
def test_no_account_is_left_when_its_row_cannot_be_saved(accounts, monkeypatch, create, found):
    def insert_fails(*args):
        raise RuntimeError("insert failed")
    monkeypatch.setattr(admin, "query", lambda *args: found)
    monkeypatch.setattr(admin, "execute", insert_fails)
    with pytest.raises(RuntimeError, match="insert failed"):
        create()
    assert accounts == ["created", "deleted u1"]


@pytest.mark.parametrize("create, found, message", [
    (lambda: admin.create_user(None, "a@example.com", "org"), [], "Unknown org id"),
    (lambda: admin.create_platform_admin(None, "a@example.com"), [["1"]], "already registered"),
])
def test_a_refused_request_creates_no_account(accounts, monkeypatch, create, found, message):
    monkeypatch.setattr(admin, "query", lambda *args: found)
    monkeypatch.setattr(admin, "execute", never)
    with pytest.raises(ValueError, match=message):
        create()
    assert not accounts


def test_a_failed_migration_is_rolled_back_and_not_recorded(monkeypatch):
    def execute(conn, sql, params=()):
        conn.calls.append(sql.split()[0])
        raise RuntimeError("syntax error")
    monkeypatch.setattr(migrate, "execute", execute)
    conn = FakeConnection()
    with pytest.raises(RuntimeError):
        migrate.JdbcExecutor(conn).apply("0099_bad.sql", "create nonsense")
    assert conn.calls == ["autocommit False", "create", "rollback", "autocommit True"]


@pytest.fixture
def server(monkeypatch):
    """Replaces the network; .answer is returned or raised, .requests are the calls made."""
    monkeypatch.setenv("SUPABASE_URL", "https://project.example.com/")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon-key-value")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-key-value")
    monkeypatch.setattr(api, "admin_auth_form", None)

    class Server:
        def __init__(self):
            self.requests, self.answer = [], None

        def urlopen(self, req, timeout):
            assert timeout == api.TIMEOUT_SECONDS
            self.requests.append(req)
            answer = self.answer(req) if callable(self.answer) else self.answer
            if isinstance(answer, Exception):
                raise answer
            body = io.BytesIO(answer)
            body.status = 200
            return body

    fake = Server()
    monkeypatch.setattr(api.urllib.request, "urlopen", fake.urlopen)
    return fake


def http_error(code, body=b'{"message": "no"}'):
    return urllib.error.HTTPError("https://project.example.com", code, "error", {}, io.BytesIO(body))


def test_http_errors_are_returned_and_network_errors_hide_the_key(server):
    server.answer = http_error(403)
    assert api.rest_select("uploads", "token") == (403, {"message": "no"})
    server.answer = urllib.error.URLError("cannot reach host with anon-key-value")
    with pytest.raises(api.SupabaseError) as e:
        api.rest_select("uploads", "token")
    assert "cannot reach host" in str(e.value) and "anon-key-value" not in str(e.value)


def test_admin_calls_fall_back_to_the_bearer_form_and_remember_it(server):
    server.answer = lambda req: b'{"id": "u1"}' if req.has_header("Authorization") else http_error(401)
    assert api.admin_create_user("a@example.com", "pw") == "u1"
    assert api.admin_create_user("b@example.com", "pw") == "u1"
    assert [r.has_header("Authorization") for r in server.requests] == [False, True, True]


def test_a_new_session_token_is_masked_in_later_messages(server, monkeypatch):
    monkeypatch.setattr(cfg, "_runtime_secrets", set())
    server.answer = b'{"access_token": "opaque-session-token"}'
    assert api.sign_in("a@example.com", "pw") == "opaque-session-token"
    assert "opaque-session-token" not in cfg.redact("failed for opaque-session-token")


def test_a_refused_sign_in_is_an_error(server):
    server.answer = http_error(400, b'{"error": "invalid_grant"}')
    with pytest.raises(api.SupabaseError, match="sign in failed: HTTP 400"):
        api.sign_in("a@example.com", "wrong")


def test_downloads_are_not_decoded(server):
    server.answer = b'{"a": 1}\xff'
    assert api.storage_download_bytes("uploads", "org/my file.csv", "key") == (200, b'{"a": 1}\xff')
    assert server.requests[0].full_url.endswith("/uploads/org/my%20file.csv")
