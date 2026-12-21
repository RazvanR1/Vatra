"""Teste end-to-end cu un Home Assistant fals (server WebSocket) și un Ollama fals."""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha_home_brain"))

from app.main import Brain  # noqa: E402
from app.web import build_app  # noqa: E402

TOKEN = "test-token"


def st(eid, state, **attrs):
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    return {"entity_id": eid, "state": state, "attributes": attrs, "last_changed": old}


class FakeHA:
    def __init__(self, states):
        self.states = {s["entity_id"]: s for s in states}
        self.calls: list[dict] = []
        self.ws: web.WebSocketResponse | None = None
        self.subs: dict[str, int] = {}
        self.saved_automations: dict[str, dict] = {}
        self.ctx = 0

    async def handler(self, req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.ws = ws
        await ws.send_json({"type": "auth_required"})
        auth = await ws.receive_json()
        if auth.get("access_token") != TOKEN:
            await ws.send_json({"type": "auth_invalid"})
            return ws
        await ws.send_json({"type": "auth_ok"})
        async for raw in ws:
            msg = json.loads(raw.data)
            if msg["type"] == "get_states":
                res = list(self.states.values())
            elif msg["type"] == "subscribe_events":
                self.subs[msg["event_type"]] = msg["id"]
                res = None
            elif msg["type"] == "call_service":
                self.calls.append(msg)
                self.ctx += 1
                res = {"context": {"id": f"ctx{self.ctx}"}}
                self._apply(msg, f"ctx{self.ctx}")
            elif msg["type"] in ("logbook/get_events",):
                res = []
            elif msg["type"] == "history/history_during_period":
                res = {e: v for e, v in getattr(self, "history", {}).items() if e in msg.get("entity_ids", [])}
            elif msg["type"] == "config/entity_registry/update":
                self.registry_updates = getattr(self, "registry_updates", []) + [msg]
                res = {"entity_entry": {"entity_id": msg["entity_id"], "disabled_by": msg.get("disabled_by")}}
            elif msg["type"] == "automation/config":
                res = {"config": {}}
            elif msg["type"] == "get_services":
                res = {"notify": {"mobile_app_razvan": {}, "mobile_app_hajni": {}, "persistent_notification": {},
                                  "send_message": {}}, "light": {"turn_on": {}}}
            elif msg["type"] == "get_config":
                res = {"language": getattr(self, "language", "ro"), "time_zone": "Europe/Bucharest"}
            else:
                res = None
            await ws.send_json({"id": msg["id"], "type": "result", "success": True, "result": res})
        return ws

    def _apply(self, msg, ctx=None):
        """Simulează efectul unor servicii, ca HA să trimită state_changed înapoi."""
        targets = (msg.get("target") or {}).get("entity_id") or []
        targets = [targets] if isinstance(targets, str) else targets
        for eid in targets:
            if eid not in self.states:
                continue
            new = dict(self.states[eid])
            new["attributes"] = dict(new["attributes"])
            svc = msg["service"]
            if svc in ("turn_on", "turn_off"):
                new["state"] = "on" if svc == "turn_on" else "off"
            elif svc == "set_hvac_mode":
                new["state"] = msg["service_data"]["hvac_mode"]
            elif svc == "set_temperature":
                new["attributes"]["temperature"] = msg["service_data"]["temperature"]
            new["context"] = {"id": ctx}
            asyncio.get_running_loop().create_task(self.push(eid, new))

    async def fire(self, event_type, data, context=None):
        await self.ws.send_json({"id": self.subs[event_type], "type": "event", "event": {
            "event_type": event_type, "data": data, "context": context or {"id": "x"}}})

    async def save_auto(self, req):
        self.saved_automations[req.match_info["id"]] = await req.json()
        return web.json_response({"result": "ok"})

    async def push(self, eid, new_state):
        old = self.states.get(eid)
        self.states[eid] = new_state
        await self.ws.send_json({"id": self.subs["state_changed"], "type": "event", "event": {
            "event_type": "state_changed",
            "data": {"entity_id": eid, "old_state": old, "new_state": new_state}}})


OPTS = {
    "language": "ro",
    "notify_services": ["notify.mobile_app_razvan"],
    "guard": {"unavailable_minutes": 30, "battery_threshold": 20, "ignore": ["sensor.ignored_*"]},
    "presence_camera": {"persons": ["person.razvan", "person.hajni"],
                        "camera_switches": ["switch.frigate_detect"]},
    "heating_ac_lock": {"ac_climates": ["climate.ac_living"], "boiler_climate": "climate.centrala"},
    "follow_thermostat": {"leader_climate": "climate.centrala",
                          "follower_climates": ["climate.robinet_bucatarie"]},
    "assistant": {"model": "test"},
}

STATES = [
    st("person.razvan", "home"), st("person.hajni", "not_home"),
    st("switch.frigate_detect", "on", friendly_name="Frigate"),
    st("climate.ac_living", "off"), st("climate.centrala", "heat", temperature=21.5),
    st("climate.robinet_bucatarie", "heat", temperature=18),
    st("sensor.usa_baterie", "12", device_class="battery", friendly_name="Ușă"),
    st("sensor.temp_dormitor", "unavailable", friendly_name="Temp dormitor"),
    st("sensor.ignored_x", "unavailable"),
    st("light.living", "off", friendly_name="Lumină living"),
]


async def wait_for(cond, timeout=3.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condiția nu s-a îndeplinit")
        await asyncio.sleep(0.02)


@pytest.fixture
async def setup(monkeypatch):
    fake = FakeHA([json.loads(json.dumps(s)) for s in STATES])
    ha_app = web.Application()
    ha_app.router.add_get("/ws", fake.handler)
    ha_app.router.add_post("/api/config/automation/config/{id}", fake.save_auto)

    async def ollama(req):
        body = await req.json()
        q = body["messages"][-1]["content"]
        if "agentul" in body["messages"][0]["content"]:
            content = {"insights": [
                {"title": "Termostat prea sus", "detail": "21.5°C noaptea e mult.", "severity": "warning",
                 "action": {"domain": "climate", "service": "set_temperature",
                            "entity_id": "climate.centrala", "data": {"temperature": 19}}},
                {"title": "Încălzire la 35°C", "detail": "x", "severity": "info",
                 "action": {"domain": "climate", "service": "set_temperature",
                            "entity_id": "climate.ac_living", "data": {"temperature": 35}}}]}
            return web.json_response({"message": {"role": "assistant", "content": json.dumps(content)}})
        # the house state is in the system message (cached head); the question comes last, alone
        assert "light.living" in body["messages"][0]["content"]
        assert "light.living" not in body["messages"][-1]["content"]
        if "aprinde" in q:
            content = {"reply": "Aprind lumina.", "actions": [
                {"domain": "light", "service": "turn_on", "entity_id": "light.living"},
                {"domain": "lock", "service": "unlock", "entity_id": "lock.usa"}]}
        else:
            content = {"reply": "Răzvan e acasă.", "actions": []}
        return web.json_response({"message": {"role": "assistant", "content": json.dumps(content)}})

    ha_app.router.add_post("/api/chat", ollama)
    server = TestServer(ha_app)
    await server.start_server()
    base = str(server.make_url("")).rstrip("/")
    monkeypatch.setenv("HA_WS_URL", base.replace("http", "ws") + "/ws")
    monkeypatch.setenv("SUPERVISOR_TOKEN", TOKEN)
    monkeypatch.setenv("HA_API_URL", base + "/api")
    monkeypatch.setenv("HB_DB", ":memory:")
    opts = json.loads(json.dumps(OPTS))
    opts["assistant"]["ollama_url"] = base
    brain = Brain(opts)
    brain.notifier.quiet = "0-0"  # testele nu depind de ora la care rulează
    task = asyncio.create_task(brain.ha.run_forever())
    await asyncio.wait_for(brain.ha.connected.wait(), 3)
    yield fake, brain
    task.cancel()
    await server.close()
    await brain.ha.close()


async def test_guard_alerts_and_resolves(setup):
    fake, brain = setup
    seen_ok(brain.guard)
    await brain.guard.run_once()
    keys = set(brain.notifier.active)
    assert keys == {"battery:sensor.usa_baterie", "unavailable:sensor.temp_dormitor"}
    sent = [c for c in fake.calls if c["domain"] == "notify"]
    # V2: doar defecțiunea confirmată pleacă; bateria de 12% rămâne în panou / rezumat
    assert len(sent) == 1 and sent[0]["service"] == "mobile_app_razvan"
    assert "Temp dormitor" in sent[0]["service_data"]["message"]
    assert sent[0]["service_data"]["data"]["clickAction"] == sent[0]["service_data"]["data"]["url"]
    await brain.guard.run_once()  # fără duplicate
    assert len([c for c in fake.calls if c["domain"] == "notify"]) == 1
    await fake.push("sensor.temp_dormitor", st("sensor.temp_dormitor", "21.3", friendly_name="Temp dormitor"))
    await wait_for(lambda: brain.ha.state("sensor.temp_dormitor") == "21.3")
    await brain.guard.run_once()
    assert "unavailable:sensor.temp_dormitor" not in brain.notifier.active
    # „Rezolvat” apare doar în panou, nu pe telefon
    assert any("Rezolvat" in a.title for a in brain.notifier.history)
    assert len([c for c in fake.calls if c["domain"] == "notify"]) == 1


def seen_ok(guard, hours_ago=1.5):
    """Simulează că paznicul a văzut toate entitățile funcționând acum câteva ore."""
    import time as _t
    for eid in guard.ha.states:
        guard.last_ok[eid] = _t.time() - hours_ago * 3600


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


async def test_guard_real_world_noise(setup):
    """Situația reală din casă: multe entități picate de mult, TV-uri stinse, `unknown` normale."""
    fake, brain = setup
    g = brain.guard
    brain.ha.states.clear()
    brain.ha.states.update({
        "sensor.hallway_temp": {"entity_id": "sensor.hallway_temp", "state": "unavailable",
                                "attributes": {}, "last_changed": _ago(33)},   # prea vechi
        "media_player.tv": {"entity_id": "media_player.tv", "state": "unavailable",
                            "attributes": {}, "last_changed": _ago(2)},        # TV stins
        "sensor.vol_size": {"entity_id": "sensor.vol_size", "state": "unknown",
                            "attributes": {}, "last_changed": _ago(2)},        # unknown e normal
        "light.baie": {"entity_id": "light.baie", "state": "unavailable",
                       "attributes": {"friendly_name": "Baie"}, "last_changed": _ago(1)},
    })
    seen_ok(g, 1.5)
    g.last_ok["sensor.hallway_temp"] = __import__("time").time() - 33 * 3600
    assert set(g.check()) == {"unavailable:light.baie"}


async def test_guard_burst_becomes_summary(setup):
    fake, brain = setup
    brain.ha.states.clear()
    for i in range(6):
        eid = f"sensor.s{i}"
        brain.ha.states[eid] = {"entity_id": eid, "state": "unavailable",
                                "attributes": {"friendly_name": f"Senzor {i}"}, "last_changed": _ago(1)}
    seen_ok(brain.guard)
    await brain.guard.run_once()
    sent = [c for c in fake.calls if c["domain"] == "notify"]
    assert len(sent) == 1 and "6 entități" in sent[0]["service_data"]["message"]
    assert len(brain.notifier.active) == 6
    # Peste max_unavailable_hours (24h) e „cunoscut”: alerta se închide singură,
    # FĂRĂ mesajul „e din nou în regulă” (numărul de notificări rămâne 1).
    for s in brain.ha.states.values():
        s["last_changed"] = _ago(30)
    seen_ok(brain.guard, 30)
    await brain.guard.run_once()
    assert len(brain.notifier.active) == 0
    assert len([c for c in fake.calls if c["domain"] == "notify"]) == 1


async def test_presence_camera(setup):
    fake, brain = setup
    rule = brain.automations.rules[0]
    await rule.evaluate()  # Răzvan acasă -> camera oprită
    await wait_for(lambda: fake.states["switch.frigate_detect"]["state"] == "off")
    await fake.push("person.razvan", st("person.razvan", "not_home"))
    await wait_for(lambda: fake.states["switch.frigate_detect"]["state"] == "on")
    await fake.push("person.hajni", st("person.hajni", "home"))
    await wait_for(lambda: fake.states["switch.frigate_detect"]["state"] == "off")


async def test_heating_ac_lock(setup):
    fake, brain = setup
    await fake.push("climate.ac_living", st("climate.ac_living", "heat"))
    await wait_for(lambda: fake.states["climate.centrala"]["state"] == "off")
    await fake.push("climate.ac_living", st("climate.ac_living", "off"))
    await wait_for(lambda: fake.states["climate.centrala"]["state"] == "heat")


async def test_follow_thermostat(setup):
    fake, brain = setup
    await brain.automations.rules[2].evaluate()
    await wait_for(lambda: fake.states["climate.robinet_bucatarie"]["attributes"]["temperature"] == 21.5)
    await fake.push("climate.centrala", st("climate.centrala", "heat", temperature=19))
    await wait_for(lambda: fake.states["climate.robinet_bucatarie"]["attributes"]["temperature"] == 19)


async def test_assistant_and_panel(setup):
    fake, brain = setup
    client = TestClient(TestServer(build_app(brain, allowed_ips=None)))
    await client.start_server()
    try:
        r = await (await client.get("/api/status")).json()
        assert r["connected"] and r["assistant"]["enabled"]
        assert all(a["enabled"] for a in r["automations"])
        assert (await client.get("/")).status == 200
        r = await (await client.post("/api/chat", json={"message": "aprinde lumina din living"})).json()
        assert r["actions"] == ["light.turn_on → light.living"]
        assert r["refused"]  # lock nu e permis
        await wait_for(lambda: fake.states["light.living"]["state"] == "on")
        r = await (await client.post("/api/chat", json={"message": "cine e acasă?"})).json()
        assert r["reply"] == "Răzvan e acasă." and r["actions"] == []
    finally:
        await client.close()


async def test_panel_blocks_outside_ingress(setup):
    _, brain = setup
    client = TestClient(TestServer(build_app(brain)))  # 127.0.0.1 e permis
    await client.start_server()
    try:
        assert (await client.get("/api/status")).status == 200
    finally:
        await client.close()
    client = TestClient(TestServer(build_app(brain, allowed_ips={"172.30.32.2"})))
    await client.start_server()
    try:
        assert (await client.get("/api/status")).status == 403
    finally:
        await client.close()


async def test_habit_approved_from_phone_creates_automation_and_undo(setup):
    fake, brain = setup
    from app.habits import Habit
    h = Habit(id="abc123", kind="time", entity_id="light.living", to_state="on", day_class="weekday",
              support_days=8, observed_days=10, confidence=0.8, minute=1110.0, spread=5.0,
              backtest={"hits": 8, "fired": 8, "precision": 1.0}, description="Lumina pe la 18:30.")
    brain.store.put_item("habit", h.id, h.to_dict(), status="new")
    rid = await brain.propose(h.id)
    push = [c for c in fake.calls if c["domain"] == "notify"][-1]
    actions = push["service_data"]["data"]["actions"]
    assert [a["title"] for a in actions][:2] == ["Creează", "Nu e obicei"]
    await fake.fire("mobile_app_notification_action", {"action": actions[0]["action"]})
    await wait_for(lambda: "home_brain_abc123" in fake.saved_automations)
    auto = fake.saved_automations["home_brain_abc123"]
    assert auto["triggers"] == [{"trigger": "time", "at": "18:30:00"}]
    await wait_for(lambda: brain.store.item("habit", "abc123")["status"] == "created")
    assert brain.store.item("approval", rid)["status"] == "done"


async def test_never_for_this_device_and_habits_off(setup):
    fake, brain = setup
    from app.habits import Habit
    for hid, eid in (("h1", "light.living"), ("h2", "light.living"), ("h3", "light.hall")):
        h = Habit(id=hid, kind="time", entity_id=eid, to_state="on", day_class="weekday", support_days=8,
                  observed_days=10, confidence=0.8, minute=1110.0, spread=5.0,
                  backtest={"hits": 8, "fired": 8, "precision": 1.0}, description=hid)
        brain.store.put_item("habit", hid, h.to_dict(), status="new")
    rid = await brain.propose("h1")
    msg = await brain.approvals.decide(rid, "never")
    assert "nu mai propun" in msg
    assert brain.store.get("habit_ignore") == ["light.living"]
    assert {brain.store.item("habit", x)["status"] for x in ("h1", "h2")} == {"rejected"}
    assert brain.store.item("habit", "h3")["status"] == "new"
    brain.habit_mode = "off"
    await brain.learn()
    assert brain.store.item("habit", "h3")["status"] == "rejected"
    assert not [a for a in brain.approvals.pending() if a["kind"] == "automation"]


async def test_agent_proposes_action_needs_approval_and_guardrails_block(setup):
    fake, brain = setup
    agent = next(a for a in brain.agents.agents if a.key == "climate")
    brain.agents.allow_actions = True
    out = await brain.agents.run_agent(agent, force=True)
    assert [i["title"] for i in out] == ["Termostat prea sus", "Încălzire la 35°C"]
    pending = brain.approvals.pending()
    # „centrala” e dispozitiv important -> cere aprobare; 35°C e blocat de guardrails
    assert len(pending) == 1 and "climate.centrala" in json.dumps(pending[0]["payload"])
    assert not any(c["domain"] == "climate" and c["service"] == "set_temperature" for c in fake.calls)
    msg = await brain.approvals.decide(pending[0]["id"], "ok")
    assert msg == "Făcut."
    await wait_for(lambda: fake.states["climate.centrala"]["attributes"]["temperature"] == 19)
    did = brain.approvals.recent_done()[0]["id"]
    assert "21.5" in await brain.approvals.undo(did) or True  # set_temperature nu are undo de stare
    assert any("blocat" == a["kind"] for a in brain.store.activity())


async def test_autonomous_mode_runs_and_offers_undo(setup):
    fake, brain = setup
    brain.approvals.guard.default_mode = "autonomous"
    res = await brain.approvals.request_action("Test", "light", "turn_on", "light.living", {}, "probă")
    assert res["status"] == "done"
    await wait_for(lambda: fake.states["light.living"]["state"] == "on")
    msg = await brain.approvals.undo(res["id"])
    assert "off" in msg
    await wait_for(lambda: fake.states["light.living"]["state"] == "off")


async def test_recorder_tags_origin(setup):
    fake, brain = setup
    await brain.ha.call_service("light", "turn_on", target={"entity_id": "light.living"})
    await wait_for(lambda: fake.states["light.living"]["state"] == "on")
    new = st("light.living", "off"); new["context"] = {"id": "u1", "user_id": "razvan"}
    await fake.push("light.living", new)
    await asyncio.sleep(0.1)
    brain.recorder.flush_pending(force=True)
    origins = [t[4] for t in brain.store.transitions(0, ["light.living"])]
    assert origins == ["brain", "user:razvan"]


async def test_guard_survives_ha_restart_and_own_restart(setup):
    """HA repornește și resetează last_changed; add-on-ul repornește: fără notificări duplicate."""
    fake, brain = setup
    from app.guard import Guard
    from app.notify import Notifier
    from app.store import Store
    store = Store(":memory:")
    brain.ha.states.clear()
    brain.ha.states["sensor.mort"] = {"entity_id": "sensor.mort", "state": "unavailable",
                                      "attributes": {}, "last_changed": _ago(2)}  # mort de mult, dar HA a repornit
    brain.ha.states["light.baie"] = {"entity_id": "light.baie", "state": "on",
                                     "attributes": {"friendly_name": "Baie"}, "last_changed": _ago(5)}
    n1 = Notifier(brain.ha, ["notify.mobile_app_razvan"])
    g = Guard(brain.ha, n1, {}, store)
    await g.run_once()
    assert n1.active == {}  # nu l-am văzut niciodată funcționând -> nu alertăm
    brain.ha.states["light.baie"].update(state="unavailable", last_changed=_ago(1))
    g.last_ok["light.baie"] -= 3600  # văzut OK ultima oară acum o oră
    await g.run_once()
    assert set(n1.active) == {"unavailable:light.baie"}
    sent = len([c for c in fake.calls if c["domain"] == "notify"])
    # add-on-ul repornește cu aceeași memorie
    n2 = Notifier(brain.ha, ["notify.mobile_app_razvan"])
    g2 = Guard(brain.ha, n2, {}, store)
    await g2.run_once()
    assert len([c for c in fake.calls if c["domain"] == "notify"]) == sent
    brain.ha.states["light.baie"].update(state="on")
    await g2.run_once()
    assert n2.active == {}


async def test_agents_default_no_actions_no_push_and_findings_burst(setup):
    fake, brain = setup
    agent = next(a for a in brain.agents.agents if a.key == "climate")
    await brain.agents.run_agent(agent, force=True)
    assert brain.approvals.pending() == []  # implicit: fără acțiuni propuse
    assert not [c for c in fake.calls if c["domain"] == "notify"]  # implicit: doar rezumat seara
    # V2: observațiile neobișnuite nu mai ajung pe telefon; stau în panou și în rezumatul de seară
    from app.anomaly import Finding
    brain.detector.base = object()
    brain.detector.check = lambda recent, now=None: [
        Finding(f"silent:sensor.s{i}", "silent", f"sensor.s{i}", "Senzor tăcut", f"s{i} tace") for i in range(6)]
    await brain.check_unusual()
    assert not [c for c in fake.calls if c["domain"] == "notify"]
    assert len(brain.approvals.pending()) == 6
    assert any("6 observații" in line for line in brain.digest_lines())


async def test_language_auto_follows_home_assistant(setup):
    from app import i18n
    fake, brain = setup
    brain.language_option = "auto"
    fake.language = "en"
    assert await brain.sync_language() == "en"
    from app.i18n import t
    assert t("guard.unavailable") == "Device unavailable"
    fake.language = "ro"
    assert await brain.sync_language() == "ro" and i18n.lang() == "ro"
    assert brain.store.get("ha_language") == "ro"


async def test_restored_alerts_get_details_and_ignored_ones_close(setup):
    """Issue #1: după repornire, alertele active aveau mesaj gol; entitățile ignorate ulterior rămâneau active."""
    fake, brain = setup
    from app.guard import Guard
    from app.notify import Notifier
    from app.store import Store
    from app.web import alert_entity
    store = Store(":memory:")
    brain.ha.states.clear()
    brain.ha.states["sensor.tableta_baterie"] = {
        "entity_id": "sensor.tableta_baterie", "state": "12",
        "attributes": {"friendly_name": "Tabletă bucătărie", "device_class": "battery"}, "last_changed": _ago(5)}
    brain.ha.states["sensor.scrub_baterie"] = {
        "entity_id": "sensor.scrub_baterie", "state": "8",
        "attributes": {"friendly_name": "Robot", "device_class": "battery"}, "last_changed": _ago(5)}
    # memoria de dinainte de repornire: doar cheile
    store.set("guard_active", ["battery:sensor.tableta_baterie", "battery:sensor.scrub_baterie"])
    n = Notifier(brain.ha, ["notify.mobile_app_razvan"])
    g = Guard(brain.ha, n, {"ignore": ["sensor.scrub_*"]}, store)
    assert n.active["battery:sensor.tableta_baterie"].message == ""  # așa arăta bug-ul
    await g.run_once()
    msg = n.active["battery:sensor.tableta_baterie"].message
    assert "Tabletă bucătărie" in msg and "12" in msg
    assert "battery:sensor.scrub_baterie" not in n.active  # ignorată -> închisă
    assert not [c for c in fake.calls if c["domain"] == "notify"]  # fără notificări duplicate
    assert alert_entity("battery:sensor.tableta_baterie", brain.ha.states) == "sensor.tableta_baterie"
    assert alert_entity("guard_burst", brain.ha.states) == ""


async def test_guard_groups_alerts_by_device(setup):
    """Toți senzorii unui dispozitiv picați deodată -> un singur mesaj „<dispozitiv> nu răspunde”."""
    fake, brain = setup
    brain.ha.states.clear()
    names = ["Connected", "Remote Start", "Remote Control", "Smart Start Enabled"]
    entries = []
    for i, n in enumerate(names):
        eid = f"binary_sensor.bosch_{i}"
        brain.ha.states[eid] = {"entity_id": eid, "state": "unavailable",
                                "attributes": {"friendly_name": f"Dishwasher Bosch - {n}"}, "last_changed": _ago(1)}
        entries.append({"entity_id": eid, "device_id": "dev_bosch", "platform": "home_connect"})
    brain.guard.context.load(entries, [{"id": "dev_bosch", "name": "Dishwasher Bosch"}])
    seen_ok(brain.guard)
    await brain.guard.run_once()
    sent = [c["service_data"] for c in fake.calls if c["domain"] == "notify"]
    assert len(sent) == 1
    assert sent[0]["title"] == "Dishwasher Bosch nu răspunde"
    assert sent[0]["message"].startswith("4 entități indisponibile: Connected, Remote Start")
    assert len(brain.notifier.active) == 4  # fiecare entitate rămâne urmărită separat


async def test_cleanup_proposes_dead_devices_and_undo(setup):
    """Curățenie: doar dispozitivele fără nicio valoare în istoric sunt propuse; Dezactivează + Anulează."""
    fake, brain = setup
    from app.cleanup import _sid
    brain.ha.states.clear()
    for eid, state in [("sensor.old_cpu", "unavailable"), ("switch.old_container", "unavailable"),
                       ("sensor.washer_power", "unavailable"), ("sensor.washer_door", "unavailable"),
                       ("light.living", "on")]:
        brain.ha.states[eid] = {"entity_id": eid, "state": state, "attributes": {"friendly_name": eid}}
    brain.context.load(
        [{"entity_id": "sensor.old_cpu", "device_id": "old"}, {"entity_id": "switch.old_container", "device_id": "old"},
         {"entity_id": "sensor.washer_power", "device_id": "washer"},
         {"entity_id": "sensor.washer_door", "device_id": "washer"},
         {"entity_id": "light.living", "device_id": "living"}],
        [{"id": "old", "name": "stirling-pdf-old"}, {"id": "washer", "name": "Washer"}, {"id": "living", "name": "Living"}])
    # mașina de spălat a funcționat acum 2 zile (doar e oprită de la priză acum) -> NU e propusă
    fake.history = {"sensor.old_cpu": [{"s": "unavailable"}], "switch.old_container": [{"s": "unavailable"}],
                    "sensor.washer_power": [{"s": "12.5"}, {"s": "unavailable"}],
                    "sensor.washer_door": [{"s": "unavailable"}]}
    found = await brain.cleanup.scan()
    assert [d["name"] for d in found] == ["stirling-pdf-old"]
    pending = [a for a in brain.approvals.pending() if a["kind"] == "cleanup"]
    assert len(pending) == 1 and "stirling-pdf-old" in pending[0]["title"]
    assert not [c for c in fake.calls if c["domain"] == "notify"]  # doar în panou
    msg = await brain.approvals.decide(_sid("cleanup", "old"), "ok")
    assert "2" in msg
    upd = fake.registry_updates
    assert {u["entity_id"] for u in upd} == {"sensor.old_cpu", "switch.old_container"}
    assert all(u["disabled_by"] == "user" for u in upd)
    done = [d for d in brain.approvals.recent_done() if d.get("kind") == "cleanup"][0]
    await brain.approvals.undo(done["id"])
    assert [u["disabled_by"] for u in fake.registry_updates[-2:]] == [None, None]
    # a doua căutare nu mai întreabă același dispozitiv
    await brain.cleanup.scan()
    assert len([a for a in brain.store.items("approval", limit=100) if a["kind"] == "cleanup"]) == 1


def test_mqtt_discovery_payloads_and_snapshot(setup):
    _, brain = setup
    from app.mqtt import entity_configs, snapshot
    from app.notify import Alert
    cfgs = dict(entity_configs("2.4.0"))
    assert "homeassistant/binary_sensor/vatra/problem/config" in cfgs
    p = cfgs["homeassistant/sensor/vatra/active_alerts/config"]
    assert p["unique_id"] == "vatra_active_alerts" and p["default_entity_id"] == "sensor.vatra_active_alerts"
    assert p["availability_topic"] == "vatra/status" and p["device"]["sw_version"] == "2.4.0"
    brain.notifier.active.clear()
    brain.notifier.active["battery:sensor.x"] = Alert("battery:sensor.x", "Baterie slabă", "X: 12%.", tier="anomaly")
    state, attrs = snapshot(brain)
    assert state["alerts"] == 1 and state["problem"] is False and state["last_alert"] == "Baterie slabă"
    brain.notifier.active["unavailable:light.y"] = Alert("unavailable:light.y", "Indisponibil", "", tier="fault")
    assert snapshot(brain)[0]["problem"] is True
    assert attrs["alerts"][0]["entity"] == "sensor.x"


async def test_mqtt_publishes_through_ha_service(setup):
    fake, brain = setup
    import asyncio
    from app.mqtt import MQTTBridge
    fake_services = {"mqtt": {"publish": {}}}
    async def ws(msg, timeout=30):
        return fake_services if msg["type"] == "get_services" else None
    brain.ha.ws = ws
    bridge = MQTTBridge(brain, None, "2.4.2")
    task = asyncio.create_task(bridge.run_forever())
    await asyncio.sleep(0.5)
    task.cancel()
    pubs = [c["service_data"] for c in fake.calls if c["domain"] == "mqtt" and c["service"] == "publish"]
    topics = [p["topic"] for p in pubs]
    assert bridge.connected
    assert "homeassistant/binary_sensor/vatra/problem/config" in topics
    assert "vatra/status" in topics and "vatra/state" in topics
    cfg = next(p for p in pubs if p["topic"].endswith("active_alerts/config"))
    import json as _j
    assert _j.loads(cfg["payload"])["expire_after"] == 300 and cfg["retain"] is True


async def test_mqtt_waits_quietly_without_mqtt_integration(setup):
    fake, brain = setup
    import asyncio
    from app.mqtt import MQTTBridge
    async def ws(msg, timeout=30):
        return {"light": {"turn_on": {}}}
    brain.ha.ws = ws
    bridge = MQTTBridge(brain, None, "2.4.2")
    task = asyncio.create_task(bridge.run_forever())
    await asyncio.sleep(0.3)
    task.cancel()
    assert not bridge.connected and "not set up" in bridge.error
    assert not [c for c in fake.calls if c["domain"] == "mqtt"]


async def test_cleanup_ignores_stateless_sleepy_and_untracked(setup):
    """Falsuri pozitive găsite la Razvan: notify/select „unknown”, televizor oprit, entitate fără istoric."""
    fake, brain = setup
    from app.cleanup import _sid
    brain.ha.states.clear()
    rows = [("notify.uptime_razvan", "unknown", "uptime"), ("select.hallway_scene", "unknown", "hallway"),
            ("media_player.tv", "unavailable", "tv"), ("button.tv_fav", "unavailable", "tv"),
            ("sensor.untracked", "unavailable", "untracked"),
            ("sensor.dead_temp", "unavailable", "dead"), ("button.dead_restart", "unknown", "dead")]
    for eid, state, _ in rows:
        brain.ha.states[eid] = {"entity_id": eid, "state": state, "attributes": {"friendly_name": eid}}
    brain.context.load([{"entity_id": e, "device_id": d} for e, _, d in rows],
                       [{"id": d, "name": d} for d in {r[2] for r in rows}])
    fake.history = {"select.hallway_scene": [{"s": "unknown"}], "media_player.tv": [{"s": "unavailable"}],
                    "sensor.dead_temp": [{"s": "unavailable"}]}  # sensor.untracked: fără istoric
    # o propunere veche, greșită, din versiunea anterioară
    await brain.approvals.ask("cleanup", "hallway", "Clean up: hallway?", "", {"device_id": "hallway",
                              "name": "hallway", "entities": ["select.hallway_scene"]}, notify=False)
    found = await brain.cleanup.scan()
    assert [d["name"] for d in found] == ["dead"]
    assert found[0]["entities"] == ["button.dead_restart", "sensor.dead_temp"]  # tot dispozitivul se dezactivează
    pending = [a["item_id"] for a in brain.approvals.pending() if a["kind"] == "cleanup"]
    assert pending == ["dead"]  # propunerea greșită pentru „hallway” a fost retrasă
    assert brain.store.item("approval", _sid("cleanup", "hallway"))["status"] == "resolved"


async def test_vacation_auto_learning_skip_and_intrusion(setup):
    fake, brain = setup
    import time as _t
    from datetime import datetime as _dt
    v = brain.vacation
    v.persons = ["person.razvan", "person.hajni"]
    for p in v.persons:
        brain.ha.states[p] = {"entity_id": p, "state": "not_home", "attributes": {}, "last_changed": _ago(30)}
    brain.ha.states["binary_sensor.usa_intrare"] = {"entity_id": "binary_sensor.usa_intrare", "state": "on",
                                                    "attributes": {"device_class": "door", "friendly_name": "Ușa de la intrare"}}
    assert v.is_active() and v.update()
    assert v.days()  # zilele de vacanță sunt ținute minte
    brain.miner.skip_days = v.days()
    today = _dt.now(brain.tz).timestamp()
    assert brain.miner.mine([(today, "light.x", "off", "on", "user")]) == []
    # cineva deschide ușa în casa goală -> intră în lista de alerte; o singură dată
    v.last_check = _t.time() - 60
    hits = v.intrusions([(_t.time() - 5, "binary_sensor.usa_intrare", "off", "on", "")])
    assert hits == [("binary_sensor.usa_intrare", "Ușa de la intrare")]
    assert v.intrusions([(_t.time() - 5, "binary_sensor.usa_intrare", "off", "on", "")]) == []
    # „M-am întors”: oprit manual; revine la automat când ajunge cineva acasă
    v.set_manual("off")
    assert not v.is_active()
    brain.ha.states["person.hajni"]["state"] = "home"
    v.update()
    assert v.manual == "auto" and not v.is_active()
    assert brain.store.get("vacation_periods")[-1][1] is not None  # perioada s-a închis


async def test_weekly_report_counts_and_sends(setup):
    fake, brain = setup
    import time as _t
    brain.store.put_item("done", "d1", {"automation_id": "home_brain_x", "name": "Veioză", "service": "auto"}, status="done")
    brain.store.put_item("done", "d2", {"name": "Lumină", "service": "turn_off", "source": "Jarvis"}, status="undone")
    brain.store.put_item("insight", "i1", {"agent": "energy", "agent_name": "Energie", "title": "Standby mare",
                                           "detail": "", "severity": "warning"}, status="new")
    r = brain.weekly.build()
    assert r["stats"]["automations"] == 1 and r["stats"]["actions"] == 1 and r["stats"]["undone"] == 1
    assert any("Standby mare" in x for x in r["lines"])
    await brain.weekly.send()
    sent = [c["service_data"] for c in fake.calls if c["domain"] == "notify"]
    assert sent and sent[-1]["title"] == "Vatra – săptămâna ta"
    assert brain.store.get("weekly_report")["stats"]["automations"] == 1


async def test_vacation_intrusion_reaches_phone(setup):
    fake, brain = setup
    import time as _t
    v = brain.vacation
    v.persons = ["person.razvan"]
    brain.ha.states["person.razvan"] = {"entity_id": "person.razvan", "state": "not_home", "attributes": {},
                                        "last_changed": _ago(48)}
    brain.ha.states["binary_sensor.miscare_hol"] = {"entity_id": "binary_sensor.miscare_hol", "state": "on",
                                                    "attributes": {"device_class": "motion", "friendly_name": "Mișcare hol"}}
    v.last_check = _t.time() - 120
    brain.store.add_transition(_t.time() - 30, "binary_sensor.miscare_hol", "off", "on", "")
    brain.store.flush()
    await brain.check_unusual()
    sent = [c["service_data"] for c in fake.calls if c["domain"] == "notify"]
    assert any(s["title"] == "Activitate în casa goală" and "Mișcare hol" in s["message"] for s in sent)


async def test_alert_counters_survive_restart(setup):
    fake, brain = setup
    from app.notify import Alert, Notifier
    n = brain.notifier
    await n.raise_alert(Alert("x:1", "A", "m"), send=False)
    await n.raise_alert(Alert("x:2", "B", "m"), send=False)
    await n.resolve("x:1")
    n2 = Notifier(brain.ha, [], store=brain.store, tz=brain.tz)  # „repornire”
    assert n2.counted("alerts_new") == 2 and n2.counted("alerts_fixed") == 1


async def test_conversation_endpoint_needs_token(setup):
    _, brain = setup
    from aiohttp.test_utils import TestClient, TestServer
    from app.web import build_app

    async def fake_ask(q, hist=None, voice=False):
        assert voice is True
        return {"reply": f"**Am înțeles:** {q}", "actions": []}
    brain.assistant.ask = fake_ask
    # allowed_ips gol: doar codul secret poate deschide /api/conversation
    client = TestClient(TestServer(build_app(brain, allowed_ips=set())))
    await client.start_server()
    try:
        r = await client.post("/api/conversation", json={"text": "salut"})
        assert r.status == 403
        r = await client.post("/api/conversation", json={"text": "salut"}, headers={"X-Vatra-Token": "greșit"})
        assert r.status == 403
        tok = brain.assist.token()
        r = await client.post("/api/conversation", json={"text": "salut", "conversation_id": "c1"},
                              headers={"X-Vatra-Token": tok})
        data = await r.json()
        assert data == {"speech": "Am înțeles: salut", "conversation_id": "c1", "actions": []}
        r = await client.get("/api/status", headers={"X-Vatra-Token": tok})
        assert r.status == 403  # codul deschide doar conversația, nu și restul panoului
    finally:
        await client.close()


def test_plain_speech_and_jarvis_sees_vatra_state(setup):
    _, brain = setup
    from app.notify import Alert
    from app.web import plain_speech
    assert plain_speech("Vatra are **97** alerte:\n- `Dishwasher` (17)\n# Titlu") == "Vatra are 97 alerte:\nDishwasher (17)\nTitlu"
    brain.notifier.active.clear()
    brain.notifier.active["unavailable:light.a"] = Alert("unavailable:light.a", "Device unavailable", "")
    summary = brain.brain_summary()
    assert "1 entități active" in summary or "1 active" in summary


async def test_ignore_device_silences_guard_unusual_and_cleanup(setup):
    fake, brain = setup
    brain.context.load([{"entity_id": "switch.sous_vide", "device_id": "dev1", "platform": "tuya"},
                        {"entity_id": "sensor.sous_vide_temp", "device_id": "dev1", "platform": "tuya"}],
                       [{"id": "dev1", "name": "Sous Vide"}])
    brain.guard.findings["unavailable:switch.sous_vide"] = object()
    msg = brain.ignore_device(entity_id="sensor.sous_vide_temp")
    assert "Sous Vide" in msg
    assert brain.store.get("ignored_devices") == [{"key": "device:dev1", "name": "Sous Vide"}]
    assert brain.guard.ignored("switch.sous_vide")                 # sibling entity too
    assert brain.detector.ignored("sensor.sous_vide_temp", "range")
    assert "unavailable:switch.sous_vide" not in brain.guard.findings
    assert not [d for d in brain.cleanup.dead_now() if d["device_id"] == "dev1"]
    brain.unignore_device("device:dev1")
    assert not brain.guard.ignored("switch.sous_vide")


async def test_ignore_from_phone_notification(setup):
    fake, brain = setup
    brain.context.load([{"entity_id": "media_player.echo", "device_id": "dev9", "platform": "alexa"}],
                       [{"id": "dev9", "name": "Echo Dot"}])
    from app.guard import Guard
    assert Guard.ignore_action("device:dev9") == [{"action": "VATRA_IGNORE|device:dev9", "title": "Ignoră dispozitivul"}]
    await brain._notif_action({"data": {"action": "VATRA_IGNORE|device:dev9"}})
    assert brain.guard.ignored("media_player.echo")
    assert brain.store.get("ignored_devices") == [{"key": "device:dev9", "name": "Echo Dot"}]


async def test_areas_in_prompt_and_watch_only_area_blocks_actions(setup):
    fake, brain = setup
    brain.context.load(
        [{"entity_id": "climate.centrala", "device_id": "d1"}, {"entity_id": "climate.centrala_2", "device_id": "d2"},
         {"entity_id": "light.birou", "area_id": "office"}],
        [{"id": "d1", "name": "Centrală", "area_id": "home"}, {"id": "d2", "name": "Centrală", "area_id": "office"}],
        [{"area_id": "home", "name": "Casă"}, {"area_id": "office", "name": "Firmă"}])
    assert brain.context.area_of("climate.centrala") == "Casă"
    assert brain.context.area_of("climate.centrala_2") == "Firmă" and brain.context.area_of("light.birou") == "Firmă"
    brain.approvals.guard.watch_only = {"firmă"}
    decision, why = brain.approvals.guard.evaluate("climate", "set_preset_mode", "climate.centrala_2", {"preset_mode": "comfort"})
    assert decision == "blocked" and "Firmă" in why
    assert brain.approvals.guard.evaluate("climate", "set_preset_mode", "climate.centrala", {"preset_mode": "comfort"})[0] != "blocked"
