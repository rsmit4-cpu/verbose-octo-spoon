import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from assistant.agent import Assistant
from assistant.db import Store
from assistant.sales.runner import SALES_PROMPT, SalesRunner
from assistant.sales.store import RuleError, SalesStore
from assistant.sales.telegram import connect_card, message_card
from assistant.sales.tools import SalesTools
from assistant.sales.web import add_routes
from assistant.tools import Toolbox

TZ = ZoneInfo("Europe/Amsterdam")


@pytest.fixture
def base(tmp_path):
    return Store(tmp_path / "t.db")


@pytest.fixture
def s(base):
    store = SalesStore(base.conn, TZ, max_connects=2, max_messages=2)
    store.save_campaign("Test", "bouwbedrijven", "afspraak maken")
    return store


def prospect(s, n=1, **kw):
    data = dict(campaign_id=1, company=f"Bouw{n} BV", name=f"Jan {n}", role="Inkoper",
                linkedin_url=f"https://www.linkedin.com/in/jan-{n}/", email=f"info@bouw{n}.nl",
                email_source=f"https://www.bouw{n}.nl/contact", website=f"https://bouw{n}.nl",
                source_url=f"https://bouw{n}.nl", why="past")
    return s.add_prospect(**{**data, **kw})


def do(s, pid, channel, kind, subject=None, body="Hallo"):
    vid = s.propose(pid, channel, kind, subject, body)
    assert s.approve(vid, 1) and s.mark_done(vid)
    return vid


def test_email_must_be_published_by_company(s):
    for bad in (None, "https://rocketreach.co/x", "bouw1.nl/contact", "https://evilbouw1.nl/"):
        with pytest.raises(RuleError):
            prospect(s, email_source=bad)
    assert prospect(s)


def test_linkedin_url_validated_and_dedupe(s):
    for bad in ("javascript:alert(1)", "https://linkedin.com.evil.nl/in/x", "https://www.linkedin.com/company/x"):
        with pytest.raises(RuleError):
            prospect(s, linkedin_url=bad)
    prospect(s)
    with pytest.raises(RuleError, match="bestaat al"):
        prospect(s, 2, linkedin_url="https://nl.linkedin.com/in/Jan-1?trk=x")


def test_exclusions(s):
    s.exclude("Bouw1", "alles", None)
    s.exclude("bouw2.nl", "bericht", "klant")
    with pytest.raises(RuleError):
        prospect(s, 1)
    p2 = prospect(s, 2)
    with pytest.raises(RuleError):
        s.propose(p2, "email", "eerste", "Hoi", "tekst")
    assert s.propose(p2, "linkedin", "connect", None, "")
    assert prospect(s, 12, company="Bouw12 BV")  # alleen hele woorden


def test_exclusion_after_approval_blocks_execution(s):
    v = s.propose(prospect(s), "linkedin", "connect", None, "")
    s.approve(v, 1)
    assert len(s.queue()) == 1
    s.exclude("bouw1 bv", "alles", None)
    assert s.queue() == [] and s.proposals("goedgekeurd") == []


def test_linkedin_flow_and_never_twice(s):
    p = prospect(s)
    v = s.propose(p, "linkedin", "connect", None, "notitie")
    assert s.proposals()[0]["body"] == ""  # nooit een notitie
    assert s.queue() == []                 # zonder akkoord niets op de werklijst
    s.approve(v, 1)
    s.mark_done(v)
    with pytest.raises(RuleError):
        s.propose(p, "linkedin", "eerste", None, "te vroeg")
    s.mark_connected(p)
    assert [x["id"] for x in s.ready_for_first()] == [p]
    do(s, p, "linkedin", "eerste")
    for channel in ("linkedin", "email"):
        with pytest.raises(RuleError):
            s.propose(p, channel, "eerste", "x", "nog eens")


def test_email_footer_and_follow_up(s):
    p = prospect(s)
    v = do(s, p, "email", "eerste", "Hoi")
    body = s.proposals("gedaan")[0]["body"]
    assert "https://www.bouw1.nl/contact" in body and "benader ik u niet meer" in body
    with pytest.raises(RuleError):
        s.propose(p, "email", "opvolging", "Re", "al?")
    old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
    s._write("UPDATE sales_proposals SET done_at = ? WHERE id = ?", old, v)
    do(s, p, "email", "opvolging", "Re")
    assert s.follow_ups_due() == []


def test_reply_and_opt_out(s):
    p = prospect(s)
    do(s, p, "email", "eerste", "Hoi")
    with pytest.raises(RuleError):
        s.propose(p, "email", "antwoord", "Re", "ongevraagd")
    s.add_reply(p, "Bel me maar")
    assert len(s.open_replies()) == 1
    v = s.propose(p, "email", "antwoord", "Re", "Doe ik")
    assert s.open_replies() == []
    s.approve(v, 1)
    s.opt_out(p)
    assert s.queue() == []
    with pytest.raises(RuleError):
        s.propose(p, "email", "antwoord", "Re", "toch nog")


def test_new_reply_after_answer_was_drafted_stays_open(s):
    p = prospect(s)
    do(s, p, "email", "eerste", "Hoi")
    s.add_reply(p, "Vraag 1")
    s.propose(p, "email", "antwoord", "Re", "A1")
    s.add_reply(p, "Vraag 2")  # het klaarstaande antwoord vervalt
    assert s.proposals() == [] and s.open_replies()[-1]["text"] == "Vraag 2"
    do(s, p, "email", "antwoord", "Re")
    assert s.open_replies() == []


def test_old_button_cannot_approve_new_text(s):
    v = s.propose(prospect(s), "email", "eerste", "Hoi", "versie 1")
    s.rewrite(v, None, "versie 2")
    assert not s.approve(v, 1)
    assert s.approve(v, 2)


def test_batch_and_daily_limit(s):
    ids = [s.propose(prospect(s, n), "linkedin", "connect", None, "") for n in range(1, 5)]
    s.set_batch(ids[:3], "b")
    assert s.decide_batch("b", True) == 3  # nummer 4 stond niet op de kaart
    q = s.queue()
    assert len(q) == 2
    for v in q:
        s.mark_done(v["id"])
    assert s.queue() == []


def test_agent_tools_have_no_user_rights(s, base):
    names = {t["name"] for t in SalesTools(s, TZ).definitions()}
    assert names == {"sales_find", "sales_add_prospect", "sales_propose", "web_search", "web_fetch"}
    with pytest.raises(ValueError):
        asyncio.run(SalesTools(s, TZ).run("sales_remove_exclusion", {"exclusion_id": 1}))
    tb = Toolbox(store=base, tz=TZ, sales=SalesTools(s, TZ, chat=True))
    all_names = [t["name"] for t in tb.definitions()]
    assert len(all_names) == len(set(all_names)) and not any("approve" in n for n in all_names)
    for t in tb.definitions():
        if "input_schema" in t:
            assert set(t["input_schema"]["required"]) == set(t["input_schema"]["properties"])
            assert t["name"].startswith("sales_") is False or hasattr(tb.sales, "_" + t["name"])
    assert "Test" in asyncio.run(tb.run("sales_status", {}, 1))


def test_cards_fit_telegram(s):
    s.propose(prospect(s, company="B" * 300, role="r" * 300), "email", "eerste", "o" * 200, "x" * 2700)
    assert len(message_card(s.proposals()[0])) <= 4096
    for n in range(2, 22):
        s.propose(prospect(s, n, company=f"C{n} " + "c" * 200, role="r" * 200), "linkedin", "connect", None, "")
    assert len(connect_card(s.proposals(kind="connect"))) < 3900


class FakeMessages:
    def __init__(self):
        self.calls = []

    async def create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})
        if len(self.calls) == 1:
            return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="t1", name="sales_add_prospect", input=dict(
                campaign_id=1, company="Nieuw BV", name=None, role=None, linkedin_url=None, email="info@nieuw.nl",
                email_source="https://nieuw.nl/contact", website="https://nieuw.nl", source_url="https://nieuw.nl", why="past"))])
        if len(self.calls) == 2:
            return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="t2", name="sales_propose", input=dict(
                prospect_id=1, channel="email", kind="eerste", subject="Kennismaken", body="Goedendag"))])
        return NS(stop_reason="end_turn", content=[NS(type="text", text="1 voorstel klaar.")])


def test_runner_round_and_schedule(s, base, tmp_path):
    fake = FakeMessages()
    agent = Assistant(SalesTools(s, TZ), "m", "low", client=NS(beta=NS(messages=fake)), system=SALES_PROMPT)
    r = SalesRunner(base, s, agent, tmp_path / "geen.md", interval_minutes=60, max_runs=2)
    now = datetime(2027, 1, 4, 8, 5, tzinfo=TZ)  # maandag
    assert not r.due(now) and not r.morning_due(now)  # standaard uit
    r.set_enabled(True)
    assert r.due(now) and r.morning_due(now)
    r.mark_morning(now)
    assert not r.morning_due(now) and not r.morning_due(now + timedelta(days=5))
    assert asyncio.run(r.run_once(now)) == "1 voorstel klaar."
    assert fake.calls[0]["system"] == SALES_PROMPT
    assert s.proposals()[0]["company"] == "Nieuw BV" and s.queue() == []
    assert not r.due(now + timedelta(minutes=59)) and r.due(now + timedelta(minutes=61))
    asyncio.run(r.run_once(now + timedelta(minutes=61)))
    assert not r.due(now + timedelta(hours=5)) and r.due(now + timedelta(days=1))
    assert asyncio.run(r.run_once(now, search=False)) is None


def test_web_worklist(s):
    p = prospect(s, name="<script>x</script>")
    v = s.propose(p, "email", "eerste", "Hoi & zo", "Regel 1\nRegel 2")
    s.approve(v, 1)
    replies = []

    async def go():
        app = web.Application()
        add_routes(app, s, "geheim", lambda: replies.append(1))
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/sales")
            assert r.status == 401 and "Bouw1" not in await r.text()
            assert (await c.post("/sales/gedaan", data={"id": v})).status == 401
            assert (await c.post("/sales/login", data={"key": "fout"})).status == 401
            r = await c.post("/sales/login", data={"key": "geheim"})
            html = await r.text()
            assert r.status == 200 and "<script>x" not in html and "mailto:info%40bouw1.nl?subject=Hoi%20%26%20zo" in html
            await c.post("/sales/gedaan", data={"id": v})
            assert s.prospect(p)["status"] == "benaderd"
            await c.post("/sales/reactie", data={"id": p, "text": "Interessant"})
            assert s.prospect(p)["status"] == "in_gesprek" and replies == [1]
            assert (await c.post("/sales/reactie", data={"id": p, "text": " "})).status == 400
            await c.post("/sales/reactie", data={"id": p, "text": "", "stop": "1"})
            assert s.prospect(p)["status"] == "afgemeld"
    asyncio.run(go())
