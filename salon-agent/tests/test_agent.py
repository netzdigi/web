import json

from conftest import response, text, tool


def test_agent_uses_real_slots_and_replies(registry, salon_id, llm):
    llm.add(
        response(tool("find_free_slots", service="Маникюр с гел лак", date_from="2026-12-10",
                      date_to="2026-12-10", time_of_day="afternoon")),
        response(text("В четвъртък имаме 12:00, 12:30 и 13:00. Кой час ви е удобен?")),
    )
    reply = registry.handle_inbound(salon_id, "viber", "u1", "Искам маникюр в четвъртък следобед", "Мария")
    assert reply.startswith("В четвъртък")
    result = json.loads(llm.last_tool_results()[0]["content"])
    assert result["slots"][0]["start"] == "2026-12-10T12:00:00+02:00"
    assert result["slots"][0]["label"] == "чт, 10 декември, 12:00"
    first = llm.calls[0]
    assert "Студио Белла" in first["system"] and "понеделник, 7 декември 2026" in first["system"]
    assert {t["name"] for t in first["tools"]} == {"find_free_slots", "book_appointment",
                                                    "get_my_appointments", "handoff_to_human"}


def test_agent_books_and_saves_customer(db, registry, tenant, salon_id, llm, sender):
    llm.add(
        response(tool("book_appointment", service="Педикюр", start="2026-12-10T15:00:00+02:00",
                      name="Мария Петрова", phone="0888 123 456", email="")),
        response(text("Готово, Мария! Записах ви за четвъртък в 15:00.")),
    )
    reply = registry.handle_inbound(salon_id, "viber", "u1", "15:00, Мария Петрова, 0888 123 456")
    assert "Готово" in reply
    assert llm.last_tool_results()[0]["is_error"] is False
    c = db.get_or_create_customer(salon_id, "viber", "u1")
    assert c["name"] == "Мария Петрова" and c["phone"] == "0888 123 456"
    assert len(tenant.calendar.events) == 1
    assert sender.to("viber")[-1]["text"] == reply  # Antwort ging über Viber raus
    assert any(m["channel"] == "sms" for m in sender.sent)


def test_invented_time_is_rejected(registry, salon_id, llm, tenant):
    llm.add(
        response(tool("book_appointment", service="Педикюр", start="2026-12-13T12:00:00+02:00",
                      name="Ана", phone="0888 000 000", email="")),
        response(text("Съжалявам, неделя е почивен ден.")),
    )
    registry.handle_inbound(salon_id, "viber", "u2", "в неделя по обяд")
    res = llm.last_tool_results()[0]
    assert res["is_error"] is True and "работното време" in res["content"]
    assert tenant.calendar.events == []


def test_unknown_service_returns_error_to_model(registry, salon_id, llm):
    llm.add(
        response(tool("find_free_slots", service="Масаж", date_from="2026-12-10", date_to="2026-12-10",
                      time_of_day="any")),
        response(text("Нямаме масаж, но предлагаме маникюр и педикюр.")),
    )
    registry.handle_inbound(salon_id, "viber", "u3", "масаж?")
    res = llm.last_tool_results()[0]
    assert res["is_error"] is True and "Педикюр" in res["content"]


def test_handoff_pauses_ai_and_notifies_salon(db, registry, salon_id, llm, sender):
    llm.add(
        response(tool("handoff_to_human", reason="Иска да отмени час")),
        response(text("Предадох молбата ви на колежка от салона.")),
    )
    registry.handle_inbound(salon_id, "instagram", "ig9", "Искам да отменя часа си")
    c = db.get_or_create_customer(salon_id, "instagram", "ig9")
    assert c["ai_paused"] == 1
    assert db.open_handoffs(salon_id)[0]["reason"] == "Иска да отмени час"
    assert any(m["channel"] == "email" and m["to"] == "owner@salon.test" for m in sender.sent)
    calls = len(llm.calls)
    assert registry.handle_inbound(salon_id, "instagram", "ig9", "Ало?") is None
    assert len(llm.calls) == calls


def test_llm_error_and_refusal_give_polite_fallback(registry, salon_id, llm):
    llm.add(RuntimeError("API down"))
    assert "техническо затруднение" in registry.handle_inbound(salon_id, "viber", "u5", "здравейте")
    llm.add(response(text(""), stop_reason="refusal"))
    assert "техническо затруднение" in registry.handle_inbound(salon_id, "viber", "u5", "здравейте пак")


def test_history_is_passed_and_staff_messages_are_marked(db, registry, salon_id, llm):
    registry.handle_inbound(salon_id, "viber", "u6", "Здравейте")
    c = db.get_or_create_customer(salon_id, "viber", "u6")
    registry.staff_reply(salon_id, c["id"], "Здравейте, тук е Даниела от салона")
    db.update_customer(c["id"], salon_id, ai_paused=0)
    registry.handle_inbound(salon_id, "viber", "u6", "Благодаря!")
    msgs = llm.calls[-1]["messages"]
    assert msgs[0]["role"] == "user"
    assert "[служител от салона]" in msgs[1]["content"]
    assert msgs[-1] == {"role": "user", "content": "Благодаря!"}
