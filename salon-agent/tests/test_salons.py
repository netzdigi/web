"""Neuen Salon anlegen: Kurzname automatisch, Adresse und Telefon werden gespeichert."""
from app.admin import slugify
from test_admin import PW, app, client, csrf, login  # noqa: F401  (Fixtures)


def test_slugify_transliterates_bulgarian():
    assert slugify("Студио Белла") == "studio-bella"
    assert slugify("Салон „Щастие“ 2") == "salon-shtastie-2"
    assert slugify("Nedko Nedkov") == "nedko-nedkov"
    assert slugify("!!!") == "salon"


def test_create_salon_with_auto_slug_and_address(client, db):
    login(client, "root@platform.bg")
    form = {"csrf": csrf(client, "/admin/salons"), "name": "Студио Роза", "slug": "",
            "address": "бул. „Цар Симеон Велики“ 135, Стара Загора", "phone": "0888 123 456",
            "email": "rosa@salon.bg", "password": "rosa-passwort-1"}
    assert "Салонът „Студио Роза“ е създаден" in client.post("/admin/salons", data=form).text
    s = db.get_salon_by_slug("studio-roza")
    assert s and s["settings"]["address"].startswith("бул. „Цар Симеон Велики“ 135") and s["settings"]["phone"] == "0888 123 456"
    # gleicher Name nochmal -> eindeutiger Kurzname
    form.update(csrf=csrf(client, "/admin/salons"), email="rosa2@salon.bg")
    client.post("/admin/salons", data=form)
    assert db.get_salon_by_slug("studio-roza-2")
    page = client.get("/admin/salons").text
    assert "Кратко име за линкове" in page and "data-address" in page
