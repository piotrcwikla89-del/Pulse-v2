import json
from datetime import date, time

import helpers


def test_tojson_serializes_database_dates_as_iso_strings():
    helpers.init_jinja_env()

    encoded = helpers.env.filters["tojson"](
        {"planned_date": date(2026, 12, 1), "start_time": time(8, 30)}
    )

    assert json.loads(str(encoded)) == {
        "planned_date": "2026-12-01",
        "start_time": "08:30:00",
    }
