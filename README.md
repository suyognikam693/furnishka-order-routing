# Order Routing API

A small FastAPI service that routes orders to a valid driver/truck pair using the supplied fleet CSVs. It stores fleet state, idempotency records, and assignments in SQLite.

## Run locally

From this directory (`order_routing_api`):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
uvicorn main:app --reload
```

You can also run from the repository root:

```powershell
python -m pytest -q order_routing_api/tests
python -m uvicorn order_routing_api.main:app --reload
```

The service is available at `http://127.0.0.1:8000`; interactive API docs are at `/docs`.
The default database is `data/order_routing.db`. Set `ORDER_ROUTING_DB` to use another path. Fleet CSVs are validated and loaded only when the database has no fleet rows; subsequent starts preserve assignments and driver hours.

Run tests with:

```powershell
python -m pytest
```

## API

### Health and fleet

- `GET /health`
- `GET /drivers` and `GET /trucks`
- Add `?available_only=true` to either fleet list. A driver is available when on duty, below the daily limit, and not assigned. A truck is available when its CSV status is `available` and it has no open assignment.

### Route one order

`POST /orders/route`

```json
{
  "order_id": "ORD-1001",
  "customer": "Example customer",
  "pickup_lat": 28.61,
  "pickup_lon": 77.21,
  "drop_lat": 28.70,
  "drop_lon": 77.10,
  "weight_kg": 300,
  "volume_m3": 1.5,
  "temp_controlled": false,
  "hazmat": false,
  "priority": "standard"
}
```

A routed response includes driver, truck, estimated hours, total distance, and a selection rationale. A valid but unroutable order returns `200` with `routed: false` and blocking rules, rather than a server error. Invalid payloads return `422`.

### Route a batch

`POST /orders/route-batch` accepts a non-empty JSON array of the same order objects. Express orders are processed first; within priority, orders with fewer currently viable pairs are processed first, then `order_id` provides a deterministic tie-break. `results` remain in the caller's original order, and `processing_order` reports the dispatch order. The entire batch is one SQLite transaction: malformed requests or a conflicting repeated ID roll back the batch; unroutable orders do not prevent other valid orders from being evaluated.

### Assignments

- `GET /assignments` and `GET /assignments/{order_id}`
- `GET /assignments/{order_id}/timeline` returns the durable lifecycle audit trail (`assigned`, `cancelled`, or `completed`)
- `DELETE /assignments/{order_id}` cancels an open assignment and frees the resources.
- `POST /assignments/{order_id}/complete` marks delivery, adds the estimated trip hours to the driver's daily total, and frees the resources.

Unknown assignments return `404`. Invalid lifecycle transitions return `409`. Repeating cancellation or completion is safe; completing an already completed assignment does not add hours twice.

## Routing rules and assumptions

Every assignment must satisfy the eight hard rules in `ASSIGNMENT.md`: truck and driver availability, load and volume capacity, refrigeration, hazmat qualifications, HMV licence for GVW above 7,500 kg, same depot, the 9-hour daily limit, and pickup within 100 km. Distances use haversine with a 6,371 km Earth radius. Estimated driving/handling time is `(depot-to-pickup + pickup-to-drop) / 40 + 0.5 hours`.

Inputs require positive weight and volume, valid coordinates, booleans, and `express` or `standard` priority. Unknown fields and malformed values are rejected. The driver and truck CSVs are treated as trusted startup configuration only after strict schema, duplicate-ID, range, enum, boolean, and depot checks; invalid fleet data fails startup with a clear error. `orders.csv` is sample/test data, not an automatic import. Its duplicate `O0001`, zero-sized order, oversized order, and long-distance order illustrate cases the API should reject or explain.

### Pair selection

The deterministic score is lexicographic:

1. Minimize unnecessary use of specialized trucks (hazmat-approved and refrigerated capabilities not required by the order).
2. For express orders, prefer the higher-rated eligible driver, then better truck fit. For standard orders, prefer the truck with the least combined normalized spare weight and volume capacity, then the higher-rated driver.
3. Prefer lower estimated hours, then driver ID and truck ID for stable tie-breaking.

This keeps rare equipment available for orders that require it, avoids assigning oversized trucks to ordinary loads, and makes driver rating especially meaningful for express deliveries. The response explains the selected priorities.

### Retries, concurrency, and persistence

- `order_id` is the idempotency key. A repeat with the same normalized payload replays its original routing result; a different payload with that ID returns `409`. Failed/unroutable outcomes are also recorded, so retrying the same ID does not silently change its result.
- Each write uses a SQLite `BEGIN IMMEDIATE` transaction. Resource selection and reservation happen under the same write lock, while partial unique indexes additionally prevent two open assignments from using the same driver or truck.
- SQLite persistence preserves assignments, idempotency results, and driver hours across restarts. Fleet CSVs seed an empty database once; changing the CSV later does not overwrite existing operational state.
- Rejected-pair counts in an unroutable response may overlap because one pair can violate multiple rules.

## Next steps

For production, I would add authentication and authorization, structured logging/metrics, migrations and backup/restore, depot and route data sourced from operational systems, stronger integration/load tests, and an explicit end-of-day driver-hours reset policy. The assignment's straight-line distance model is intentionally retained rather than presenting it as road-route distance.
