# Turni a cavallo della mezzanotte: prove sul motore.
from tests.test_solver import emp, need, req, by_person, MON, TUE, WED
from app.solver import solve

SUN_PREV = "2026-12-27"
SUN = "2027-01-03"

def mine(r, who="anna"):
    return [(str(a.date), a.start, a.end) for a in by_person(r).get(who, [])]

def test_turno_notturno_coperto_e_ore_giuste():
    r = solve(req(employees=[emp("anna")], requirements=[need(MON, "22:00", "02:00")]))
    assert mine(r) == [(MON, "22:00", "02:00")], mine(r)
    s = [e for e in r.employees if e.employee_id == "anna"][0]
    assert s.minutes == 240, s

def test_riposo_dopo_la_notte():
    reqs = [need(MON, "22:00", "02:00"), need(TUE, "08:00", "12:00")]
    r = solve(req(employees=[emp("anna")], requirements=reqs))
    assert len(mine(r)) == 1, mine(r)  # 6h di riposo < 8h
    r = solve(req(employees=[emp("anna")], requirements=[need(MON, "22:00", "02:00"), need(TUE, "10:00", "14:00")]))
    assert len(mine(r)) == 2, mine(r)  # 8h esatte

def test_niente_sovrapposizione_dopo_mezzanotte():
    r = solve(req(employees=[emp("anna", min_rest_minutes=0)], requirements=[need(MON, "22:00", "02:00"), need(TUE, "01:00", "05:00")]))
    assert len(mine(r)) == 1, mine(r)

def test_indisponibile_la_mattina_dopo():
    a = emp("anna", unavailable=[{"date": TUE, "start": "00:00", "end": "03:00"}])
    r = solve(req(employees=[a], requirements=[need(MON, "22:00", "02:00")]))
    assert mine(r) == [], mine(r)

def test_disponibilita_che_passa_la_mezzanotte():
    a = emp("anna", availability=[{"date": MON, "start": "18:00", "end": "03:00"}])
    r = solve(req(employees=[a], requirements=[need(MON, "22:00", "02:00")]))
    assert len(mine(r)) == 1, mine(r)
    b = emp("anna", availability=[{"date": MON, "start": "18:00", "end": "23:59"}])
    r = solve(req(employees=[b], requirements=[need(MON, "22:00", "02:00")]))
    assert mine(r) == [], mine(r)

def test_disponibilita_di_due_giorni_attaccati():
    # disponibile lunedì fino a mezzanotte e martedì da mezzanotte: il turno 22-02 ci sta?
    a = emp("anna", availability=[{"date": MON, "start": "18:00", "end": "00:00"}, {"date": TUE, "start": "00:00", "end": "06:00"}])
    r = solve(req(employees=[a], requirements=[need(MON, "22:00", "02:00")]))
    assert len(mine(r)) == 1, mine(r)

def test_storico_domenica_notte_e_lunedi_mattina():
    h = [{"employee_id": "anna", "date": SUN_PREV, "start": "22:00", "end": "04:00", "role": "Cameriere"}]
    r = solve(req(employees=[emp("anna")], requirements=[need(MON, "07:00", "11:00")], history=h))
    assert mine(r) == [], mine(r)  # 3h di riposo

def test_ultima_notte_della_settimana():
    r = solve(req(employees=[emp("anna")], requirements=[need(SUN, "22:00", "03:00")]))
    assert mine(r) == [(SUN, "22:00", "03:00")], mine(r)

def test_spezzato_con_la_notte():
    reqs = [need(MON, "11:30", "15:00"), need(MON, "22:00", "02:00")]
    r = solve(req(employees=[emp("anna")], requirements=reqs))
    assert len(mine(r)) == 2, mine(r)

def test_fisso_notturno_occupa_il_posto():
    f = [{"employee_id": "anna", "date": MON, "start": "22:00", "end": "02:00", "role": "Cameriere"}]
    r = solve(req(employees=[emp("anna"), emp("bea")], requirements=[need(MON, "22:00", "02:00")], fixed_assignments=f))
    assert [a.employee_id for a in r.assignments] == ["anna"], r.assignments

def test_turno_fino_a_mezzanotte():
    r = solve(req(employees=[emp("anna")], requirements=[need(MON, "18:00", "00:00")]))
    s = [e for e in r.employees if e.employee_id == "anna"][0]
    assert s.minutes == 360, s

def test_buchi_non_propone_chi_ha_appena_chiuso():
    from app.models import GapCandidatesRequest
    from app.solver import gap_candidates
    h = [{"employee_id": "anna", "date": SUN_PREV, "start": "22:00", "end": "04:00", "role": "Cameriere"}]
    r = gap_candidates(GapCandidatesRequest.model_validate({"week_start": MON, "employees": [emp("anna"), emp("bea")], "requirements": [need(MON, "07:00", "11:00")], "history": h}))
    who = {c.employee_id for g in r.gaps for c in g.candidates}
    assert who == {"bea"}, who
