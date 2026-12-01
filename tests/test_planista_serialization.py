import json
from datetime import date

from routers.planista import _serialize_live_plan


def test_live_plan_serializer_normalizes_postgres_date_for_json_response():
    plan = _serialize_live_plan(
        {
            "id": 1,
            "machine": "D6",
            "planned_date": date(2026, 12, 1),
        }
    )

    assert plan["planned_date"] == "2026-12-01"
    assert json.loads(json.dumps(plan))["planned_date"] == "2026-12-01"
