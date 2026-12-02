from app.db import Database, hash_password, verify_password
from conftest import make_salon


def test_password_hashing():
    h = hash_password("geheim-123456")
    assert h.startswith("scrypt$") and "geheim" not in h
    assert verify_password("geheim-123456", h)
    assert not verify_password("falsch", h)


def test_tokens_are_encrypted_at_rest(db):
    sid = make_salon(db, page_token="super-secret-token")
    raw = db.one("SELECT secrets FROM salons WHERE id = ?", (sid,))["secrets"]
    assert "super-secret-token" not in raw
    assert db.get_salon(sid)["secrets"]["meta_page_token"] == "super-secret-token"
    # anderer Schlüssel -> nicht lesbar
    other = Database(":memory:", "anderer-" + "k" * 40)
    assert other.decrypt(raw) == ""
    # leere Eingabe überschreibt vorhandenes Token nicht
    db.update_salon_channels(sid, {}, {"meta_page_token": ""})
    assert db.get_salon(sid)["secrets"]["meta_page_token"] == "super-secret-token"


def test_login_lockout_after_10_failures(db):
    db.create_user("a@b.bg", "richtig-123456", "superadmin")
    for _ in range(9):
        assert db.authenticate("a@b.bg", "falsch")[1] == "invalid"
    assert db.authenticate("a@b.bg", "falsch")[1] == "locked"
    assert db.authenticate("a@b.bg", "richtig-123456") == (None, "locked")


def test_customers_are_isolated_per_salon(db):
    a = make_salon(db, "a", "A")
    b = make_salon(db, "b", "B")
    ca = db.get_or_create_customer(a, "facebook", "same-id", "Ана")
    cb = db.get_or_create_customer(b, "facebook", "same-id", "Бети")
    assert ca["id"] != cb["id"]
    assert db.get_customer(ca["id"], b) is None
    db.update_customer(ca["id"], b, name="Hack")
    assert db.get_customer(ca["id"], a)["name"] == "Ана"


def test_base_url_falls_back_to_render_address(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://salon-asistent.onrender.com/")
    assert Settings.from_env(read_dotenv=False).base_url == "https://salon-asistent.onrender.com"
    monkeypatch.setenv("BASE_URL", "https://app.salonasistent.bg")
    assert Settings.from_env(read_dotenv=False).base_url == "https://app.salonasistent.bg"
