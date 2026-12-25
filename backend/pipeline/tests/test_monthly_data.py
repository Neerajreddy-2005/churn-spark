from src.evidence.monthly_data import generate_months, month_names


def customer(i):
    return {"customerID": f"C{i:03d}", "tenure": "3", "MonthlyCharges": "20.10", "TotalCharges": " " if i == 0 else "60.30",
            "Contract": "One year"}


def test_month_names_cross_the_year():
    assert month_names("2026-10") == ["2026-10", "2026-11", "2026-12", "2027-01", "2027-02", "2027-03"]


def test_each_synthetic_month_has_exactly_the_planned_changes():
    real = [customer(i) for i in range(200)]
    kwargs = dict(count=4, changes=7, leavers=5, returners=2, new=3)
    months = generate_months(real, **kwargs)
    assert months[0] == real and months == generate_months(real, **kwargs)  # real file untouched; seeded
    seen = {r["customerID"] for r in real}
    for number, (before, after) in enumerate(zip(months, months[1:])):
        old, new = ({r["customerID"]: r for r in rows} for rows in (before, after))
        assert len(new) == len(after)  # no customer twice
        joined = set(new) - set(old)
        assert len(set(old) - set(new)) == 5
        assert len(joined - seen) == 3 and len(joined & seen) == (2 if number else 0)
        stayed = set(old) & set(new)
        assert sum(old[c]["Contract"] != new[c]["Contract"] for c in stayed) == 7
        assert all(int(new[c]["tenure"]) == int(old[c]["tenure"]) + 1 for c in stayed)
        seen |= joined
    assert next(r for r in months[1] if r["customerID"] == "C000")["TotalCharges"] == "20.10"
