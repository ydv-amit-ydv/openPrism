"""Portal mode: a host (Tessera) decides who may use OpenPrism; no own accounts or passwords."""
import json
import time

from helpers import H, b64, wrap
from openprism.app import create_app
from openprism.portal import Portal
from openprism.store import Store

SECRET = "s" * 40


def make(tmp_path, admin=False):
    store = Store(tmp_path / "openprism.db")
    if admin:
        store.setup("root", "root password 123")
    portal = Portal(SECRET, "Tessera", 47913)
    app = create_app(store=store, portal=portal)
    app.testing = True
    return app.test_client(), store, portal


def enter(c, portal, user):
    return c.get("/portal/enter?t=" + portal.make_ticket(user))


def sync(c, portal, users, ts=None, sig=None):
    raw = json.dumps({"users": users, "ts": ts or time.time()}).encode()
    return c.post("/api/portal/sync", data=raw, headers={**H, "Content-Type": "application/json",
                                                          "X-Portal-Signature": sig or portal.sign_sync(raw)})


def test_no_setup_needed_and_no_own_accounts(tmp_path):
    c, store, portal = make(tmp_path)
    st = c.get("/api/status").get_json()
    assert st["setup"] and not st["registration"] and st["portal"] == {"name": "Tessera", "port": 47913}
    for path in ("/api/auth/register", "/api/auth/login", "/api/auth/reset-request"):
        r = c.post(path, json={"username": "amy", "auth": "x" * 43}, headers=H)
        assert r.status_code == 403 and r.get_json()["portal"]["name"] == "Tessera"


def test_ticket_enters_once_and_makes_account_without_keys(tmp_path):
    c, store, portal = make(tmp_path)
    t = portal.make_ticket("amy")
    r = c.get("/portal/enter?t=" + t)
    assert r.status_code == 303 and r.headers["Location"] == "/"
    me = c.get("/api/auth/me").get_json()
    assert me["auth"] and me["username"] == "amy" and me["keys"]["keyState"] == "none" and me["portal"]["name"] == "Tessera"
    c2 = create_app(store=store, portal=portal).test_client()
    assert c2.get("/portal/enter?t=" + t).status_code == 403          # used once already


def test_bad_tickets(tmp_path):
    c, store, portal = make(tmp_path)
    other = Portal("o" * 40)
    assert c.get("/portal/enter?t=" + other.make_ticket("amy")).status_code == 403   # wrong secret
    assert c.get("/portal/enter?t=" + portal.make_ticket("amy", ttl=-5)).status_code == 403   # expired
    assert c.get("/portal/enter?t=" + portal.make_ticket("amy", ttl=3600)).status_code == 403  # too long-lived
    body, sig = portal.make_ticket("amy").split(".")
    assert c.get(f"/portal/enter?t={body[:-2]}xx.{sig}").status_code == 403          # tampered
    assert c.get("/portal/enter?t=garbage").status_code == 403
    assert c.get("/api/auth/me").get_json()["auth"] is False


def test_admin_name_refused(tmp_path):
    c, store, portal = make(tmp_path, admin=True)
    assert enter(c, portal, "root").status_code == 409


def test_keys_first_time_then_forgot(tmp_path):
    c, store, portal = make(tmp_path)
    enter(c, portal, "amy")
    k = {"auth": b64(32), "salt": b64(16), "wrappedKey": wrap()}
    assert c.post("/api/auth/portal-keys", json=k, headers=H).status_code == 400      # first time needs a recovery key
    rec = wrap()
    me = c.post("/api/auth/portal-keys", json={**k, "recoveryKey": rec}, headers=H).get_json()
    assert me["keys"]["keyState"] == "ok" and me["keys"]["recoveryKey"] == rec
    k2 = {"auth": b64(32), "salt": b64(16), "wrappedKey": wrap()}
    me = c.post("/api/auth/portal-keys", json=k2, headers=H).get_json()                 # forgot: new passphrase
    assert me["keys"]["wrappedKey"] == k2["wrappedKey"] and me["keys"]["recoveryKey"] == rec   # recovery kept
    anon = create_app(store=store, portal=portal).test_client()
    assert anon.post("/api/auth/portal-keys", json=k2, headers=H).status_code == 401


def test_existing_account_keeps_its_keys(tmp_path):
    store = Store(tmp_path / "openprism.db")
    store.setup("root", "root password 123")
    uid = store.create_user("bob", b64(32), b64(16), wrap(), wrap())
    before = store.get_user(uid)
    portal = Portal(SECRET, "Tessera")
    c = create_app(store=store, portal=portal).test_client()
    enter(c, portal, "bob")
    me = c.get("/api/auth/me").get_json()
    assert me["keys"]["keyState"] == "ok" and me["keys"]["wrappedKey"] == before["wrapped_key"]


def test_sync_disables_and_signs_out(tmp_path):
    c, store, portal = make(tmp_path)
    enter(c, portal, "amy")
    assert c.get("/api/auth/me").get_json()["auth"]
    assert sync(c, portal, ["amy"]).get_json()["disabled"] == 0
    assert sync(c, portal, ["zed"]).get_json()["disabled"] == 1
    assert c.get("/api/auth/me").get_json()["auth"] is False
    enter(c, portal, "amy")                                     # let in again by the portal: enabled
    assert c.get("/api/auth/me").get_json()["auth"]


def test_sync_refuses_bad_signature_or_old(tmp_path):
    c, store, portal = make(tmp_path)
    enter(c, portal, "amy")
    assert sync(c, portal, [], sig="0" * 64).status_code == 403
    assert sync(c, portal, [], ts=time.time() - 3600).status_code == 403
    assert c.get("/api/auth/me").get_json()["auth"]


def test_switching_user_ends_old_session(tmp_path):
    c, store, portal = make(tmp_path)
    enter(c, portal, "amy")
    enter(c, portal, "bob")
    assert c.get("/api/auth/me").get_json()["username"] == "bob"
    with store.conn() as con:
        assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


def test_off_without_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENPRISM_PORTAL_SECRET", raising=False)
    store = Store(tmp_path / "openprism.db")
    store.setup("root", "root password 123")
    c = create_app(store=store).test_client()
    assert c.get("/api/status").get_json()["portal"] is None
    assert c.get("/portal/enter?t=x").status_code == 404
    assert c.post("/api/portal/sync", data=b"{}", headers=H).status_code == 404
