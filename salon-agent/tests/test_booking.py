import threading
from datetime import datetime, timedelta

from app.db import iso
from conftest import local


def svc(tenant, name="Маникюр с гел лак"):
    return tenant.booking.find_service(name)


def customer(db, salon_id, channel="facebook", uid="u1", **fields):
    c = db.get_or_create_customer(salon_id, channel, uid, fields.pop("name", "Мария"))
    if fields:
        db.update_customer(c["id"], salon_id, **fields)
    return db.get_customer(c["id"], salon_id)


def test_booking_creates_event_confirmations_and_followup(db, tenant, salon_id, sender):
    c = customer(db, salon_id, phone="0888 123 456", email="maria@test.bg")
    result = tenant.booking.book(c, svc(tenant), local(2026, 12, 8, 15))
    assert result.ok
    events = tenant.calendar.events
    assert len(events) == 1 and events[0].private["source"] == "salon-agent"
    assert events[0].end - events[0].start == timedelta(minutes=90)
    channels = sorted(m["channel"] for m in sender.sent)
    assert channels == ["email", "email", "sms"]  # Kundin: SMS + E-Mail, Studio: E-Mail
    assert any(m["channel"] == "email" and m["to"] == "owner@salon.test" for m in sender.sent)
    fu = db.one("SELECT * FROM followups WHERE booking_id = ?", (result.booking_id,))
    assert fu["due_at"].startswith("2026-12-08T19:00")


def test_double_booking_is_prevented(db, tenant, salon_id):
    c = customer(db, salon_id)
    assert tenant.booking.book(c, svc(tenant), local(2026, 12, 8, 15)).ok
    second = tenant.booking.book(c, svc(tenant), local(2026, 12, 8, 16))  # überschneidet 15:00–16:30
    assert not second.ok and "зает" in second.message


def test_booking_rules(db, tenant, salon_id, clock):
    c = customer(db, salon_id)
    assert not tenant.booking.book(c, svc(tenant), local(2026, 12, 13, 12)).ok  # Sonntag
    assert not tenant.booking.book(c, svc(tenant), local(2026, 12, 7, 18)).ok   # 18:00+90 > 19:00
    assert not tenant.booking.book(c, svc(tenant), local(2026, 12, 7, 9)).ok    # < 2 h Vorlauf
    assert not tenant.booking.book(c, svc(tenant), local(2027, 6, 1, 10)).ok    # zu weit voraus


def test_concurrent_bookings_only_one_wins(db, tenant, salon_id):
    customers = [customer(db, salon_id, uid=f"u{i}") for i in range(5)]
    results = []

    def go(c):
        results.append(tenant.booking.book(c, svc(tenant), local(2026, 12, 9, 10)).ok)

    threads = [threading.Thread(target=go, args=(c,)) for c in customers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1
    assert len(tenant.calendar.events) == 1


def test_followup_offer_and_accept_with_number(db, registry, tenant, salon_id, sender, clock):
    c = customer(db, salon_id, phone="0888 123 456", last_inbound_at=iso(local(2026, 12, 8, 10)))  # schrieb heute -> 24-h-Fenster offen
    booking = tenant.booking.book(c, svc(tenant), local(2026, 12, 8, 15))
    clock.dt = local(2026, 12, 8, 19, 5)
    sender.sent.clear()
    assert registry.run_due_followups() == {"sent": 1}
    offer = sender.to("meta")[0]["text"]
    assert "1)" in offer and "3)" in offer and "януари" in offer
    fu = db.open_offer(salon_id, c["id"])
    assert len(fu["options"]) == 3
    chosen = fu["options"][1]
    reply = registry.handle_inbound(salon_id, "facebook", "u1", "2")
    assert reply.startswith("Готово")
    new = db.future_bookings(salon_id, c["id"], local(2026, 12, 9, 0))
    assert len(new) == 1 and new[0]["start"] == iso(datetime.fromisoformat(chosen))
    assert db.one("SELECT status FROM followups WHERE id = ?", (fu["id"],))["status"] == "accepted"
    assert booking.ok


def test_followup_skipped_when_next_visit_exists(db, registry, tenant, salon_id, clock):
    c = customer(db, salon_id)
    tenant.booking.book(c, svc(tenant), local(2026, 12, 8, 15))
    tenant.booking.book(c, svc(tenant), local(2027, 1, 5, 15))
    clock.dt = local(2026, 12, 8, 20)
    assert registry.run_due_followups().get("skipped") == 1


def test_meta_24h_rule_uses_sms_after_window(db, registry, tenant, salon_id, sender, clock):
    c = customer(db, salon_id, channel="instagram", uid="ig1", phone="0888 111 222")
    db.add_message(salon_id, c["id"], "in", "customer", "здравейте")
    db.execute("UPDATE customers SET last_inbound_at = ? WHERE id = ?", (iso(local(2026, 12, 5, 10)), c["id"]))
    tenant.booking.book(db.get_customer(c["id"], salon_id), svc(tenant), local(2026, 12, 8, 15))
    clock.dt = local(2026, 12, 8, 19, 5)
    sender.sent.clear()
    registry.run_due_followups()
    assert [m["channel"] for m in sender.sent] == ["sms"]
    assert "Instagram или Facebook" in sender.sent[0]["text"] and "Viber" not in sender.sent[0]["text"]


def test_meta_within_24h_uses_messenger(db, registry, tenant, salon_id, sender, clock):
    c = customer(db, salon_id, channel="facebook", uid="fb1", phone="0888 111 222")
    tenant.booking.book(c, svc(tenant), local(2026, 12, 8, 15))
    db.execute("UPDATE customers SET last_inbound_at = ? WHERE id = ?", (iso(local(2026, 12, 8, 12)), c["id"]))
    clock.dt = local(2026, 12, 8, 19, 5)
    sender.sent.clear()
    registry.run_due_followups()
    assert [m["channel"] for m in sender.sent] == ["meta"]


def test_offer_expires_after_a_week(db, registry, tenant, salon_id, clock, llm):
    c = customer(db, salon_id)
    tenant.booking.book(c, svc(tenant), local(2026, 12, 8, 15))
    clock.dt = local(2026, 12, 8, 19, 5)
    registry.run_due_followups()
    clock.advance(days=8)
    reply = registry.handle_inbound(salon_id, "facebook", "u1", "1")
    assert reply == "OK"  # keine Buchung, die KI antwortet normal
    assert len(llm.calls) == 1


def test_booking_respects_break_and_closed_days(db, tenant, salon_id):
    st = tenant.booking.settings
    st["breaks"] = {"tue": ["13:00", "14:00"]}
    st["closed_dates"] = [{"from": "2026-12-10", "to": "2026-12-11", "note": "отпуск"}]
    c = customer(db, salon_id)
    r = tenant.booking.book(c, svc(tenant, "Педикюр"), local(2026, 12, 8, 12, 30))
    assert not r.ok and "почивката" in r.message
    r = tenant.booking.book(c, svc(tenant, "Педикюр"), local(2026, 12, 10, 10))
    assert not r.ok and "затворен" in r.message
    free = tenant.booking.free_slots(svc(tenant, "Педикюр"), local(2026, 12, 10, 0).date(), local(2026, 12, 11, 0).date())
    assert free == []
