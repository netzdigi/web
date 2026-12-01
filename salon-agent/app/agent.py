"""Der KI-Agent: bulgarischer System-Prompt + Werkzeuge, Tool-Schleife über die Claude-API."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from .booking import BookingService
from .db import Database, parse_iso
from .slots import format_date_long_bg, format_dt_bg, format_hours_bg

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 8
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
            },
            "required": ["service", "date_from", "date_to", "time_of_day"],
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
                "name": {"type": "string", "description": "Име на клиентката"},
                "phone": {"type": "string", "description": "Телефон на клиентката"},
                "email": {"type": "string", "description": "Имейл, ако го е дала, иначе празно"},
            },
            "required": ["service", "start", "name", "phone", "email"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "get_my_appointments",
        "description": "Показва предстоящите часове на тази клиентка.",
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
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
            for x in s.get("services", [])
        )
        known = []
        if customer.get("name"):
            known.append(f"име: {customer['name']}")
        if customer.get("phone"):
            known.append(f"телефон: {customer['phone']}")
        if customer.get("email"):
            known.append(f"имейл: {customer['email']}")
        today = self.booking.now().astimezone(self.booking.tz).date()
        return f"""Ти си виртуалната рецепционистка на салон „{s.get('name', self.salon['name'])}“.
Пишеш с клиентки във {customer['channel']}. Отговаряй винаги на български, учтиво, топло и кратко
(1–4 изречения, като в чат). Обръщай се с „вие“. Не използвай Markdown.

Днес е {format_date_long_bg(today)}. Часова зона: {self.booking.tz.key}.

За салона:
{s.get('info', '').strip()}
Адрес: {s.get('address', '')}
Телефон: {s.get('phone', '')}

Работно време:
{format_hours_bg(s.get('opening_hours', {}))}

Услуги (име: продължителност, цена):
{services}

Какво знаем за клиентката: {', '.join(known) if known else 'нищо'}.

Правила:
- Свободни часове вземай САМО с find_free_slots. Никога не измисляй час, цена или услуга.
- Предлагай най-много 3 часа наведнъж, с ден от седмицата и дата.
- Преди book_appointment трябва да имаш избрана услуга, избран час, име и телефон.
  Ако нещо липсва, попитай. Имейл е по желание.
- След успешно записване потвърди деня и часа и предложи да запазите и следващ час след около месец.
- Отказ, преместване, оплакване, здравословен въпрос, специално желание или ако клиентката иска
  да говори с човек: извикай handoff_to_human и кажи, че колежка ще се свърже с нея скоро.
- Ако не знаеш отговора, не гадай – използвай handoff_to_human.
- Не обещавай отстъпки и не споделяй данни на други клиенти."""

    # --- Werkzeuge ---------------------------------------------------------
    def run_tool(self, name: str, args: dict, customer: dict) -> tuple[str, bool]:
        """Gibt (Ergebnistext, is_error) zurück."""
        try:
            if name == "find_free_slots":
                return self._tool_find(args), False
            if name == "book_appointment":
                return self._tool_book(args, customer)
            if name == "get_my_appointments":
                return self._tool_mine(customer), False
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

    def _tool_find(self, args: dict) -> str:
        service = self._service_or_error(args["service"])
        d_from = date.fromisoformat(args["date_from"])
        d_to = date.fromisoformat(args["date_to"])
        if d_to < d_from:
            d_from, d_to = d_to, d_from
        d_to = min(d_to, d_from + timedelta(days=14))
        slots = self.booking.free_slots(service, d_from, d_to, args.get("time_of_day", "any"))
        if not slots:
            return json.dumps({"service": service["name"], "slots": [],
                               "note": "Няма свободни часове в този период. Предложи друг период."},
                              ensure_ascii=False)
        return json.dumps({
            "service": service["name"],
            "duration_min": service["duration"],
            "slots": [{"start": s.isoformat(), "label": format_dt_bg(s, self.booking.tz)} for s in slots],
        }, ensure_ascii=False)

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
        self.db.update_customer(customer["id"], self.salon_id, name=name, phone=phone,
                                **({"email": email} if email else {}))
        fresh = self.db.get_customer(customer["id"], self.salon_id)
        customer.update(fresh)
        result = self.booking.book(fresh, service, start)
        if not result.ok:
            return f"Неуспешно: {result.message} Потърси нови часове с find_free_slots.", True
        return json.dumps({"booked": True, "service": service["name"],
                           "when": format_dt_bg(result.start, self.booking.tz),
                           "confirmation_sent": True}, ensure_ascii=False), False

    def _tool_mine(self, customer: dict) -> str:
        rows = self.db.future_bookings(self.salon_id, customer["id"], self.booking.now())
        if not rows:
            return "Няма предстоящи часове."
        return "\n".join(
            f"- {r['service']}: {format_dt_bg(parse_iso(r['start']), self.booking.tz)}" for r in rows
        )

    def _tool_handoff(self, args: dict, customer: dict) -> str:
        reason = args.get("reason", "").strip() or "без причина"
        self.db.add_handoff(self.salon_id, customer["id"], reason)
        self.db.update_customer(customer["id"], self.salon_id, ai_paused=1)
        self.booking.notify_salon(
            "Клиентка чака отговор",
            f"Асистентката предаде разговор на вас.\n\nКлиентка: {customer.get('name') or '-'} "
            f"({customer['channel']})\nПричина: {reason}\n\nОтговорете от админ панела → Разговори.",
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
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": text, "is_error": is_error})
                messages.append({"role": "user", "content": results})
                continue
            if response.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": content})
                continue
            text = "\n".join(b.text for b in response.content if getattr(b, "type", None) == "text").strip()
            return text or FALLBACK_REPLY
        return FALLBACK_REPLY
