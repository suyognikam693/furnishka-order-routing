# Order Routing API — Technical Project Walkthrough

This document explains the implementation, the reasoning behind its decisions, and how to discuss it in a technical review. It is written to be read independently of the source code.

## 1. Problem being solved

A dispatcher submits a delivery order and needs one compatible driver and one compatible truck. A pair is selectable only when it satisfies every hard rule:

1. The truck is available, the driver is on duty, and neither is already reserved by an open assignment.
2. Truck weight and volume capacities both cover the order.
3. Temperature-controlled goods require a refrigerated truck.
4. Hazardous goods require an approved truck and a certified driver.
5. A truck with gross vehicle weight (GVW) above 7,500 kg requires an HMV driver licence.
6. Driver and truck must belong to the same depot.
7. The driver's existing daily hours plus the estimated trip must be at most 9 hours.
8. Pickup must be no more than 100 km from the depot.

If several pairs pass, the service ranks them deterministically and tells the caller why it selected the winner. If none pass, it returns an unroutable result with the rules that excluded candidate pairs.

## 2. Project files

- `main.py` contains request validation, fleet loading, distance calculations, candidate evaluation, API routes, and assignment lifecycle logic.
- `data/drivers.csv` and `data/trucks.csv` are the initial fleet snapshot. They are validated and copied into the SQLite database on its first initialization.
- `data/orders.csv` is example data only; the service does not import it automatically.
- `tests/test_api.py` exercises routing rules, retries, lifecycle operations, concurrency, restart persistence, and invalid fleet data.
- `requirements.txt` lists FastAPI, Uvicorn, pytest, and HTTPX.
- `README.md` gives short setup and endpoint instructions. This walkthrough provides the deeper design explanation.

## 3. Architecture and request flow

The application is a synchronous FastAPI service backed by SQLite:

```text
HTTP request
    ↓
FastAPI + Pydantic validation
    ↓
route function
    ↓
SQLite transaction
    ├── look up idempotency key (order_id)
    ├── evaluate eligible driver/truck pairs
    ├── rank pairs
    └── persist response and assignment
    ↓
JSON response
```

`create_app()` constructs an app with an injectable database path and fleet CSV paths. This makes the production app use a stable default database while tests can create isolated databases under temporary directories. The FastAPI lifespan hook initializes the database before serving requests. API handlers obtain the initialized database through a dependency.

The default SQLite file is `data/order_routing.db`. `ORDER_ROUTING_DB` can override that location. SQLite connections use named-row access, enable foreign-key checks, and have a 10-second lock wait.

## 4. Request validation

The `Order` Pydantic model is the API boundary. It requires:

- A non-empty `order_id` (up to 100 characters) and customer name (up to 200 characters).
- Latitude/longitude values in geographic ranges.
- Positive weight and volume.
- Boolean temperature and hazmat flags.
- Priority exactly `express` or `standard`.
- No unknown JSON fields and no non-finite numeric values.

Invalid requests are rejected by FastAPI with HTTP `422` before routing starts. For example, zero weight, a missing required field, an unknown priority, an extra field, or an out-of-range coordinate is a client validation error, not an unsuccessful fleet match.

That distinction matters:

- **Invalid input:** the service cannot treat the submitted object as a valid order (`422`).
- **Valid but impossible order:** input is well-formed, but there is no feasible fleet pair (`200`, `routed: false`, with blocker reasons).

## 5. Fleet loading and data trust

Fleet data is loaded only when both database fleet tables are empty. This makes CSVs a seed snapshot rather than a live configuration source. Once seeded, operational data in SQLite is retained across restarts and later CSV edits do not silently overwrite it.

Before loading, the CSV reader checks:

- The exact expected header fields and a non-empty row set.
- That every row has all expected values and no extra columns.
- Unique, non-empty IDs.
- Recognized depot, licence, and truck-status values.
- Valid finite numeric values and their expected ranges.
- Boolean text must be `true` or `false`.

The driver CSV's hours must be between 0 and 9 and its rating between 1 and 5. Truck capacities and GVW must be positive. Invalid fleet files fail application startup with an error so the service does not operate with silently skipped or partially trusted fleet rows.

The sample `orders.csv` intentionally contains awkward records such as a duplicate `O0001`, a zero-sized order, an order above truck capacity, and a distant pickup. It is not loaded because these are order request examples, not fleet state. Incoming API requests are validated independently.

## 6. Distance and trip-time calculation

The implementation uses the haversine formula with Earth radius 6,371 km to calculate great-circle distance between latitude/longitude coordinates.

For each truck's depot:

```text
depot_to_pickup_km = haversine(depot, pickup)
pickup_to_drop_km  = haversine(pickup, drop)
total_distance_km  = depot_to_pickup_km + pickup_to_drop_km
estimated_hours    = total_distance_km / 40 + 0.5
```

The two legs used in estimated hours include depot-to-pickup and pickup-to-drop; the final drop-to-depot leg is not included because the assignment formula does not specify it. The 0.5 hours is handling time. The 100 km pickup limit is checked against depot-to-pickup distance only.

This is straight-line distance, not road distance. It is deterministic and matches the assignment, but a production dispatcher should use a routing/mapping provider and model service times, traffic, and return journeys explicitly.

## 7. Candidate evaluation and explanations

`_evaluate()` enumerates the Cartesian product of drivers and trucks. For each pair it accumulates all failing rules rather than stopping at the first one. This has two useful properties:

1. A feasible pair is accepted only when its failure list is empty.
2. An infeasible response can report multiple reasons instead of forcing the caller to submit the order repeatedly to discover the next rule.

The work is `O(number_of_drivers × number_of_trucks)` per evaluated order. That is intentionally simple and appropriate for the small fixed fleet in this assignment. For a much larger fleet, filtering by depot, equipment, and capacities first (or using a database/query index) would reduce candidate work.

For an unroutable order, each blocker contains a stable rule code, a human-readable explanation, and the number of rejected pairs that hit that rule. Counts may overlap: one pair can fail capacity and duty-hour rules at the same time. Therefore blocker counts are diagnostic, not mutually exclusive totals.

## 8. Pair scoring decision

Only pairs that pass every hard rule are scored. The score is a lexicographic tuple, meaning the first score component is compared first; later components are tie-breakers only:

```text
(
    unnecessary_special_capabilities,
    express_driver_rating_priority,
    normalized_truck_capacity_waste,
    standard_driver_rating_priority,
    estimated_hours,
    driver_id,
    truck_id
)
```

The first component counts specialized capabilities the order does not need:

- One point if a non-hazmat order uses a hazmat-approved truck.
- One point if a non-temperature-controlled order uses a refrigerated truck.

For express orders, a higher driver rating is preferred before truck fit. The rating is negated in the sort tuple, so a larger rating sorts earlier. For standard orders, driver rating comes after truck fit.

Truck fit is the sum of normalized unused weight and volume capacity:

```text
(capacity_kg - order_weight_kg) / capacity_kg
+ (capacity_m3 - order_volume_m3) / capacity_m3
```

Lower waste ranks first. Estimated hours and then stable IDs break remaining ties.

**Why this order?** Specialized capability is scarce and worth preserving. Standard orders should avoid wasting a large truck on a small load. Express orders should receive the strongest eligible driver, while still preferring a truck that does not consume unnecessary specialized capability. Deterministic IDs make exact ties reproducible.

The response contains a concise rationale describing the priority used. The complete score is an internal ranking mechanism, not exposed as a numerical public API contract.

## 9. SQLite schema and state

The database contains four tables:

| Table | Purpose |
|---|---|
| `drivers` | Current driver properties and accumulated daily driving hours. |
| `trucks` | Current truck properties and availability status. |
| `route_requests` | Idempotency record: original normalized payload and original JSON routing response, keyed by `order_id`. |
| `assignments` | Reservation and lifecycle record, including resource IDs, estimated trip hours, distance, reason, status, and timestamps. |

Assignments have status `assigned`, `completed`, or `cancelled`. The `assignments` table references its route request and the selected fleet records. Partial unique indexes allow historical completed/cancelled assignments but enforce at most one `assigned` row for a driver and at most one for a truck.

## 10. Idempotency and retries

`order_id` is the idempotency key. Before routing, the service serializes the validated Pydantic model to canonical JSON: keys are sorted and separators are fixed. This makes payload comparison stable after validation.

- First request with an unused ID: route and store the result.
- Repeat with the same ID and same canonical payload: replay the stored result without reserving another pair.
- Same ID with different payload: return `409 Conflict`.
- Unroutable result: store it too, so an identical retry does not unexpectedly route later just because fleet state changed.

If the original assignment has since been cancelled or completed, a same-payload retry replays the original response while updating the returned assignment status to the current lifecycle status. The ID remains consumed; cancelled/completed IDs cannot be repurposed for a different order.

This is a deliberate exactly-once effect for assignment creation at the application level: HTTP retries may happen, but there is only one persisted assignment for that order ID.

## 11. Concurrency and resource reservation

Routing and assignment insertion occur inside a SQLite `BEGIN IMMEDIATE` transaction. This obtains SQLite's write reservation before candidate selection. If two requests try to reserve the same currently free resources:

1. One request enters the write transaction and selects/inserts its assignment.
2. The other waits for the SQLite lock.
3. After the first commits, the second evaluates the updated active assignments and cannot choose the now-reserved resources.

The partial unique indexes on active driver and truck assignments provide a second integrity barrier. The transaction is important: checking availability outside the transaction and inserting later would introduce a time-of-check/time-of-use race.

This is suitable for the assignment's modest single-database workload. SQLite serializes writers, so high write throughput or multiple independently deployed service instances would eventually call for a server database and a stronger reservation/locking strategy. The current lock wait is finite; excessive contention can still surface as a database error rather than being silently hidden.

## 12. Batch routing behavior

`POST /orders/route-batch` performs these steps in one transaction:

1. Validate the entire input array as `Order` objects.
2. Reject an empty batch with `422`.
3. Evaluate each order against the initial current fleet state to estimate its number of eligible pairs.
4. Sort for processing by:
   - Express before standard.
   - Fewer eligible pairs first within the priority group.
   - `order_id` as a deterministic tie-breaker.
5. Route each order in that order, so earlier reservations affect the later orders' candidate sets.
6. Return `processing_order` and results in the caller's original array order.

The initial candidate count is a snapshot for prioritization; it is not a promise that the same number of candidates will still be available after earlier batch orders reserve resources. Unroutable orders receive an effectively infinite scarcity count and are ordered after routable orders in their priority group.

The whole batch is atomic with respect to exceptions: a conflicting reused ID or another raised error rolls back all database writes from that batch. An order that is valid but unroutable is a normal result and does not abort routing the other batch entries.

## 13. API endpoint reference

| Endpoint | Behavior |
|---|---|
| `GET /health` | Returns `{"status": "ok"}`. |
| `GET /drivers` | Lists all drivers. `?available_only=true` filters to on-duty, below 9 hours, not actively assigned. |
| `GET /trucks` | Lists all trucks. `?available_only=true` filters to available status and not actively assigned. |
| `POST /orders/route` | Validates and routes one order, or returns blockers. |
| `POST /orders/route-batch` | Prioritizes and routes a non-empty order array. |
| `GET /assignments` | Lists all assignment records, including completed and cancelled history. |
| `GET /assignments/{order_id}` | Returns one assignment or `404`. |
| `DELETE /assignments/{order_id}` | Cancels an open assignment; cancelled history remains stored. |
| `POST /assignments/{order_id}/complete` | Completes an open assignment, adds the estimated hours to the driver's total, and frees the resources. |

Typical status behavior:

- `200`: health/list/read, routing result including a valid-but-unroutable result, or successful lifecycle operation.
- `422`: invalid request body, invalid order field, or empty batch.
- `404`: requested assignment does not exist.
- `409`: an `order_id` is reused with changed content, a completed assignment is cancelled, or a cancelled assignment is completed.

Completion and cancellation are safe to repeat. Completion adds hours only on the transition from `assigned` to `completed`; a repeat does not add hours twice. Cancelling an already cancelled assignment returns the cancelled state. Completed assignments cannot be cancelled, and cancelled assignments cannot be completed.

## 14. Tests and what they demonstrate

Run from the `order_routing_api` directory:

```powershell
python -m pytest
```

The current suite contains 20 tests. It checks:

- A successful route includes its resources, time, distance, and rationale.
- Same-payload retries do not duplicate assignments; changed-payload retries conflict.
- Individual hard-rule blockers for weight, volume, temperature control, truck and driver hazmat qualifications, HMV licensing, same depot, daily hours, pickup radius, truck status, and driver duty.
- Existing active assignments prevent reuse of either selected resource.
- Invalid weight, priority, and extra fields are rejected.
- Cancellation frees both resources.
- Completion adds hours once and does not double-count on repeat.
- Express-first batch ordering and result order preservation.
- Concurrent requests cannot both reserve a single available pair.
- Assignment state and idempotency survive app restart when the same SQLite file is reused.
- Duplicate fleet identifiers cause startup validation to fail.

Test fixtures use a temporary SQLite database, so tests do not alter the developer's default operational database.

## 15. Key trade-offs and limitations

These are intentional boundaries of the assignment solution, not claims that it is production-ready:

- **Static starting fleet:** fleet properties are seeded from CSV once. There is no API for changing truck maintenance or driver duty state.
- **Simplified travel model:** haversine distance and constant 40 km/h do not represent real road journeys or traffic.
- **No daily rollover:** the application does not reset driver hours at midnight; an operational reset process is a next step.
- **Estimated hours at completion:** completion adds the estimate, not actual telematics/trip duration.
- **One SQLite database:** write transactions serialize, limiting throughput compared with a server database.
- **No authentication:** the API is intended for local assignment demonstration.
- **No schema migration framework:** tables are created with `IF NOT EXISTS`; future schema changes need a deliberate migration strategy.
- **No fleet refresh policy:** later CSV changes are ignored once the DB is seeded.
- **Unroutable results are idempotent:** resolving the blocker later requires a new `order_id` or an explicit future re-route policy, neither of which is implemented here.

These trade-offs favor clear behavior and reliable demo-scale state over speculative production features.

## 16. A concise way to explain the design

> “I validate each order at the API boundary with Pydantic, then use a SQLite write transaction to make candidate selection and reservation atomic. I evaluate every driver/truck pair against all hard rules, report accumulated blockers if no pair survives, and use an explicit lexicographic score to preserve specialized vehicles, fit the truck to the order, and prioritize driver rating for express deliveries. The order ID is an idempotency key: identical retries replay, while changed payloads conflict. SQLite persists assignments across restarts, and unique partial indexes protect against double-booking. Batch dispatch handles express and constrained orders first, while returning results in input order. The tests verify each of those behaviors, including concurrent reservations and lifecycle transitions.” 

Before a review, run the tests and be ready to explain the score tuple, why the transaction starts before resource evaluation, the difference between invalid and unroutable orders, and the limitations of straight-line distance and SQLite write serialization.
