import json

from conftest import response, text, tool


def test_agent_uses_real_slots_and_replies(registry, salon_id, llm):
    llm.add(
        response(tool("find_free_slots", service="Маникюр с гел лак", date_from="2026-12-10",
                      date_to="2026-12-10", time_of_day="afternoon")),
        response(text("В четвъртък имаме 12:00, 12:30 и 13:00. Кой час ви е удобен?")),
    )
    reply = registry.handle_inbound(salon_id, "facebook", "u1", "Искам маникюр в четвъртък следобед", "Мария")
    assert reply.startswith("В четвъртък")
    result = json.loads(llm.last_tool_results()[0]["content"])
    assert result["slots"][0]["start"] == "2026-12-10T12:00:00+02:00"
    assert result["slots"][0]["label"] == "чт, 10 декември, 12:00"
    first = llm.calls[0]
    assert "Студио Белла" in first["system"] and "понеделник, 7 декември 2026" in first["system"]
    assert {t["name"] for t in first["tools"]} == {"find_free_slots", "book_appointment", "get_my_appointments",
                                                    "cancel_appointment", "handoff_to_human"}


def test_agent_books_and_saves_customer(db, registry, tenant, salon_id, llm, sender):
    llm.add(
        response(tool("book_appointment", service="Педикюр", start="2026-12-10T15:00:00+02:00",
                      name="Мария Петрова", phone="0888 123 456", email="")),
        response(text("Готово, Мария! Записах ви за четвъртък в 15:00.")),
    )
    reply = registry.handle_inbound(salon_id, "facebook", "u1", "15:00, Мария Петрова, 0888 123 456")
    assert "Готово" in reply
    assert llm.last_tool_results()[0]["is_error"] is False
    c = db.get_or_create_customer(salon_id, "facebook", "u1")
    assert c["name"] == "Мария Петрова" and c["phone"] == "0888 123 456"
    assert len(tenant.calendar.events) == 1
    assert sender.to("meta")[-1]["text"] == reply  # Antwort ging über Facebook raus
    assert any(m["channel"] == "sms" for m in sender.sent)


def test_invented_time_is_rejected(registry, salon_id, llm, tenant):
    llm.add(
        response(tool("book_appointment", service="Педикюр", start="2026-12-13T12:00:00+02:00",
                      name="Ана", phone="0888 000 000", email="")),
        response(text("Съжалявам, неделя е почивен ден.")),
    )
    registry.handle_inbound(salon_id, "facebook", "u2", "в неделя по обяд")
    res = llm.last_tool_results()[0]
    assert res["is_error"] is True and "работното време" in res["content"]
    assert tenant.calendar.events == []


def test_unknown_service_returns_error_to_model(registry, salon_id, llm):
    llm.add(
        response(tool("find_free_slots", service="Масаж", date_from="2026-12-10", date_to="2026-12-10",
                      time_of_day="any")),
        response(text("Нямаме масаж, но предлагаме маникюр и педикюр.")),
    )
    registry.handle_inbound(salon_id, "facebook", "u3", "масаж?")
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
    assert "техническо затруднение" in registry.handle_inbound(salon_id, "facebook", "u5", "здравейте")
    llm.add(response(text(""), stop_reason="refusal"))
    assert "техническо затруднение" in registry.handle_inbound(salon_id, "facebook", "u5", "здравейте пак")


def test_history_is_passed_and_staff_messages_are_marked(db, registry, salon_id, llm):
    registry.handle_inbound(salon_id, "facebook", "u6", "Здравейте")
    c = db.get_or_create_customer(salon_id, "facebook", "u6")
    registry.staff_reply(salon_id, c["id"], "Здравейте, тук е Даниела от салона")
    db.update_customer(c["id"], salon_id, ai_paused=0)
    registry.handle_inbound(salon_id, "facebook", "u6", "Благодаря!")
    msgs = llm.calls[-1]["messages"]
    assert msgs[0]["role"] == "user"
    assert "[служител от салона]" in msgs[1]["content"]
    assert msgs[-1] == {"role": "user", "content": "Благодаря!"}


def test_offered_slots_are_remembered_for_next_message(db, registry, salon_id, llm):
    llm.add(
        response(tool("find_free_slots", service="Педикюр", date_from="2026-12-10", date_to="2026-12-10",
                      time_of_day="any")),
        response(text("В четвъртък имаме 09:00, 09:30 и 10:00. Кой час ви е удобен?")),
    )
    registry.handle_inbound(salon_id, "facebook", "u7", "педикюр в четвъртък?")
    llm.add(
        response(tool("book_appointment", service="Педикюр", start="2026-12-10T09:30:00+02:00",
                      name="Ана", phone="0888 000 111", email="")),
        response(text("Готово! Записах ви за четвъртък в 9:30.")),
    )
    reply = registry.handle_inbound(salon_id, "facebook", "u7", "Вторият. Ана, 0888 000 111")
    second_system = llm.calls[2]["system"]
    assert "Последно предложени свободни часове" in second_system
    assert "2) Педикюр: чт, 10 декември, 09:30 – start 2026-12-10T09:30:00+02:00" in second_system
    assert "find_free_slots" not in [c["messages"][-1].get("content", "") for c in llm.calls[2:3]]
    assert reply.startswith("Готово")
    c = db.get_or_create_customer(salon_id, "facebook", "u7")
    assert c["offered"] == "[]"  # nach der Buchung geleert


def test_invented_time_triggers_check_and_new_answer(registry, salon_id, llm):
    llm.add(
        response(text("Имаме свободно в четвъртък в 13:15.")),  # ohne Kalender – erfunden
        response(tool("find_free_slots", service="Педикюр", date_from="2026-12-10", date_to="2026-12-10",
                      time_of_day="afternoon")),
        response(text("В четвъртък имаме 12:00 и 12:30.")),
    )
    reply = registry.handle_inbound(salon_id, "facebook", "u8", "педикюр в четвъртък следобед?")
    assert reply == "В четвъртък имаме 12:00 и 12:30."
    checks = [m["content"] for m in llm.calls[-1]["messages"] if isinstance(m["content"], str) and "Системна проверка" in m["content"]]
    assert len(checks) == 1 and "13:15" in checks[0]
    assert len(llm.calls) == 3


def test_repeated_invention_falls_back_to_calendar_list(registry, salon_id, llm):
    llm.add(
        response(tool("find_free_slots", service="Педикюр", date_from="2026-12-10", date_to="2026-12-10",
                      time_of_day="any")),
        response(text("Имаме 13:15.")),
        response(text("Имаме 13:45.")),
    )
    reply = registry.handle_inbound(salon_id, "facebook", "u9", "педикюр в четвъртък?")
    assert "13:15" not in reply and "13:45" not in reply
    assert reply.startswith("Ето свободните часове според календара") and "09:00" in reply


def test_customer_times_and_opening_hours_are_allowed(registry, salon_id, llm):
    llm.add(response(text("В 18:30 вече затваряме – работим до 19:00. Да проверя ли друг час?")))
    reply = registry.handle_inbound(salon_id, "facebook", "u10", "може ли в 18:30?")
    assert reply.startswith("В 18:30") and len(llm.calls) == 1


def test_inactive_services_and_notes_reach_the_assistant(db, registry, salon_id, llm):
    salon = db.get_salon(salon_id)
    st = salon["settings"]
    st["services"] = [{"name": "Мигли 3D", "duration": 120, "price": "45 €", "note": "включва сваляне", "active": True},
                      {"name": "Вежди", "duration": 30, "price": "15 €", "note": "", "active": False}]
    db.update_salon_settings(salon_id, st)
    llm.add(
        response(tool("find_free_slots", service="Вежди", date_from="2026-12-10", date_to="2026-12-10", time_of_day="any")),
        response(text("В момента не предлагаме вежди.")),
    )
    registry.handle_inbound(salon_id, "facebook", "u11", "вежди?")
    system = llm.calls[0]["system"]
    assert "- Мигли 3D: 120 мин, 45 €. включва сваляне" in system and "Вежди" not in system
    assert llm.last_tool_results()[0]["is_error"] is True  # ausgeschaltete Leistung kann nicht gesucht werden


def test_prompt_shows_breaks_and_upcoming_closures(db, registry, salon_id, llm):
    st = db.get_salon(salon_id)["settings"]
    st["breaks"] = {"mon": ["13:00", "14:00"]}
    st["closed_dates"] = [{"from": "2026-12-24", "to": "2026-12-26", "note": "Коледа"},
                          {"from": "2026-11-01", "to": "2026-11-02", "note": "минало"}]
    db.update_salon_settings(salon_id, st)
    llm.add(response(text("Здравейте!")))
    registry.handle_inbound(salon_id, "facebook", "u12", "здравейте")
    system = llm.calls[0]["system"]
    assert "понеделник: 09:00–19:00 (почивка 13:00–14:00)" in system
    assert "24 декември – 26 декември (Коледа)" in system and "минало" not in system
