"""Punctul de intrare: creierul care leagă memoria, învățarea, detectorul, aprobările și agenții."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web

from .agents import Agents
from .anomaly import Baselines, Detector
from .approvals import Approvals
from .assistant import Assistant
from .automations import Automations
from .context import FAULT, HomeContext, tier_label
from . import i18n
from .i18n import t
from .guard import Guard
from .habits import Habit, HabitMiner, automation_index, build_automation, mark_covered
from .ha import HAClient
from .llm import LLM
from .notify import Notifier
from .recorder import Recorder
from .assist import AssistDiscovery
from .cleanup import Cleanup
from .mqtt import MQTTBridge
from .vacation import QUIET_KINDS, Vacation
from .costs import Costs
from .modes import ModeWatch
from .monthly import MonthlyReport
from .weekly import WeeklyReport
from .setup import Supervisor
from .store import Store
from .web import build_app

OPTIONS = Path(os.environ.get("HB_OPTIONS", "/data/options.json"))
log = logging.getLogger("home_brain")


class Brain:
    def __init__(self, opts: dict, store: Store | None = None) -> None:
        self.opts = opts
        self.tz = ZoneInfo(opts.get("time_zone") or os.environ.get("TZ") or "Europe/Bucharest")
        self.ha = HAClient()
        self.store = store or Store()
        # Limba: explicit din opțiuni, sau (auto) ultima limbă văzută în HA, până ne conectăm.
        self.language_option = (opts.get("language") or "auto").lower()
        i18n.resolve(self.language_option, self.store.get("ha_language"))
        ncfg = dict(opts.get("notifications") or {})
        ncfg.setdefault("quiet_hours", (opts.get("agents") or {}).get("quiet_hours", "22-7"))
        self.notifier = Notifier(self.ha, opts.get("notify_services", []), opts.get("ntfy_url", ""),
                                 cfg=ncfg, tz=self.tz, store=self.store)
        self.context = HomeContext(self.ha)
        self.context.ignored_integrations = {
            str(i).strip().lower() for i in opts.get("guard", {}).get("ignored_integrations", [])
            if str(i).strip()
        }
        self.guard = Guard(self.ha, self.notifier, opts.get("guard", {}), self.store, self.context)
        self.automations = Automations(self.ha, self.notifier, opts, self.store)
        self.recorder = Recorder(self.ha, self.store, opts.get("learning", {}))
        learn = opts.get("learning", {})
        self.persons = [p for p in learn.get("persons", []) if p]
        self.learning_enabled = bool(learn.get("enabled", True))
        self.auto_propose = bool(learn.get("propose_automations", True))
        # notify = proposals reach the phone; panel = only in the Habits tab; off = no habit learning
        mode = (learn.get("proposals") or "").lower()
        self.habit_mode = mode if mode in ("notify", "panel", "off") else ("notify" if self.auto_propose else "panel")
        self.ignore_users_opt = [u.strip() for u in learn.get("ignore_users", []) if isinstance(u, str) and u.strip()]
        self.max_proposals_per_day = int(learn.get("max_proposals_per_day", 2))
        self.miner = HabitMiner(self.tz, self.persons,
                                min_support=int(learn.get("min_support_days", 4)),
                                min_confidence=float(learn.get("min_confidence", 0.6)))
        self.detector = Detector(self.ha, opts.get("unusual", {}), self.tz, self.persons, self.context)
        self.max_finding_push = int(opts.get("unusual", {}).get("max_push_per_day", 5))
        self.detector.muted = set(self.store.get("muted", []))
        self.context.ignored = {d["key"] for d in self.store.get("ignored_devices", [])}
        self.detector.dwell_factor = self.store.get("dwell_factor", {})
        self.llm = LLM(opts.get("assistant", {}))
        self.supervisor = Supervisor()
        self.approvals = Approvals(self.ha, self.store, self.notifier, opts.get("safety", {}))
        site = opts.get("site_context", "")
        self.agents = Agents(self.ha, self.store, self.llm, self.approvals, self.notifier,
                             {**opts.get("agents", {}), "site_context": site}, self.tz, self.context)
        self.agents.extra_digest = self.digest_lines
        self.assistant = Assistant(self.ha, self.llm, opts.get("assistant", {}), self.approvals,
                                   site, self.brain_summary)
        self.assistant.context = self.context
        self.approvals.guard.area_of = self.context.area_of
        pause = 60 * float((opts.get("assistant") or {}).get("agents_pause_minutes", 10))
        self.agents.busy = lambda: time.time() - self.assistant.last_ask < pause
        self.approvals.on("action", self.approvals.handle_action)
        self.approvals.on("undo", self.approvals.handle_undo)
        self.approvals.on("automation", self._decide_habit)
        self.approvals.on("finding", self._decide_finding)
        self.vacation = Vacation(self.ha, self.store, self.persons, self.tz, opts.get("vacation", {}))
        self.cleanup = Cleanup(self.ha, self.store, self.context, self.approvals, opts.get("cleanup", {}))
        self.approvals.on("cleanup", self.cleanup.handle)
        self.approvals.on("invoice", self._seen)
        self.ha.on_event("mobile_app_notification_action", self._notif_action)
        self.approvals.undo_handlers["cleanup"] = self.cleanup.undo
        self.weekly = WeeklyReport(self, opts)
        self.monthly = MonthlyReport(self, opts)
        self.modes = ModeWatch(self.ha, self.store, self.notifier, self.tz, opts.get("modes", {}))
        self.ha.on_state_change(self._mode_change)
        self.costs = Costs(self.ha, self.llm, self.store, self.tz, opts.get("costs", {}))
        self.costs.on_new_invoice = self._new_invoice
        self._month_at = 0.0
        self.assist = AssistDiscovery(self, self.supervisor)
        self.mqtt = MQTTBridge(self, self.supervisor, os.environ.get("VATRA_VERSION", ""),
                               enabled=bool(opts.get("mqtt_entities", True)))
        self.last_learning: float | None = None
        self.findings: dict[str, dict] = {}
        self._migrate()

    def _migrate(self) -> None:
        if not self.store.get("migrated_200"):
            # V2: observațiile vechi au fost trimise fără context; pornim curat.
            for a in self.store.items("approval", "pending", limit=1000):
                if a["kind"] == "finding":
                    self.store.set_status("approval", a["id"], "resolved")
            self.store.set("migrated_200", True)
        if self.store.get("migrated_042"):
            return
        for a in self.store.items("approval", "pending", limit=1000):
            if a["kind"] in ("finding", "action"):
                self.store.set_status("approval", a["id"], "resolved")
        self.store.delete_items("insight")
        for k in ("climate", "energy", "security", "server"):
            self.store.set(f"agent_fp:{k}", None)
        self.store.set("migrated_042", True)

    # ---------- învățare ----------
    def names(self) -> dict[str, str]:
        return {e: s.get("attributes", {}).get("friendly_name", e) for e, s in self.ha.states.items()}

    async def learn(self) -> list[Habit]:
        since = time.time() - 30 * 86400
        transitions = self.store.transitions(since)
        await self.context.refresh()
        self.guard.learn_patterns(transitions)
        self.miner.skip_days = self.vacation.days()
        self.miner.ignore_users = await self._ignored_users()
        self.miner.ignore_entities = set(self.store.get("habit_ignore", [])) | {
            e for e, a in self.context.entity_area.items() if a.lower() in self.approvals.guard.watch_only}
        if self.habit_mode == "off":
            self._withdraw_habit_proposals()
            habits = []
        else:
            habits = self.miner.mine(transitions, self.names())
            if self.miner.machine_skipped:
                log.info("Habits: %d entities skipped (changed at the exact same time every day – "
                         "a schedule, not a person): %s", len(self.miner.machine_skipped),
                         ", ".join(self.miner.machine_skipped[:10]))
        try:
            index = automation_index(await self.ha.automation_configs())
        except Exception as err:  # noqa: BLE001
            log.warning("Could not read automations: %s", err)
            index = []
        mark_covered(habits, index)
        for h in habits:
            old = self.store.item("habit", h.id)
            status = old["status"] if old else ("covered" if h.covered_by else "new")
            if h.covered_by and status == "new":
                status = "covered"
            self.store.put_item("habit", h.id, h.to_dict(), status=status)
        self.detector.base = Baselines(self.tz).build(
            self.store.samples(int(since // 3600)), transitions)
        self.last_learning = time.time()
        self.store.log("învățare", t("main.learned", n=len(habits),
                                     covered=sum(1 for h in habits if h.covered_by), tr=len(transitions)))
        if self.habit_mode == "notify":
            await self._propose_strong(habits)
        return habits

    async def _ignored_users(self) -> set[str]:
        """HA users whose actions are not human habits: system users (Supervisor, cloud…) and the
        names/IDs from `learning.ignore_users` (e.g. the user an AI agent or a script logs in with)."""
        wanted = {u.lower() for u in self.ignore_users_opt}
        out = set(self.ignore_users_opt)
        try:
            users = await self.ha.ws({"type": "config/auth/list"}) or []
        except Exception as err:  # noqa: BLE001 – not admin / older HA: use the IDs as written
            log.debug("Users list not available: %s", err)
            return out
        for u in users:
            names = {str(u.get(k) or "").lower() for k in ("name", "username", "id")} - {""}
            if u.get("system_generated") or names & wanted:
                out.add(u.get("id"))
        return out - {None}

    def _withdraw_habit_proposals(self) -> None:
        for a in self.approvals.pending():
            if a.get("kind") == "automation":
                self.store.set_status("approval", a["id"], "resolved")
        for h in self.store.items("habit", ("new", "proposed"), 500):
            self.store.set_status("habit", h["id"], "rejected")

    async def _notif_action(self, event: dict) -> None:
        """'Ignore this device' pressed on a phone notification."""
        action = (event.get("data") or {}).get("action", "")
        if action.startswith("VATRA_IGNORE|"):
            msg = self.ignore_device(key=action.split("|", 1)[1])
            await self.notifier.send(t("btn.ignore_dev"), msg, "info", key="vatra_ignored")

    async def _seen(self, _item, _decision) -> str:
        return "OK"

    async def _new_invoice(self, inv: dict, cmp: dict) -> None:
        """A new invoice in Paperless: amount, kWh, and how it compares with the previous one."""
        lines = [t("inv.msg", total=f"{inv['total']:.2f}", qty=f"{inv['quantity']:.0f}", unit=inv["unit"],
                   price=f"{inv['price']:.3f}", start=inv["period_start"], end=inv["period_end"])]
        if cmp.get("day_change") is not None:
            lines.append(t("inv.day_up" if cmp["day_change"] > 0 else "inv.day_down", pct=abs(cmp["day_change"])))
        if cmp.get("price_change"):
            lines.append(t("inv.price_change", pct=f"{cmp['price_change']:+d}"))
        if cmp.get("top") and cmp["top"].get("lei") is not None:
            lines.append(t("inv.top", name=cmp["top"]["name"], lei=f"{cmp['top']['lei']:.2f}", kwh=f"{cmp['top']['kwh']:.0f}"))
        await self.approvals.ask("invoice", str(inv.get("doc_id")), t("inv.title", supplier=inv["supplier"]),
                                 " ".join(lines), {"doc_id": inv.get("doc_id")}, buttons=[("seen", "OK")], notify=True)

    def ignore_device(self, entity_id: str | None = None, key: str | None = None) -> str:
        """'Ignore this device': no offline / unusual alerts and no clean-up proposals for it."""
        if not key and entity_id:
            key, name = self.context.group_of(entity_id)
        else:
            name = next((d["name"] for d in self.store.get("ignored_devices", []) if d["key"] == key), key or "")
            if key and key.startswith("device:"):
                name = self.context.device_name.get(key[7:], name)
        if not key:
            return "—"
        items = [d for d in self.store.get("ignored_devices", []) if d["key"] != key] + [{"key": key, "name": name}]
        self.store.set("ignored_devices", items)
        self.context.ignored = {d["key"] for d in items}
        # Forget what is already raised for it.
        for k in list(self.guard.findings):
            eid = k.partition(":")[2]
            if eid and self.context.is_ignored(eid):
                self.guard.findings.pop(k, None)
        if key.startswith("device:"):
            for a in self.approvals.pending():
                if a.get("kind") == "cleanup" and a["payload"].get("device_id") == key[7:]:
                    self.store.set_status("approval", a["id"], "resolved")
        self.store.log("ignore", t("main.ignored", name=name))
        return t("main.ignored", name=name)

    def unignore_device(self, key: str) -> str:
        items = [d for d in self.store.get("ignored_devices", []) if d["key"] != key]
        self.store.set("ignored_devices", items)
        self.context.ignored = {d["key"] for d in items}
        return t("web.restored")

    async def never_for_entity(self, habit_id: str) -> str:
        """'Don't propose this device again': all its habits go away, now and in the future."""
        item = self.store.item("habit", habit_id)
        if not item:
            return t("main.habit_gone")
        eid = item["entity_id"]
        ignored = set(self.store.get("habit_ignore", [])) | {eid}
        self.store.set("habit_ignore", sorted(ignored))
        self.miner.ignore_entities = ignored
        for h in self.store.items("habit", ("new", "proposed"), 500):
            if h.get("entity_id") == eid:
                self.store.set_status("habit", h["id"], "rejected")
        for a in self.approvals.pending():
            if a.get("kind") == "automation" and (self.store.item("habit", a["payload"].get("habit_id")) or {}).get("entity_id") == eid:
                self.store.set_status("approval", a["id"], "resolved")
        return t("main.never_entity", name=self.ha.name(eid))

    def _strong(self, h: Habit) -> bool:
        return (not h.covered_by and h.confidence >= 0.75 and h.support_days >= 5
                and h.backtest.get("precision", 0) >= 0.8)

    async def _propose_strong(self, habits: list[Habit]) -> None:
        today = datetime.now(self.tz).date().isoformat()
        sent = self.store.get(f"proposals:{today}", 0)
        for h in habits:
            if sent >= self.max_proposals_per_day:
                break
            item = self.store.item("habit", h.id)
            if item and item["status"] == "new" and self._strong(h):
                await self.propose(h.id)
                sent += 1
        self.store.set(f"proposals:{today}", sent)

    async def propose(self, habit_id: str, notify: bool = True) -> str | None:
        item = self.store.item("habit", habit_id)
        if not item:
            return None
        bt = item.get("backtest", {})
        rid = await self.approvals.ask(
            "automation", habit_id, t("main.habit_title"),
            t("main.habit_msg", desc=item['description'], hits=bt.get('hits'), fired=bt.get('fired')),
            {"habit_id": habit_id},
            buttons=[("ok", t("btn.create")), ("no", t("btn.not_habit")), ("never", t("btn.never_entity"))],
            notify=notify)
        self.store.set_status("habit", habit_id, "proposed")
        return rid

    async def create_automation(self, habit_id: str) -> str:
        item = self.store.item("habit", habit_id)
        if not item:
            return t("main.habit_gone")
        fields = {k: item[k] for k in Habit.__dataclass_fields__ if k in item}
        h = Habit(**fields)
        auto = build_automation(h, self.names(), self.persons)
        await self.ha.save_automation(auto["id"], auto)
        self.store.set_status("habit", habit_id, "created")
        self.store.put_item("done", f"auto_{habit_id}", {
            "source": t("main.learning"), "domain": "automation", "service": "create", "entity_id": "",
            "name": auto["alias"], "automation_id": auto["id"], "reason": h.description}, status="done")
        self.store.log("automatizare", t("main.created_log", alias=auto['alias']))
        return t("main.created", alias=auto['alias'])

    async def reject_habit(self, habit_id: str) -> str:
        self.store.set_status("habit", habit_id, "rejected")
        return t("main.not_habit")

    async def _decide_habit(self, item: dict, decision: str) -> str:
        hid = item["payload"]["habit_id"]
        if decision in ("ok", "always"):
            return await self.create_automation(hid)
        if decision == "no":
            return await self.reject_habit(hid)
        if decision == "never":
            return await self.never_for_entity(hid)
        return "—"

    # ---------- neobișnuit ----------
    async def check_unusual(self) -> None:
        """Observațiile apar în panou. Pe telefon ajung doar cele critice sau defecțiunile confirmate;
        restul intră în rezumatul de seară."""
        recent = self.store.transitions(time.time() - 1800)
        away = self.vacation.update()
        for eid, name in self.vacation.intrusions(recent):
            now_s = int(time.time())
            await self.approvals.ask("finding", f"vacation:{eid}:{now_s // 600}", t("vac.alert_title"),
                                     t("vac.alert_msg", name=name),
                                     {"key": f"vacation:{eid}", "kind": "vacation", "entity_id": eid, "tier": FAULT},
                                     buttons=[("seen", t("btn.seen"))], notify=True, level="critical")
        now = time.time()
        # a finding marked "seen" stays out of the panel and the digest for 24 h
        found = {f.key: f for f in self.detector.check(recent)
                 if not (away and f.kind in QUIET_KINDS and f.level != "critical")
                 and self.store.get(f"snooze:{f.key}", 0) <= now}
        new = [f for k, f in found.items() if k not in self.findings]
        today = datetime.now(self.tz).date().isoformat()
        pushed = self.store.get(f"finding_push:{today}", 0)
        for f in new:
            d = f.to_dict()
            d["tier_label"] = tier_label(f.tier)
            self.findings[f.key] = d
            push = (f.level == "critical" or f.tier == FAULT) and pushed < self.max_finding_push
            pushed += 1 if push else 0
            await self.approvals.ask("finding", f"{f.key}:{int(now // 86400)}", f.title,
                                     f.message + (f" {f.context}" if f.context else ""),
                                     {"key": f.key, "kind": f.kind, "entity_id": f.entity_id, "tier": f.tier},
                                     buttons=[("seen", t("btn.seen")), ("mute", t("btn.mute"))],
                                     notify=push, level=f.level)
        self.store.set(f"finding_push:{today}", pushed)
        for key in list(self.findings):
            if key not in found:
                self.findings.pop(key)
                for a in self.approvals.pending():
                    if a["kind"] == "finding" and a["payload"].get("key") == key:
                        self.store.set_status("approval", a["id"], "resolved")

    async def sync_language(self) -> str:
        """Pe `auto`, Vatra vorbește limba Home Assistant-ului (ro → română, orice altceva → engleză)."""
        ha_lang = None
        try:
            cfg = await self.ha.ws({"type": "get_config"})
            ha_lang = (cfg or {}).get("language")
        except Exception as err:  # noqa: BLE001
            log.debug("Could not read HA language: %s", err)
        if ha_lang:
            self.store.set("ha_language", ha_lang)
        lang = i18n.resolve(self.language_option, ha_lang or self.store.get("ha_language"))
        log.info("Language: %s (option %s, HA %s)", lang, self.language_option, ha_lang)
        return lang

    def digest_lines(self) -> list[str]:
        """Ce intră în rezumatul de seară, pe lângă observațiile agenților."""
        lines = []
        anomalies = [a for a in self.notifier.active.values() if a.tier and a.tier != FAULT]
        if anomalies:
            lines.append(t("digest.guard", n=len(anomalies), example=anomalies[0].message))
        if self.findings:
            first = next(iter(self.findings.values()))
            lines.append(t("digest.unusual", n=len(self.findings), example=first['message']))
        if self.cleanup.candidates:
            lines.append(t("digest.cleanup", n=len(self.cleanup.candidates)))
        if self.vacation.is_active():
            lines.append(t("digest.vacation"))
        return lines

    async def _decide_finding(self, item: dict, decision: str) -> str:
        p = item["payload"]
        key, eid, kind = p["key"], p["entity_id"], p["kind"]
        self.findings.pop(key, None)
        if decision == "mute":
            self.detector.muted.add(f"{eid}:{kind}")
            self.store.set("muted", sorted(self.detector.muted))
            return t("main.muted")
        self.store.set(f"snooze:{key}", time.time() + 86400)
        if kind == "dwell":
            self.detector.dwell_factor[eid] = self.detector.dwell_factor.get(eid, 1.0) * 2
            self.store.set("dwell_factor", self.detector.dwell_factor)
            return t("main.dwell_more")
        return t("main.snoozed")

    # ---------- rezumat pentru Jarvis ----------
    def brain_summary(self) -> str:
        lines = []
        prices = self.costs.summary_line()   # first: it must survive the length limit
        if prices:
            lines.append(f"- {prices}")
        active = list(self.notifier.active.values())
        if active:
            groups = self.guard.group(active)
            top = sorted(groups.values(), key=lambda g: -len(g[1]))[:6]
            lines.append(t("jarvis.ctx_alerts", n=len(active), groups=len(groups),
                           top="; ".join(f"{label} ({len(items)})" for label, items in top)))
        else:
            lines.append(t("jarvis.ctx_no_alerts"))
        pending = self.approvals.pending()
        if pending:
            lines.append(t("jarvis.ctx_pending", n=len(pending),
                           titles="; ".join(a["title"] for a in pending[:4])))
        if self.cleanup.candidates:
            lines.append(t("jarvis.ctx_cleanup", n=len(self.cleanup.candidates),
                           names=", ".join(d["name"] for d in self.cleanup.candidates[:5])))
        if self.vacation.is_active():
            lines.append(t("jarvis.ctx_vacation"))
        lines = [f"- {x}" for x in lines]
        lines += [f"- {f['message']}" for f in list(self.findings.values())[:5]]
        lines += [f"- {i['agent_name']}: {i['title']}" for i in self.agents.insights(5)]
        lines += [f"- {t('main.habit')}: {h['description']}" for h in self.store.items("habit", ("new", "proposed", "created"), 5)]
        if self.modes.entities:
            lines += [f"- {x}" for x in self.modes.context().splitlines()]
        return "\n".join(lines)

    # ---------- bucle ----------
    async def learning_loop(self) -> None:
        await self.ha.connected.wait()
        while self.recorder.import_status in ("not_started", "running"):
            await asyncio.sleep(10)
        while True:
            if self.learning_enabled:
                try:
                    await self.learn()
                except Exception:  # noqa: BLE001
                    log.exception("Learning failed")
            try:
                if not self.learning_enabled:
                    await self.context.refresh()
                await self.cleanup.scan()
            except Exception:  # noqa: BLE001
                log.exception("Cleanup scan failed")
            await asyncio.sleep(6 * 3600)

    async def _mode_change(self, entity_id, _old, new, _origin) -> None:
        if new is not None and entity_id in self.modes.entities:
            self.modes.on_change(entity_id, new.get("state"))

    async def unusual_loop(self) -> None:
        while True:
            await asyncio.sleep(300)
            if self.costs.enabled:
                try:
                    await self.costs.sync()
                except Exception:  # noqa: BLE001
                    log.exception("Invoice sync failed")
            if time.time() - self._month_at > 1800 and self.ha.connected.is_set():
                self._month_at = time.time()
                try:
                    await self.costs.refresh_month()
                except Exception:  # noqa: BLE001
                    log.exception("Month cost failed")
            if self.modes.entities and self.ha.connected.is_set():
                try:
                    await self.modes.check()
                except Exception:  # noqa: BLE001
                    log.exception("Mode monitor failed")
            if self.detector.base is not None and self.ha.connected.is_set():
                try:
                    await self.check_unusual()
                except Exception:  # noqa: BLE001
                    log.exception("Detector failed")

    async def guard_bridge(self) -> None:
        """Alertele paznicului apar și în panou (ca istoric); cele noi le trimite el însuși."""
        await self.ha.connected.wait()
        await self.sync_language()
        await self.context.refresh()
        await self.notifier.resolve_panel_url()
        await self.assist.announce()
        await self.guard.run_forever()


async def amain() -> None:
    opts = json.loads(OPTIONS.read_text()) if OPTIONS.exists() else {}
    logging.basicConfig(level=getattr(logging, str(opts.get("log_level", "info")).upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    brain = Brain(opts)
    runner = web.AppRunner(build_app(brain))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("HB_PORT", "8099"))).start()
    log.info("Vatra started, panel on port 8099")
    await asyncio.gather(
        brain.ha.run_forever(),
        brain.recorder.run_forever(),
        brain.guard_bridge(),
        brain.automations.run_forever(),
        brain.learning_loop(),
        brain.unusual_loop(),
        brain.agents.run_forever(),
        brain.agents.digest_loop(),
        brain.notifier.run_forever(),
        brain.mqtt.run_forever(),
        brain.weekly.run_forever(),
        brain.monthly.run_forever(),
    )


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
