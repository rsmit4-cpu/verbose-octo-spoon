"""Telegram-kant van de sales agent: /sales, /voorstellen, goedkeuringsknoppen en de achtergrondlus."""
from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import datetime

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler

from .runner import SalesRunner
from .store import RuleError

log = logging.getLogger(__name__)
POLL_SECONDS = 60
CARDS = 10
CONNECTS_PER_CARD = 20
KIND = {"eerste": "Eerste bericht", "opvolging": "Opvolging", "antwoord": "Antwoord op reactie"}


def message_card(v: dict) -> str:
    who = " · ".join(x for x in (v["name"], v["role"], v["company"]) if x)
    to = f"📧 {v['email']} (bron: {v['email_source']})" if v["channel"] == "email" else f"💼 {v['linkedin_url']}"
    subject = f"Onderwerp: {v['subject']}\n\n" if v["subject"] else ""
    return f"#{v['id']} {KIND[v['kind']]} · {v['campaign'][:60]}\n{who[:200]}\n{to[:400]}\n\n{subject[:250]}{v['body']}"


def connect_card(rows: list[dict]) -> str:
    lines = [f"#{v['id']} {(v['name'] or '?')[:40]} · {(v['role'] or '-')[:40]} · {v['company'][:50]}" for v in rows]
    return f"🤝 {len(rows)} connectieverzoeken (zonder notitie)\n\n" + "\n".join(lines)


def register(app: Application, runner: SalesRunner, allowed, owner: int | None) -> None:
    store = runner.store
    now = lambda: datetime.now(store.tz)

    async def send_cards(chat_id: int) -> None:
        connects = store.proposals(kind="connect")
        messages = [v for v in store.proposals() if v["kind"] != "connect"]
        if not connects and not messages:
            await app.bot.send_message(chat_id, "Geen voorstellen die op je akkoord wachten.")
            return
        if part := connects[:CONNECTS_PER_CARD]:
            batch = secrets.token_hex(6)
            store.set_batch([v["id"] for v in part], batch)
            await app.bot.send_message(chat_id, connect_card(part) + "\n\nEen naam eruit? Typ bijv. 'haal voorstel 12 weg' "
                                       "vóór je akkoord geeft.", reply_markup=InlineKeyboardMarkup([[
                Button("✅ Alle akkoord", callback_data=f"sales:batch:{batch}:1"), Button("❌ Geen", callback_data=f"sales:batch:{batch}:0")]]))
        for v in messages[:CARDS]:
            await app.bot.send_message(chat_id, message_card(v), disable_web_page_preview=True, reply_markup=InlineKeyboardMarkup([[
                Button("✅ GO", callback_data=f"sales:ok:{v['id']}:{v['rev']}"), Button("❌ Niet", callback_data=f"sales:no:{v['id']}:0")]]))
        rest = len(connects) - len(connects[:CONNECTS_PER_CARD]) + len(messages) - len(messages[:CARDS])
        if rest:
            await app.bot.send_message(chat_id, f"Nog {rest} meer. Stuur /voorstellen als je deze hebt afgehandeld.")

    async def do_run(chat_id: int, search: bool = True, quiet: bool = False) -> None:
        try:
            report = await runner.run_once(now(), search)
        except Exception:
            log.exception("Sales-ronde mislukt")
            if not quiet:
                await app.bot.send_message(chat_id, "De sales-ronde is mislukt; zie het logbestand.")
            return
        if not quiet:
            await app.bot.send_message(chat_id, f"🔎 {report[:3500]}\n\n/voorstellen" if report else
                                       "Niets te doen. Maak eerst een campagne, of handel de open voorstellen af.")

    def spawn(coro) -> None:
        app.bot_data.setdefault("sales_tasks", set()).add(task := asyncio.create_task(coro))
        task.add_done_callback(app.bot_data["sales_tasks"].discard)

    async def reply_received() -> None:
        await do_run(owner, search=False, quiet=True)
        await send_cards(owner)

    async def sales(update: Update, context) -> None:
        if not allowed(update):
            return
        arg = context.args[0].lower() if context.args else ""
        if arg == "nu":
            await update.message.reply_text("Ik begin een ronde. Dat kan enkele minuten duren.")
            spawn(do_run(update.effective_chat.id))
            return
        if arg in ("aan", "uit"):
            runner.set_enabled(arg == "aan")
        s = store.stats()
        active = [c["name"] for c in store.campaigns() if c["active"]]
        await update.message.reply_text(
            f"Sales agent: {'aan' if runner.enabled else 'uit'} · rondes vandaag {runner.runs_on(now())}/{runner.max_runs}\n"
            f"Campagnes: {', '.join(active) or 'nog geen'}\n"
            f"Prospects: {', '.join(f'{k} {n}' for k, n in s['prospects'].items()) or 'nog geen'}\n"
            f"Wacht op akkoord: {s['voorstellen'].get('voorstel', 0)} · klaar om uit te voeren: {s['voorstellen'].get('goedgekeurd', 0)}\n"
            f"Vandaag gedaan: {s['vandaag_connecties']}/{s['limieten']['connect']} connecties, "
            f"{s['vandaag_berichten']}/{s['limieten']['bericht']} berichten\n\n"
            "/sales aan · /sales uit · /sales nu · /voorstellen"[:4000])

    async def voorstellen(update: Update, _) -> None:
        if allowed(update):
            await send_cards(update.effective_chat.id)

    async def on_button(update: Update, _) -> None:
        query = update.callback_query
        await query.answer()
        if not allowed(update):
            return
        _, action, key, arg = query.data.split(":")
        try:
            if action == "batch":
                n = store.decide_batch(key, arg == "1")
                result = f"✅ {n} goedgekeurd" if arg == "1" else f"❌ {n} afgewezen"
            elif action == "ok":
                result = "✅ Goedgekeurd, staat op je werklijst" if store.approve(int(key), int(arg)) else \
                    "⚠️ Verouderd of al afgehandeld. Stuur /voorstellen voor de actuele versie"
            else:
                result = "❌ Afgewezen" if store.reject(int(key)) else "⚠️ Al afgehandeld"
        except RuleError as exc:
            result = f"⚠️ Niet toegestaan: {exc}"
        await query.edit_message_text(f"{result}\n\n{query.message.text}"[:4096], disable_web_page_preview=True)

    async def loop() -> None:
        while True:
            try:
                if owner is not None and runner.morning_due(now()):
                    runner.mark_morning(now())
                    await app.bot.send_message(owner, "☀️ Je sales-voorstellen van vandaag:")
                    await send_cards(owner)
                if runner.due(now()):
                    await do_run(owner, quiet=True)  # 's nachts geen pushberichten; de oogst komt in de ochtendlijst
            except Exception:
                log.exception("Fout in sales-lus")
            await asyncio.sleep(POLL_SECONDS)

    app.add_handler(CommandHandler("sales", sales))
    app.add_handler(CommandHandler("voorstellen", voorstellen))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^sales:"))  # vóór de algemene knop-handler registreren
    app.bot_data["sales_loop"] = loop
    app.bot_data["sales_reply"] = lambda: spawn(reply_received())
