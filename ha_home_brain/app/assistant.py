"""Jarvis: răspunde despre casă și execută comenzi, prin același model local ca agenții."""
from __future__ import annotations

import fnmatch
import re
import time
import logging

from .i18n import t

log = logging.getLogger("home_brain.assistant")

CONTROL_DOMAINS = ("light", "switch", "climate", "cover", "fan", "media_player", "lock",
                   "vacuum", "humidifier", "alarm_control_panel", "scene", "script")
SENSOR_CLASSES = {"temperature", "humidity", "power", "energy", "battery", "co2", "pm25",
                  "illuminance", "gas", "moisture"}
BINARY_CLASSES = {"door", "window", "motion", "occupancy", "presence", "gas", "moisture",
                  "smoke", "opening", "lock", "problem"}
NOISE = ["switch.*_container", "sensor.*_volume_size", "*_image*", "*_restart_count",
         "*_memory_*", "*_cpu_*", "*_out_of_memory"]

class Assistant:
    def __init__(self, ha, llm, cfg: dict, approvals=None, site: str = "", extra_context=None) -> None:
        self.ha = ha
        self.llm = llm
        self.context = None        # HomeContext: leaves diagnostic / hidden entities out of the prompt
        self.last_ask = 0.0        # background agents wait while a conversation is going on
        self.last_prompt_chars = 0
        self.approvals = approvals
        self.site = site
        self.extra_context = extra_context  # funcție -> text (obiceiuri, alerte, observații)
        self.allowed = set(cfg.get("allowed_domains") or ["light", "switch", "climate", "cover",
                                                          "fan", "media_player", "scene", "script"])
        self.max_entities = int(cfg.get("max_entities", 150))

    @property
    def enabled(self) -> bool:
        return self.llm.enabled

    @property
    def model(self) -> str:
        return self.llm.model

    def _relevant(self, eid: str, st: dict) -> bool:
        if any(fnmatch.fnmatch(eid, p) for p in NOISE):
            return False
        if self.context is not None and eid in getattr(self.context, "secondary", ()):
            return False
        if st.get("state") in ("unavailable", "unknown"):
            return False
        domain = eid.split(".", 1)[0]
        dc = st.get("attributes", {}).get("device_class")
        if domain == "person" or domain in CONTROL_DOMAINS:
            return True
        if domain == "sensor":
            return dc in SENSOR_CLASSES
        if domain == "binary_sensor":
            return dc in BINARY_CLASSES
        return False

    def house_context(self) -> str:
        stable, moving = self.house_parts()
        return "\n".join(stable + moving)

    def house_parts(self) -> tuple[list[str], list[str]]:
        """(devices whose state rarely changes, measurements that move all the time) – each in a fixed order."""
        budget = self.llm.budget_chars(0.5)
        order = {"person": 0, "climate": 1, "light": 2, "binary_sensor": 3, "sensor": 4}
        items = sorted(((e, s) for e, s in self.ha.states.items() if self._relevant(e, s)),
                       key=lambda x: (order.get(x[0].split(".")[0], 5), x[0]))
        picked, size = [], 0
        for eid, st in items[: self.max_entities]:
            a = st.get("attributes", {})
            extra = f" {a['unit_of_measurement']}" if "unit_of_measurement" in a else ""
            if eid.startswith("climate."):
                extra = f" (target {a.get('temperature')}, current {a.get('current_temperature')})"
            area = self.context.area_of(eid) if self.context is not None and hasattr(self.context, "area_of") else ""
            name = a.get("friendly_name", eid) + (f" [{area}]" if area else "")
            line = f"{eid} | {name} | {st.get('state')}{extra}"
            if size + len(line) > budget:
                break
            picked.append((self._volatile(eid, st), eid, line))
            size += len(line) + 1
        # Prompt cache: every entity keeps a fixed position (by entity_id) and the ones whose value
        # moves all the time (measurements, thermostats) come last. Between two questions the text
        # only changes where a value changed – the long stable head is reused by the AI server.
        picked.sort()
        return [line for v, _, line in picked if not v], [line for v, _, line in picked if v]

    FAST_BINARY = {"motion", "occupancy", "presence", "moving", "vibration", "sound", "light",
                   "power", "running", "plug", "connectivity"}

    @classmethod
    def _volatile(cls, eid: str, st: dict) -> int:
        """1 = changes often (goes after Vatra's notes, at the end of the prompt)."""
        domain = eid.split(".", 1)[0]
        attrs = st.get("attributes", {})
        if domain in ("climate", "weather", "sun", "media_player", "water_heater", "device_tracker",
                      "timer", "counter", "vacuum", "lawn_mower", "event"):
            return 1
        if domain == "binary_sensor" and attrs.get("device_class") in cls.FAST_BINARY:
            return 1
        if domain in ("sensor", "number", "input_number", "input_datetime", "input_text"):
            state = str(st.get("state"))
            if attrs.get("device_class") in ("timestamp", "date") or re.match(r"\d{4}-\d\d-\d\d", state):
                return 1   # "last seen", "last motion"…
            try:
                float(state)
                return 1
            except ValueError:
                return 0
        return 0

    async def ask(self, question: str, history: list[dict] | None = None, voice: bool = False) -> dict:
        if not self.enabled:
            return {"reply": t("jarvis.off"), "actions": []}
        self.last_ask = time.time()
        # Prompt cache: the request is ordered from what never changes to what changes all the time –
        # instructions, devices that rarely change (fixed order), Vatra's notes (alerts, costs: change
        # every few minutes), measurements, then the conversation and the question. The AI server reuses
        # everything up to the first difference, so the long stable head is read only once.
        stable, moving = self.house_parts()
        ctx = t("jarvis.state") + "\n" + "\n".join(stable)
        more = self.extra_context() if self.extra_context else ""
        if more:
            ctx += "\n\n" + t("jarvis.observed") + "\n" + more[:2500]
        if moving:
            ctx += "\n\n" + t("jarvis.measures") + "\n" + "\n".join(moving)
        system = t("jarvis.prompt", site=self.site or t("agent.default_site"))
        if self.context is not None and getattr(self.context, "entity_area", None):
            system += "\n\n" + t("jarvis.areas")
        if voice:
            system += "\n\n" + t("jarvis.voice")
        self.last_prompt_chars = len(system) + len(ctx)
        log.debug("Jarvis prompt: %d + %d characters", len(system), len(ctx))
        messages = [{"role": "system", "content": system + "\n\n" + ctx},
                    *(history or [])[-6:],
                    {"role": "user", "content": question}]
        try:
            data, raw = await self.llm.chat_json(messages, timeout=120)
        except Exception as err:  # noqa: BLE001
            log.warning("AI server unavailable: %s", err)
            return {"reply": t("jarvis.no_model", err=err), "actions": []}
        if data is None:
            return {"reply": raw.strip() or t("jarvis.empty"), "actions": []}
        return await self._handle(data, raw)

    async def _handle(self, data: dict, raw: str = "") -> dict:
        reply = str(data.get("reply") or data.get("answer") or data.get("response") or "").strip()
        done, refused = [], []
        for act in data.get("actions") or []:
            if not isinstance(act, dict):
                continue
            domain, service, eid = act.get("domain", ""), act.get("service", ""), act.get("entity_id", "")
            if domain not in self.allowed or eid not in self.ha.states or eid.split(".", 1)[0] != domain:
                refused.append(f"{domain}.{service} {eid}")
                continue
            data_ = act.get("data") if isinstance(act.get("data"), dict) else {}
            if self.approvals is not None:
                res = await self.approvals.request_action("Jarvis", domain, service, eid, data_,
                                                          t("jarvis.asked"), user_initiated=True)
                if res["status"] == "done":
                    done.append(f"{domain}.{service} → {eid}")
                elif res["status"] == "pending":
                    refused.append(t("jarvis.pending", eid=eid))
                else:
                    refused.append(f"{eid}: {res.get('reason', res['status'])}")
                continue
            try:
                await self.ha.call_service(domain, service, data_ or None, target={"entity_id": eid})
                done.append(f"{domain}.{service} → {eid}")
            except Exception as err:  # noqa: BLE001
                refused.append(f"{eid}: {err}")
        if not reply:
            reply = t("jarvis.done") if done else t("jarvis.unexpected", raw=raw[:300])
        return {"reply": reply, "actions": done, "refused": refused}
