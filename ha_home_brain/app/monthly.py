"""Monthly report: on the 1st, what last month cost and what Vatra did, next to the month before."""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta

from .i18n import t

log = logging.getLogger("home_brain.monthly")


def month_bounds(day: date) -> tuple[date, date]:
    """First and last day of the month that contains `day`."""
    first = day.replace(day=1)
    nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def pct(new: float | None, old: float | None) -> int | None:
    if not new or not old:
        return None
    return round(100 * (new / old - 1))


class MonthlyReport:
    def __init__(self, brain, cfg: dict | None = None) -> None:
        cfg = cfg or {}
        self.brain = brain
        self.enabled = bool(cfg.get("monthly_report", True))
        self.hour = int((cfg.get("agents") or {}).get("digest_hour", 19))

    def _count(self, name: str, start: date, end: date) -> int:
        store = self.brain.store
        days = (end - start).days + 1
        return sum(store.get(f"{name}:{(start + timedelta(days=i)).isoformat()}", 0) or 0 for i in range(days))

    async def build(self, today: date | None = None) -> dict:
        """The report for the month before `today`."""
        b = self.brain
        today = today or datetime.now(b.tz).date()
        start, end = month_bounds(today.replace(day=1) - timedelta(days=1))
        p_start, p_end = month_bounds(start - timedelta(days=1))
        ts0 = datetime.combine(start, datetime.min.time(), b.tz).timestamp()
        ts1 = datetime.combine(end + timedelta(days=1), datetime.min.time(), b.tz).timestamp()
        label = f"{start.year}-{start.month:02d}"
        lines: list[str] = []
        stats: dict = {"month": label}

        costs = getattr(b, "costs", None)
        if costs is not None:
            cur = await costs.period(start, end)
            prev = await costs.period(p_start, p_end)
            stats.update({"kwh": cur["kwh"], "lei": cur["lei"], "kwh_prev": prev["kwh"]})
            if cur["kwh"]:
                # Only devices measured in both months: a meter added last month is not "+600%".
                before = {d["entity_id"]: d["kwh"] for d in prev["devices"]}
                common = [d for d in cur["devices"] if d["entity_id"] in before]
                change = None
                if common and sum(d["kwh"] for d in common) >= 0.6 * cur["kwh"]:
                    change = pct(sum(d["kwh"] for d in common), sum(before[d["entity_id"]] for d in common))
                lines.append(t("month.el", kwh=f"{cur['kwh']:.0f}",
                               lei=f"{cur['lei']:.0f}" if cur["lei"] is not None else "—")
                             + (" " + t("month.vs", pct=f"{change:+d}") if change is not None else ""))
                top = ", ".join(f"{d['name']} {d['lei']:.0f} lei" if d.get("lei") is not None else f"{d['name']} {d['kwh']:.0f} kWh"
                                for d in cur["devices"][:3])
                if top:
                    lines.append(t("month.top", top=top))
            gas = cur.get("gas")
            if gas and gas.get("m3"):
                gprev = costs.gas_period(p_start, p_end)
                change = pct(gas["m3"], (gprev or {}).get("m3"))
                billed = next((i["lei"] for i in gas.get("invoices", []) if i["month"] == label), None)
                stats.update({"gas_m3": gas["m3"], "gas_lei": gas["lei"]})
                lines.append(t("month.gas", m3=f"{gas['m3']:.0f}", lei=f"{gas['lei']:.0f}")
                             + (" " + t("month.vs", pct=f"{change:+d}") if change is not None else "")
                             + (" " + t("month.gas_billed", lei=f"{billed:.2f}") if billed is not None else ""))
            if cur["lei"] is not None or (gas and gas.get("lei")):
                total = (cur["lei"] or 0) + ((gas or {}).get("lei") or 0)
                stats["total"] = round(total, 2)
                lines.append(t("month.total", lei=f"{total:.0f}"))

        alerts = self._count("alerts_new", start, end)
        fixed = self._count("alerts_fixed", start, end)
        stats.update({"alerts": alerts, "alerts_fixed": fixed})
        lines.append(t("month.alerts", n=alerts, fixed=fixed))
        done = [d for d in b.store.items("done", limit=1000) if ts0 <= (d.get("ts") or 0) < ts1]
        autos = [d for d in done if d.get("automation_id")]
        habits = [h for h in b.store.items("habit", limit=500) if ts0 <= (h.get("ts") or 0) < ts1]
        stats.update({"automations": len(autos), "habits": len(habits)})
        if autos or habits:
            lines.append(t("month.habits", found=len(habits), created=len(autos)))
        return {"month": label, "stats": stats, "lines": lines}

    async def send(self, today: date | None = None) -> dict:
        report = await self.build(today)
        self.brain.store.set("monthly_report", report)
        await self.brain.notifier.send(t("month.title", month=report["month"]),
                                       "\n".join(f"• {x}" for x in report["lines"]), "info", key="monthly")
        self.brain.store.log("memorie", t("month.sent", month=report["month"]))
        return report

    async def run_forever(self) -> None:
        if not self.enabled:
            return
        while True:
            await asyncio.sleep(600)
            now = datetime.now(self.brain.tz)
            key = now.strftime("%Y-%m")
            if now.day != 1 or now.hour < self.hour or self.brain.store.get("monthly_sent") == key:
                continue
            self.brain.store.set("monthly_sent", key)
            try:
                await self.send()
            except Exception:  # noqa: BLE001
                log.exception("Monthly report failed")
