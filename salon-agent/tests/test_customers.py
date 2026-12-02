"""Kundenkarte: letzter Besuch, Leistung, Name, Telefon zum Anrufen."""
import re

from conftest import local, make_salon
from test_admin import app, client, csrf, login  # noqa: F401  (Fixtures)

from app.admin import tel_href


def visit(db, tenant, salon_id, uid, name, phone, *slots):
    c = db.get_or_create_customer(salon_id, "facebook", uid, name)
    db.update_customer(c["id"], salon_id, phone=phone)
    c = db.get_customer(c["id"], salon_id)
    ids = []
    for service, start in slots:
        r = tenant.booking.book(c, tenant.booking.find_service(service), start)
        assert r.ok, r.message
        ids.append(r.booking_id)
    return c, ids


def test_tel_links():
    assert tel_href("0888 123 456") == "tel:+359888123456"
    assert tel_href("+49 151 2345678") == "tel:+491512345678"
    assert tel_href("") == "" and tel_href("няма") == ""


def test_list_shows_last_visit_service_and_callable_phone(client, db, tenant, salon_id, clock):
    c, _ = visit(db, tenant, salon_id, "m1", "Мария Петрова", "0888 123 456",
                 ("Педикюр", local(2026, 12, 8, 10)), ("Маникюр с гел лак", local(2026, 12, 9, 11)),
                 ("Педикюр", local(2026, 12, 17, 15)))
    clock.advance(days=3)  # 10. Dezember: 8. und 9. sind vorbei, 17. kommt noch
    login(client)
    page = client.get("/admin/customers").text
    assert f'href="/admin/customers/{c["id"]}"' in page
    assert 'href="tel:+359888123456"' in page
    row = page[page.index("Мария Петрова"):page.index("</tr>", page.index("Мария Петрова"))]
    assert "Маникюр с гел лак" in row and "9 декември" in row and "17 декември" in row


def test_customer_card(client, db, tenant, salon_id, clock):
    c, ids = visit(db, tenant, salon_id, "m2", "Ана Иванова", "0899 111 222",
                   ("Педикюр", local(2026, 12, 8, 10)), ("Педикюр", local(2026, 12, 9, 10)),
                   ("Маникюр с гел лак", local(2026, 12, 10, 12)))
    tenant.booking.cancel(ids[2], by="salon", reason="болна служителка")
    clock.advance(days=4)
    login(client)
    page = client.get(f"/admin/customers/{c['id']}").text
    assert "Ана Иванова" in page and 'href="tel:+359899111222"' in page and "0899 111 222" in page
    assert "Последно посещение" in page and "9 декември" in page and "преди 2 дни" in page
    assert "най-често: Педикюр" in page and "1 отказан" in page and "болна служителка" in page
    # Daten ändern
    client.post(f"/admin/customers/{c['id']}", data={"csrf": csrf(client, f"/admin/customers/{c['id']}"),
                                                       "name": "Ана Иванова-Петрова", "phone": "0899 111 333", "email": "ana@abv.bg"})
    c2 = db.get_customer(c["id"], salon_id)
    assert c2["name"] == "Ана Иванова-Петрова" and c2["phone"] == "0899 111 333" and c2["email"] == "ana@abv.bg"


def test_other_salons_customer_is_hidden(client, db):
    other = make_salon(db, "lili", "Студио Лили")
    foreign = db.get_or_create_customer(other, "facebook", "x", "Чужда")
    login(client)
    assert client.get(f"/admin/customers/{foreign['id']}").status_code == 404
    t = csrf(client, "/admin/customers")
    assert client.post(f"/admin/customers/{foreign['id']}", data={"csrf": t, "name": "X"}).status_code == 404
    assert db.get_customer(foreign["id"], other)["name"] == "Чужда"
