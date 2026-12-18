"""Motore turni con OR-Tools CP-SAT. FISSO: tutto ciò che cambia arriva dall'API.

Ingresso: persone e disponibilità, fabbisogno (regole con date di validità +
eccezioni per data), turni esistenti e le
REGOLE come codice Python (vibecoding del titolare e dei dipendenti), eseguite
in sandbox con la libreria di _RuleApi (documentata nel README).

Sempre duri (fatti, non preferenze):
- ruolo del posto fra i ruoli della persona; competenza "required" posseduta;
- posto interamente dentro la disponibilità dichiarata e fuori dalle
  indisponibilità;
- niente sovrapposizioni (salvo override), riposo minimo fra una giornata e
  la successiva, massimo turni al giorno (2 = spezzato pranzo + cena);
- turni esistenti restano alla loro persona; i tappabuchi (auto_assign=false)
  non vengono mai assegnati dal motore.

Obiettivo: massima copertura (coverage_weight × priority per posto) meno le
penalità delle regole soft, dello spezzato e dello squilibrio fra persone.
Se le regole hard non stanno insieme si risolve di nuovo con le hard come
preferenze fortissime: relaxed_hard=true e violations dice quali sono saltate.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Optional

from ortools.sat.python import cp_model

from . import calendar_it
from . import rules as sandbox
from .models import (
    Assignment,
    AvailabilityCheckRequest,
    AvailabilityCheckResponse,
    CodeRule,
    Employee,
    EmployeeSummary,
    Event,
    NeedRule,
    OpenSlot,
    Requirement,
    RequirementsPreviewRequest,
    RequirementsPreviewResponse,
    ScheduleCheckRequest,
    ScheduleCheckResponse,
    Gap,
    GapCandidate,
    GapCandidatesRequest,
    GapCandidatesResponse,
    RequirementsResolveRequest,
    ResolvedRequirement,
    RuleError,
    RulesValidateRequest,
    RulesValidateResponse,
    SlotRef,
    SolveAlternative,
    SolveRequest,
    SolveResponse,
    TimeWindow,
    Violation,
)

RELAXED_HARD_WEIGHT = 100_000
EMPLOYEE_MAX_WEIGHT = 50
MAX_INT = 10_000_000
DAY = 24 * 60


def _norm(s: str) -> str:
    return s.strip().casefold()


def _hm(v: str) -> int:
    h, m = v.split(":")
    return int(h) * 60 + int(m)


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return min(a[1], b[1]) > max(a[0], b[0])


def _merge(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _contains(slot: dict, d: date, start: str, end: str, role: str) -> bool:
    """Il turno (accorciato) sta dentro il posto: stessa data e ruolo, orario compreso."""
    if slot["date"] != d or _norm(slot["role"]) != _norm(role):
        return False
    a, b = _span(slot["start"], slot["end"])
    x, y = _span(start, end)
    return a <= x and y <= b and (x, y) != (a, b)


# Uno spezzato ha una pausa vera fra i due turni.
SPLIT_BREAK_MINUTES = 60


def _label(m: int) -> str:
    """Minuti assoluti → "HH:MM" del giorno."""
    m %= DAY
    return f"{m // 60:02d}:{m % 60:02d}"


def _pieces(slot: tuple[int, int], allowed, blocked) -> list[tuple[int, int]]:
    """Le parti del posto dentro la disponibilità (None = tutta) e fuori dalle assenze."""
    parts = [slot] if allowed is None else [
        (max(a, slot[0]), min(b, slot[1])) for a, b in allowed if min(b, slot[1]) > max(a, slot[0])]
    for u0, u1 in blocked:
        nxt = []
        for a, b in parts:
            if u1 <= a or u0 >= b:
                nxt.append((a, b))
                continue
            if u0 > a:
                nxt.append((a, u0))
            if u1 < b:
                nxt.append((u1, b))
        parts = nxt
    return parts


# ── Dati preparati ──────────────────────────────────────────────────────────


@dataclass
class _Shift:
    id: str
    date: date
    start: int  # minuti assoluti dalla data base
    end: int
    start_label: str
    end_label: str
    role_label: str
    role: str
    skill_label: Optional[str]
    required_skill: Optional[str]
    skill_strength: str
    pinned: Optional[str]
    fixed: bool
    priority: int
    ref: Optional[str]
    category: str
    current: Optional[str] = None  # chi ha il posto ora (current_assignments)
    move_cost: int = 0
    optional: Optional[int] = None  # posto «se possibile»: quanto vale coperto
    parent: Optional[int] = None  # turno accorciato: l'indice del posto che copre in parte

    @property
    def minutes(self) -> int:
        return self.end - self.start


@dataclass
class _Ctx:
    base: date
    plan_dates: list[date]
    shifts: list[_Shift]
    employees: list[Employee]
    emp_by_id: dict[str, Employee]
    eligible: dict[tuple[int, str], bool] = field(default_factory=dict)
    asked: set[tuple[int, str]] = field(default_factory=set)  # ammissibile solo in una ask_window
    warnings: list[str] = field(default_factory=list)
    history: list["_Shift"] = field(default_factory=list)
    need_errors: list = field(default_factory=list)
    kids: dict[int, list[int]] = field(default_factory=dict)  # posto → i suoi turni accorciati

    @property
    def emp_ids(self) -> list[str]:
        return [e.id for e in self.employees]

    def window(self, d: date, start: Optional[str], end: Optional[str]) -> tuple[int, int]:
        s0 = (d - self.base).days * DAY
        if start is None:
            return s0, s0 + DAY
        a, b = s0 + _hm(start), s0 + _hm(end)
        return (a, b + DAY) if b <= a else (a, b)

    def tw(self, w: TimeWindow) -> tuple[int, int]:
        return self.window(w.date, w.start, w.end)


def _slot_key(d: date, start: str, end: str, role: str) -> tuple:
    return (d, start, end, _norm(role))


def resolve_requirements(week_start: Optional[date], horizon_days: int, requirement_rules, requirements) -> list[dict]:
    return resolve_with_code(week_start, horizon_days, requirement_rules, requirements)[0]


def resolve_with_code(week_start: Optional[date], horizon_days: int, requirement_rules, requirements,
                      need_rules=(), events=()) -> tuple[list[dict], list]:
    """Fabbisogno effettivo per data, fascia e ruolo.

    Ordine: regole "set" attive quel giorno (vince quella con valid_from più
    recente), poi regole "add" attive, poi il fabbisogno calcolato da codice
    (need_rules, nell'ordine ricevuto), poi le eccezioni della singola data
    ("set" sostituisce, "add" somma). Mai sotto zero.
    """
    slots: dict[tuple, dict] = {}
    errors: list = []

    def apply(d: date, n) -> None:
        key = _slot_key(d, n.start, n.end, n.role)
        cur = slots.get(key)
        weight = getattr(n, "weight", None)
        if weight:
            # Posti «se possibile»: si aggiungono alla fascia, senza toccare quanti ne servono.
            if cur is None:
                cur = slots[key] = dict(
                    date=d, start=n.start, end=n.end, role=n.role, headcount=0,
                    required_skill=n.required_skill, skill_headcount=n.skill_headcount,
                    skill_strength=n.skill_strength, priority=n.priority, optional=[],
                )
            cur.setdefault("optional", []).extend([int(weight)] * max(0, n.headcount))
            return
        if n.mode == "set" or cur is None:
            prev = 0 if cur is None else cur["headcount"]
            slots[key] = dict(
                date=d, start=n.start, end=n.end, role=n.role,
                headcount=n.headcount if n.mode == "set" else prev + n.headcount,
                required_skill=n.required_skill, skill_headcount=n.skill_headcount,
                skill_strength=n.skill_strength, priority=n.priority,
                optional=[] if cur is None else cur.get("optional", []),
            )
        else:
            cur["headcount"] += n.headcount

    if week_start is not None:
        for k in range(horizon_days):
            d = week_start + timedelta(days=k)
            active = [
                r for r in requirement_rules
                if (r.days_of_week is None or d.weekday() in r.days_of_week)
                and (r.valid_from is None or r.valid_from <= d)
                and (r.valid_to is None or d <= r.valid_to)
            ]
            for r in sorted((r for r in active if r.mode == "set"), key=lambda r: r.valid_from or date.min):
                apply(d, r)
            for r in active:
                if r.mode == "add":
                    apply(d, r)
    if need_rules and week_start is not None:
        dates = [week_start + timedelta(days=k) for k in range(horizon_days)]
        for nr in need_rules:
            ops: list = []
            try:
                sandbox.run(nr.code, _NeedApi(nr, dates, list(events), slots, ops).build())
            except Exception as exc:  # noqa: BLE001 — una regola sbagliata non tocca il fabbisogno
                errors.append(_rule_error(nr, exc))
                continue
            for op in ops:
                op(apply)
    for r in requirements:
        apply(r.date, r)
    out = [{**v, "headcount": max(0, v["headcount"])} for v in slots.values()]
    return sorted(out, key=lambda v: (v["date"], v["start"], v["role"])), errors


class SlotView:
    """Una fascia del fabbisogno già calcolata, in sola lettura (per base())."""

    def __init__(self, v: dict):
        self.date, self.start, self.end, self.role = v["date"], v["start"], v["end"], v["role"]
        self.headcount, self.skill = v["headcount"], v["required_skill"]

    def __repr__(self) -> str:
        return f"<fascia {self.date} {self.start}-{self.end} {self.role} x{self.headcount}>"


class EventView:
    """Un evento del calendario del locale, in sola lettura."""

    def __init__(self, e: Event):
        self.id, self.date, self.start, self.end = e.id, e.date, e.start, e.end
        self.kind, self.title, self.note = (e.kind or "evento").strip().casefold(), e.title or "", e.note or ""
        self.guests = e.guests or 0
        self.weekday = e.date.weekday()

    def __repr__(self) -> str:
        return f"<evento {self.date} {self.kind} {self.title}>"


def _span(start: Optional[str], end: Optional[str]) -> tuple[int, int]:
    if start is None:
        return 0, DAY
    a, b = _hm(start), _hm(end)
    return (a, b + DAY) if b <= a else (a, b)


def ceil_div(a: int, b: int) -> int:
    """Divisione arrotondata per eccesso: ceil_div(30, 15) = 2, ceil_div(31, 15) = 3."""
    if b == 0:
        raise sandbox.RuleRejected("ceil_div: divisione per zero")
    return -((-int(a)) // int(b))


CALENDAR_API = {
    "is_holiday": calendar_it.is_holiday,
    "holiday_name": calendar_it.holiday_name,
    "easter": calendar_it.easter,
    "week_of_month": calendar_it.week_of_month,
    "is_last_of_month": calendar_it.is_last_of_month,
    "month_start": calendar_it.month_start,
    "month_end": calendar_it.month_end,
    "ceil_div": ceil_div,
}


class _NeedApi:
    """Libreria del fabbisogno calcolato. Le modifiche si applicano solo se la
    regola arriva in fondo senza errori (buffer `ops`)."""

    def __init__(self, rule: NeedRule, dates: list[date], events: list[Event], slots: dict, ops: list):
        vf, vt = rule.valid_from, rule.valid_to
        self.dates = [d for d in dates if (vf is None or d >= vf) and (vt is None or d <= vt)]
        self._active = set(self.dates)
        self.events = [EventView(e) for e in events if e.date in set(dates)]
        self.slots, self.ops = slots, ops

    def need(self, day, start, end, role, n, skill=None, skill_n=1, strength="required", mode="add", priority=1,
             weight=None):
        """Aggiunge (mode="add") o fissa (mode="set") n persone di un ruolo in una fascia di quel giorno.
        weight = posti «se possibile»: valgono quanto una preferenza di quel peso, vuoti non sono buchi."""
        if not isinstance(day, date):
            raise sandbox.RuleRejected("need(): il primo argomento è una data (es. un elemento di dates o e.date)")
        r = Requirement.model_validate(dict(
            date=day, start=start, end=end, role=role, headcount=int(n), mode=mode, required_skill=skill,
            skill_headcount=int(skill_n), skill_strength=strength, priority=int(priority),
            weight=None if weight is None else int(weight),
        ))
        if day in self._active:
            self.ops.append(lambda apply, r=r: apply(r.date, r))

    def close(self, day, start=None, end=None, role=None):
        """Nessuno serve in quel giorno (o in quella fascia, o per quel ruolo): chiusura, ferie del locale."""
        if not isinstance(day, date):
            raise sandbox.RuleRejected("close(): il primo argomento è una data")
        if (start is None) != (end is None):
            raise sandbox.RuleRejected("close(): start ed end vanno indicati insieme")
        win = _span(start, end)
        if day not in self._active:
            return

        def op(_apply, day=day, win=win, role=role):
            for v in self.slots.values():
                if v["date"] != day or (role is not None and _norm(v["role"]) != _norm(role)):
                    continue
                if _overlaps(_span(v["start"], v["end"]), win):
                    v["headcount"] = 0
                    v["optional"] = []
        self.ops.append(op)

    def base(self, day, role=None) -> list[SlotView]:
        """Le fasce già calcolate per quel giorno (griglia e regole precedenti)."""
        return [SlotView(v) for v in self.slots.values()
                if v["date"] == day and (role is None or _norm(v["role"]) == _norm(role))]

    def events_on(self, day) -> list[EventView]:
        return [e for e in self.events if e.date == day]

    def build(self) -> dict:
        api = {"dates": list(self.dates), "week_start": self.dates[0] if self.dates else None,
               "events": list(self.events), **CALENDAR_API}
        for name in ("need", "close", "base", "events_on"):
            api[name] = getattr(self, name)
        return api


def _prepare(req: SolveRequest) -> _Ctx:
    plan = set(req.plan_dates) if req.plan_dates else None
    raw: list[dict] = []
    resolved, need_errors = resolve_with_code(req.week_start, req.horizon_days, req.requirement_rules,
                                              req.requirements, req.need_rules, req.events)
    for r in resolved:
        if plan is not None and r["date"] not in plan:
            continue
        with_skill = min(r["skill_headcount"], r["headcount"]) if r["required_skill"] else 0
        for n in range(r["headcount"]):
            raw.append(dict(
                id=f"req:{r['date']}:{r['start']}-{r['end']}:{r['role']}:{n + 1}",
                date=r["date"], start=r["start"], end=r["end"], role=r["role"],
                skill=r["required_skill"] if n < with_skill else None, strength=r["skill_strength"],
                pinned=None, fixed=False, priority=r["priority"], ref=None,
            ))
        for n, w in enumerate(r.get("optional", [])):
            raw.append(dict(
                id=f"opt:{r['date']}:{r['start']}-{r['end']}:{r['role']}:{n + 1}",
                date=r["date"], start=r["start"], end=r["end"], role=r["role"], skill=None, strength="required",
                pinned=None, fixed=False, priority=1, ref=None, optional=w,
            ))
    # Un turno esistente occupa il posto corrispondente (stessa data, orario e
    # ruolo; a parità quello con la stessa competenza): niente doppia copertura.
    # Fuori dalle date pianificate resta comunque come contesto (ore, riposi).
    for k, f in enumerate(req.fixed_assignments):
        key = _slot_key(f.date, f.start, f.end, f.role)
        free = [s for s in raw if s["pinned"] is None and _slot_key(s["date"], s["start"], s["end"], s["role"]) == key]
        free.sort(key=lambda s: s.get("optional") is not None)  # prima i posti che servono
        same = [s for s in free if s["skill"] and f.required_skill and _norm(s["skill"]) == _norm(f.required_skill)]
        # Un turno accorciato occupa il posto che lo contiene, col suo orario.
        inside = [s for s in raw if s["pinned"] is None and _contains(s, f.date, f.start, f.end, f.role)]
        target = (same or free or inside or [None])[0]
        if target is not None:
            target.update(pinned=f.employee_id, fixed=True, ref=f.ref, start=f.start, end=f.end)
        else:
            raw.append(dict(id=f"fixed:{f.ref or k + 1}", date=f.date, start=f.start, end=f.end, role=f.role,
                            skill=f.required_skill, strength="required", pinned=f.employee_id, fixed=True,
                            priority=1, ref=f.ref))
    # La settimana com'è ora: ogni turno prende il suo posto come «attuale», il
    # motore può cambiarlo pagando move_cost. Fuori dalle date pianificate, o
    # senza un posto del fabbisogno che gli corrisponda, resta com'è (come un
    # turno fisso: conta per ore, riposi e regole).
    for k, c in enumerate(req.current_assignments):
        key = _slot_key(c.date, c.start, c.end, c.role)
        free = [s for s in raw if s["pinned"] is None and s.get("current") is None
                and _slot_key(s["date"], s["start"], s["end"], s["role"]) == key]
        free.sort(key=lambda s: s.get("optional") is not None)
        same = [s for s in free if s["skill"] and c.required_skill and _norm(s["skill"]) == _norm(c.required_skill)]
        inside = [s for s in raw if s["pinned"] is None and s.get("current") is None
                  and _contains(s, c.date, c.start, c.end, c.role)]
        target = (same or free or inside or [None])[0] if plan is None or c.date in plan else None
        if target is not None:
            target.update(current=c.employee_id, move_cost=c.move_cost, ref=c.ref, start=c.start, end=c.end)
        else:
            raw.append(dict(id=f"fixed:{c.ref or 'cur' + str(k + 1)}", date=c.date, start=c.start, end=c.end,
                            role=c.role, skill=c.required_skill, strength="required", pinned=c.employee_id,
                            fixed=True, priority=1, ref=c.ref))

    known = [s["date"] for s in raw] + [w.date for e in req.employees for w in (e.availability or []) + e.unavailable]
    if req.week_start:
        known.append(req.week_start)
    base = min(known) if known else date.today()
    if req.plan_dates:
        plan_dates = sorted(req.plan_dates)
    elif req.week_start:
        plan_dates = [req.week_start + timedelta(days=k) for k in range(req.horizon_days)]
    else:
        plan_dates = sorted({s["date"] for s in raw})
    cutoff = _hm(req.settings.category_cutoff)
    ctx = _Ctx(base=base, plan_dates=plan_dates, shifts=[], employees=list(req.employees),
               emp_by_id={e.id: e for e in req.employees}, need_errors=need_errors)

    def make(s: dict) -> _Shift:
        a = (s["date"] - base).days * DAY + _hm(s["start"])
        b = (s["date"] - base).days * DAY + _hm(s["end"])
        return _Shift(
            id=s["id"], date=s["date"], start=a, end=b + DAY if b <= a else b, start_label=s["start"],
            end_label=s["end"], role_label=s["role"], role=_norm(s["role"]), skill_label=s["skill"],
            required_skill=_norm(s["skill"]) if s["skill"] else None, skill_strength=s["strength"],
            pinned=s["pinned"], fixed=s["fixed"], priority=s["priority"], ref=s["ref"],
            category="MORNING" if _hm(s["start"]) < cutoff else "EVENING",
            current=s.get("current"), move_cost=s.get("move_cost", 0), optional=s.get("optional"),
        )

    for s in raw:
        ctx.shifts.append(make(s))
    for k, h in enumerate(req.history):
        ctx.history.append(make(dict(
            id=f"hist:{h.ref or k + 1}", date=h.date, start=h.start, end=h.end, role=h.role,
            skill=h.required_skill, strength="required", pinned=h.employee_id, fixed=True, priority=1,
            ref=h.ref,
        )))

    short_min = req.settings.short_shift_min_minutes
    variants: list[tuple[_Shift, str]] = []
    # Gli orari scritti nelle regole di una persona («il venerdì fino alle 22») sono punti dove un suo
    # turno si può accorciare: il motore prova anche quelle parti, e le regole decidono.
    cuts_of: dict[str, set[int]] = {}
    for r in getattr(req, "rules", None) or []:
        for who in r.about:
            cuts_of.setdefault(who, set()).update(
                int(h) * 60 + int(m) for h, m in re.findall(r"(?<!\d)([01]\d|2[0-3]):([0-5]\d)(?!\d)", r.code))
    for e in req.employees:
        roles = {_norm(r) for r in e.roles}
        skills = {_norm(k) for k in e.skills}
        avail = None if e.availability is None else _merge([ctx.tw(w) for w in e.availability])
        ask = _merge([ctx.tw(w) for w in e.ask_windows])
        unavail = [ctx.tw(w) for w in e.unavailable]
        for i, s in enumerate(ctx.shifts):
            fits = e.auto_assign and s.role in roles
            if fits and s.required_skill and s.skill_strength == "required":
                fits = s.required_skill in skills
            ok, asked = fits, False
            if ok and avail is not None and not any(a <= s.start and s.end <= b for a, b in avail):
                # Fuori dalla sua disponibilità: solo dove l'app ha detto che gli si può chiedere.
                asked = any(a <= s.start and s.end <= b for a, b in ask)
                ok = asked
            if ok and any(_overlaps((s.start, s.end), u) for u in unavail):
                ok = False
            ctx.eligible[(i, e.id)] = ok
            if ok and asked:
                ctx.asked.add((i, e.id))
            # Disponibile solo per una parte del posto: può prenderne la parte più lunga, se il titolare
            # accetta turni accorciati (short_shift_min_minutes) e la parte dura abbastanza.
            if not fits or not short_min or s.pinned:
                continue
            parts: list[tuple[int, int]] = []
            if not ok:
                piece = max(_pieces((s.start, s.end), avail, unavail), key=lambda p: p[1] - p[0], default=None)
                if piece:
                    parts.append(piece)
            day0 = s.start - s.start % DAY
            for c in sorted({day0 + m + k * DAY for m in cuts_of.get(e.id, ()) for k in (0, 1)}):
                if s.start < c < s.end:
                    for cand in ((s.start, c), (c, s.end)):
                        if any(a <= cand[0] and cand[1] <= b for a, b in _pieces(cand, avail, unavail)):
                            parts.append(cand)
            for a, b in dict.fromkeys(parts):
                if short_min <= b - a < s.minutes:
                    variants.append((replace(
                        s, id=f"{s.id}~{e.id}" + ("" if len(parts) == 1 else f"~{_label(a)}-{_label(b)}"),
                        start=a, end=b, start_label=_label(a), end_label=_label(b),
                        category="MORNING" if a % DAY < cutoff else "EVENING", parent=i, current=None, move_cost=0,
                    ), e.id))
    for v, eid in variants:
        j = len(ctx.shifts)
        ctx.shifts.append(v)
        ctx.kids.setdefault(v.parent, []).append(j)
        for e in req.employees:
            ctx.eligible[(j, e.id)] = e.id == eid

    for s in ctx.shifts:
        if s.pinned and s.pinned not in ctx.emp_by_id:
            ctx.warnings.append(f"{s.id}: persona del turno esistente sconosciuta ({s.pinned}), posto lasciato scoperto")
    for i, s in enumerate(ctx.shifts):
        if s.parent is not None or s.optional is not None:
            continue
        if not s.pinned and not any(ctx.eligible[(i, e)] for e in ctx.emp_ids):
            if any(ctx.eligible[(j, e)] for j in ctx.kids.get(i, []) for e in ctx.emp_ids):
                continue  # c'è chi può farne una parte
            ctx.warnings.append(
                f"{s.date} {s.start_label}-{s.end_label} {s.role_label}: nessuna persona ammissibile "
                "(ruolo, competenza o disponibilità)"
            )
    return ctx


# ── Libreria delle regole (quello che vede il codice Python) ────────────────


class ShiftView:
    """Un posto da coprire, in sola lettura."""

    def __init__(self, s: _Shift):
        self.id, self.date, self.start, self.end = s.id, s.date, s.start_label, s.end_label
        self.role, self.skill, self.category, self.minutes = s.role_label, s.skill_label, s.category, s.minutes
        self.weekday, self.fixed, self.held_by = s.date.weekday(), s.fixed, s.pinned

    def __repr__(self) -> str:
        return f"<turno {self.date} {self.start}-{self.end} {self.role}>"


class EmployeeView:
    """Una persona, in sola lettura."""

    def __init__(self, e: Employee):
        self.id, self.name, self.roles, self.skills = e.id, e.name, list(e.roles), list(e.skills)
        self.hourly_cost_cents, self.auto_assign = e.hourly_cost_cents, e.auto_assign

    def __repr__(self) -> str:
        return f"<persona {self.name or self.id}>"


@dataclass
class _Cond:
    rule: CodeRule
    severity: str
    msg: str
    ok: Optional[object] = None  # letterale "condizione rispettata" (se reificata)
    enforce: Optional[object] = None  # letterale "condizione attiva" (hard_if/soft_if)
    always_false: bool = False

    def broken(self, solver: cp_model.CpSolver) -> bool:
        if self.always_false:
            return True
        if self.ok is None:
            return False
        active = self.enforce is None or solver.BooleanValue(self.enforce)
        return active and not solver.BooleanValue(self.ok)


class _RuleApi:
    """La libreria per UNA regola. Il codice dei dipendenti vede e vincola solo
    i propri turni; le sue condizioni sono preferenze (peso massimo 50) finché
    il titolare non approva la regola."""

    _FILTERS = ("date", "dates", "days", "start", "end", "within", "role", "skill", "category")

    def __init__(self, ctx: _Ctx, model: cp_model.CpModel, x, by_emp, rule: CodeRule, *, relax_hard: bool,
                 check_mode: bool, conds: list, penalties: list, day_cache: dict):
        self.ctx, self.model, self.x, self.by_emp, self.rule = ctx, model, x, by_emp, rule
        self.relax_hard, self.check_mode, self.conds, self.penalties = relax_hard, check_mode, conds, penalties
        self.me = rule.author_employee_id if rule.author == "employee" else None
        self.views = [ShiftView(s) for s in ctx.shifts]
        self.emps = {e.id: EmployeeView(e) for e in ctx.employees}
        self._day_cache = day_cache
        # Validità della regola: vede solo i giorni (e i turni) del suo periodo.
        vf, vt = rule.valid_from, rule.valid_to
        self.active_dates = [d for d in ctx.plan_dates if (vf is None or d >= vf) and (vt is None or d <= vt)]
        self._valid = None if (vf is None and vt is None) else set(self.active_dates)

    # ── persone e filtri ──
    def _emp_id(self, who) -> str:
        if isinstance(who, EmployeeView):
            eid = who.id
        elif isinstance(who, str):
            if who in self.ctx.emp_by_id:
                eid = who
            else:
                hits = [e.id for e in self.ctx.employees if e.name and _norm(e.name) == _norm(who)]
                hits = hits or [e.id for e in self.ctx.employees if e.name and _norm(who) in _norm(e.name).split()]
                if len(hits) != 1:
                    raise sandbox.RuleRejected(f"persona '{who}' {'ambigua' if hits else 'sconosciuta'}")
                eid = hits[0]
        else:
            raise sandbox.RuleRejected("indica una persona (id, nome o emp(...))")
        if self.me is not None and eid != self.me:
            raise sandbox.RuleRejected("la regola di un dipendente può riguardare solo i suoi turni")
        return eid

    def _many(self, who) -> list[str]:
        if who is None:
            return [self.me] if self.me is not None else list(self.ctx.emp_ids)
        if isinstance(who, (list, tuple, set)):
            return [self._emp_id(w) for w in who]
        return [self._emp_id(who)]

    def _filters(self, kw: dict) -> dict:
        bad = set(kw) - set(self._FILTERS)
        if bad:
            raise sandbox.RuleRejected(f"filtri sconosciuti: {', '.join(sorted(bad))}")
        if (kw.get("start") is None) != (kw.get("end") is None):
            raise sandbox.RuleRejected("start ed end vanno indicati insieme")
        # Dates come as ISO strings (YYYY-MM-DD) or as dates: always compared as dates. A string that is
        # not a date is an error, never a filter that silently matches nothing.
        def as_date(v):
            if isinstance(v, date):
                return v
            try:
                return date.fromisoformat(str(v))
            except ValueError:
                raise sandbox.RuleRejected(f"data non valida: {v!r} (scrivi YYYY-MM-DD)")
        if kw.get("date") is not None:
            kw = {**kw, "date": as_date(kw["date"])}
        if kw.get("dates") is not None:
            kw = {**kw, "dates": [as_date(v) for v in kw["dates"]]}
        w = kw.get("within")
        if w is not None:
            parts = str(w).replace("–", "-").split("-")
            if len(parts) != 2:
                raise sandbox.RuleRejected('within va scritto "HH:MM-HH:MM"')
            try:
                _hm(parts[0].strip()), _hm(parts[1].strip())
            except Exception:
                raise sandbox.RuleRejected('within va scritto "HH:MM-HH:MM"')
            kw = {**kw, "within": (parts[0].strip(), parts[1].strip())}
        return kw

    def _match(self, s: _Shift, f: dict, validity: bool = True) -> bool:
        if validity and self._valid is not None and s.date not in self._valid:
            return False
        if f.get("date") is not None and s.date != f["date"]:
            return False
        if f.get("dates") is not None and s.date not in set(f["dates"]):
            return False
        if f.get("days") is not None and s.date.weekday() not in set(f["days"]):
            return False
        if f.get("role") is not None and s.role != _norm(f["role"]):
            return False
        if f.get("skill") is not None and s.required_skill != _norm(f["skill"]):
            return False
        if f.get("category") is not None and s.category != f["category"]:
            return False
        if f.get("start") is not None and not _overlaps((s.start, s.end), self.ctx.window(s.date, f["start"], f["end"])):
            return False
        if f.get("within") is not None:
            ws, we = f["within"]
            # Il turno sta tutto dentro la fascia (di quel giorno o, per le
            # fasce che passano la mezzanotte, di quella del giorno prima).
            inside = any(a <= s.start and s.end <= b
                         for a, b in (self.ctx.window(s.date, ws, we), self.ctx.window(s.date - timedelta(days=1), ws, we)))
            if not inside:
                return False
        return True

    def _vars(self, eid: str, f: dict):
        return [(i, self.x[(i, eid)]) for i in self.by_emp.get(eid, []) if self._match(self.ctx.shifts[i], f)]

    def _w(self, weight) -> int:
        w = int(weight)
        return min(w, EMPLOYEE_MAX_WEIGHT) if self.me is not None else w

    # ── lettura ──
    def emp(self, who) -> EmployeeView:
        return self.emps[self._emp_id(who)]

    def shifts_where(self, **kw) -> list[ShiftView]:
        f = self._filters(kw)
        return [v for v, s in zip(self.views, self.ctx.shifts) if s.parent is None and self._match(s, f)]

    def employees_where(self, role=None, skill=None) -> list[EmployeeView]:
        out = [self.emps[e] for e in self._many(None)]
        if role is not None:
            out = [e for e in out if _norm(role) in {_norm(r) for r in e.roles}]
        if skill is not None:
            out = [e for e in out if _norm(skill) in {_norm(k) for k in e.skills}]
        return out

    # ── espressioni sulle assegnazioni ──
    def _slot(self, shift: ShiftView) -> list[int]:
        """Il posto e i suoi turni accorciati."""
        i = next((k for k, s in enumerate(self.ctx.shifts) if s.id == shift.id), None)
        return [] if i is None else [i, *self.ctx.kids.get(i, [])]

    def assigned(self, shift: ShiftView, who):
        eid = self._emp_id(who)
        return sum(self.x[(k, eid)] for k in self._slot(shift) if (k, eid) in self.x)

    def covered(self, shift: ShiftView):
        """1 se il posto è coperto da qualcuno (anche accorciato)."""
        ks = set(self._slot(shift))
        return sum(v for (k, _e), v in self.x.items() if k in ks)

    def works(self, who=None, **kw):
        f = self._filters(kw)
        return sum(v for e in self._many(who) for _, v in self._vars(e, f))

    def minutes(self, who=None, **kw):
        f = self._filters(kw)
        return sum(v * self.ctx.shifts[i].minutes for e in self._many(who) for i, v in self._vars(e, f))

    def cost(self, who=None, **kw):
        f = self._filters(kw)
        total = 0
        for e in self._many(who):
            cents = self.ctx.emp_by_id[e].hourly_cost_cents or 0
            total += sum(v * (self.ctx.shifts[i].minutes * cents // 60) for i, v in self._vars(e, f))
        return total

    def works_on(self, who, day: date, **kw):
        eid = self._emp_id(who)
        f = self._filters({**kw, "date": day})
        key = (eid, day, tuple(sorted((k, str(v)) for k, v in f.items())))
        if key not in self._day_cache:
            vs = [v for _, v in self._vars(eid, f)]
            if not vs:
                self._day_cache[key] = 0
            else:
                w = self.model.NewBoolVar("")
                self.model.AddMaxEquality(w, vs)
                self._day_cache[key] = w
        return self._day_cache[key]

    def can_work(self, who=None, **kw):
        """Quanti posti potrebbe prendere (ruolo, competenza, disponibilità): per non chiedere l'impossibile."""
        f = self._filters(kw)
        return sum(len(self._vars(e, f)) for e in self._many(who))

    # ── storico (turni già lavorati prima del periodo) ──
    def _past(self, who, since, until, kw) -> list[_Shift]:
        f = self._filters(kw)
        ids = set(self._many(who))
        return [h for h in self.ctx.history
                if h.pinned in ids and (since is None or h.date >= since) and (until is None or h.date <= until)
                and self._match(h, f, validity=False)]

    def past(self, who=None, since=None, until=None, **kw) -> int:
        """Turni già lavorati (storico), con gli stessi filtri di works()."""
        return len(self._past(who, since, until, kw))

    def past_minutes(self, who=None, since=None, until=None, **kw) -> int:
        return sum(h.minutes for h in self._past(who, since, until, kw))

    def past_days(self, who=None, since=None, until=None, **kw) -> int:
        return len({h.date for h in self._past(who, since, until, kw)})

    def days_worked(self, who=None, **kw):
        f = self._filters(kw)
        days = list(self.active_dates)
        if f.get("days") is not None:
            days = [d for d in days if d.weekday() in set(f["days"])]
        if f.get("dates") is not None:
            days = [d for d in days if d in set(f["dates"])]
        rest = {k: v for k, v in f.items() if k not in ("days", "dates", "date")}
        return sum(self.works_on(e, d, **rest) for e in self._many(who) for d in days)

    def together(self, a, b, **kw):
        """Quanti turni sovrapposti fanno insieme due persone."""
        if self.me is not None:
            raise sandbox.RuleRejected("la regola di un dipendente non può riguardare altre persone")
        ea, eb = self._emp_id(a), self._emp_id(b)
        f = self._filters(kw)
        terms = []
        for i, va in self._vars(ea, f):
            for j, vb in self._vars(eb, f):
                si, sj = self.ctx.shifts[i], self.ctx.shifts[j]
                if i != j and _overlaps((si.start, si.end), (sj.start, sj.end)):
                    y = self.model.NewBoolVar("")
                    self.model.AddMultiplicationEquality(y, [va, vb])
                    terms.append(y)
        return sum(terms)

    # ── mattoni OR-Tools ──
    def new_bool(self):
        return self.model.NewBoolVar("")

    def new_int(self, lo: int, hi: int):
        if not (-MAX_INT <= lo <= hi <= MAX_INT):
            raise sandbox.RuleRejected("limiti di new_int fuori intervallo")
        return self.model.NewIntVar(lo, hi, "")

    def _var(self, e):
        """Un'espressione come variabile: OR-Tools sbaglia min/max/abs su
        espressioni con costante (es. 1 - x), quindi passano sempre da qui."""
        if isinstance(e, cp_model.IntVar):
            return e
        v = self.model.NewIntVar(-MAX_INT, MAX_INT, "")
        self.model.Add(v == e)
        return v

    def any_of(self, items):
        """Vale 1 se almeno uno degli elementi (0/1) vale 1."""
        lits = [self._var(i) for i in items if not isinstance(i, int)]
        if any(isinstance(i, int) and i for i in items):
            return 1
        if not lits:
            return 0
        b = self.model.NewBoolVar("")
        self.model.AddMaxEquality(b, lits)
        return b

    def all_of(self, items):
        """Vale 1 se tutti gli elementi (0/1) valgono 1."""
        if any(isinstance(i, int) and not i for i in items):
            return 0
        lits = [self._var(i) for i in items if not isinstance(i, int)]
        if not lits:
            return 1
        b = self.model.NewBoolVar("")
        self.model.AddMinEquality(b, lits)
        return b

    def max_of(self, items):
        items = list(items)
        if not items:
            return 0
        v = self.model.NewIntVar(-MAX_INT, MAX_INT, "")
        self.model.AddMaxEquality(v, [i if isinstance(i, int) else self._var(i) for i in items])
        return v

    def min_of(self, items):
        items = list(items)
        if not items:
            return 0
        v = self.model.NewIntVar(-MAX_INT, MAX_INT, "")
        self.model.AddMinEquality(v, [i if isinstance(i, int) else self._var(i) for i in items])
        return v

    def abs_of(self, expr):
        v = self.model.NewIntVar(0, MAX_INT, "")
        self.model.AddAbsEquality(v, expr if isinstance(expr, int) else self._var(expr))
        return v

    # ── condizioni ──
    def _cond(self, cond, severity: str, weight: int, msg: Optional[str], enforce=None):
        label = msg or self.rule.label
        if self.me is not None and not self.rule.approved:
            severity, weight = "soft", min(weight, EMPLOYEE_MAX_WEIGHT)
        if isinstance(enforce, int):
            if not enforce:
                return
            enforce = None
        if isinstance(cond, bool):
            if not cond:
                if enforce is None:
                    self.conds.append(_Cond(self.rule, severity, label, always_false=True))
                else:
                    # "se enforce allora falso" = enforce deve essere 0.
                    self._cond(enforce == 0, severity, weight, msg)
            return
        strict = (severity == "hard" and not self.relax_hard) or (self.check_mode and not self.relax_hard)
        if strict:
            ct = self.model.Add(cond)
            if enforce is not None:
                ct.OnlyEnforceIf(enforce)
            self.conds.append(_Cond(self.rule, severity, label))
            return
        ok = self.model.NewBoolVar("")
        lits = [ok] if enforce is None else [ok, enforce]
        self.model.Add(cond).OnlyEnforceIf(lits)
        w = RELAXED_HARD_WEIGHT if (severity == "hard" or self.check_mode) else weight
        if enforce is None:
            self.penalties.append((1 - ok, w))
        else:
            viol = self.model.NewBoolVar("")
            self.model.Add(viol >= enforce - ok)
            self.penalties.append((viol, w))
        self.conds.append(_Cond(self.rule, severity, label, ok=ok, enforce=enforce))

    def hard(self, cond, msg: Optional[str] = None):
        self._cond(cond, "hard", RELAXED_HARD_WEIGHT, msg)

    def soft(self, cond, weight: int = 50, msg: Optional[str] = None):
        self._cond(cond, "soft", self._w(weight), msg)

    def hard_if(self, when, cond, msg: Optional[str] = None):
        """La condizione vale solo quando `when` (0/1) vale 1."""
        self._cond(cond, "hard", RELAXED_HARD_WEIGHT, msg, enforce=when)

    def soft_if(self, when, cond, weight: int = 50, msg: Optional[str] = None):
        self._cond(cond, "soft", self._w(weight), msg, enforce=when)

    def prefer(self, expr, weight: int = 10):
        """Premia expr: più è alto, meglio è ("preferirebbe")."""
        if not isinstance(expr, int):
            self.penalties.append((-expr, self._w(weight)))

    def avoid(self, expr, weight: int = 10):
        """Penalizza expr: più è alto, peggio è ("preferirebbe di no")."""
        if not isinstance(expr, int):
            self.penalties.append((expr, self._w(weight)))

    def balance(self, exprs, weight: int = 10):
        """Avvicina fra loro i valori (es. weekend di ciascuno): penalizza max − min."""
        exprs = list(exprs)
        if len(exprs) > 1:
            self.avoid(self.max_of(exprs) - self.min_of(exprs), weight)

    def max_streak(self, who, n: int, msg: Optional[str] = None, weight: Optional[int] = None, already: int = 0):
        """Al massimo n giorni lavorati di fila (already = giorni di fila già fatti prima del periodo)."""
        days = list(self.active_dates)
        for e in self._many(who):
            worked = [self.works_on(e, d) for d in days]
            seq = [1] * min(already, n + 1) + worked
            for k in range(0, len(seq) - n):
                window = seq[k:k + n + 1]
                expr = sum(window)
                if weight is None:
                    self.hard(expr <= n, msg)
                else:
                    self.soft(expr <= n, weight, msg)

    def build(self) -> dict:
        api = {
            "shifts": [v for v, s in zip(self.views, self.ctx.shifts) if self._valid is None or s.date in self._valid],
            "employees": [self.emps[e] for e in self._many(None)],
            "dates": list(self.active_dates),
            "week_start": self.ctx.plan_dates[0] if self.ctx.plan_dates else None,
            "MORNING": "MORNING",
            "EVENING": "EVENING",
            **CALENDAR_API,
        }
        for name in ("emp", "shifts_where", "employees_where", "assigned", "covered", "works", "works_on",
                     "days_worked", "minutes", "cost", "new_bool", "new_int", "any_of", "all_of", "max_of",
                     "min_of", "abs_of", "hard", "soft", "hard_if", "soft_if", "prefer", "avoid", "balance",
                     "max_streak", "can_work", "past", "past_minutes", "past_days"):
            api[name] = getattr(self, name)
        if self.me is None:
            api["together"] = self.together
        else:
            api["me"] = self.emps[self.me]
        return api


# ── Modello ─────────────────────────────────────────────────────────────────


def _build_and_solve(req: SolveRequest, ctx: _Ctx, *, relax_hard: bool, check_mode: bool = False,
                     time_limit: Optional[float] = None, exclude: Optional[list[dict]] = None,
                     keep: frozenset[str] = frozenset()):
    model = cp_model.CpModel()
    st = req.settings
    x: dict[tuple[int, str], cp_model.IntVar] = {}
    for i, s in enumerate(ctx.shifts):
        for e in ctx.emp_ids:
            if ctx.eligible[(i, e)] or s.pinned == e:
                x[(i, e)] = model.NewBoolVar("")

    for i, s in enumerate(ctx.shifts):
        if s.pinned:
            for e in ctx.emp_ids:
                if (i, e) in x:
                    model.Add(x[(i, e)] == (1 if e == s.pinned else 0))

    # Un posto lo prende una persona sola, intero o accorciato. Coperto vale coverage_weight × priority
    # (un posto «se possibile» vale il suo peso); accorciato, la parte che copre.
    covered = []
    for i, s in enumerate(ctx.shifts):
        if s.parent is not None:
            continue
        full = [x[(i, e)] for e in ctx.emp_ids if (i, e) in x]
        part = [(j, x[(j, e)]) for j in ctx.kids.get(i, []) for e in ctx.emp_ids if (j, e) in x]
        if not full and not part:
            continue
        model.Add(sum(full) + sum(v for _, v in part) <= 1)
        value = s.optional if s.optional is not None else st.coverage_weight * s.priority
        if full:
            covered.append((sum(full), value))
        for j, v in part:
            covered.append((v, value * ctx.shifts[j].minutes // max(1, s.minutes)))

    by_emp: dict[str, list[int]] = defaultdict(list)
    for (i, e) in x:
        by_emp[e].append(i)

    penalties: list[tuple] = []
    for e, idxs in by_emp.items():
        emp = ctx.emp_by_id[e]
        allow_overlap = st.allow_overlap if emp.allow_overlap is None else emp.allow_overlap
        rest = st.min_rest_minutes if emp.min_rest_minutes is None else emp.min_rest_minutes
        max_day = st.max_shifts_per_day if emp.max_shifts_per_day is None else emp.max_shifts_per_day
        idxs.sort(key=lambda i: ctx.shifts[i].start)
        for pos, a in enumerate(idxs):
            sa = ctx.shifts[a]
            for b in idxs[pos + 1:]:
                sb = ctx.shifts[b]
                if sb.start >= sa.end + rest:
                    break
                if sa.pinned == e and sb.pinned == e:
                    continue
                if sb.start < sa.end:
                    if not allow_overlap:
                        model.Add(x[(a, e)] + x[(b, e)] <= 1)
                elif sa.date != sb.date:
                    # Riposo fra giornate.
                    model.Add(x[(a, e)] + x[(b, e)] <= 1)
                elif max(sa.end, sb.end) - sa.start > DAY - rest:
                    # Stessa giornata senza il riposo in mezzo: il riposo va garantito anche nelle sue 24 ore,
                    # quindi dall'inizio del primo turno alla fine dell'ultimo al massimo 24 ore meno il riposo
                    # (11 ore → 13): uno spezzato 11-15 + 19-23 sì, un 07-15 + 15-23 no.
                    model.Add(x[(a, e)] + x[(b, e)] <= 1)
        # I turni già lavorati prima del periodo (storico) contano per riposo e
        # sovrapposizioni: chi chiude domenica alle 4 non apre lunedì alle 7.
        for h in ctx.history:
            if h.pinned != e:
                continue
            for i in idxs:
                s = ctx.shifts[i]
                if s.pinned == e:
                    continue
                if _overlaps((s.start, s.end), (h.start, h.end)):
                    if not allow_overlap:
                        model.Add(x[(i, e)] == 0)
                elif s.date != h.date and s.start < h.end + rest and h.start < s.end + rest:
                    model.Add(x[(i, e)] == 0)
        per_day: dict[date, list[int]] = defaultdict(list)
        for i in idxs:
            per_day[ctx.shifts[i].date].append(i)
        for day_idxs in per_day.values():
            vs = [x[(i, e)] for i in day_idxs]
            if len(vs) > max_day:
                model.Add(sum(vs) <= max_day)
            if len(vs) < 2 or not st.split_shift_weight:
                continue
            if st.split_shift_weight > 0:
                # Evitato: ogni turno oltre il primo nella giornata costa.
                works_day = model.NewBoolVar("")
                model.AddMaxEquality(works_day, vs)
                penalties.append((sum(vs) - works_day, st.split_shift_weight))
            else:
                # Cercato: vale solo uno spezzato vero, due turni con una pausa in mezzo (due turni
                # attaccati sono una giornata lunga, non uno spezzato).
                for pos, a in enumerate(day_idxs):
                    for b in day_idxs[pos + 1:]:
                        sa, sb = ctx.shifts[a], ctx.shifts[b]
                        if sb.start - sa.end < SPLIT_BREAK_MINUTES and sa.start - sb.end < SPLIT_BREAK_MINUTES:
                            continue
                        both = model.NewBoolVar("")
                        model.AddMultiplicationEquality(both, [x[(a, e)], x[(b, e)]])
                        penalties.append((both, st.split_shift_weight))

    # Ogni regola gira prima su un modello di prova: nel modello vero entrano
    # solo le regole eseguite per intero (CP-SAT non toglie i vincoli già
    # aggiunti, quindi una regola che fallisce a metà non deve mai toccarlo).
    usable, errors, _counts = _probe_rules(req, ctx)
    errors = list(ctx.need_errors) + errors
    # Competenza "preferibile" del fabbisogno: chi non la possiede costa un po'.
    for (i, e), v in x.items():
        sh = ctx.shifts[i]
        if sh.required_skill and sh.skill_strength == "preferred" and not sh.pinned:
            if sh.required_skill not in {_norm(k) for k in ctx.emp_by_id[e].skills}:
                penalties.append((v, st.preferred_skill_weight))

    # Persone da chiedere: ogni turno in una ask_window costa (si chiede solo se serve).
    for p in ctx.asked:
        if p in x and st.ask_weight:
            penalties.append((x[p], st.ask_weight))
    # Meno cambi possibili, per gruppi di posti uguali (stessa data, orario, ruolo,
    # competenza): chi ha ora uno di quei posti e ne tiene uno non ha cambiato,
    # in qualunque dei posti uguali lo metta il motore. Ogni turno perso costa move_cost.
    cnt = _group_counts(ctx, model, x)
    for g, holders in _current_by_group(ctx).items():
        for e, costs in holders.items():
            if (g, e) not in cnt:
                continue  # non può più averlo (indisponibile, ruolo): il cambio è comunque contato
            kept = [model.NewBoolVar("") for _ in costs]
            model.Add(sum(kept) <= cnt[(g, e)])
            for k, c in zip(kept, costs):
                if c:
                    penalties.append((1 - k, c))
    # Scenari: ognuno rinuncia ad almeno uno dei cambi delle soluzioni precedenti
    # (contati per gruppo: due persone scambiate fra posti uguali non sono uno scenario nuovo).
    for prev in exclude or []:
        diffs = []
        for key, v in prev.items():
            if key not in cnt:
                continue
            d = model.NewBoolVar("")
            model.Add(cnt[key] == v).OnlyEnforceIf(d.Not())
            model.Add(cnt[key] != v).OnlyEnforceIf(d)
            diffs.append(d)
        if diffs:
            model.AddBoolOr(diffs)

    conds: list[_Cond] = []
    day_cache: dict = {}
    for rule in usable:
        api = _RuleApi(ctx, model, x, by_emp, rule, relax_hard=relax_hard and rule.id not in keep,
                       check_mode=check_mode, conds=conds, penalties=penalties, day_cache=day_cache)
        sandbox.run(rule.code, api.build())

    loads = [sum(x[(i, e)] for i in by_emp[e]) for e in ctx.emp_ids
             if ctx.emp_by_id[e].auto_assign and by_emp.get(e)]
    if st.fairness_weight and len(loads) > 1:
        hi = model.NewIntVar(0, len(ctx.shifts), "")
        lo = model.NewIntVar(0, len(ctx.shifts), "")
        model.AddMaxEquality(hi, loads)
        model.AddMinEquality(lo, loads)
        penalties.append((hi - lo, st.fairness_weight * 10))

    obj = [cov * w for cov, w in covered] + [-expr * w for expr, w in penalties]
    model.Maximize(sum(obj) if obj else 0)

    solver = cp_model.CpSolver()
    limit = time_limit or req.time_limit_seconds
    solver.parameters.max_time_in_seconds = limit or float(os.environ.get("SOLVER_MAX_SECONDS", "600"))
    solver.parameters.num_workers = int(os.environ.get("SOLVER_THREADS", "4"))
    solver.parameters.random_seed = 7
    if limit:
        status = solver.Solve(model)
    else:
        # Quanto serve: si ferma alla soluzione ottima o quando smette di migliorare.
        status = _solve_until_stall(solver, model)
    return solver, status, x, conds, errors


class _Progress(cp_model.CpSolverSolutionCallback):
    """Segna quando la soluzione migliora per l'ultima volta."""

    def __init__(self) -> None:
        super().__init__()
        self.best: Optional[float] = None
        self.last_improvement = time.monotonic()

    def on_solution_callback(self) -> None:
        v = self.ObjectiveValue()
        if self.best is None or v > self.best + 1e-9:
            self.best = v
            self.last_improvement = time.monotonic()


def _solve_until_stall(solver: cp_model.CpSolver, model: cp_model.CpModel) -> int:
    """Ferma la ricerca quando non migliora da un po': almeno STALL_MIN secondi e
    almeno un quarto del tempo già speso (i problemi grandi hanno più margine)."""
    stall_min = float(os.environ.get("SOLVER_STALL_SECONDS", "10"))
    progress = _Progress()
    started = time.monotonic()
    done = threading.Event()

    def watch() -> None:
        while not done.wait(1.0):
            if progress.best is None:
                continue
            now = time.monotonic()
            quiet = now - progress.last_improvement
            if quiet >= max(stall_min, 0.25 * (now - started)):
                solver.StopSearch()  # sicuro da un altro thread
                return

    t = threading.Thread(target=watch, daemon=True)
    t.start()
    try:
        return solver.Solve(model, progress)
    finally:
        done.set()


def _violations(solver, conds: list[_Cond]) -> list[Violation]:
    return [Violation(rule_id=c.rule.id, label=c.rule.label, severity=c.severity, detail=c.msg)
            for c in conds if c.broken(solver)]


def _group_key(s: _Shift) -> tuple:
    return (s.date, s.start_label, s.end_label, s.role, s.required_skill, s.optional is not None)


def _groups(ctx: _Ctx) -> dict[tuple, list[int]]:
    """Posti uguali e non fissi: per il motore sono intercambiabili."""
    out: dict[tuple, list[int]] = defaultdict(list)
    for i, s in enumerate(ctx.shifts):
        if not s.pinned and s.parent is None:
            out[_group_key(s)].append(i)
    return out


def _group_counts(ctx: _Ctx, model, x) -> dict:
    cnt = {}
    for g, idxs in _groups(ctx).items():
        for e in ctx.emp_ids:
            vs = [x[(i, e)] for i in idxs if (i, e) in x]
            if vs:
                v = model.NewIntVar(0, len(vs), "")
                model.Add(v == sum(vs))
                cnt[(g, e)] = v
    return cnt


def _current_by_group(ctx: _Ctx) -> dict[tuple, dict[str, list[int]]]:
    out: dict[tuple, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for g, idxs in _groups(ctx).items():
        for i in idxs:
            s = ctx.shifts[i]
            if s.current:
                out[g][s.current].append(s.move_cost)
    return out


def _owners(ctx: _Ctx, solver, x) -> dict[int, Optional[str]]:
    """Chi ha ogni posto. Fra posti uguali chi aveva già il posto lo tiene, nello stesso turno dell'app."""
    owner: dict[int, Optional[str]] = {i: None for i in range(len(ctx.shifts))}
    for (i, e), v in x.items():
        if solver.Value(v):
            owner[i] = e
    for idxs in _groups(ctx).values():
        if len(idxs) < 2:
            continue
        new = [owner[i] for i in idxs if owner[i]]
        keep: dict[int, str] = {}
        for i in idxs:
            c = ctx.shifts[i].current
            if c and c in new:
                new.remove(c)
                keep[i] = c
        for i in idxs:
            owner[i] = keep.get(i) or (new.pop(0) if new else None)
    return owner


def _changed(ctx: _Ctx, solver, x) -> dict:
    """I cambi della soluzione rispetto alla settimana attuale (o, senza settimana attuale, le assegnazioni),
    per gruppo di posti uguali: le scelte che uno scenario successivo non può ripetere tutte."""
    has_current = any(s.current for s in ctx.shifts)
    out: dict = {}
    for g, idxs in _groups(ctx).items():
        now: dict[str, int] = defaultdict(int)
        was: dict[str, int] = defaultdict(int)
        for i in idxs:
            if ctx.shifts[i].current:
                was[ctx.shifts[i].current] += 1
            for e in ctx.emp_ids:
                if (i, e) in x and solver.Value(x[(i, e)]):
                    now[e] += 1
        for e in set(now) | set(was):
            if (has_current and now[e] != was[e]) or (not has_current and now[e]):
                out[(g, e)] = now[e]
    return out


def _result(ctx: _Ctx, solver, x, conds) -> dict:
    owner = _owners(ctx, solver, x)
    summary = []
    for e in ctx.emp_ids:
        mine = [ctx.shifts[i] for i, o in owner.items() if o == e]
        summary.append(EmployeeSummary(
            employee_id=e, shifts=len(mine), minutes=sum(s.minutes for s in mine),
            morning=sum(1 for s in mine if s.category == "MORNING"),
            evening=sum(1 for s in mine if s.category == "EVENING"),
        ))
    moved = sum(1 for i, s in enumerate(ctx.shifts) if s.current and owner[i] != s.current)
    # Un posto coperto da un turno accorciato esce col suo orario vero (e quello del posto accanto);
    # un posto «se possibile» rimasto vuoto non esce: non è un buco.
    assignments, unassigned = [], []
    for i, s in enumerate(ctx.shifts):
        if s.parent is not None:
            continue
        who, real = owner[i], s
        if who is None:
            j = next((j for j in ctx.kids.get(i, []) if owner[j]), None)
            if j is not None:
                who, real = owner[j], ctx.shifts[j]
        if who is None and s.optional is not None:
            continue
        if who is None:
            unassigned.append(s.id)
        assignments.append(Assignment(
            shift_id=s.id, employee_id=who, date=s.date, start=real.start_label, end=real.end_label,
            role=s.role_label, required_skill=s.skill_label, fixed=s.fixed, ref=s.ref,
            current_employee_id=s.current, asked=(i, who) in ctx.asked,
            slot_start=s.start_label if real is not s else None, slot_end=s.end_label if real is not s else None,
            optional=s.optional is not None,
        ))
    return dict(
        objective=solver.ObjectiveValue(),
        assignments=assignments,
        unassigned_shift_ids=unassigned,
        violations=_violations(solver, conds),
        employees=summary,
        changes=moved,
    )


def solve(req: SolveRequest) -> SolveResponse:
    t0 = time.monotonic()
    ctx = _prepare(req)
    solver, status, x, conds, errors = _build_and_solve(req, ctx, relax_hard=False)
    relaxed = False
    if status == cp_model.INFEASIBLE:
        relaxed = True
        solver, status, x, conds, errors = _build_and_solve(req, ctx, relax_hard=True)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return SolveResponse(
            status="INFEASIBLE" if status == cp_model.INFEASIBLE else "NO_SOLUTION", relaxed_hard=relaxed,
            solve_seconds=round(time.monotonic() - t0, 3), assignments=[],
            unassigned_shift_ids=[s.id for s in ctx.shifts], violations=[], rule_errors=errors, employees=[],
            warnings=ctx.warnings,
        )
    best = _result(ctx, solver, x, conds)
    optimal = status == cp_model.OPTIMAL
    seen = [_changed(ctx, solver, x)]
    alternatives: list[SolveAlternative] = []
    for _ in range(req.alternatives):
        if not seen[-1]:
            break  # nessun cambio da evitare: non ci sono scenari diversi da proporre
        s2, st2, x2, c2, _e = _build_and_solve(req, ctx, relax_hard=relaxed, exclude=seen)
        if st2 not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            break
        alternatives.append(SolveAlternative(**_result(ctx, s2, x2, c2)))
        seen.append(_changed(ctx, s2, x2))
    return SolveResponse(
        status="OPTIMAL" if optimal else "FEASIBLE",
        relaxed_hard=relaxed,
        solve_seconds=round(time.monotonic() - t0, 3),
        rule_errors=errors,
        warnings=list(dict.fromkeys(ctx.warnings)),
        alternatives=alternatives,
        **best,
    )


# ── Fabbisogno risolto (per parser, calendario e controlli) ─────────────────


def resolve(req: RequirementsResolveRequest) -> list[ResolvedRequirement]:
    return [ResolvedRequirement(**{k: v for k, v in r.items() if k not in ("priority", "optional")}, optional=len(r.get("optional", [])))
            for r in resolve_requirements(req.week_start, req.horizon_days, req.requirement_rules, req.requirements)]


# ── Prova delle regole (ciclo di vibecoding) ────────────────────────────────


def _rule_error(rule: CodeRule, exc: Exception) -> RuleError:
    if isinstance(exc, (sandbox.RuleRejected, sandbox.RuleTooLong)):
        msg = str(exc)
    else:
        msg = f"{type(exc).__name__}: {exc}"
    return RuleError(rule_id=rule.id, label=rule.label, error=msg)


def _probe_rules(req: SolveRequest, ctx: _Ctx) -> tuple[list[CodeRule], list[RuleError], dict[str, int]]:
    """Esegue ogni regola su un modello usa-e-getta: separa quelle valide dagli errori."""
    model = cp_model.CpModel()
    x = {(i, e): model.NewBoolVar("") for i in range(len(ctx.shifts)) for e in ctx.emp_ids
         if ctx.eligible[(i, e)] or ctx.shifts[i].pinned == e}
    by_emp: dict[str, list[int]] = defaultdict(list)
    for (i, e) in x:
        by_emp[e].append(i)
    ok, errors, counts = [], [], {}
    for rule in req.rules:
        conds: list[_Cond] = []
        try:
            api = _RuleApi(ctx, model, x, by_emp, rule, relax_hard=False, check_mode=False, conds=conds,
                           penalties=[], day_cache={})
            sandbox.run(rule.code, api.build())
            ok.append(rule)
            counts[rule.id] = len(conds)
        except Exception as exc:  # noqa: BLE001 — una regola sbagliata non ferma il motore
            errors.append(_rule_error(rule, exc))
    return ok, errors, counts


def validate_rules(req: RulesValidateRequest) -> RulesValidateResponse:
    sreq = SolveRequest(week_start=req.week_start, horizon_days=req.horizon_days, employees=req.employees,
                        requirement_rules=req.requirement_rules, requirements=req.requirements,
                        need_rules=req.need_rules, events=req.events, history=req.history,
                        fixed_assignments=req.fixed_assignments, rules=req.rules, time_limit_seconds=1)
    ctx = _prepare(sreq)
    _ok, errors, counts = _probe_rules(sreq, ctx)
    errors = list(ctx.need_errors) + errors
    conflicts: list[Violation] = []
    # Le obbligatorie insieme si possono rispettare? Se no, quali rompere
    # (le regole con errori restano fuori, come in generazione).
    limit = float(os.environ.get("RULES_FEASIBILITY_SECONDS", "5"))
    _s, status, _x, _c, _e = _build_and_solve(sreq, ctx, relax_hard=False, time_limit=limit)
    if status == cp_model.INFEASIBLE:
        # Le regole in keep (le nuove) non si rompono: le altre da rompere sono quelle con cui
        # si scontrano. Se nemmeno così si può, sono le nuove da sole a non potersi rispettare.
        keep = frozenset(req.keep)
        solver, status, _x, conds, _e = _build_and_solve(sreq, ctx, relax_hard=True, time_limit=limit, keep=keep)
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            conflicts = [v for v in _violations(solver, conds) if v.severity == "hard"]
        elif keep:
            conflicts = [Violation(rule_id=r.id, label=r.label, severity="hard", detail="non si può rispettare")
                         for r in req.rules if r.id in keep]
    return RulesValidateResponse(ok=not errors, rule_errors=errors, conditions=counts, conflicts=conflicts)


# ── Controllo immediato della disponibilità di una persona ──────────────────


def personal_rules(rules: list[CodeRule], employee_id: str) -> list[CodeRule]:
    """Solo le regole che riguardano UNA persona: coppie e regole generali
    dipendono dagli altri e le risolve il motore in generazione."""
    return [r for r in rules if r.about == [employee_id]]


def check_availability(req: AvailabilityCheckRequest) -> AvailabilityCheckResponse:
    """La persona da sola, con tutto il fabbisogno a disposizione: se nemmeno
    così le sue regole personali sono rispettabili, la disponibilità è
    incompatibile con le aspettative del titolare."""
    emp = req.employee.model_copy(update={"auto_assign": True})
    base = dict(week_start=req.week_start, horizon_days=req.horizon_days, employees=[emp],
                requirement_rules=req.requirement_rules, requirements=req.requirements,
                need_rules=req.need_rules, events=req.events, history=req.history, time_limit_seconds=10)
    sreq = SolveRequest(**base, rules=personal_rules(req.rules, emp.id),
                        settings=req.settings.model_copy(update={"coverage_weight": 1, "fairness_weight": 0}))
    ctx = _prepare(sreq)
    solver, status, _x, conds, errors = _build_and_solve(sreq, ctx, relax_hard=False, check_mode=True)
    conflicts: list[Violation] = []
    if status == cp_model.INFEASIBLE:
        solver, status, _x, conds, errors = _build_and_solve(sreq, ctx, relax_hard=True, check_mode=True)
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            conflicts = _violations(solver, conds)
    else:
        conflicts = [Violation(rule_id=c.rule.id, label=c.rule.label, severity=c.severity, detail=c.msg)
                     for c in conds if c.always_false]

    free = solve(SolveRequest(**base, settings=req.settings))
    coverable = [SlotRef(date=s.date, start=s.start_label, end=s.end_label, role=s.role_label)
                 for i, s in enumerate(ctx.shifts) if ctx.eligible[(i, emp.id)]]
    roles = {_norm(r) for r in emp.roles}
    role_slots = [(s.start, s.end) for s in ctx.shifts if s.role in roles]
    unmatched = [w for w in (emp.availability or []) if not any(_overlaps(ctx.tw(w), r) for r in role_slots)]
    summary = next((e for e in free.employees if e.employee_id == emp.id), None)
    return AvailabilityCheckResponse(
        employee_id=emp.id,
        compatible=not any(c.severity == "hard" for c in conflicts),
        conflicts=conflicts,
        rule_errors=errors,
        coverable_slots=list({(c.date, c.start, c.end, c.role): c for c in coverable}.values()),
        unmatched_windows=unmatched,
        max_shifts=summary.shifts if summary else 0,
        max_minutes=summary.minutes if summary else 0,
    )


# ── Buchi: a chi chiedere disponibilità aggiuntiva ──────────────────────────


def gap_candidates(req: GapCandidatesRequest) -> GapCandidatesResponse:
    """Buchi del calendario attuale (e posti a rischio) e, per ognuno, chi
    potrebbe coprirlo. Esclude i fatti certi (ruolo, indisponibilità,
    conflitti con i suoi turni); le regole personali che violerebbe restano
    visibili in would_exceed."""
    sreq = SolveRequest(week_start=req.week_start, horizon_days=req.horizon_days, settings=req.settings,
                        employees=req.employees, requirement_rules=req.requirement_rules,
                        requirements=req.requirements, need_rules=req.need_rules, events=req.events,
                        fixed_assignments=req.fixed_assignments, history=req.history)
    ctx = _prepare(sreq)
    st, flt = req.settings, req.candidate_filter
    current: dict[str, list[_Shift]] = defaultdict(list)
    for s in [*ctx.shifts, *ctx.history]:
        if s.pinned in ctx.emp_by_id:
            current[s.pinned].append(s)

    groups: dict[tuple, list[_Shift]] = {}
    for s in ctx.shifts:
        if s.pinned is not None:
            continue
        if not req.include_past and req.today and s.date < req.today:
            continue
        key = (s.date, s.start_label, s.end_label, s.role_label, s.skill_label)
        groups.setdefault(key, []).append(s)

    pool = list(req.employees)
    if flt.employee_ids is not None:
        pool = [e for e in pool if e.id in set(flt.employee_ids)]
    if flt.roles is not None:
        want = {_norm(r) for r in flt.roles}
        pool = [e for e in pool if want & {_norm(r) for r in e.roles}]
    if flt.auto_assign is not None:
        pool = [e for e in pool if e.auto_assign == flt.auto_assign]

    gaps: list[Gap] = []
    for (d, start, end, role, skill), slots in groups.items():
        s = slots[0]
        iv = (s.start, s.end)
        cands: list[GapCandidate] = []
        for emp in pool:
            if s.role not in {_norm(r) for r in emp.roles}:
                continue
            if s.required_skill and s.skill_strength == "required" and s.required_skill not in {_norm(k) for k in emp.skills}:
                continue
            if any(_overlaps(iv, ctx.tw(w)) for w in emp.unavailable):
                continue
            allow_overlap = st.allow_overlap if emp.allow_overlap is None else emp.allow_overlap
            rest = st.min_rest_minutes if emp.min_rest_minutes is None else emp.min_rest_minutes
            max_day = st.max_shifts_per_day if emp.max_shifts_per_day is None else emp.max_shifts_per_day
            mine = current[emp.id]
            same_day = [o for o in mine if o.date == s.date]
            clash = len(same_day) >= max_day
            for o in mine:
                if _overlaps(iv, (o.start, o.end)):
                    clash = clash or not allow_overlap
                elif o.date != s.date and s.start < o.end + rest and o.start < s.end + rest:
                    clash = True
            if clash:
                continue
            avail = None if emp.availability is None else _merge([ctx.tw(w) for w in emp.availability])
            already = avail is None or any(a <= s.start and s.end <= b for a, b in avail)
            cands.append(GapCandidate(
                employee_id=emp.id, name=emp.name, already_available=already,
                would_exceed=_personal_breaks(req, emp, mine, s),
                shifts_this_week=len(mine), minutes_this_week=sum(o.minutes for o in mine),
                same_day_shifts=len(same_day),
            ))
        cands.sort(key=lambda c: (not c.already_available, bool(c.would_exceed), c.minutes_this_week, c.same_day_shifts))
        gaps.append(Gap(date=d, start=start, end=end, role=role, required_skill=skill, missing=len(slots),
                        candidates=cands[: req.max_candidates]))
    gaps.sort(key=lambda g: (g.date, g.start, g.role))
    return GapCandidatesResponse(gaps=gaps, warnings=list(dict.fromkeys(ctx.warnings)))


def _personal_breaks(req: GapCandidatesRequest, emp: Employee, mine: list[_Shift], gap: _Shift) -> list[str]:
    """Regole personali hard della persona violate se prendesse anche questo turno."""
    rules = personal_rules(req.rules, emp.id)
    if not rules:
        return []
    fixed = [dict(employee_id=emp.id, date=o.date, start=o.start_label, end=o.end_label, role=o.role_label,
                  required_skill=o.skill_label) for o in mine + [gap]]
    sreq = SolveRequest(week_start=req.week_start, horizon_days=req.horizon_days, settings=req.settings,
                        employees=[emp.model_copy(update={"auto_assign": False})], fixed_assignments=fixed,
                        history=req.history, rules=rules, time_limit_seconds=2)
    ctx = _prepare(sreq)
    _solver, status, *_ = _build_and_solve(sreq, ctx, relax_hard=False, time_limit=2)
    if status != cp_model.INFEASIBLE:
        return []
    solver, status, _x, conds, _e = _build_and_solve(sreq, ctx, relax_hard=True, time_limit=2)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return ["regole personali"]
    return [v.detail for v in _violations(solver, conds) if v.severity == "hard"]


# ── Anteprima del fabbisogno (con codice ed eventi) ─────────────────────────


def preview_requirements(req: RequirementsPreviewRequest) -> RequirementsPreviewResponse:
    out, errors = resolve_with_code(req.week_start, req.horizon_days, req.requirement_rules, req.requirements,
                                    req.need_rules, req.events)
    return RequirementsPreviewResponse(
        requirements=[ResolvedRequirement(**{k: v for k, v in r.items() if k not in ("priority", "optional")}, optional=len(r.get("optional", []))) for r in out],
        rule_errors=errors,
    )


# ── Controllo del calendario così com'è ─────────────────────────────────────


def check_schedule(req: ScheduleCheckRequest) -> ScheduleCheckResponse:
    """Nessuna assegnazione nuova: i turni esistenti contro regole e fabbisogno."""
    sreq = SolveRequest(week_start=req.week_start, horizon_days=req.horizon_days, settings=req.settings,
                        employees=req.employees, requirement_rules=req.requirement_rules,
                        requirements=req.requirements, need_rules=req.need_rules, events=req.events,
                        fixed_assignments=req.fixed_assignments, history=req.history, rules=req.rules,
                        time_limit_seconds=5)
    ctx = _prepare(sreq)
    for k in ctx.eligible:
        ctx.eligible[k] = False  # solo i turni esistenti: nessuno viene assegnato
    solver, status, _x, conds, errors = _build_and_solve(sreq, ctx, relax_hard=True, time_limit=5)
    violations = _violations(solver, conds) if status in (cp_model.OPTIMAL, cp_model.FEASIBLE) else []
    groups: dict[tuple, int] = {}
    for sh in ctx.shifts:
        if sh.pinned is None and sh.parent is None and sh.optional is None and sh.date in set(ctx.plan_dates):
            key = (sh.date, sh.start_label, sh.end_label, sh.role_label, sh.skill_label)
            groups[key] = groups.get(key, 0) + 1
    summary = []
    for e in ctx.emp_ids:
        mine = [sh for sh in ctx.shifts if sh.pinned == e and sh.date in set(ctx.plan_dates)]
        summary.append(EmployeeSummary(
            employee_id=e, shifts=len(mine), minutes=sum(sh.minutes for sh in mine),
            morning=sum(1 for sh in mine if sh.category == "MORNING"),
            evening=sum(1 for sh in mine if sh.category == "EVENING"),
        ))
    return ScheduleCheckResponse(
        violations=violations,
        rule_errors=errors,
        open_slots=[OpenSlot(date=k[0], start=k[1], end=k[2], role=k[3], required_skill=k[4], missing=n)
                    for k, n in sorted(groups.items(), key=lambda kv: tuple("" if v is None else str(v) for v in kv[0]))],
        employees=summary,
        warnings=list(dict.fromkeys(ctx.warnings)),
    )
