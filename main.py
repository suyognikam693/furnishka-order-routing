import csv
import json
import math
import os
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DEPOTS = {
    "DEL": (28.6139, 77.2090),
    "BOM": (19.0760, 72.8777),
    "BLR": (12.9716, 77.5946),
    "HYD": (17.3850, 78.4867),
}
DRIVER_FIELDS = {
    "driver_id", "name", "licence_class", "hazmat_certified", "depot",
    "hours_driven_today", "on_duty", "rating",
}
TRUCK_FIELDS = {
    "truck_id", "type", "capacity_kg", "capacity_m3", "gvw_kg",
    "refrigerated", "hazmat_approved", "depot", "status",
}


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    order_id: str = Field(min_length=1, max_length=100)
    customer: str = Field(min_length=1, max_length=200)
    pickup_lat: float = Field(ge=-90, le=90)
    pickup_lon: float = Field(ge=-180, le=180)
    drop_lat: float = Field(ge=-90, le=90)
    drop_lon: float = Field(ge=-180, le=180)
    weight_kg: float = Field(gt=0)
    volume_m3: float = Field(gt=0)
    temp_controlled: bool
    hazmat: bool
    priority: str

    @field_validator("order_id", "customer")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, value: str) -> str:
        if value not in {"express", "standard"}:
            raise ValueError("must be 'express' or 'standard'")
        return value


class Database:
    def __init__(
        self,
        path: str | Path,
        drivers_csv: str | Path = DATA_DIR / "drivers.csv",
        trucks_csv: str | Path = DATA_DIR / "trucks.csv",
    ) -> None:
        self.path = Path(path)
        self.drivers_csv = Path(drivers_csv)
        self.trucks_csv = Path(trucks_csv)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS drivers (
                    driver_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    licence_class TEXT NOT NULL,
                    hazmat_certified INTEGER NOT NULL,
                    depot TEXT NOT NULL,
                    hours_driven_today REAL NOT NULL,
                    on_duty INTEGER NOT NULL,
                    rating REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trucks (
                    truck_id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    capacity_kg REAL NOT NULL,
                    capacity_m3 REAL NOT NULL,
                    gvw_kg REAL NOT NULL,
                    refrigerated INTEGER NOT NULL,
                    hazmat_approved INTEGER NOT NULL,
                    depot TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS route_requests (
                    order_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    response_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS assignments (
                    order_id TEXT PRIMARY KEY REFERENCES route_requests(order_id),
                    driver_id TEXT NOT NULL REFERENCES drivers(driver_id),
                    truck_id TEXT NOT NULL REFERENCES trucks(truck_id),
                    estimated_hours REAL NOT NULL,
                    distance_km REAL NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('assigned', 'completed', 'cancelled')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS assignment_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL REFERENCES assignments(order_id),
                    event_type TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_assignment_per_driver
                    ON assignments(driver_id) WHERE status = 'assigned';
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_assignment_per_truck
                    ON assignments(truck_id) WHERE status = 'assigned';
                """
            )
        with self.transaction() as connection:
            driver_count = connection.execute("SELECT COUNT(*) FROM drivers").fetchone()[0]
            truck_count = connection.execute("SELECT COUNT(*) FROM trucks").fetchone()[0]
            if driver_count and truck_count:
                return
            if driver_count or truck_count:
                raise RuntimeError("Database has only some fleet data; restore a consistent database.")

        drivers = self._read_drivers()
        trucks = self._read_trucks()
        with self.transaction() as connection:
            driver_count = connection.execute("SELECT COUNT(*) FROM drivers").fetchone()[0]
            truck_count = connection.execute("SELECT COUNT(*) FROM trucks").fetchone()[0]
            if driver_count and truck_count:
                return
            if driver_count or truck_count:
                raise RuntimeError("Database has only some fleet data; restore a consistent database.")
            connection.executemany(
                """INSERT INTO drivers VALUES
                (:driver_id, :name, :licence_class, :hazmat_certified, :depot,
                 :hours_driven_today, :on_duty, :rating)""",
                drivers,
            )
            connection.executemany(
                """INSERT INTO trucks VALUES
                (:truck_id, :type, :capacity_kg, :capacity_m3, :gvw_kg,
                 :refrigerated, :hazmat_approved, :depot, :status)""",
                trucks,
            )

    def _read_csv(self, path: Path, expected: set[str]) -> list[dict[str, str]]:
        try:
            with path.open(newline="", encoding="utf-8-sig") as file:
                reader = csv.DictReader(file)
                if reader.fieldnames is None or set(reader.fieldnames) != expected:
                    raise ValueError(f"{path.name} has an unexpected header.")
                rows = list(reader)
        except OSError as exc:
            raise RuntimeError(f"Cannot read required fleet file {path}: {exc}") from exc
        if not rows:
            raise ValueError(f"{path.name} must contain at least one row.")
        if any(None in row or any(value is None for value in row.values()) for row in rows):
            raise ValueError(f"{path.name} contains a malformed row.")
        return rows

    def _read_drivers(self) -> list[dict[str, Any]]:
        rows = self._read_csv(self.drivers_csv, DRIVER_FIELDS)
        parsed: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            for row in rows:
                driver_id = row["driver_id"].strip()
                depot = row["depot"].strip()
                licence = row["licence_class"].strip()
                hours = float(row["hours_driven_today"])
                rating = float(row["rating"])
                if not driver_id or driver_id in seen:
                    raise ValueError(f"Duplicate or blank driver_id: {driver_id!r}.")
                if not row["name"].strip() or depot not in DEPOTS:
                    raise ValueError(f"Invalid name or depot for driver {driver_id}.")
                if licence not in {"LMV", "HMV"}:
                    raise ValueError(f"Invalid licence class for driver {driver_id}.")
                if not math.isfinite(hours) or not math.isfinite(rating):
                    raise ValueError(f"Non-finite hours or rating for driver {driver_id}.")
                if not 0 <= hours <= 9 or not 1 <= rating <= 5:
                    raise ValueError(f"Invalid hours or rating for driver {driver_id}.")
                parsed.append({
                    "driver_id": driver_id, "name": row["name"].strip(),
                    "licence_class": licence, "hazmat_certified": self._boolean(row["hazmat_certified"], driver_id),
                    "depot": depot, "hours_driven_today": hours,
                    "on_duty": self._boolean(row["on_duty"], driver_id), "rating": rating,
                })
                seen.add(driver_id)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid driver data: {exc}") from exc
        return parsed

    def _read_trucks(self) -> list[dict[str, Any]]:
        rows = self._read_csv(self.trucks_csv, TRUCK_FIELDS)
        parsed: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            for row in rows:
                truck_id = row["truck_id"].strip()
                depot = row["depot"].strip()
                capacity_kg = float(row["capacity_kg"])
                capacity_m3 = float(row["capacity_m3"])
                gvw_kg = float(row["gvw_kg"])
                if not truck_id or truck_id in seen:
                    raise ValueError(f"Duplicate or blank truck_id: {truck_id!r}.")
                if not row["type"].strip():
                    raise ValueError(f"Missing truck type for {truck_id}.")
                if depot not in DEPOTS or row["status"].strip() not in {"available", "maintenance"}:
                    raise ValueError(f"Invalid depot or status for truck {truck_id}.")
                if not all(math.isfinite(value) for value in (capacity_kg, capacity_m3, gvw_kg)):
                    raise ValueError(f"Non-finite capacity/weight for truck {truck_id}.")
                if min(capacity_kg, capacity_m3, gvw_kg) <= 0:
                    raise ValueError(f"Non-positive capacity/weight for truck {truck_id}.")
                parsed.append({
                    "truck_id": truck_id, "type": row["type"].strip(),
                    "capacity_kg": capacity_kg, "capacity_m3": capacity_m3, "gvw_kg": gvw_kg,
                    "refrigerated": self._boolean(row["refrigerated"], truck_id),
                    "hazmat_approved": self._boolean(row["hazmat_approved"], truck_id),
                    "depot": depot, "status": row["status"].strip(),
                })
                seen.add(truck_id)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid truck data: {exc}") from exc
        return parsed

    @staticmethod
    def _boolean(value: str, record_id: str) -> int:
        if value.strip().lower() not in {"true", "false"}:
            raise ValueError(f"Invalid boolean value for {record_id}.")
        return int(value.strip().lower() == "true")


def haversine_km(point_a: tuple[float, float], point_b: tuple[float, float]) -> float:
    earth_radius_km = 6371
    lat1, lon1 = map(math.radians, point_a)
    lat2, lon2 = map(math.radians, point_b)
    delta_lat = lat2 - lat1
    delta_lon = lon2 - lon1
    value = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * earth_radius_km * math.asin(math.sqrt(value))


def _as_bool(value: Any) -> bool:
    return bool(value)


def _public_driver(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["hazmat_certified"] = _as_bool(result["hazmat_certified"])
    result["on_duty"] = _as_bool(result["on_duty"])
    return result


def _public_truck(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["refrigerated"] = _as_bool(result["refrigerated"])
    result["hazmat_approved"] = _as_bool(result["hazmat_approved"])
    return result


def _canonical_payload(order: Order) -> str:
    return json.dumps(order.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def _evaluate(
    connection: sqlite3.Connection,
    order: Order,
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, int]]]:
    drivers = connection.execute("SELECT * FROM drivers ORDER BY driver_id").fetchall()
    trucks = connection.execute("SELECT * FROM trucks ORDER BY truck_id").fetchall()
    active_drivers = {
        row["driver_id"] for row in connection.execute(
            "SELECT driver_id FROM assignments WHERE status = 'assigned'"
        )
    }
    active_trucks = {
        row["truck_id"] for row in connection.execute(
            "SELECT truck_id FROM assignments WHERE status = 'assigned'"
        )
    }
    passing: list[dict[str, Any]] = []
    blocked: dict[str, tuple[str, int]] = {}

    def reject(code: str, message: str) -> None:
        old_message, count = blocked.get(code, (message, 0))
        blocked[code] = (old_message, count + 1)

    for driver in drivers:
        for truck in trucks:
            failures: list[tuple[str, str]] = []
            if truck["status"] != "available":
                failures.append(("truck_unavailable", "Truck is not marked available."))
            if not driver["on_duty"]:
                failures.append(("driver_off_duty", "Driver is not on duty."))
            if truck["truck_id"] in active_trucks:
                failures.append(("truck_assigned", "Truck already has an open assignment."))
            if driver["driver_id"] in active_drivers:
                failures.append(("driver_assigned", "Driver already has an open assignment."))
            if truck["capacity_kg"] < order.weight_kg:
                failures.append(("weight_capacity", "Truck capacity in kg is below the order weight."))
            if truck["capacity_m3"] < order.volume_m3:
                failures.append(("volume_capacity", "Truck capacity in m3 is below the order volume."))
            if order.temp_controlled and not truck["refrigerated"]:
                failures.append(("temperature_control", "Order requires a refrigerated truck."))
            if order.hazmat and not truck["hazmat_approved"]:
                failures.append(("truck_hazmat_approval", "Truck is not approved for hazardous goods."))
            if order.hazmat and not driver["hazmat_certified"]:
                failures.append(("driver_hazmat_certification", "Driver is not hazmat certified."))
            if truck["gvw_kg"] > 7500 and driver["licence_class"] != "HMV":
                failures.append(("heavy_vehicle_licence", "Truck GVW exceeds 7,500 kg; driver needs an HMV licence."))
            if driver["depot"] != truck["depot"]:
                failures.append(("same_depot", "Driver and truck are not at the same depot."))

            depot_distance = haversine_km(DEPOTS[truck["depot"]], (order.pickup_lat, order.pickup_lon))
            order_distance = haversine_km(
                (order.pickup_lat, order.pickup_lon), (order.drop_lat, order.drop_lon)
            )
            estimated_hours = (depot_distance + order_distance) / 40 + 0.5
            if driver["hours_driven_today"] + estimated_hours > 9:
                failures.append(("daily_hours", "Estimated trip would take the driver over 9 hours today."))
            if depot_distance > 100:
                failures.append(("pickup_distance", "Pickup is more than 100 km from the depot."))

            for code, message in failures:
                reject(code, message)
            if not failures:
                kg_slack = (truck["capacity_kg"] - order.weight_kg) / truck["capacity_kg"]
                volume_slack = (truck["capacity_m3"] - order.volume_m3) / truck["capacity_m3"]
                capability_penalty = (
                    int(not order.hazmat and bool(truck["hazmat_approved"]))
                    + int(not order.temp_controlled and bool(truck["refrigerated"]))
                )
                truck_waste = kg_slack + volume_slack
                express_rating = -driver["rating"] if order.priority == "express" else 0
                standard_rating = -driver["rating"] if order.priority == "standard" else 0
                score = (
                    capability_penalty,
                    express_rating,
                    truck_waste,
                    standard_rating,
                    estimated_hours,
                    driver["driver_id"],
                    truck["truck_id"],
                )
                passing.append({
                    "driver": _public_driver(driver),
                    "truck": _public_truck(truck),
                    "depot_distance_km": depot_distance,
                    "order_distance_km": order_distance,
                    "distance_km": depot_distance + order_distance,
                    "estimated_hours": estimated_hours,
                    "score": score,
                    "capability_penalty": capability_penalty,
                    "truck_waste": truck_waste,
                })
    passing.sort(key=lambda candidate: candidate["score"])
    return passing, blocked


def _route_in_transaction(
    connection: sqlite3.Connection,
    order: Order,
) -> dict[str, Any]:
    payload = _canonical_payload(order)
    existing = connection.execute(
        "SELECT payload_json, response_json FROM route_requests WHERE order_id = ?",
        (order.order_id,),
    ).fetchone()
    if existing is not None:
        if existing["payload_json"] != payload:
            raise HTTPException(
                status_code=409,
                detail={"code": "idempotency_conflict", "message": "order_id was already used with a different payload."},
            )
        response = json.loads(existing["response_json"])
        assignment = connection.execute(
            "SELECT status FROM assignments WHERE order_id = ?", (order.order_id,)
        ).fetchone()
        if assignment is not None:
            response["assignment"]["status"] = assignment["status"]
        return response

    candidates, blocked = _evaluate(connection, order)
    if not candidates:
        blockers = [
            {"rule": code, "reason": message, "rejected_pairs": count}
            for code, (message, count) in sorted(blocked.items())
        ]
        response = {
            "order_id": order.order_id,
            "routed": False,
            "message": "No driver/truck pair satisfies all hard routing rules.",
            "blockers": blockers,
            "note": "Rejected-pair counts can overlap because a pair may fail multiple rules.",
        }
        connection.execute(
            "INSERT INTO route_requests VALUES (?, ?, ?)",
            (order.order_id, payload, json.dumps(response, sort_keys=True)),
        )
        return response

    selected = candidates[0]
    driver = selected["driver"]
    truck = selected["truck"]
    if order.priority == "express":
        rationale = (
            f"Selected the best-rated eligible driver for this express order while preserving "
            f"{selected['capability_penalty']} unnecessary specialized truck capability(ies); "
            "truck fit, estimated hours, and IDs break ties."
        )
    else:
        rationale = (
            f"Selected the truck with the least normalized spare capacity while preserving "
            f"{selected['capability_penalty']} unnecessary specialized truck capability(ies); "
            "driver rating, estimated hours, and IDs break ties."
        )
    now = datetime.now(timezone.utc).isoformat()
    assignment = {
        "order_id": order.order_id,
        "driver": driver,
        "truck": truck,
        "estimated_hours": round(selected["estimated_hours"], 3),
        "distance_km": round(selected["distance_km"], 3),
        "depot_to_pickup_km": round(selected["depot_distance_km"], 3),
        "pickup_to_drop_km": round(selected["order_distance_km"], 3),
        "reason": rationale,
        "status": "assigned",
        "created_at": now,
        "updated_at": now,
    }
    response = {"order_id": order.order_id, "routed": True, "assignment": assignment}
    connection.execute(
        "INSERT INTO route_requests VALUES (?, ?, ?)",
        (order.order_id, payload, json.dumps(response, sort_keys=True)),
    )
    connection.execute(
        """INSERT INTO assignments
        (order_id, driver_id, truck_id, estimated_hours, distance_km, reason, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 'assigned', ?, ?)""",
        (
            order.order_id, driver["driver_id"], truck["truck_id"],
            assignment["estimated_hours"], selected["distance_km"], rationale, now, now,
        ),
    )
    connection.execute(
        """INSERT INTO assignment_events
        (order_id, event_type, details_json, created_at)
        VALUES (?, 'assigned', ?, ?)""",
        (
            order.order_id,
            json.dumps({
                "driver_id": driver["driver_id"],
                "truck_id": truck["truck_id"],
                "reason": rationale,
            }, sort_keys=True),
            now,
        ),
    )
    return response


def _assignment_response(connection: sqlite3.Connection, order_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        """SELECT a.*, d.*, t.*
        FROM assignments a
        JOIN drivers d ON d.driver_id = a.driver_id
        JOIN trucks t ON t.truck_id = a.truck_id
        WHERE a.order_id = ?""",
        (order_id,),
    ).fetchone()
    if row is None:
        return None
    events = connection.execute(
        """SELECT event_id, event_type, details_json, created_at
        FROM assignment_events
        WHERE order_id = ?
        ORDER BY event_id""",
        (order_id,),
    ).fetchall()
    timeline = [
        {
            "event_id": event["event_id"],
            "event_type": event["event_type"],
            "details": json.loads(event["details_json"]),
            "created_at": event["created_at"],
        }
        for event in events
    ]
    return {
        "order_id": row["order_id"],
        "driver": _public_driver(connection.execute(
            "SELECT * FROM drivers WHERE driver_id = ?", (row["driver_id"],)
        ).fetchone()),
        "truck": _public_truck(connection.execute(
            "SELECT * FROM trucks WHERE truck_id = ?", (row["truck_id"],)
        ).fetchone()),
        "estimated_hours": round(row["estimated_hours"], 3),
        "distance_km": round(row["distance_km"], 3),
        "reason": row["reason"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "timeline": timeline,
    }


def create_app(
    db_path: str | Path | None = None,
    drivers_csv: str | Path = DATA_DIR / "drivers.csv",
    trucks_csv: str | Path = DATA_DIR / "trucks.csv",
) -> FastAPI:
    database = Database(
        db_path or os.environ.get("ORDER_ROUTING_DB", DATA_DIR / "order_routing.db"),
        drivers_csv,
        trucks_csv,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database.initialize()
        app.state.database = database
        yield

    app = FastAPI(title="Order Routing API", version="1.0.0", lifespan=lifespan)

    def get_database() -> Database:
        return app.state.database

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/drivers")
    def list_drivers(
        available_only: bool = Query(default=False),
        db: Database = Depends(get_database),
    ) -> list[dict[str, Any]]:
        with db.connect() as connection:
            rows = connection.execute(
                """SELECT d.* FROM drivers d
                WHERE (? = 0 OR (
                    d.on_duty = 1 AND d.hours_driven_today < 9
                    AND NOT EXISTS (
                        SELECT 1 FROM assignments a
                        WHERE a.driver_id = d.driver_id AND a.status = 'assigned'
                    )
                ))
                ORDER BY d.driver_id""",
                (int(available_only),),
            ).fetchall()
        return [_public_driver(row) for row in rows]

    @app.get("/trucks")
    def list_trucks(
        available_only: bool = Query(default=False),
        db: Database = Depends(get_database),
    ) -> list[dict[str, Any]]:
        with db.connect() as connection:
            rows = connection.execute(
                """SELECT t.* FROM trucks t
                WHERE (? = 0 OR (
                    t.status = 'available'
                    AND NOT EXISTS (
                        SELECT 1 FROM assignments a
                        WHERE a.truck_id = t.truck_id AND a.status = 'assigned'
                    )
                ))
                ORDER BY t.truck_id""",
                (int(available_only),),
            ).fetchall()
        return [_public_truck(row) for row in rows]

    @app.post("/orders/route")
    def route_order(order: Order, db: Database = Depends(get_database)) -> dict[str, Any]:
        with db.transaction() as connection:
            return _route_in_transaction(connection, order)

    @app.post("/orders/route-batch")
    def route_batch(orders: list[Order], db: Database = Depends(get_database)) -> dict[str, Any]:
        if not orders:
            raise HTTPException(status_code=422, detail="Batch must contain at least one order.")
        with db.transaction() as connection:
            indexed_orders = list(enumerate(orders))
            initial_candidates: dict[int, int] = {}
            for index, order in indexed_orders:
                candidates, _ = _evaluate(connection, order)
                initial_candidates[index] = len(candidates)
            processing_order = sorted(
                indexed_orders,
                key=lambda item: (
                    0 if item[1].priority == "express" else 1,
                    initial_candidates[item[0]] if initial_candidates[item[0]] else math.inf,
                    item[1].order_id,
                    item[0],
                ),
            )
            results: list[dict[str, Any] | None] = [None] * len(orders)
            for index, order in processing_order:
                results[index] = _route_in_transaction(connection, order)
            return {
                "processing_order": [order.order_id for _, order in processing_order],
                "results": results,
            }

    @app.get("/assignments")
    def list_assignments(db: Database = Depends(get_database)) -> list[dict[str, Any]]:
        with db.connect() as connection:
            order_ids = connection.execute(
                "SELECT order_id FROM assignments ORDER BY created_at, order_id"
            ).fetchall()
            return [
                _assignment_response(connection, row["order_id"])
                for row in order_ids
            ]

    @app.get("/assignments/{order_id}")
    def get_assignment(order_id: str, db: Database = Depends(get_database)) -> dict[str, Any]:
        with db.connect() as connection:
            assignment = _assignment_response(connection, order_id)
        if assignment is None:
            raise HTTPException(status_code=404, detail="Assignment not found.")
        return assignment

    @app.get("/assignments/{order_id}/timeline")
    def get_assignment_timeline(order_id: str, db: Database = Depends(get_database)) -> list[dict[str, Any]]:
        with db.connect() as connection:
            assignment = connection.execute(
                "SELECT order_id FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if assignment is None:
                raise HTTPException(status_code=404, detail="Assignment not found.")
            events = connection.execute(
                """SELECT event_id, event_type, details_json, created_at
                FROM assignment_events
                WHERE order_id = ?
                ORDER BY event_id""",
                (order_id,),
            ).fetchall()
        return [
            {
                "event_id": event["event_id"],
                "event_type": event["event_type"],
                "details": json.loads(event["details_json"]),
                "created_at": event["created_at"],
            }
            for event in events
        ]

    @app.delete("/assignments/{order_id}")
    def cancel_assignment(order_id: str, db: Database = Depends(get_database)) -> dict[str, Any]:
        with db.transaction() as connection:
            existing = connection.execute(
                "SELECT status, updated_at FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Assignment not found.")
            if existing["status"] == "completed":
                raise HTTPException(status_code=409, detail="Completed assignments cannot be cancelled.")
            if existing["status"] == "assigned":
                now = datetime.now(timezone.utc).isoformat()
                connection.execute(
                    "UPDATE assignments SET status = 'cancelled', updated_at = ? WHERE order_id = ?",
                    (now, order_id),
                )
                connection.execute(
                    """INSERT INTO assignment_events
                    (order_id, event_type, details_json, created_at)
                    VALUES (?, 'cancelled', ?, ?)""",
                    (order_id, json.dumps({"status": "cancelled"}, sort_keys=True), now),
                )
            return {"order_id": order_id, "status": "cancelled"}

    @app.post("/assignments/{order_id}/complete")
    def complete_assignment(order_id: str, db: Database = Depends(get_database)) -> dict[str, Any]:
        with db.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Assignment not found.")
            if existing["status"] == "cancelled":
                raise HTTPException(status_code=409, detail="Cancelled assignments cannot be completed.")
            if existing["status"] == "assigned":
                now = datetime.now(timezone.utc).isoformat()
                connection.execute(
                    "UPDATE drivers SET hours_driven_today = hours_driven_today + ? WHERE driver_id = ?",
                    (existing["estimated_hours"], existing["driver_id"]),
                )
                connection.execute(
                    "UPDATE assignments SET status = 'completed', updated_at = ? WHERE order_id = ?",
                    (now, order_id),
                )
                connection.execute(
                    """INSERT INTO assignment_events
                    (order_id, event_type, details_json, created_at)
                    VALUES (?, 'completed', ?, ?)""",
                    (
                        order_id,
                        json.dumps({
                            "status": "completed",
                            "hours_added": existing["estimated_hours"],
                        }, sort_keys=True),
                        now,
                    ),
                )
            return _assignment_response(connection, order_id)

    return app


app = create_app()
