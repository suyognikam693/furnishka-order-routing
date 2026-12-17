# Order Routing API: Technical Assignment

## Welcome

Thank you for taking the time to do this assignment. We want to see how you think about a real logistics problem, so please treat it as a small piece of real work. It is not a puzzle with one right answer.

You will build a small web service. A caller sends it an order. The service picks a **driver** and a **truck** for that order, or explains clearly why it cannot.

- **Time:** plan for 4 to 6 hours. Keep to the scope. A smaller solution that is correct and well explained is better than a large one that is not.
- **Tools:** use any language and framework you like. You may use AI tools. If you do, be ready to explain every part of your code in the follow-up call.
- **Questions:** if something is unclear, make a sensible assumption and write it in your `README`. That is what we do at work.

## The scenario

A delivery company has trucks and drivers at four depots (Delhi, Mumbai, Bengaluru, Hyderabad). Orders arrive through an API. For each order, the dispatcher needs the best valid **driver + truck** pair, and a reason they can trust.

You have three CSV files in `data/`. Read `docs/DATA_DICTIONARY.md` first.

| File | Contents |
|---|---|
| `drivers.csv` | Driver licence class, hazmat certificate, depot, hours already driven today, duty status, rating |
| `trucks.csv` | Truck type, load and volume capacity, gross weight, refrigeration, hazmat approval, depot, status |
| `orders.csv` | Pickup and drop location, weight, volume, temperature control, hazmat, priority |

## What to build

### Part A: Routing rules (the core)

An assignment is valid only if **all** these hard rules pass:

1. The truck has status `available`. The driver is `on_duty`. Neither is already assigned to another open order.
2. The truck carries the order: `capacity_kg >= weight_kg` and `capacity_m3 >= volume_m3`.
3. If the order is `temp_controlled`, the truck must be `refrigerated`.
4. If the order is `hazmat`, the truck must be `hazmat_approved` **and** the driver must be `hazmat_certified`.
5. If the truck `gvw_kg` is above 7,500 kg, the driver must hold an `HMV` licence.
6. The driver and the truck must be at the **same depot**.
7. The driver must not go over **9 hours** of driving in the day. Estimate the trip as:
   `(distance from depot to pickup + distance from pickup to drop) / 40 km/h + 0.5 hours handling`.
   Use straight-line (haversine) distance. Add the estimate to `hours_driven_today`.
8. The pickup must be within **100 km** of the depot.

If more than one pair is valid, choose the **best** one. How you define "best" is your decision. Think about what a dispatcher would want: for example, do not waste a large truck on a small parcel, do not use a hazmat-certified driver when it is not needed, and give express orders the best available driver. **State your scoring rule in the README and explain why.**

### Part B: The API

Expose these endpoints (you may add more):

| Method and path | Purpose |
|---|---|
| `GET /health` | Service is up |
| `GET /drivers`, `GET /trucks` | List current state, with an optional filter for available only |
| `POST /orders/route` | Route one order. Body: one order as JSON |
| `POST /orders/route-batch` | Route a list of orders in one call |
| `GET /assignments` and `GET /assignments/{order_id}` | See what has been assigned |
| `DELETE /assignments/{order_id}` | Cancel an assignment and free the driver and truck |
| `POST /assignments/{order_id}/complete` | Mark delivered. Free the truck. Add the trip hours to the driver |

A successful routing response must include the driver, the truck, the estimated hours, the distance, and **the reason this pair was chosen**.

An order that cannot be routed must not be a server error. Return a clear response that says which rules blocked it and why.

### Part C: Think about real use

These are the parts that separate a demo from a service. Pick the behaviour you think is right, build it, and explain it.

- **Repeated calls.** A caller retries `POST /orders/route` for the same `order_id` after a timeout. What should happen? It must not reserve a second driver and truck.
- **Two requests at once.** Two callers route different orders at the same moment. Both could pick the same truck. How do you prevent that?
- **Batch order.** In a batch, the order you process first gets the best resources. In what order should you process them, and why?
- **Bad input.** Weight of zero, a missing field, an unknown priority, a malformed location. What does the caller get back?
- **Data you do not trust.** Look at the CSV files closely before you load them. Some rows may be wrong or tell you less than you expect. Decide how to handle them.
- **Restart.** The service restarts. What is lost? Decide whether that is acceptable and say so.

### Part D: Tests and documentation

- Automated tests for the rules and for the API. They should cover at least one case for each hard rule, plus the retry and the cancel flows.
- A `README` in your repository: how to set up and run, how to call each endpoint (with example requests), your assumptions, your scoring rule, and what you would do next with more time.

## What we look for

| Area | Weight |
|---|---|
| Correct routing rules and a sensible choice among valid pairs | 30% |
| API design: status codes, validation, clear error responses | 20% |
| Handling of real-world behaviour (Part C) | 20% |
| Code structure and readability | 10% |
| Tests | 10% |
| README and communication | 10% |

We care more about your **reasoning** than about the number of features. A short, honest "I did not do X because Y" is a good answer.

## Submission

1. Create a **private repository in your own GitHub account**. Do not push to this repository.
2. Copy the `order_routing_api/` folder into it (or start from it) and build your solution there.
3. Make small, meaningful commits. Do not commit secrets, virtual environments or build output.
4. Add the GitHub account named in your invitation email as a collaborator.
5. Send us the repository link by the deadline in the email.

After we review your work, we will ask you to walk us through it in a short call.

---
*Generated by Claude*
