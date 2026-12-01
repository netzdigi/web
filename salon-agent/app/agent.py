"""Der KI-Agent: bulgarischer System-Prompt + Werkzeuge, Tool-Schleife über die Claude-API."""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from .booking import BookingService
from .db import Database, parse_iso
from .slots import closed_ranges, format_date_long_bg, format_date_short_bg, format_dt_bg, format_hours_bg

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 8
GUARD_RETRIES = 1
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")
TIME_RE = re.compile(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b")


def times_in(text: str) -> set[str]:
    """Alle Uhrzeiten in einem Text, normalisiert auf 'H:MM' ('09.30' -> '9:30')."""
    return {f"{int(h)}:{m}" for h, m in TIME_RE.findall(text or "")}
HISTORY_LIMIT = 30
FALLBACK_REPLY = ("Извинете, в момента имам техническо затруднение. "
                  "Колежка от салона ще ви отговори възможно най-скоро.")

TOOLS: list[dict] = [
    {
        "name": "find_free_slots",
        "description": (
            "Връща реално свободните часове за услуга в даден период. Използвай го ВИНАГИ, преди да "
            "предложиш час. Никога не измисляй часове."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "Точното име на услугата от списъка"},
                "date_from": {"type": "string", "description": "Първи ден, формат YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "Последен ден, формат YYYY-MM-DD"},
                "time_of_day": {"type": "string", "enum": ["any", "morning", "afternoon", "evening"],
                                "description": "morning <12:00, afternoon 12–17, evening след 17:00"},
                "staff": {"type": "string",
                          "description": "Име на служител, само ако клиентката иска конкретен човек. Иначе празно."},
            },
            "required": ["service", "date_from", "date_to", "time_of_day", "staff"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "book_appointment",
        "description": (
            "Записва час. Използвай само start от резултат на find_free_slots и само след като "
            "клиентката е избрала час и е дала име и телефон."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "start": {"type": "string", "description": "ISO време точно както е от find_free_slots"},
                "staff": {"type": "string", "description": "Служителят от същия слот във find_free_slots (празно, ако няма)"},
                "name": {"type": "string", "description": "Име на клиентката"},
                "phone": {"type": "string", "description": "Телефон на клиентката"},
                "email": {"type": "string",
                          "description": "Имейл за потвърждението. Празно само ако клиентката изрично не иска да даде имейл."},
            },
            "required": ["service", "start", "staff", "name", "phone", "email"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "get_my_appointments",
        "description": "Показва предстоящите часове на тази клиентка с техния booking_id.",
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "cancel_appointment",
        "description": (
            "Отказва час на тази клиентка. Използвай booking_id от get_my_appointments и само след като "
            "клиентката е казала причината и изрично е потвърдила кой час отказва."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"booking_id": {"type": "integer"},
                           "reason": {"type": "string", "description": "Причината за отказа с думите на клиентката"}},
            "required": ["booking_id", "reason"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "handoff_to_human",
        "description": (
            "Предава разговора на служител от салона: оплакване, отказ или преместване на час, "
            "специално желание, въпрос, на който не знаеш отговора, или ако клиентката иска човек."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "Кратко обяснение за салона"}},
            "required": ["reason"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


class LLM(Protocol):
    def create(self, **kwargs: Any) -> Any: ...


class AnthropicLLM:
    """Dünne Hülle um das Anthropic-SDK (mit serverseitigem Fallback bei Ablehnungen)."""

    def __init__(self, api_key: str, model: str):
        import anthropic

        self.client = anthropic.Anthropic(api_key=api_key or None)
        self.model = model

    def create(self, **kwargs: Any) -> Any:
        return self.client.beta.messages.create(
            model=self.model,
            max_tokens=4096,
            output_config={"effort": "low"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            **kwargs,
        )


def _block_to_param(block: Any) -> Any:
    """Blöcke der Antwort unverändert zurückgeben (SDK-Objekte serialisiert das SDK selbst)."""
    if hasattr(block, "model_dump") or isinstance(block, dict):
        return block
    data = {"type": block.type}
    for key in ("text", "id", "name", "input"):
        if hasattr(block, key):
            data[key] = getattr(block, key)
    return data


class SalonAgent:
    def __init__(self, db: Database, salon: dict, booking: BookingService, llm: LLM | None):
        self.db = db
        self.salon = salon
        self.salon_id = salon["id"]
        self.booking = booking
        self.llm = llm

    # --- System-Prompt -----------------------------------------------------
    def system_prompt(self, customer: dict) -> str:
        s = self.salon["settings"]
        services = "\n".join(
            f"- {x['name']}: {x['duration']} мин" + (f", {x['price']}" if x.get("price") else "")
            + (f". {x['note']}" if x.get("note") else "")
            for x in self.booking.services
        )
        team = self.booking.staff
        team_block = ""
        if team:
            lines = "\n".join(f"- {m['name']}" + (f" ({m['title']})" if m.get("title") else "") + ": "
                               + ", ".join(m.get("services") or []) for m in team)
            team_block = f"""
Екип (кой какво прави):
{lines}
"""
        known = []
        if customer.get("name"):
            known.append(f"име: {customer['name']}")
        if customer.get("phone"):
            known.append(f"телефон: {customer['phone']}")
        if customer.get("email"):
            known.append(f"имейл: {customer['email']}")
        today = self.booking.now().astimezone(self.booking.tz).date()
        upcoming = [(a, b, n) for a, b, n in closed_ranges(s) if b >= today]
        closures = ("\nЗатворено (отпуск/празници, не записвай в тези дни): " + "; ".join(
            (format_date_short_bg(a) if a == b else f"{format_date_short_bg(a)} – {format_date_short_bg(b)}")
            + (f" ({n})" if n else "") for a, b, n in upcoming)) if upcoming else ""
        offered = self.current_offer(customer)
        if offered:
            offer_txt = "\n".join(f"{o['n']}) {o['service']}: {o['label']}" + (f" при {o['staff']}" if o.get("staff") else "")
                                  + f" – start {o['start']}" + (f", staff {o['staff']}" if o.get("staff") else "") for o in offered)
            offer_block = f"""
Последно предложени свободни часове (проверени в календара, използвай точно тези start стойности):
{offer_txt}
"""
        else:
            offer_block = ""
        return f"""Ти си виртуалната рецепционистка на салон „{s.get('name', self.salon['name'])}“.
Пишеш с клиентки във {customer['channel']}. Отговаряй винаги на български, учтиво, топло и кратко
(1–4 изречения, като в чат). Обръщай се с „вие“. Не използвай Markdown.

Днес е {format_date_long_bg(today)}. Часова зона: {self.booking.tz.key}.

За салона:
{s.get('info', '').strip()}
Адрес: {s.get('address', '')}
Телефон: {s.get('phone', '')}

Работно време:
{format_hours_bg(s.get('opening_hours', {}), s.get('breaks', {}))}{closures}

Услуги (име: продължителност, цена, описание). Предлагай само тези:
{services}

{team_block}
Какво знаем за клиентката: {', '.join(known) if known else 'нищо'}.
{offer_block}
Правила:
- Свободни часове вземай САМО с find_free_slots. Никога не измисляй час, цена или услуга.
- Преди да назовеш който и да е свободен час, извикай find_free_slots в същия отговор и изчакай
  резултата. Не пиши нищо за часове по памет или предположение.
- Когато клиентката избере час от „Последно предложени свободни часове“ (по номер, ден или час),
  използвай точно неговия start в book_appointment. Не търси отново.
- Никога не казвай, че си сгрешила или си погледнала грешно. Ако час вече е зает, кажи, че току-що
  е бил зает, и предложи нови часове от find_free_slots.
- Предлагай най-много 3 часа наведнъж, с ден от седмицата и дата.
- Ако има екип: не питай при кого иска клиентката. Казвай при кого е часът („в 15:00 при Ани“).
  Ако клиентката иска конкретен човек, подай името в staff на find_free_slots. В book_appointment
  подавай staff точно от избрания слот.
- Преди book_appointment трябва да имаш избрана услуга, избран час, име, телефон и имейл.
  Ако нещо липсва, попитай. За имейла кажи, че там ще получи потвърждение с всички детайли
  и часа за календара си. Ако клиентката не иска да даде имейл, запиши без него
  (потвърждението ще е по SMS).
- След успешно записване потвърди деня и часа и предложи да запазите и следващ час след около месец.
- Отказ на час: извикай get_my_appointments, назови часа (услуга, ден, час) и попитай за причината
  (кратко, напр. „Ще ми кажете ли защо отказвате?“) и дали да го откажеш. Едва когато имаш причина и
  изрично „да“, извикай cancel_appointment с reason. Ако има няколко часа, попитай кой.
  Онлайн отказ е възможен до {int(s.get('cancel_notice_hours', 12))} ч. преди часа; ако е по-късно, предай на салона.
- Преместване: намери нов час с find_free_slots, запиши го с book_appointment и едва след успешно
  записване откажи стария с cancel_appointment (reason: „преместен за <нов ден и час>“).
  Никога не отказвай стария преди новият да е записан.
- Оплакване, здравословен въпрос, специално желание или ако клиентката иска да говори с човек:
  извикай handoff_to_human и кажи, че колежка ще се свърже с нея скоро.
- Ако не знаеш отговора, не гадай – използвай handoff_to_human.
- Не обещавай отстъпки и не споделяй данни на други клиенти."""

    # --- Werkzeuge ---------------------------------------------------------
    _customer: dict | None = None

    def run_tool(self, name: str, args: dict, customer: dict) -> tuple[str, bool]:
        """Gibt (Ergebnistext, is_error) zurück."""
        self._customer = customer
        try:
            if name == "find_free_slots":
                return self._tool_find(args), False
            if name == "book_appointment":
                return self._tool_book(args, customer)
            if name == "get_my_appointments":
                return self._tool_mine(customer), False
            if name == "cancel_appointment":
                return self._tool_cancel(args, customer)
            if name == "handoff_to_human":
                return self._tool_handoff(args, customer), False
            return f"Непознат инструмент: {name}", True
        except Exception as exc:  # noqa: BLE001 – Fehler an die KI zurückgeben statt abzustürzen
            log.exception("Werkzeug %s fehlgeschlagen", name)
            return f"Грешка: {exc}", True

    def _service_or_error(self, name: str) -> dict:
        service = self.booking.find_service(name)
        if not service:
            names = ", ".join(s["name"] for s in self.booking.services)
            raise ValueError(f"Няма услуга „{name}“. Налични: {names}")
        return service

    def _staff_or_error(self, name: str, service: dict | None = None) -> dict | None:
        if not (name or "").strip() or not self.booking.staff:
            return None
        member = self.booking.find_staff(name)
        if not member:
            names = ", ".join(m["name"] for m in self.booking.staff)
            raise ValueError(f"Няма служител „{name}“. В екипа са: {names}")
        if service and service["name"] not in (member.get("services") or []):
            who = ", ".join(m["name"] for m in self.booking.staff_for(service)) or "никой"
            raise ValueError(f"{member['name']} не прави „{service['name']}“. Прави я: {who}")
        return member

    def _tool_find(self, args: dict) -> str:
        service = self._service_or_error(args["service"])
        member = self._staff_or_error(args.get("staff", ""), service)
        if self.booking.staff and not self.booking.staff_for(service):
            raise ValueError(f"В момента никой в екипа не прави „{service['name']}“.")
        d_from = date.fromisoformat(args["date_from"])
        d_to = date.fromisoformat(args["date_to"])
        if d_to < d_from:
            d_from, d_to = d_to, d_from
        d_to = min(d_to, d_from + timedelta(days=14))
        slots = self.booking.free_slots_staff(service, d_from, d_to, args.get("time_of_day", "any"), member=member)
        if not slots:
            return json.dumps({"service": service["name"], "slots": [],
                               "note": "Няма свободни часове в този период. Предложи друг период."},
                              ensure_ascii=False)
        items = [{"n": i, "service": service["name"], "start": s.isoformat(), "staff": m["name"] if m else "",
                  "label": format_dt_bg(s, self.booking.tz)} for i, (s, m) in enumerate(slots, 1)]
        if self._customer is not None:
            self.db.update_customer(self._customer["id"], self.salon_id, offered=json.dumps(items, ensure_ascii=False))
            self._customer["offered"] = json.dumps(items, ensure_ascii=False)
        return json.dumps({
            "service": service["name"],
            "duration_min": service["duration"],
            "slots": [{"n": it["n"], "start": it["start"], "label": it["label"], **({"staff": it["staff"]} if it["staff"] else {})}
                      for it in items],
        }, ensure_ascii=False)

    def current_offer(self, customer: dict) -> list[dict]:
        """Zuletzt angebotene Zeiten, die noch in der Zukunft liegen."""
        try:
            items = json.loads(customer.get("offered") or "[]")
        except ValueError:
            return []
        now = self.booking.now()
        return [o for o in items if datetime.fromisoformat(o["start"]) > now]

    def _tool_book(self, args: dict, customer: dict) -> tuple[str, bool]:
        service = self._service_or_error(args["service"])
        name, phone = args.get("name", "").strip(), args.get("phone", "").strip()
        if not name or not phone:
            return "Липсва име или телефон. Попитай клиентката.", True
        try:
            start = datetime.fromisoformat(args["start"])
        except ValueError:
            return "Невалиден start. Използвай start от find_free_slots.", True
        if start.tzinfo is None:
            start = start.replace(tzinfo=self.booking.tz)
        email = (args.get("email") or "").strip()
        if email and not EMAIL_RE.fullmatch(email):
            return "Имейлът изглежда невалиден. Помоли клиентката да го провери.", True
        self.db.update_customer(customer["id"], self.salon_id, name=name, phone=phone,
                                **({"email": email} if email else {}))
        fresh = self.db.get_customer(customer["id"], self.salon_id)
        customer.update(fresh)
        member = self._staff_or_error(args.get("staff", ""), service)
        result = self.booking.book(fresh, service, start, member=member)
        if not result.ok:
            return f"Неуспешно: {result.message} Потърси нови часове с find_free_slots.", True
        self.db.update_customer(customer["id"], self.salon_id, offered="[]")
        customer["offered"] = "[]"
        return json.dumps({"booked": True, "service": service["name"],
                           "when": format_dt_bg(result.start, self.booking.tz),
                           **({"staff": result.staff["name"]} if result.staff else {}),
                           "confirmation_email": fresh.get("email") or None,
                           "confirmation_sms": bool(fresh.get("phone"))}, ensure_ascii=False), False

    def _tool_mine(self, customer: dict) -> str:
        rows = self.db.future_bookings(self.salon_id, customer["id"], self.booking.now())
        if not rows:
            return "Няма предстоящи часове."
        return json.dumps([{"booking_id": r["id"], "service": r["service"],
                            "when": format_dt_bg(parse_iso(r["start"]), self.booking.tz),
                            **({"staff": r["staff"]} if r.get("staff") else {})} for r in rows], ensure_ascii=False)

    def _tool_cancel(self, args: dict, customer: dict) -> tuple[str, bool]:
        try:
            booking_id = int(args.get("booking_id"))
        except (TypeError, ValueError):
            return "Липсва booking_id. Извикай get_my_appointments.", True
        result = self.booking.cancel(booking_id, customer_id=customer["id"], reason=str(args.get("reason", "")))
        if not result.ok:
            return f"Неуспешно: {result.message} Ако е твърде късно, предай на салона с handoff_to_human.", True
        return json.dumps({"cancelled": True, "when": format_dt_bg(result.start, self.booking.tz),
                           "confirmation_sent": bool(customer.get("email") or customer.get("phone"))},
                          ensure_ascii=False), False

    def _tool_handoff(self, args: dict, customer: dict) -> str:
        reason = args.get("reason", "").strip() or "без причина"
        self.db.add_handoff(self.salon_id, customer["id"], reason)
        self.db.update_customer(customer["id"], self.salon_id, ai_paused=1)
        who = customer.get("name") or "Клиентка"
        self.booking.notify_salon(
            "handoff", f"{who} чака вашия отговор",
            [("Причина", reason), ("Клиентка", who), ("Телефон", customer.get("phone", "")),
             ("Канал", customer["channel"])],
            link=f"/admin/chats/{customer['id']}",
            sms=f"{who} чака отговор: {reason[:60]}. Салон Асистент",
        )
        return "Предадено на салона. Асистентката е на пауза за тази клиентка."

    # --- Gesprächsschleife --------------------------------------------------
    def _history(self, customer_id: int) -> list[dict]:
        rows = self.db.recent_messages(self.salon_id, customer_id, HISTORY_LIMIT)
        messages: list[dict] = []
        for r in rows:
            role = "user" if r["direction"] == "in" else "assistant"
            text = r["text"] if r["author"] != "staff" else f"[служител от салона]: {r['text']}"
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"] += "\n" + text
            else:
                messages.append({"role": role, "content": text})
        while messages and messages[0]["role"] != "user":
            messages.pop(0)
        return messages

    def reply(self, customer: dict) -> str:
        """Erzeugt die Antwort auf die zuletzt gespeicherte Nachricht der Kundin."""
        if self.llm is None:
            return "(Демо режим без ANTHROPIC_API_KEY – тук ще отговори асистентката.)"
        messages = self._history(customer["id"])
        if not messages:
            return ""
        system = self.system_prompt(customer)
        # Erlaubte Uhrzeiten: Öffnungszeiten, Nachrichten der Kundin, letztes Angebot, Werkzeug-Ergebnisse
        allowed: set[str] = set()
        st = self.salon["settings"]
        for hours in list(st.get("opening_hours", {}).values()) + list(st.get("breaks", {}).values()):
            if hours:
                allowed |= times_in(" ".join(hours))
        for m in messages:
            if m["role"] == "user" and isinstance(m["content"], str):
                allowed |= times_in(m["content"])
        allowed |= times_in(" ".join(o["label"] for o in self.current_offer(customer)))
        guard_left = GUARD_RETRIES
        for _ in range(MAX_TOOL_ROUNDS):
            try:
                response = self.llm.create(system=system, tools=TOOLS, messages=messages)
            except Exception:  # noqa: BLE001
                log.exception("Claude-Aufruf fehlgeschlagen")
                return FALLBACK_REPLY
            if response.stop_reason == "refusal":
                return FALLBACK_REPLY
            content = [_block_to_param(b) for b in response.content]
            if response.stop_reason == "tool_use":
                messages.append({"role": "assistant", "content": content})
                results = []
                for block in response.content:
                    if getattr(block, "type", None) != "tool_use":
                        continue
                    text, is_error = self.run_tool(block.name, dict(block.input or {}), customer)
                    allowed |= times_in(text)
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": text, "is_error": is_error})
                messages.append({"role": "user", "content": results})
                continue
            if response.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": content})
                continue
            text = "\n".join(b.text for b in response.content if getattr(b, "type", None) == "text").strip()
            invented = times_in(text) - allowed
            if invented:
                log.warning("Erfundene Uhrzeiten %s – Antwort wird neu erzeugt", invented)
                if guard_left > 0:
                    guard_left -= 1
                    messages.append({"role": "assistant", "content": content})
                    messages.append({"role": "user", "content": (
                        "[Системна проверка, не е от клиентката] В отговора ти има часове, които не са "
                        f"проверени в календара: {', '.join(sorted(invented))}. Извикай find_free_slots и "
                        "отговори отново на клиентката само с върнатите часове. Не споменавай тази проверка.")})
                    continue
                return self._safe_reply(customer)
            return text or FALLBACK_REPLY
        return FALLBACK_REPLY

    def _safe_reply(self, customer: dict) -> str:
        """Antwort ohne KI, wenn das Modell trotz Prüfung Uhrzeiten erfindet."""
        offer = self.current_offer(customer)[:3]
        if offer:
            lines = "\n".join(f"{o['n']}) {o['label']}" for o in offer)
            return f"Ето свободните часове според календара:\n{lines}\nКой ви е удобен?"
        return "Кой ден и по кое време ви е удобно? Ще проверя свободните часове в календара."
