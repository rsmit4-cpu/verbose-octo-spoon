"""Werklijst in de browser (/sales): goedgekeurde acties uitvoeren en reacties teruggeven aan de agent.

Bedoeld voor jou, of voor je Chrome-extensie: die leest de lijst, voert uit in LinkedIn en drukt op 'Gedaan'.
"""
from __future__ import annotations

import hashlib
import hmac
from html import escape
from typing import Callable
from urllib.parse import quote

from aiohttp import web

from .store import RuleError, SalesStore

COOKIE = "sales"
CSS = """body{font:16px system-ui;max-width:760px;margin:2rem auto;padding:0 1rem;color:#1c2430;background:#f6f7f9}
article{background:#fff;border:1px solid #dde1e7;border-radius:8px;padding:1rem;margin:.8rem 0}
pre{white-space:pre-wrap;font:inherit;background:#f6f7f9;padding:.8rem;border-radius:6px}form{display:inline}
button{font:inherit;padding:.4rem .9rem;margin-right:.4rem}textarea,select,input[type=password]{font:inherit;width:100%;box-sizing:border-box;margin:.4rem 0}"""
KIND = {"connect": "Connectieverzoek (zonder notitie)", "eerste": "Eerste bericht", "opvolging": "Opvolging", "antwoord": "Antwoord"}


def _page(body: str, status: int = 200) -> web.Response:
    return web.Response(status=status, content_type="text/html", headers={"Referrer-Policy": "no-referrer"}, text=(
        f"<!doctype html><html lang=nl><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>Sales-werklijst</title><style>{CSS}</style><h1>Sales-werklijst</h1>{body}</html>"))


def _button(action: str, item: int, label: str) -> str:
    return f"<form method=post action='/sales/{action}'><input type=hidden name=id value={item}><button>{label}</button></form>"


def _who(r: dict) -> str:
    return escape(" · ".join(x for x in (r["name"], r["role"], r["company"]) if x))


def add_routes(app: web.Application, store: SalesStore, token: str, on_reply: Callable[[], None]) -> None:
    session = hmac.new(token.encode(), b"sales-sessie", hashlib.sha256).hexdigest()

    def authed(request: web.Request) -> bool:
        return hmac.compare_digest(request.cookies.get(COOKIE, "").encode(), session.encode())

    async def login(request: web.Request) -> web.Response:
        given = str((await request.post()).get("key", ""))
        if not hmac.compare_digest(given.encode(), token.encode()):
            return _page("<p>Onjuiste sleutel. <a href=/sales>Opnieuw</a></p>", 401)
        response = web.Response(status=303, headers={"Location": "/sales"})
        response.set_cookie(COOKIE, session, httponly=True, samesite="Strict", max_age=30 * 86400)
        return response

    async def index(request: web.Request) -> web.Response:
        if not authed(request):
            return _page("<form method=post action=/sales/login><label>Sleutel (API_TOKEN)"
                         "<input type=password name=key></label><button>Openen</button></form>", 401)
        items = []
        for v in store.queue():
            if v["channel"] == "email":
                link = (f"mailto:{quote(v['email'])}?subject={quote(v['subject'] or '')}"
                        f"&body={quote(v['body'].replace(chr(10), chr(13) + chr(10)))}")
                go = f"<a href='{escape(link, quote=True)}'>Open in je mailprogramma</a> ({escape(v['email'])})"
            else:
                go = f"<a href='{escape(v['linkedin_url'], quote=True)}' target=_blank rel=noopener>{escape(v['linkedin_url'])}</a>"
            text = f"<pre>{escape(v['body'])}</pre>" if v["body"] else ""
            items.append(f"<article><b>#{v['id']} {KIND[v['kind']]}</b><br>{_who(v)}<br>{go}{text}"
                         f"{_button('gedaan', v['id'], 'Gedaan')}{_button('mislukt', v['id'], 'Niet gelukt')}</article>")
        invited = "".join(f"<article>{_who(p)}<br>{_button('verbonden', p['id'], 'Geaccepteerd')}</article>"
                          for p in store.find(status="uitgenodigd", limit=200))
        people = [p for s in ("benaderd", "in_gesprek", "verbonden", "uitgenodigd") for p in store.find(status=s, limit=500)]
        options = "".join(f"<option value={p['id']}>{_who(p)}</option>" for p in people)
        reply = (f"<form method=post action=/sales/reactie><select name=id>{options}</select>"
                 "<textarea name=text rows=5 placeholder='Plak de ontvangen reactie'></textarea>"
                 "<label><input type=checkbox name=stop value=1> Wil geen contact meer</label><br>"
                 "<button>Doorgeven aan agent</button></form>") if people else "<p>Nog niemand benaderd.</p>"
        return _page(f"<h2>Uitvoeren ({len(items)})</h2>{''.join(items) or '<p>Niets goedgekeurd. Keur goed via /voorstellen in Telegram.</p>'}"
                     f"<h2>Reactie ontvangen</h2>{reply}<h2>Wacht op acceptatie</h2>{invited or '<p>Geen.</p>'}")

    async def act(request: web.Request) -> web.Response:
        if not authed(request):
            return _page("<p>Niet ingelogd.</p>", 401)
        form, action = await request.post(), request.match_info["action"]
        try:
            item = int(str(form.get("id", "")))
            if action in ("gedaan", "mislukt"):
                store.mark_done(item, success=action == "gedaan")
            elif action == "verbonden":
                store.mark_connected(item)
            elif form.get("stop"):
                store.opt_out(item)
            else:
                store.add_reply(item, str(form.get("text", "")))
                on_reply()
        except (RuleError, ValueError) as exc:
            return _page(f"<p>Niet gelukt: {escape(str(exc))}. <a href=/sales>Terug</a></p>", 400)
        return web.Response(status=303, headers={"Location": "/sales"})

    app.add_routes([web.get("/sales", index), web.post("/sales/login", login),
                    web.post("/sales/{action:gedaan|mislukt|verbonden|reactie}", act)])
