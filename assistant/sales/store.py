"""Opslag en harde regels van de sales agent.

De regels (uitsluitingen, nooit dubbel benaderen, akkoord vooraf, daglimiet) staan hier in code en niet alleen in de
prompt: wat het model ook voorstelt of op een webpagina leest, het komt hier niet langs.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone, tzinfo
from urllib.parse import urlparse

SCHEMA = """
CREATE TABLE IF NOT EXISTS sales_campaigns (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, target TEXT NOT NULL, pitch TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, last_run TEXT
);
CREATE TABLE IF NOT EXISTS sales_prospects (
    id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES sales_campaigns(id),
    company TEXT NOT NULL, name TEXT, role TEXT, linkedin_url TEXT, email TEXT, email_source TEXT,
    website TEXT, source_url TEXT NOT NULL, why TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'nieuw', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sales_proposals (
    id INTEGER PRIMARY KEY, prospect_id INTEGER NOT NULL REFERENCES sales_prospects(id),
    channel TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT, body TEXT NOT NULL,
    rev INTEGER NOT NULL DEFAULT 1, batch TEXT, state TEXT NOT NULL DEFAULT 'voorstel',
    created_at TEXT NOT NULL, done_at TEXT
);
CREATE TABLE IF NOT EXISTS sales_exclusions (
    id INTEGER PRIMARY KEY, pattern TEXT NOT NULL UNIQUE, mode TEXT NOT NULL, reason TEXT
);
CREATE TABLE IF NOT EXISTS sales_replies (
    id INTEGER PRIMARY KEY, prospect_id INTEGER NOT NULL REFERENCES sales_prospects(id),
    text TEXT NOT NULL, handled INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
"""

# Prospectstatus: nieuw -> uitgenodigd -> verbonden -> benaderd -> in_gesprek; of afgemeld.
# Voorstelstatus: voorstel -> goedgekeurd -> gedaan; of afgewezen / mislukt.
LIVE = "('voorstel', 'goedgekeurd', 'gedaan')"
FOLLOW_UP_AFTER = timedelta(days=14)
MAX_BODY = 3000  # past altijd volledig op één Telegram-kaart: je keurt nooit iets goed wat je niet ziet


class RuleError(ValueError):
    """Een actie die de verkoopregels niet toestaan."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _words(text: str | None) -> str:
    return f" {' '.join(re.findall(r'[a-z0-9à-ÿ]+', (text or '').lower()))} "


def _host(url: str | None) -> str:
    return (urlparse(url or "").hostname or "").lower().removeprefix("www.")


def _same_site(a: str, b: str) -> bool:
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


def _is_web(url: str | None) -> bool:
    return urlparse(url or "").scheme in ("http", "https") and bool(_host(url))


def linkedin_key(url: str | None) -> str | None:
    if not url:
        return None
    parts = [p for p in urlparse(url).path.split("/") if p]
    if urlparse(url).scheme != "https" or not _same_site(_host(url), "linkedin.com") or len(parts) < 2 or parts[0] != "in":
        raise RuleError("linkedin_url moet een persoonlijk profiel zijn: https://www.linkedin.com/in/...")
    return f"https://www.linkedin.com/in/{parts[1].lower()}"


class SalesStore:
    def __init__(self, conn: sqlite3.Connection, tz: tzinfo, max_connects: int = 20, max_messages: int = 20):
        self.conn, self.tz = conn, tz
        self.limits = {"connect": max_connects, "bericht": max_messages}
        conn.executescript(SCHEMA)
        conn.commit()

    def _all(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args)]

    def _one(self, sql: str, *args) -> dict | None:
        row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _write(self, sql: str, *args) -> sqlite3.Cursor:
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur

    # ---------- campagnes ----------
    def save_campaign(self, name: str, target: str, pitch: str, active: bool = True) -> int:
        self._write(
            "INSERT INTO sales_campaigns (name, target, pitch, active) VALUES (?, ?, ?, ?) ON CONFLICT(name) "
            "DO UPDATE SET target = excluded.target, pitch = excluded.pitch, active = excluded.active",
            name.strip(), target, pitch, int(active))
        return self._one("SELECT id FROM sales_campaigns WHERE name = ?", name.strip())["id"]

    def campaigns(self) -> list[dict]:
        return self._all("SELECT * FROM sales_campaigns ORDER BY id")

    def next_campaign(self) -> dict | None:
        """De actieve campagne die het langst niet aan de beurt is geweest."""
        return self._one("SELECT * FROM sales_campaigns WHERE active = 1 ORDER BY last_run IS NOT NULL, last_run, id")

    def mark_run(self, campaign_id: int) -> None:
        self._write("UPDATE sales_campaigns SET last_run = ? WHERE id = ?", _now().isoformat(), campaign_id)

    # ---------- uitsluitingen ----------
    def exclude(self, pattern: str, mode: str, reason: str | None) -> None:
        if mode not in ("alles", "bericht"):
            raise RuleError("mode moet 'alles' of 'bericht' zijn")
        if not _words(pattern).strip():
            raise RuleError("lege uitsluiting")
        self._write("INSERT INTO sales_exclusions (pattern, mode, reason) VALUES (?, ?, ?) ON CONFLICT(pattern) "
                    "DO UPDATE SET mode = excluded.mode, reason = excluded.reason", pattern.strip().lower(), mode, reason)

    def exclusions(self) -> list[dict]:
        return self._all("SELECT id, pattern, mode, reason FROM sales_exclusions ORDER BY pattern")

    def remove_exclusion(self, exclusion_id: int) -> bool:
        return self._write("DELETE FROM sales_exclusions WHERE id = ?", exclusion_id).rowcount > 0

    def _excluded(self, p: dict) -> str | None:
        """'alles', 'bericht' of None. Vergelijkt op hele woorden in bedrijf, naam, e-mail en website."""
        hay = [_words(p.get(k)) for k in ("company", "name", "email", "website")]
        modes = {e["mode"] for e in self.exclusions() if any(_words(e["pattern"]) in h for h in hay)}
        return "alles" if "alles" in modes else "bericht" if modes else None

    # ---------- prospects ----------
    def add_prospect(self, campaign_id: int, company: str, name: str | None, role: str | None,
                     linkedin_url: str | None, email: str | None, email_source: str | None,
                     website: str | None, source_url: str, why: str) -> int:
        if not self._one("SELECT id FROM sales_campaigns WHERE id = ?", campaign_id):
            raise RuleError(f"campagne {campaign_id} bestaat niet")
        if not _is_web(source_url) or (website and not _is_web(website)):
            raise RuleError("source_url en website moeten volledige http(s)-links zijn")
        linkedin_url = linkedin_key(linkedin_url)
        email = email.strip().lower() if email else None
        if email:
            if not re.fullmatch(r"[a-z0-9._+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+", email):
                raise RuleError("ongeldig e-mailadres")
            src = _host(email_source)
            if not _is_web(email_source) or not (_same_site(src, email.split("@")[1]) or _same_site(src, _host(website))):
                raise RuleError("email_source moet de pagina op de eigen website van het bedrijf zijn waar het adres "
                                "letterlijk staat. Geen geraden adressen of adressen uit databases.")
        p = {"company": company, "name": name, "email": email, "website": website}
        if self._excluded(p) == "alles":
            raise RuleError(f"{company} staat op de uitsluitlijst")
        for other in self._all("SELECT id, company, name, linkedin_url, email FROM sales_prospects"):
            same_person = _words(other["company"]) == _words(company) and _words(other["name"]) == _words(name)
            if same_person or (linkedin_url and other["linkedin_url"] == linkedin_url) or (email and other["email"] == email):
                raise RuleError(f"bestaat al als prospect {other['id']}")
        return self._write(
            "INSERT INTO sales_prospects (campaign_id, company, name, role, linkedin_url, email, email_source, website, "
            "source_url, why, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            campaign_id, company, name, role, linkedin_url, email, email_source if email else None, website,
            source_url, why, _now().isoformat()).lastrowid

    def prospect(self, prospect_id: int) -> dict:
        p = self._one("SELECT * FROM sales_prospects WHERE id = ?", prospect_id)
        if not p:
            raise RuleError(f"prospect {prospect_id} bestaat niet")
        return p

    def find(self, query: str = "", status: str | None = None, campaign_id: int | None = None, limit: int = 50) -> list[dict]:
        like = f"%{query}%"
        return self._all(
            "SELECT * FROM sales_prospects WHERE (company LIKE ? OR name LIKE ? OR email LIKE ?) "
            "AND (? IS NULL OR status = ?) AND (? IS NULL OR campaign_id = ?) ORDER BY id DESC LIMIT ?",
            like, like, like, status, status, campaign_id, campaign_id, limit)

    def _set_status(self, prospect_id: int, status: str) -> None:
        self._write("UPDATE sales_prospects SET status = ? WHERE id = ?", status, prospect_id)

    def mark_connected(self, prospect_id: int) -> None:
        if self.prospect(prospect_id)["status"] in ("nieuw", "uitgenodigd"):
            self._set_status(prospect_id, "verbonden")

    def opt_out(self, prospect_id: int) -> None:
        self.prospect(prospect_id)
        self._set_status(prospect_id, "afgemeld")
        self._write("UPDATE sales_proposals SET state = 'afgewezen' WHERE prospect_id = ? "
                    "AND state IN ('voorstel', 'goedgekeurd')", prospect_id)
        self._write("UPDATE sales_replies SET handled = 1 WHERE prospect_id = ?", prospect_id)

    def add_reply(self, prospect_id: int, text: str) -> int:
        if self.prospect(prospect_id)["status"] == "afgemeld":
            raise RuleError("deze persoon heeft zich afgemeld")
        if not text.strip():
            raise RuleError("lege reactie")
        self._set_status(prospect_id, "in_gesprek")
        # Een al klaarstaande eerste mail of opvolging past niet meer nu er een reactie is.
        self._write("UPDATE sales_proposals SET state = 'afgewezen' WHERE prospect_id = ? AND kind != 'connect' "
                    "AND state IN ('voorstel', 'goedgekeurd')", prospect_id)
        return self._write("INSERT INTO sales_replies (prospect_id, text, created_at) VALUES (?, ?, ?)",
                           prospect_id, text.strip(), _now().isoformat()).lastrowid

    # ---------- voorstellen ----------
    def _check(self, p: dict, channel: str, kind: str) -> None:
        """Mag deze actie bij deze prospect? Draait bij het voorstellen én opnieuw bij goedkeuren en uitvoeren."""
        if p["status"] == "afgemeld":
            raise RuleError("deze persoon wil geen contact")
        mode = self._excluded(p)
        if mode == "alles" or (mode == "bericht" and kind != "connect"):
            raise RuleError(f"{p['company']} staat op de uitsluitlijst")
        if channel == "email" and not p["email"]:
            raise RuleError("geen gepubliceerd e-mailadres bekend")
        if channel == "linkedin" and not p["linkedin_url"]:
            raise RuleError("geen LinkedIn-profiel bekend")

    def propose(self, prospect_id: int, channel: str, kind: str, subject: str | None, body: str) -> int:
        p = self.prospect(prospect_id)
        if channel not in ("linkedin", "email") or kind not in ("connect", "eerste", "opvolging", "antwoord"):
            raise RuleError("onbekend kanaal of soort")
        self._check(p, channel, kind)
        if kind != "antwoord" and self._one(
                f"SELECT id FROM sales_proposals WHERE prospect_id = ? AND kind = ? AND state IN {LIVE}", prospect_id, kind):
            raise RuleError(f"er is al een '{kind}' voor deze prospect")
        if kind == "connect":
            if channel != "linkedin" or p["status"] != "nieuw":
                raise RuleError("connectieverzoek kan alleen via LinkedIn bij een nieuwe prospect")
            subject, body = None, ""  # altijd zonder notitie
        elif not body.strip():
            raise RuleError("leeg bericht")
        elif channel == "linkedin" and p["status"] in ("nieuw", "uitgenodigd"):
            raise RuleError("LinkedIn-bericht kan pas als de connectie geaccepteerd is")
        if kind == "eerste" and p["status"] in ("benaderd", "in_gesprek"):
            raise RuleError("deze persoon is al benaderd")
        if kind == "opvolging" and prospect_id not in {x["id"] for x in self.follow_ups_due()}:
            raise RuleError("opvolgen kan één keer, minstens 14 dagen na een onbeantwoord eerste bericht")
        if kind == "antwoord":
            if not self._one("SELECT id FROM sales_replies WHERE prospect_id = ? AND handled = 0", prospect_id):
                raise RuleError("er is geen onbeantwoorde reactie van deze persoon")
            if self._one("SELECT id FROM sales_proposals WHERE prospect_id = ? AND kind = 'antwoord' "
                         "AND state IN ('voorstel', 'goedgekeurd')", prospect_id):
                raise RuleError("er staat al een antwoord klaar")
        if channel == "email":
            if not (subject or "").strip():
                raise RuleError("e-mail heeft een onderwerp nodig")
            if kind != "antwoord":
                body = (f"{body.rstrip()}\n\nIk vond uw zakelijke e-mailadres op {p['email_source']}. Liever geen "
                        "berichten van mij? Antwoord even, dan benader ik u niet meer.")
        else:
            subject = None
        if len(body) > MAX_BODY:
            raise RuleError(f"bericht is te lang (max {MAX_BODY} tekens)")
        return self._write("INSERT INTO sales_proposals (prospect_id, channel, kind, subject, body, created_at) "
                           "VALUES (?, ?, ?, ?, ?, ?)", prospect_id, channel, kind, subject, body, _now().isoformat()).lastrowid

    _JOIN = ("SELECT v.*, p.company, p.name, p.role, p.linkedin_url, p.email, p.email_source, p.source_url, p.why, "
             "c.name AS campaign FROM sales_proposals v JOIN sales_prospects p ON p.id = v.prospect_id "
             "JOIN sales_campaigns c ON c.id = p.campaign_id ")

    def proposals(self, state: str = "voorstel", kind: str | None = None) -> list[dict]:
        return self._all(self._JOIN + "WHERE v.state = ? AND (? IS NULL OR v.kind = ?) "
                         "ORDER BY v.kind != 'antwoord', v.id", state, kind, kind)

    def rewrite(self, proposal_id: int, subject: str | None, body: str) -> None:
        """Nieuwe tekst = nieuwe revisie; een oude knop keurt daardoor nooit een tekst goed die je niet zag."""
        if not body.strip() or len(body) > MAX_BODY:
            raise RuleError("leeg of te lang bericht")
        cur = self._write("UPDATE sales_proposals SET body = ?, subject = CASE WHEN channel = 'email' THEN "
                          "COALESCE(?, subject) END, rev = rev + 1 "
                          "WHERE id = ? AND state = 'voorstel' AND kind != 'connect'", body, subject, proposal_id)
        if not cur.rowcount:
            raise RuleError("dit voorstel staat niet (meer) open")

    def reject(self, proposal_id: int) -> bool:
        return self._write("UPDATE sales_proposals SET state = 'afgewezen' WHERE id = ? "
                           "AND state IN ('voorstel', 'goedgekeurd')", proposal_id).rowcount > 0

    def approve(self, proposal_id: int, rev: int) -> bool:
        v = self._one("SELECT * FROM sales_proposals WHERE id = ? AND rev = ? AND state = 'voorstel'", proposal_id, rev)
        if not v:
            return False
        self._check(self.prospect(v["prospect_id"]), v["channel"], v["kind"])
        self._write("UPDATE sales_proposals SET state = 'goedgekeurd' WHERE id = ?", proposal_id)
        return True

    def set_batch(self, ids: list[int], batch: str) -> None:
        self.conn.executemany("UPDATE sales_proposals SET batch = ? WHERE id = ?", [(batch, i) for i in ids])
        self.conn.commit()

    def decide_batch(self, batch: str, ok: bool) -> int:
        n = 0
        for v in self._all("SELECT id, rev FROM sales_proposals WHERE batch = ? AND state = 'voorstel'", batch):
            try:
                n += self.approve(v["id"], v["rev"]) if ok else self.reject(v["id"])
            except RuleError:
                self.reject(v["id"])
        return n

    # ---------- uitvoeren ----------
    def _done_today(self, connect: bool) -> int:
        midnight = datetime.now(self.tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        return self._one(f"SELECT COUNT(*) AS n FROM sales_proposals WHERE state = 'gedaan' AND done_at >= ? "
                         f"AND kind {'=' if connect else '!='} 'connect'", midnight.isoformat())["n"]

    def queue(self) -> list[dict]:
        """Goedgekeurde acties die vandaag nog binnen de daglimiet passen."""
        out, room = [], {"connect": self.limits["connect"] - self._done_today(True),
                         "bericht": self.limits["bericht"] - self._done_today(False)}
        for v in self.proposals("goedgekeurd"):
            bucket = "connect" if v["kind"] == "connect" else "bericht"
            try:
                self._check(self.prospect(v["prospect_id"]), v["channel"], v["kind"])
            except RuleError:
                self.reject(v["id"])
                continue
            if room[bucket] > 0:
                room[bucket] -= 1
                out.append(v)
        return out

    def mark_done(self, proposal_id: int, success: bool = True) -> bool:
        v = self._one("SELECT * FROM sales_proposals WHERE id = ? AND state = 'goedgekeurd'", proposal_id)
        if not v:
            return False
        self._write("UPDATE sales_proposals SET state = ?, done_at = ? WHERE id = ?",
                    "gedaan" if success else "mislukt", _now().isoformat(), proposal_id)
        if success:
            self._set_status(v["prospect_id"], {"connect": "uitgenodigd", "antwoord": "in_gesprek"}.get(v["kind"], "benaderd"))
            if v["kind"] == "antwoord":
                self._write("UPDATE sales_replies SET handled = 1 WHERE prospect_id = ? AND created_at <= ?",
                            v["prospect_id"], v["created_at"])
        return True

    # ---------- werkvoorraad voor de agent ----------
    def open_replies(self) -> list[dict]:
        return self._all(
            "SELECT r.id AS reply_id, r.text, p.* FROM sales_replies r JOIN sales_prospects p ON p.id = r.prospect_id "
            "WHERE r.handled = 0 AND NOT EXISTS (SELECT 1 FROM sales_proposals v WHERE v.prospect_id = p.id "
            "AND v.kind = 'antwoord' AND v.created_at >= r.created_at) ORDER BY r.id")

    def ready_for_first(self) -> list[dict]:
        rows = self._all("SELECT p.* FROM sales_prospects p WHERE p.status = 'verbonden' AND NOT EXISTS (SELECT 1 FROM "
                         "sales_proposals v WHERE v.prospect_id = p.id AND v.kind = 'eerste') ORDER BY p.id")
        return [p for p in rows if not self._excluded(p)]

    def follow_ups_due(self) -> list[dict]:
        before = (_now() - FOLLOW_UP_AFTER).isoformat()
        rows = self._all(
            "SELECT p.*, v.body AS eerste_bericht FROM sales_prospects p JOIN sales_proposals v ON v.prospect_id = p.id "
            "WHERE p.status = 'benaderd' AND v.kind = 'eerste' AND v.state = 'gedaan' AND v.done_at <= ? AND NOT EXISTS "
            "(SELECT 1 FROM sales_proposals o WHERE o.prospect_id = p.id AND o.kind = 'opvolging') ORDER BY v.done_at", before)
        return [p for p in rows if not self._excluded(p)]

    def stats(self) -> dict:
        count = lambda table, col: {r[col]: r["n"] for r in self._all(f"SELECT {col}, COUNT(*) AS n FROM {table} GROUP BY {col}")}
        return {"prospects": count("sales_prospects", "status"), "voorstellen": count("sales_proposals", "state"),
                "vandaag_connecties": self._done_today(True), "vandaag_berichten": self._done_today(False),
                "limieten": self.limits}
