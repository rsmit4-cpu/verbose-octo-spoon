"""Tools van de sales agent. De autonome agent krijgt minder rechten dan jij in de chat, en niemand kan 'versturen'."""
from __future__ import annotations

import json
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from ..tools import I, S, S_OPT, _tool
from .store import SalesStore

I_OPT = {"type": ["integer", "null"]}

# Voor de autonome agent én de chat
AGENT_TOOLS = [
    _tool("sales_find", "Zoek in de eigen prospectdatabase.", {
        "query": {**S, "description": "Deel van bedrijf, naam of e-mail; leeg = alles"},
        "status": {**S_OPT, "description": "nieuw, uitgenodigd, verbonden, benaderd, in_gesprek, afgemeld of null"},
        "campaign_id": I_OPT,
    }),
    _tool("sales_add_prospect", "Sla een gevonden prospect op. Alleen gegevens die je echt in een bron zag; anders null.", {
        "campaign_id": I, "company": S, "name": S_OPT, "role": S_OPT,
        "linkedin_url": {**S_OPT, "description": "https://www.linkedin.com/in/..., alleen als die letterlijk in een zoekresultaat stond"},
        "email": {**S_OPT, "description": "Zakelijk adres dat het bedrijf zelf publiceert. Nooit raden of afleiden"},
        "email_source": {**S_OPT, "description": "De pagina op de bedrijfswebsite waar het adres letterlijk staat"},
        "website": S_OPT,
        "source_url": {**S, "description": "Waar je bedrijf/persoon vond"},
        "why": {**S, "description": "In één zin: waarom past deze prospect bij de campagne"},
    }),
    _tool("sales_propose", "Zet een actie klaar ter goedkeuring door de gebruiker. Er wordt niets verstuurd.", {
        "prospect_id": I,
        "channel": {"type": "string", "enum": ["linkedin", "email"]},
        "kind": {"type": "string", "enum": ["connect", "eerste", "opvolging", "antwoord"]},
        "subject": {**S_OPT, "description": "Alleen bij e-mail"},
        "body": {**S, "description": "Berichttekst; leeg bij connect"},
    }),
]

# Alleen in jouw eigen chat
CHAT_TOOLS = [
    _tool("sales_status", "Stand van zaken: campagnes, aantallen, daglimieten.", {}),
    _tool("sales_save_campaign", "Maak een campagne of werk hem bij (op naam). Zet active op false om te pauzeren.", {
        "name": S,
        "target": {**S, "description": "Doelgroep: sector, regio, omvang, functies"},
        "pitch": {**S, "description": "Boodschap en doel van het bericht"},
        "active": {"type": "boolean"},
    }),
    _tool("sales_exclude", "Sluit een bedrijf of persoon uit. Alleen als de gebruiker dat vraagt.", {
        "pattern": {**S, "description": "Bedrijfsnaam, persoonsnaam of domein"},
        "mode": {"type": "string", "enum": ["alles", "bericht"], "description": "alles = helemaal niet benaderen; bericht = wel verbinden, nooit een bericht"},
        "reason": S_OPT,
    }),
    _tool("sales_list_exclusions", "Toon de uitsluitlijst.", {}),
    _tool("sales_remove_exclusion", "Haal iets van de uitsluitlijst. Alleen als de gebruiker dat vraagt.", {"exclusion_id": I}),
    _tool("sales_list_proposals", "Toon voorstellen die op akkoord wachten.", {}),
    _tool("sales_rewrite", "Pas de tekst van een open voorstel aan. De gebruiker keurt daarna opnieuw goed via /voorstellen.", {
        "proposal_id": I, "subject": S_OPT, "body": S,
    }),
    _tool("sales_reject", "Haal een voorstel weg.", {"proposal_id": I}),
    _tool("sales_mark_connected", "De prospect heeft de LinkedIn-uitnodiging geaccepteerd.", {"prospect_id": I}),
    _tool("sales_log_reply", "Leg een ontvangen reactie van een prospect vast.", {"prospect_id": I, "text": S}),
    _tool("sales_opt_out", "Prospect wil geen contact (meer): nooit meer benaderen.", {"prospect_id": I}),
]


@dataclass
class SalesTools:
    store: SalesStore
    tz: ZoneInfo
    chat: bool = False  # True = jouw eigen chat, False = de autonome agent

    def definitions(self) -> list[dict]:
        if self.chat:
            return [*AGENT_TOOLS, *CHAT_TOOLS]
        return [*AGENT_TOOLS,
                {"type": "web_search_20260318", "name": "web_search", "max_uses": 10,
                 "user_location": {"type": "approximate", "country": "NL", "timezone": self.tz.key}},
                {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 15, "max_content_tokens": 8000,
                 "blocked_domains": ["linkedin.com"]}]

    async def run(self, name: str, args: dict, chat_id: int = 0) -> str:
        if name not in {t["name"] for t in self.definitions() if "input_schema" in t}:
            raise ValueError(f"Onbekende tool: {name}")
        out = getattr(self, f"_{name}")(**args)
        return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)

    def _sales_find(self, query, status, campaign_id):
        return self.store.find(query, status, campaign_id) or "Niets gevonden."

    def _sales_add_prospect(self, **kw):
        return {"prospect_id": self.store.add_prospect(**kw)}

    def _sales_propose(self, **kw):
        return {"proposal_id": self.store.propose(**kw), "status": "Wacht op akkoord van de gebruiker."}

    def _sales_status(self):
        return {"campagnes": self.store.campaigns(), **self.store.stats()}

    def _sales_save_campaign(self, **kw):
        return {"campaign_id": self.store.save_campaign(**kw)}

    def _sales_exclude(self, **kw):
        self.store.exclude(**kw)
        return "Uitgesloten."

    def _sales_list_exclusions(self):
        return self.store.exclusions() or "Leeg."

    def _sales_remove_exclusion(self, exclusion_id):
        return "Verwijderd." if self.store.remove_exclusion(exclusion_id) else "Niet gevonden."

    def _sales_list_proposals(self):
        return self.store.proposals() or "Geen open voorstellen."

    def _sales_rewrite(self, **kw):
        self.store.rewrite(**kw)
        return "Aangepast. De gebruiker kan de nieuwe versie goedkeuren via /voorstellen."

    def _sales_reject(self, proposal_id):
        return "Weggehaald." if self.store.reject(proposal_id) else "Niet gevonden of al uitgevoerd."

    def _sales_mark_connected(self, prospect_id):
        self.store.mark_connected(prospect_id)
        return "Vastgelegd."

    def _sales_log_reply(self, prospect_id, text):
        self.store.add_reply(prospect_id, text)
        return "Vastgelegd. De sales agent stelt een antwoord voor bij zijn volgende ronde (of nu, via /sales nu)."

    def _sales_opt_out(self, prospect_id):
        self.store.opt_out(prospect_id)
        return "Wordt niet meer benaderd."
