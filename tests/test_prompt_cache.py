"""Jarvis: the house state is ordered oldest change first, so the AI server can reuse its prompt cache."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha_home_brain"))

from app.assistant import Assistant  # noqa: E402


def _st(state, updated, name):
    return {"state": state, "last_updated": updated, "attributes": {"friendly_name": name}}


def _assistant(states):
    llm = SimpleNamespace(enabled=True, model="m", budget_chars=lambda share: 100000)
    return Assistant(SimpleNamespace(states=states), llm, {})


def _num(state, updated, name):
    return {"state": state, "last_updated": updated, "attributes": {"friendly_name": name, "device_class": "temperature"}}


def test_fixed_positions_and_measurements_last():
    states = {
        "person.a": _st("home", "2026-11-22T20:00:00+00:00", "A"),
        "sensor.power": _num("120", "2026-11-22T21:00:00+00:00", "Power"),
        "light.hall": _st("off", "2026-11-01T10:00:00+00:00", "Hall"),
        "switch.pump": _st("on", "2026-11-20T08:00:00+00:00", "Pump"),
    }
    first = _assistant(states).house_context().splitlines()
    assert [line.split(" | ")[0] for line in first] == ["light.hall", "person.a", "switch.pump", "sensor.power"]
    # The pump and the power change: only those lines differ, nothing moves.
    states["switch.pump"] = _st("off", "2026-11-22T22:00:00+00:00", "Pump")
    states["sensor.power"] = _num("80", "2026-11-22T22:00:00+00:00", "Power")
    second = _assistant(states).house_context().splitlines()
    assert second[:2] == first[:2] and second[2].endswith("| off") and second[3].endswith("| 80")


def test_history_comes_after_the_house_state():
    import asyncio
    sent = []

    class LLM:
        enabled, model = True, "m"
        def budget_chars(self, share): return 100000
        async def chat_json(self, messages, timeout=120):
            sent.append(messages); return {"reply": "ok"}, "ok"
    a = Assistant(SimpleNamespace(states={"light.hall": _st("off", "2026-11-01T10:00:00+00:00", "Hall")}), LLM(), {})
    hist = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}]
    asyncio.run(a.ask("q2", hist))
    m = sent[0]
    assert m[0]["role"] == "system" and "light.hall" in m[0]["content"]
    assert m[1:3] == hist and m[3] == {"role": "user", "content": "q2"}


def test_diagnostic_and_hidden_entities_stay_out_of_the_prompt():
    states = {"light.hall": _st("off", "2026-11-01T10:00:00+00:00", "Hall"),
              "sensor.hall_signal": {**_st("-60", "2026-11-01T10:00:00+00:00", "Signal"),
                                     "attributes": {"friendly_name": "Signal", "device_class": "temperature"}}}
    a = _assistant(states)
    assert "sensor.hall_signal" in a.house_context()
    a.context = SimpleNamespace(secondary={"sensor.hall_signal"})
    assert "sensor.hall_signal" not in a.house_context() and "light.hall" in a.house_context()


def test_json_mode_option():
    from app.llm import LLM
    assert LLM({"backend": "openai", "openai_url": "http://x/v1"})._json_mode is True
    assert LLM({"backend": "openai", "openai_url": "http://x/v1", "json_mode": False})._json_mode is False


def test_notes_sit_between_stable_devices_and_measurements():
    import asyncio
    sent = []

    class LLM:
        enabled, model = True, "m"
        def budget_chars(self, share): return 100000
        async def chat_json(self, messages, timeout=120):
            sent.append(messages[0]["content"]); return {"reply": "ok"}, "ok"
    states = {"light.hall": _st("off", "2026-11-01T10:00:00+00:00", "Hall"),
              "sensor.power": _num("120", "2026-11-22T21:00:00+00:00", "Power")}
    a = Assistant(SimpleNamespace(states=states), LLM(), {})
    a.extra_context = lambda: "- NOTE: 2 alerts"
    asyncio.run(a.ask("q"))
    s = sent[0]
    assert s.index("light.hall") < s.index("NOTE: 2 alerts") < s.index("sensor.power")


def test_motion_and_timestamps_count_as_measurements():
    v = Assistant._volatile
    assert v("binary_sensor.hall_motion", {"state": "on", "attributes": {"device_class": "motion"}}) == 1
    assert v("binary_sensor.front_door", {"state": "off", "attributes": {"device_class": "door"}}) == 0
    assert v("sensor.phone_last_seen", {"state": "2026-12-10T08:12:00+00:00", "attributes": {"device_class": "timestamp"}}) == 1
    assert v("sensor.washer_status", {"state": "idle", "attributes": {}}) == 0
    assert v("device_tracker.phone", {"state": "home", "attributes": {}}) == 1


def test_area_shows_next_to_the_name():
    a = _assistant({"climate.centrala_2": {"state": "heat", "last_updated": "x", "attributes": {"friendly_name": "Centrală"}}})
    a.context = SimpleNamespace(secondary=set(), area_of=lambda e: "Firmă", entity_area={"climate.centrala_2": "Firmă"})
    assert "climate.centrala_2 | Centrală [Firmă] | heat" in a.house_context()
