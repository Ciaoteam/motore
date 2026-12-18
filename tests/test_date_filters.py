"""Date filters written as ISO strings (as the agent writes them) must hold like dates."""
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_hard_rule_on_iso_dates_is_respected():
    week = "2027-01-25"
    body = {
        "week_start": week,
        "horizon_days": 7,
        "employees": [
            {"id": "p", "name": "Paolo Neri", "roles": ["camerieri"], "skills": ["camerieri"]},
            {"id": "q", "name": "Pablo", "roles": ["camerieri"], "skills": ["camerieri"]},
        ],
        "requirements": [{"date": "2027-01-28", "start": "19:00", "end": "23:00", "role": "camerieri", "headcount": 1, "mode": "set"}],
        "rules": [{"id": "r", "label": "Paolo non il 28", "code": 'hard(works("Paolo Neri", dates=["2027-01-28"]) == 0, "Paolo non il 28")', "about": ["p"]}],
        "plan_dates": ["2027-01-28"],
    }
    r = client.post("/solve", json=body).json()
    on28 = [a for a in r["assignments"] if a["date"] == "2027-01-28"]
    assert on28 and all(a["employee_id"] == "q" for a in on28), r


def test_bad_date_is_an_error():
    body = {
        "week_start": "2027-01-25", "horizon_days": 7,
        "employees": [{"id": "p", "name": "Paolo", "roles": ["camerieri"], "skills": ["camerieri"]}],
        "rules": [{"id": "r", "label": "x", "code": 'hard(works("Paolo", date="28 gennaio") == 0, "x")', "about": []}],
    }
    r = client.post("/solve", json=body).json()
    assert r["rule_errors"], r
