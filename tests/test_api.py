from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from main import create_app


PROJECT_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(tmp_path):
    app = create_app(
        db_path=tmp_path / "routing.sqlite",
        drivers_csv=PROJECT_DIR / "data" / "drivers.csv",
        trucks_csv=PROJECT_DIR / "data" / "trucks.csv",
    )
    with TestClient(app) as test_client:
        yield test_client


def order(**overrides):
    data = {
        "order_id": "TEST-001",
        "customer": "Test Customer",
        "pickup_lat": 28.61,
        "pickup_lon": 77.21,
        "drop_lat": 28.70,
        "drop_lon": 77.10,
        "weight_kg": 300,
        "volume_m3": 1.5,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    data.update(overrides)
    return data


def keep_only_pair(client, driver_updates=None, truck_updates=None):
    driver_updates = driver_updates or {}
    truck_updates = truck_updates or {}
    with client.app.state.database.transaction() as connection:
        connection.execute("UPDATE drivers SET on_duty = 0")
        connection.execute("UPDATE trucks SET status = 'maintenance'")
        connection.execute(
            """UPDATE drivers
            SET on_duty = 1, hours_driven_today = 0, depot = 'DEL',
                licence_class = 'HMV', hazmat_certified = 1
            WHERE driver_id = 'D021'"""
        )
        connection.execute(
            """UPDATE trucks
            SET status = 'available', depot = 'DEL', capacity_kg = 750,
                capacity_m3 = 4, gvw_kg = 1800, refrigerated = 0,
                hazmat_approved = 0
            WHERE truck_id = 'T001'"""
        )
        for field, value in driver_updates.items():
            connection.execute(
                f"UPDATE drivers SET {field} = ? WHERE driver_id = 'D021'", (value,)
            )
        for field, value in truck_updates.items():
            connection.execute(
                f"UPDATE trucks SET {field} = ? WHERE truck_id = 'T001'", (value,)
            )


def assert_unroutable(client, payload, expected_rule):
    response = client.post("/orders/route", json=payload)
    assert response.status_code == 200
    result = response.json()
    assert result["routed"] is False
    assert expected_rule in {blocker["rule"] for blocker in result["blockers"]}
    return result


def test_routes_and_retry_is_idempotent(client):
    response = client.post("/orders/route", json=order())
    assert response.status_code == 200
    result = response.json()
    assert result["routed"] is True
    assignment = result["assignment"]
    assert assignment["driver"]["depot"] == assignment["truck"]["depot"]
    assert assignment["estimated_hours"] > 0
    assert assignment["distance_km"] > 0
    assert assignment["reason"]

    retry = client.post("/orders/route", json=order())
    assert retry.status_code == 200
    assert retry.json()["assignment"]["driver"]["driver_id"] == assignment["driver"]["driver_id"]
    assert retry.json()["assignment"]["truck"]["truck_id"] == assignment["truck"]["truck_id"]
    assert len(client.get("/assignments").json()) == 1


def test_same_order_id_with_changed_payload_conflicts(client):
    client.post("/orders/route", json=order())
    response = client.post("/orders/route", json=order(weight_kg=301))
    assert response.status_code == 409


@pytest.mark.parametrize(
    ("driver_updates", "truck_updates", "payload", "expected_rule"),
    [
        ({}, {"capacity_kg": 299}, {}, "weight_capacity"),
        ({}, {"capacity_m3": 1}, {}, "volume_capacity"),
        ({}, {}, {"temp_controlled": True}, "temperature_control"),
        ({"hazmat_certified": 0}, {"hazmat_approved": 1}, {"hazmat": True}, "driver_hazmat_certification"),
        ({}, {}, {"hazmat": True}, "truck_hazmat_approval"),
        ({"licence_class": "LMV"}, {"gvw_kg": 8001}, {}, "heavy_vehicle_licence"),
        ({"depot": "HYD"}, {}, {}, "same_depot"),
        ({"hours_driven_today": 8.9}, {}, {}, "daily_hours"),
        ({}, {}, {"pickup_lat": 24, "pickup_lon": 80}, "pickup_distance"),
        ({}, {"status": "maintenance"}, {}, "truck_unavailable"),
        ({"on_duty": 0}, {}, {}, "driver_off_duty"),
    ],
)
def test_hard_routing_rules_are_explained(
    client, driver_updates, truck_updates, payload, expected_rule
):
    keep_only_pair(client, driver_updates, truck_updates)
    assert_unroutable(client, order(**payload), expected_rule)


def test_active_assignment_blocks_driver_and_truck(client):
    keep_only_pair(client)
    first = client.post("/orders/route", json=order()).json()["assignment"]
    second = assert_unroutable(
        client, order(order_id="TEST-002"), "driver_assigned"
    )
    assert "truck_assigned" in {blocker["rule"] for blocker in second["blockers"]}
    assert first["status"] == "assigned"


def test_invalid_order_is_rejected(client):
    assert client.post("/orders/route", json=order(weight_kg=0)).status_code == 422
    assert client.post("/orders/route", json=order(priority="urgent")).status_code == 422
    assert client.post("/orders/route", json=order(unexpected=True)).status_code == 422


def test_cancel_frees_resources_and_complete_adds_hours_once(client):
    keep_only_pair(client)
    first = client.post("/orders/route", json=order()).json()["assignment"]
    first_timeline = client.get(f"/assignments/{first['order_id']}/timeline")
    assert first_timeline.status_code == 200
    assert [event["event_type"] for event in first_timeline.json()] == ["assigned"]

    cancelled = client.delete(f"/assignments/{first['order_id']}")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    cancelled_timeline = client.get(f"/assignments/{first['order_id']}/timeline").json()
    assert [event["event_type"] for event in cancelled_timeline] == ["assigned", "cancelled"]

    second = client.post("/orders/route", json=order(order_id="TEST-002")).json()["assignment"]
    assert second["driver"]["driver_id"] == first["driver"]["driver_id"]
    assert second["truck"]["truck_id"] == first["truck"]["truck_id"]
    hours_before = client.get("/drivers").json()
    before = next(row["hours_driven_today"] for row in hours_before if row["driver_id"] == "D021")

    completed = client.post(f"/assignments/{second['order_id']}/complete")
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"
    completed_timeline = client.get(f"/assignments/{second['order_id']}/timeline").json()
    assert [event["event_type"] for event in completed_timeline] == ["assigned", "completed"]
    hours_after = client.get("/drivers").json()
    after = next(row["hours_driven_today"] for row in hours_after if row["driver_id"] == "D021")
    assert after == pytest.approx(before + second["estimated_hours"])
    client.post(f"/assignments/{second['order_id']}/complete")
    hours_again = client.get("/drivers").json()
    assert next(row["hours_driven_today"] for row in hours_again if row["driver_id"] == "D021") == after


def test_batch_prioritizes_express_and_preserves_input_result_order(client):
    standard = order(order_id="BATCH-STD", weight_kg=500)
    express = order(order_id="BATCH-EXP", weight_kg=400, priority="express")
    response = client.post("/orders/route-batch", json=[standard, express])
    assert response.status_code == 200
    result = response.json()
    assert result["processing_order"][0] == "BATCH-EXP"
    assert [item["order_id"] for item in result["results"]] == ["BATCH-STD", "BATCH-EXP"]


def test_concurrent_orders_cannot_reserve_the_same_pair(client):
    keep_only_pair(client)
    payloads = [order(order_id="RACE-1"), order(order_id="RACE-2")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda payload: client.post("/orders/route", json=payload), payloads))
    assert all(response.status_code == 200 for response in responses)
    assert sum(response.json()["routed"] for response in responses) == 1
    assert len([item for item in client.get("/assignments").json() if item["status"] == "assigned"]) == 1


def test_state_survives_app_restart(tmp_path):
    db_path = tmp_path / "persistent.sqlite"
    first_app = create_app(db_path=db_path)
    with TestClient(first_app) as first_client:
        assert first_client.post("/orders/route", json=order()).json()["routed"] is True

    second_app = create_app(db_path=db_path)
    with TestClient(second_app) as second_client:
        assert len(second_client.get("/assignments").json()) == 1
        assert second_client.post("/orders/route", json=order()).json()["routed"] is True


def test_duplicate_fleet_ids_fail_startup(tmp_path):
    source = PROJECT_DIR / "data" / "drivers.csv"
    invalid_drivers = tmp_path / "drivers.csv"
    invalid_drivers.write_text(
        source.read_text(encoding="utf-8").replace("D002,", "D001,", 1),
        encoding="utf-8",
    )
    app = create_app(
        db_path=tmp_path / "invalid.sqlite",
        drivers_csv=invalid_drivers,
        trucks_csv=PROJECT_DIR / "data" / "trucks.csv",
    )
    with pytest.raises(ValueError, match="Duplicate or blank driver_id"):
        with TestClient(app):
            pass
