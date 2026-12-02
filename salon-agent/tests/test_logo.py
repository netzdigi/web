"""Salon-Logo: Upload in den Einstellungen, öffentliche Adresse, Anzeige in E-Mails."""
import io
import re

from PIL import Image

from conftest import local
from test_admin import PW, app, client, csrf, login  # noqa: F401  (Fixtures)


def png_bytes(w=1200, h=800, color=(200, 160, 90, 255)):
    buf = io.BytesIO()
    Image.new("RGBA", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def upload(client, data, name="logo.png", mime="image/png"):
    return client.post("/admin/settings/logo", data={"csrf": csrf(client, "/admin/settings")},
                       files={"logo": (name, data, mime)})


def test_logo_upload_resize_serve_and_delete(client, db, salon_id):
    login(client)
    page = upload(client, png_bytes()).text
    assert "Логото е запазено" in page
    v = db.get_salon(salon_id)["settings"]["logo_version"]
    assert f'/logo/{salon_id}.png?v={v}' in page  # Vorschau in den Einstellungen und in der Leiste
    r = client.get(f"/logo/{salon_id}.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    img = Image.open(io.BytesIO(r.content))
    assert max(img.size) == 512  # verkleinert
    # Einstellungen speichern verliert das Logo nicht
    client.post("/admin/settings", data={"csrf": csrf(client, "/admin/settings"), "name": "Студио Белла"})
    assert db.get_salon(salon_id)["settings"]["logo_version"] == v
    client.post("/admin/settings/logo/delete", data={"csrf": csrf(client, "/admin/settings")})
    assert "logo_version" not in db.get_salon(salon_id)["settings"]
    assert client.get(f"/logo/{salon_id}.png").status_code == 404


def test_logo_rejects_non_images(client, db, salon_id):
    login(client)
    assert "Това не е изображение" in upload(client, b"<svg onload=alert(1)>", "x.svg", "image/svg+xml").text
    assert "Това не е изображение" in upload(client, b"%PDF-1.4 fake", "x.pdf", "application/pdf").text
    assert "logo_version" not in db.get_salon(salon_id)["settings"]


def test_logo_appears_in_customer_email(client, db, tenant, salon_id, sender, registry):
    login(client)
    upload(client, png_bytes(300, 300))
    v = db.get_salon(salon_id)["settings"]["logo_version"]
    t = registry.get(salon_id)
    c = db.get_or_create_customer(salon_id, "facebook", "lg", "Ива")
    db.update_customer(c["id"], salon_id, email="iva@abv.bg")
    sender.sent.clear()
    assert t.booking.book(db.get_customer(c["id"], salon_id), t.booking.find_service("Педикюр"), local(2026, 12, 10, 15)).ok
    mail = [m for m in sender.sent if m["channel"] == "email" and m["to"] == "iva@abv.bg"][0]
    assert f'src="https://test.example/logo/{salon_id}.png?v={v}"' in mail["html"]
