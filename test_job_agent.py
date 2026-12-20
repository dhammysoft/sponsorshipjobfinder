import pytest
import job_agent as ja


@pytest.mark.parametrize("text,expected", [
    ("Skilled Worker visa sponsorship may be available for this role", "yes"),
    ("candidates are unlikely to be sponsored", "no"),
    ("Sponsorship is not guaranteed", "maybe"),
    ("We are unable to sponsor this role", "no"),
    ("We do not currently offer sponsorship", "no"),
    ("Good knowledge of ICT systems required", "none"),
])
def test_classify(text, expected):
    assert ja.classify(text) == expected


def test_salary_and_dates():
    assert ja.max_salary("£50,952 to £57,349 a year") == 57349
    assert str(ja.parse_date("13-Jan-2027")) == "2027-01-13"


def test_salary_floors():
    assert ja.floor_for("nhs", "Healthcare") == 25_000
    assert ja.floor_for("reed", "Tech") == ja.MIN_SALARY
    assert ja.floor_for("justice", "Prison & Justice") == 0


def test_healthcare_has_own_seen_list():
    assert ja.seen_table("Healthcare") != ja.seen_table("Tech")