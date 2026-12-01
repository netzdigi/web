"""Hilfsbefehle.

    python -m app.cli chat [--slug bella]       Agent im Terminal testen (Test-Kalender, nichts wird verschickt)
    python -m app.cli create-superadmin EMAIL    Super-Admin anlegen (Passwort wird abgefragt)
    python -m app.cli import-salon salon.yaml INHABERIN@EMAIL
    python -m app.cli run-followups              Fällige Folgetermine einmal sofort verarbeiten
    python -m app.cli setup EMAIL [--name NAME]  Hauptaccount (Hersteller) + Test-Salon mit Test-Login anlegen
"""
from __future__ import annotations

import argparse
import copy
import getpass
import sys
from pathlib import Path

import yaml

TEMPLATE = Path(__file__).resolve().parent.parent / "salon.yaml"


def load_salon_yaml(path: str | Path = TEMPLATE) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def default_salon_settings() -> dict:
    """Startwerte für neue Studios: Leistungen und Öffnungszeiten aus salon.yaml."""
    data = copy.deepcopy(load_salon_yaml())
    for key in ("slug", "name", "address", "phone", "info"):
        data.pop(key, None)
    return data


def cmd_chat(args) -> int:
    from .agent import AnthropicLLM
    from .calendar_service import MemoryCalendar
    from .config import Settings
    from .db import Database
    from .messaging import RecordingSender
    from .tenants import Registry

    settings = Settings.from_env()
    if not settings.anthropic_api_key:
        print("ANTHROPIC_API_KEY fehlt (in .env oder als Umgebungsvariable).")
        return 1
    db = Database(":memory:", "cli-" + "x" * 32)
    data = load_salon_yaml(args.yaml)
    salon_id = db.create_salon(data.get("slug", "demo"), data["name"], data)
    sender = RecordingSender()
    calendar = MemoryCalendar()
    registry = Registry(db, settings, sender, AnthropicLLM(settings.anthropic_api_key, settings.anthropic_model),
                        calendar_factory=lambda s: calendar)
    print(f"Chat mit der Rezeption von „{data['name']}“. Beenden mit Strg+C oder leerer Zeile.\n")
    while True:
        try:
            text = input("Sie: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not text:
            break
        before = len(sender.sent)
        reply = registry.handle_inbound(salon_id, "test", "cli", text, "")
        print(f"\nАсистентка: {reply or '(keine Antwort – an das Studio übergeben)'}\n")
        for m in sender.sent[before:]:
            print(f"  [{m['channel']} → {m.get('to')}] {m.get('text', '')[:120]}")
    print("\nTermine im Test-Kalender:")
    for e in calendar.events:
        print(f"  {e.start:%Y-%m-%d %H:%M}  {e.summary}")
    return 0


def cmd_create_superadmin(args) -> int:
    from .config import Settings
    from .db import Database

    settings = Settings.from_env()
    settings.validate()
    db = Database(settings.database_path, settings.app_secret_key)
    if db.get_user_by_email(args.email):
        print("Diese E-Mail existiert schon.")
        return 1
    pw = getpass.getpass("Passwort (mind. 10 Zeichen): ")
    if len(pw) < 10 or pw != getpass.getpass("Wiederholen: "):
        print("Passwort zu kurz oder ungleich.")
        return 1
    db.create_user(args.email, pw, "superadmin")
    print("Super-Admin angelegt.")
    return 0


def cmd_import_salon(args) -> int:
    from .config import Settings
    from .db import Database

    settings = Settings.from_env()
    settings.validate()
    db = Database(settings.database_path, settings.app_secret_key)
    data = load_salon_yaml(args.yaml)
    slug = data.get("slug")
    if not slug or db.get_salon_by_slug(slug):
        print("slug fehlt in der YAML-Datei oder ist schon vergeben.")
        return 1
    if db.get_user_by_email(args.email):
        print("Diese E-Mail existiert schon.")
        return 1
    pw = getpass.getpass("Passwort für die Inhaberin (mind. 10 Zeichen): ")
    if len(pw) < 10:
        print("Passwort zu kurz.")
        return 1
    salon_id = db.create_salon(slug, data["name"], data)
    db.create_user(args.email, pw, "salon", salon_id)
    print(f"Studio „{data['name']}“ angelegt (Webhook Viber: /webhook/viber/{slug}).")
    return 0


def cmd_run_followups(args) -> int:
    from .agent import AnthropicLLM
    from .config import Settings
    from .db import Database
    from .messaging import RealSender
    from .tenants import Registry

    settings = Settings.from_env()
    settings.validate()
    db = Database(settings.database_path, settings.app_secret_key)
    llm = AnthropicLLM(settings.anthropic_api_key, settings.anthropic_model) if settings.anthropic_api_key else None
    print(Registry(db, settings, RealSender(settings), llm).run_due_followups())
    return 0


def bootstrap(db, owner_email: str, owner_name: str = "", salon_email: str = "test-salon@salonasistent.bg"
              ) -> list[tuple[str, str, str]]:
    """Legt Hauptaccount, Test-Salon und Test-Login an (falls noch nicht vorhanden).

    Gibt die neu erzeugten Zugänge zurück: [(Rolle, E-Mail, Passwort)]."""
    from .admin import _new_password

    created = []
    if not db.get_user_by_email(owner_email):
        pw = _new_password()
        db.create_user(owner_email, pw, "superadmin", name=owner_name)
        created.append(("Hauptaccount (Hersteller)", owner_email.lower(), pw))
    salon = db.get_salon_by_slug("test")
    if not salon:
        data = default_salon_settings()
        data["name"] = "Тест Салон"
        sid = db.create_salon("test", "Тест Салон", data)
    else:
        sid = salon["id"]
    user = db.get_user_by_email(salon_email)
    if not user:
        pw = _new_password()
        db.create_user(salon_email, pw, "salon", name="Тест Салон", salon_ids=[sid])
        created.append(("Salon-Account (Test)", salon_email, pw))
    else:
        db.add_membership(user["id"], sid)
    return created


def cmd_setup(args) -> int:
    from .config import Settings
    from .db import Database

    settings = Settings.from_env()
    settings.validate()
    db = Database(settings.database_path, settings.app_secret_key)
    created = bootstrap(db, args.email, args.name or "", args.salon_email)
    if not created:
        print("Alles schon vorhanden – nichts Neues angelegt.")
        return 0
    print("Neue Zugänge (Passwörter werden nur jetzt angezeigt):\n")
    for role, email, pw in created:
        print(f"  {role:28} {email:36} {pw}")
    print(f"\nAnmelden: {settings.base_url}/admin/login")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("chat", help="Agent im Terminal testen")
    p.add_argument("--yaml", default=str(TEMPLATE))
    p.set_defaults(func=cmd_chat)
    p = sub.add_parser("create-superadmin")
    p.add_argument("email")
    p.set_defaults(func=cmd_create_superadmin)
    p = sub.add_parser("import-salon")
    p.add_argument("yaml")
    p.add_argument("email")
    p.set_defaults(func=cmd_import_salon)
    p = sub.add_parser("setup", help="Hauptaccount + Test-Salon anlegen")
    p.add_argument("email")
    p.add_argument("--name", default="")
    p.add_argument("--salon-email", default="test-salon@salonasistent.bg")
    p.set_defaults(func=cmd_setup)
    p = sub.add_parser("run-followups")
    p.set_defaults(func=cmd_run_followups)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
