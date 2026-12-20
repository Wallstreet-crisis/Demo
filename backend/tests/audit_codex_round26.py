"""Explicit diagnostic probes for 628ce0e. Run with pytest tests/audit_codex_round26.py -s."""
from news_time_support import t, timed_news_room
from test_news_attention_channels import _forward, _promote, _configure_m3, BOT_A
from test_news_inspection_timed import _fresh_inspection_target
from test_auth_contract_flow import _rule_terms
import pytest

def setup_room(factory,mp):
    mp.setenv("IF_NEWS_ATTENTION_CYCLE_MIN","30")
    mp.setenv("IF_NEWS_ATTENTION_CYCLE_MAX","30")
    _configure_m3(mp)
    return factory("review26",players={"alice":100000.,"host":100000.,"bob":100000.},clock=t(0))

def step(h,i):
    h.set_clock(t(i))
    h.tick_at(t(i),limit=200)

@pytest.mark.parametrize("draft",[False,True])
def test_unsigned(timed_news_room,monkeypatch,draft):
    h=setup_room(timed_news_room,monkeypatch)
    u="user:alice"
    if draft:
        r=h.env.request("POST","/contracts/create",room=h.room,actor="alice",json=dict(actor_id=u,kind="RULES",title="audit",terms=_rule_terms(amount=1,src=u,dst=BOT_A),parties=[u,BOT_A],required_signers=[u,BOT_A]))
        assert r.status_code==200,r.text
    _,v=h.create_material(actor="alice",at=t(0),direction="DOWN")
    _forward(h,u,v,[BOT_A],"unsigned")
    step(h,6)
    print("AUDIT draft",len(h.reaction_tasks()),len(h.tasks(kind="NEWS_ATTENTION_CYCLE")))
    assert not h.reaction_tasks()

@pytest.mark.parametrize("counter",[False,True])
def test_reader(timed_news_room,monkeypatch,counter):
    h=setup_room(timed_news_room,monkeypatch)
    c,v=h.create_material(actor="alice",at=t(0),text="BLUEGOLD 兑付暂停",direction="DOWN")
    _promote(h,"alice",v,[BOT_A],"paid")
    step(h,6)
    if counter:
        v2=h.create_variant(c,actor="alice",parent_variant_id=v,direction="UP")
        _forward(h,"alice",v2,[BOT_A],"counter")
        step(h,12)
        assert h.tasks(kind="NEWS_ATTENTION_CYCLE")[0]["due_at"] > t(18).isoformat()
    step(h,18)
    print("AUDIT reader",counter,[(x["status"],x["result"].get("outcome")) for x in h.reaction_tasks()],h.query("select first_read_at,first_judged_at from news_receipt_ledger where user_id=?",(BOT_A,)))
    if counter:
        assert not h.query("select * from news_receipt_ledger where user_id=? and variant_id=? and first_judged_at is not null",(BOT_A,v2))

@pytest.mark.parametrize("wait",[False,True])
@pytest.mark.parametrize("overlap",[False,True])
def test_pricing(timed_news_room,monkeypatch,wait,overlap):
    h=setup_room(timed_news_room,monkeypatch)
    v=_fresh_inspection_target(h,1)
    def inspect(start,length):
        body=dict(variant_id=v,player_id="bob",layer=1,window_start=start,window_length=length)
        def req(op):
            return h.env.request("POST","/news/patches/"+op,room=h.room,actor="bob",headers={"Idempotency-Key":op+str(start)},json=body).json()
        body["quote_id"]=req("quote")["quote_id"]
        return req("commit")
    before=h.cash("user:bob")
    inspect(0,12)
    first=before-h.cash("user:bob")
    if wait:
        step(h,16)
    if overlap:
        inspect(1,11)
    else:
        inspect(12,12)
    step(h,32)
    progress=h.query("select * from news_patch_inspections where variant_id=?",(v,))
    units=h.query("SELECT units FROM news_mutation_progress WHERE account_id='user:bob' AND source_id=?", (progress[0]["source_id"],))
    print("AUDIT pricing",overlap,wait,round(first,2),round(before-h.cash("user:bob"),2),units)
    assert units == [{"units":12 if overlap else 24}]
    if overlap:
        assert before-h.cash("user:bob")==pytest.approx(first)
    else:
        assert before-h.cash("user:bob") > 2*first + 0.01


def test_spent_target(timed_news_room,monkeypatch):
    from ifrontier.services.news_suppression import get_suppression
    h=setup_room(timed_news_room,monkeypatch)
    _,v=h.create_material(actor="alice",at=t(0),text="BLUEGOLD 兑付暂停",direction="DOWN")
    h.deliver(v,"bob",at=t(0),from_actor="alice",reason="PRIVATE_SHARE")
    _promote(h,"alice",v,[BOT_A],"first")
    step(h,6)
    step(h,18)
    assert h.query("select * from news_receipt_ledger where user_id=? and variant_id=? and first_judged_at is not null",(BOT_A,v))
    s=h.env.request("POST","/news/economy/suppressions",room=h.room,actor="bob",
        headers={"Idempotency-Key":"defend"}, json=dict(target_variant_id=v,scope="VERSION",budget_cash=15.,ttl_seconds=120)).json()
    cash=h.cash("user:alice")
    for i in range(3):
        _promote(h,"alice",v,[BOT_A],f"dup-{i}")
    step(h,26)
    with h.env.room_scope(h.room):
        spent=get_suppression(s["suppression_id"],actor_id="user:bob")["spent_cents"]
    print("AUDIT waste",spent,cash-h.cash("user:alice"),len(h.reaction_tasks(variant_id=v)))
    assert spent==0
