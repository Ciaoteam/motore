"""Turni accorciati, posti «se possibile», spezzato evitato o cercato: li sceglie il titolare."""
from app.models import RequirementsPreviewRequest, ScheduleCheckRequest, SolveRequest
from app.solver import check_schedule, preview_requirements, solve

MON, TUE = "2026-12-28", "2026-12-29"


def emp(id_, roles=("Cameriere",), **kw):
    return {"id": id_, "name": id_.capitalize(), "roles": list(roles), **kw}


def need(d, start="18:00", end="23:00", role="Cameriere", n=1, **kw):
    return {"date": d, "start": start, "end": end, "role": role, "headcount": n, **kw}


def req(**kw):
    base = {"time_limit_seconds": 5, "week_start": MON, "employees": []}
    base.update(kw)
    return SolveRequest.model_validate(base)


def from19(id_="giulia"):
    return emp(id_, availability=[{"date": MON, "start": "19:00", "end": "23:59"}])


# ── turni accorciati ────────────────────────────────────────────────────────


def test_senza_accorciati_chi_arriva_alle_19_non_prende_il_posto():
    r = solve(req(employees=[from19()], requirements=[need(MON)]))
    assert r.assignments[0].employee_id is None and r.unassigned_shift_ids


def test_accorciato_prende_la_parte_che_puo():
    r = solve(req(employees=[from19()], requirements=[need(MON)], settings={"short_shift_min_minutes": 180}))
    a = r.assignments[0]
    assert (a.employee_id, a.start, a.end, a.slot_start, a.slot_end) == ("giulia", "19:00", "23:00", "18:00", "23:00")
    assert not r.unassigned_shift_ids and len(r.assignments) == 1


def test_accorciato_solo_se_dura_abbastanza():
    r = solve(req(employees=[from19()], requirements=[need(MON)], settings={"short_shift_min_minutes": 300}))
    assert r.assignments[0].employee_id is None


def test_chi_lo_copre_intero_vince_sull_accorciato():
    r = solve(req(employees=[from19(), emp("bea")], requirements=[need(MON)], settings={"short_shift_min_minutes": 60}))
    a = r.assignments[0]
    assert a.employee_id == "bea" and a.slot_start is None


def test_accorciato_anche_per_un_assenza_a_meta():
    away = emp("marco", unavailable=[{"date": MON, "start": "22:00", "end": "23:59"}])
    r = solve(req(employees=[away], requirements=[need(MON)], settings={"short_shift_min_minutes": 180}))
    a = r.assignments[0]
    assert (a.employee_id, a.start, a.end) == ("marco", "18:00", "22:00")


def test_accorciato_per_una_regola_sull_orario():
    """«Giulia il lunedì solo fino alle 22», detto come regola: fa 18-22 invece di lasciare il posto scoperto."""
    rule = {"id": "fino22", "label": "Giulia il lunedì fino alle 22", "about": ["giulia"],
            "code": 'hard(works("giulia", days=[0]) == works("giulia", days=[0], within="00:00-22:00"))'}
    r = solve(req(employees=[emp("giulia")], requirements=[need(MON)], rules=[rule],
                  settings={"short_shift_min_minutes": 180}))
    a = r.assignments[0]
    assert (a.employee_id, a.start, a.end, a.slot_start, a.slot_end) == ("giulia", "18:00", "22:00", "18:00", "23:00")
    assert not r.unassigned_shift_ids and len(r.assignments) == 1


def test_regola_sull_orario_non_accorcia_chi_puo_farlo_intero():
    rule = {"id": "fino22", "label": "Giulia il lunedì fino alle 22", "about": ["giulia"],
            "code": 'hard(works("giulia", days=[0]) == works("giulia", days=[0], within="00:00-22:00"))'}
    r = solve(req(employees=[emp("giulia"), emp("bea")], requirements=[need(MON)], rules=[rule],
                  settings={"short_shift_min_minutes": 180}))
    a = r.assignments[0]
    assert a.employee_id == "bea" and a.slot_start is None


def test_le_regole_vedono_le_ore_vere_e_il_posto_coperto():
    rules = [{"id": "ore", "label": "ore", "code": 'hard(minutes("giulia") == 240)'},
             {"id": "cop", "label": "cop", "code": "for s in shifts_where():\n    hard(covered(s) == 1)"}]
    r = solve(req(employees=[from19()], requirements=[need(MON)], rules=rules, settings={"short_shift_min_minutes": 120}))
    assert not r.violations and r.assignments[0].employee_id == "giulia"


# ── posti «se possibile» ────────────────────────────────────────────────────


def test_terzo_se_possibile_coperto_se_ce_qualcuno():
    nr = [{"id": "terzo", "label": "terzo", "code": 'for d in dates:\n    need(d, "18:00", "23:00", "Cameriere", 1, weight=30)'}]
    r = solve(req(employees=[emp("a"), emp("b"), emp("c")], requirements=[need(MON, n=2)], need_rules=nr,
                  horizon_days=1))
    assert len([a for a in r.assignments if a.employee_id]) == 3
    assert sum(1 for a in r.assignments if a.optional) == 1


def test_terzo_se_possibile_vuoto_non_e_un_buco():
    nr = [{"id": "terzo", "label": "terzo", "code": 'for d in dates:\n    need(d, "18:00", "23:00", "Cameriere", 1, weight=30)'}]
    r = solve(req(employees=[emp("a"), emp("b")], requirements=[need(MON, n=2)], need_rules=nr, horizon_days=1))
    assert not r.unassigned_shift_ids and len(r.assignments) == 2 and all(a.employee_id for a in r.assignments)


def test_se_possibile_cede_a_una_preferenza_piu_forte():
    nr = [{"id": "terzo", "label": "terzo", "code": 'for d in dates:\n    need(d, "18:00", "23:00", "Cameriere", 1, weight=20)'}]
    rules = [{"id": "c", "label": "c a casa", "code": 'avoid(works("c"), 60)'}]
    r = solve(req(employees=[emp("a"), emp("b"), emp("c")], requirements=[need(MON, n=2)], need_rules=nr, rules=rules,
                  horizon_days=1))
    assert "c" not in {a.employee_id for a in r.assignments} and not r.unassigned_shift_ids


def test_se_possibile_nell_anteprima_e_a_parte():
    nr = [{"id": "terzo", "label": "terzo", "code": 'for d in dates:\n    need(d, "18:00", "23:00", "Cameriere", 1, weight=30)'}]
    p = preview_requirements(RequirementsPreviewRequest.model_validate(
        {"week_start": MON, "horizon_days": 1, "requirements": [need(MON, n=2)], "need_rules": nr}))
    r = p.requirements[0]
    assert (r.headcount, r.optional) == (2, 1)


def test_controllo_non_segnala_il_se_possibile():
    nr = [{"id": "terzo", "label": "terzo", "code": 'for d in dates:\n    need(d, "18:00", "23:00", "Cameriere", 1, weight=30)'}]
    c = check_schedule(ScheduleCheckRequest.model_validate({"week_start": MON, "horizon_days": 1, "employees": [emp("a")],
        "requirements": [need(MON)], "need_rules": nr,
        "fixed_assignments": [{"employee_id": "a", "date": MON, "start": "18:00", "end": "23:00", "role": "Cameriere"}]}))
    assert c.open_slots == []


# ── spezzato ────────────────────────────────────────────────────────────────


def _lunch_dinner(weight):
    reqs = [need(MON, "11:30", "15:00"), need(MON, "19:00", "23:00")]
    return solve(req(employees=[emp("anna"), emp("bea")], requirements=reqs, horizon_days=1,
                     settings={"split_shift_weight": weight, "fairness_weight": 0}))


def test_spezzato_evitato_di_base():
    assert len({a.employee_id for a in _lunch_dinner(30).assignments}) == 2


def test_spezzato_cercato_se_il_titolare_lo_preferisce():
    assert len({a.employee_id for a in _lunch_dinner(-30).assignments}) == 1


def test_accorciato_gia_in_settimana_occupa_il_suo_posto():
    fixed = [{"employee_id": "giulia", "date": MON, "start": "19:00", "end": "23:00", "role": "Cameriere"}]
    r = solve(req(employees=[from19(), emp("bea")], requirements=[need(MON)], fixed_assignments=fixed, horizon_days=1))
    assert "bea" not in {a.employee_id for a in r.assignments} and not r.unassigned_shift_ids
    cur = [{"employee_id": "giulia", "date": MON, "start": "19:00", "end": "23:00", "role": "Cameriere", "move_cost": 500}]
    r2 = solve(req(employees=[from19(), emp("bea")], requirements=[need(MON)], current_assignments=cur, horizon_days=1,
                   settings={"short_shift_min_minutes": 120}))
    assert len(r2.assignments) == 1


# ── riposo dentro la giornata ───────────────────────────────────────────────


def test_due_turni_lunghi_attaccati_non_alla_stessa_persona():
    reqs = [need(MON, "07:00", "15:00"), need(MON, "15:00", "23:00")]
    r = solve(req(employees=[emp("anna")], requirements=reqs, horizon_days=1,
                  settings={"split_shift_weight": -30, "min_rest_minutes": 660}))
    assert len([a for a in r.assignments if a.employee_id == "anna"]) == 1


def test_spezzato_con_riposo_rispettato_si():
    reqs = [need(MON, "11:00", "15:00"), need(MON, "19:00", "23:00")]
    r = solve(req(employees=[emp("anna")], requirements=reqs, horizon_days=1, settings={"min_rest_minutes": 660}))
    assert len([a for a in r.assignments if a.employee_id == "anna"]) == 2


def test_giornata_lunga_segue_il_riposo_della_persona():
    reqs = [need(MON, "08:00", "14:00"), need(MON, "17:00", "23:00")]  # 15 ore dall'inizio alla fine
    base = solve(req(employees=[emp("anna")], requirements=reqs, horizon_days=1, settings={"min_rest_minutes": 660}))
    assert len([a for a in base.assignments if a.employee_id == "anna"]) == 1
    short_rest = solve(req(employees=[emp("anna", min_rest_minutes=540)], requirements=reqs, horizon_days=1,
                           settings={"min_rest_minutes": 660}))
    assert len([a for a in short_rest.assignments if a.employee_id == "anna"]) == 2


def test_preferire_lo_spezzato_non_premia_i_turni_attaccati():
    reqs = [need(MON, "10:00", "14:00"), need(MON, "14:00", "18:00")]
    r = solve(req(employees=[emp("anna"), emp("bea")], requirements=reqs, horizon_days=1,
                  settings={"split_shift_weight": -30, "fairness_weight": 1}))
    assert len({a.employee_id for a in r.assignments}) == 2
