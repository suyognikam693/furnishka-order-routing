"""Generate the sample data for the Order Routing API assignment.

Seeded, so the output is always the same. Run from the assignment folder:

    python scripts/generate_sample_data.py

Writes data/drivers.csv, data/trucks.csv and data/orders.csv.
The data is synthetic and deliberately has a few awkward cases.
"""
import csv
import random
from pathlib import Path

SEED = 7
OUT = Path(__file__).resolve().parent.parent / "data"

DEPOTS = {
    "DEL": (28.6139, 77.2090),
    "BOM": (19.0760, 72.8777),
    "BLR": (12.9716, 77.5946),
    "HYD": (17.3850, 78.4867),
}

# type, capacity_kg, capacity_m3, gvw_kg, refrigerated, hazmat_approved
TRUCK_TYPES = [
    ("mini",   750,   4.0,  1800, False, False),
    ("lcv",    2000,  12.0, 4500, False, False),
    ("14ft",   4000,  22.0, 7000, False, True),
    ("20ft",   7000,  38.0, 12000, False, True),
    ("reefer", 3000,  18.0, 7400, True,  False),
    ("reefer_hv", 6000, 30.0, 11000, True, True),
]

FIRST = ["Ravi", "Sunil", "Imran", "Deepak", "Manoj", "Gurpreet", "Anil", "Vijay",
         "Suresh", "Karthik", "Naveen", "Pradeep", "Rohit", "Salim", "Arjun", "Mahesh"]
LAST = ["Kumar", "Singh", "Khan", "Yadav", "Patil", "Reddy", "Sharma", "Naik"]


def jitter(rng, lat, lon, km):
    d = km / 111.0
    return round(lat + rng.uniform(-d, d), 4), round(lon + rng.uniform(-d, d), 4)


def write(name, header, rows):
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / name, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)
    print(f"{name}: {len(rows)} rows")


def main():
    rng = random.Random(SEED)
    depots = list(DEPOTS)

    # ---- trucks ----
    trucks = []
    n = 0
    for depot in depots:
        for t in TRUCK_TYPES:
            for _ in range(2 if t[0] in ("mini", "lcv") else 1):
                n += 1
                status = "available"
                trucks.append([
                    f"T{n:03d}", t[0], t[1], t[2], t[3],
                    str(t[4]).lower(), str(t[5]).lower(), depot, status,
                ])
    # awkward cases
    trucks[3][8] = "maintenance"       # a truck that cannot be used
    trucks[10][8] = "maintenance"
    write("trucks.csv",
          ["truck_id", "type", "capacity_kg", "capacity_m3", "gvw_kg",
           "refrigerated", "hazmat_approved", "depot", "status"], trucks)

    # ---- drivers ----
    drivers = []
    for i in range(1, 31):
        depot = depots[(i - 1) % len(depots)]
        licence = "HMV" if rng.random() < 0.45 else "LMV"
        hazmat = "true" if (licence == "HMV" and rng.random() < 0.5) else "false"
        hours = round(rng.choice([0, 0, 1.5, 3, 4.5, 6, 7.5, 8.5]), 1)
        on_duty = "false" if rng.random() < 0.1 else "true"
        rating = round(rng.uniform(3.4, 4.9), 1)
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        drivers.append([f"D{i:03d}", name, licence, hazmat, depot,
                        hours, on_duty, rating])
    write("drivers.csv",
          ["driver_id", "name", "licence_class", "hazmat_certified", "depot",
           "hours_driven_today", "on_duty", "rating"], drivers)

    # ---- orders ----
    orders = []
    for i in range(1, 26):
        depot = rng.choice(depots)
        plat, plon = jitter(rng, *DEPOTS[depot], km=25)
        far = rng.random() < 0.15
        dlat, dlon = jitter(rng, *DEPOTS[depot], km=300 if far else 90)
        kind = rng.random()
        weight = round(rng.choice([80, 200, 450, 900, 1500, 2600, 3800, 5200, 6800]) * rng.uniform(0.8, 1.1))
        volume = round(weight / rng.uniform(150, 260), 1)
        temp = "true" if kind < 0.15 else "false"
        hazmat = "true" if 0.15 <= kind < 0.25 else "false"
        priority = "express" if rng.random() < 0.25 else "standard"
        orders.append([f"O{i:04d}", f"Customer {rng.randint(1, 25):02d}",
                       plat, plon, dlat, dlon, weight, volume,
                       temp, hazmat, priority])
    # awkward cases (kept at the end so IDs stay stable)
    orders.append(["O0026", "Customer 03", 28.61, 77.21, 28.70, 77.10, 9000, 30.0, "false", "false", "standard"])  # too heavy for any truck
    orders.append(["O0027", "Customer 07", 19.07, 72.88, 19.20, 72.90, 500, 2.0, "true", "true", "express"])        # reefer AND hazmat
    orders.append(["O0028", "Customer 11", 12.97, 77.59, 12.99, 77.60, 0, 0.0, "false", "false", "standard"])       # zero weight, invalid
    orders.append(["O0029", "Customer 11", 17.39, 78.49, 28.61, 77.21, 300, 1.5, "false", "false", "standard"])     # ~1,250 km trip
    orders.append(["O0001", "Customer 01", 28.61, 77.21, 28.70, 77.10, 300, 1.5, "false", "false", "standard"])     # duplicate order id
    write("orders.csv",
          ["order_id", "customer", "pickup_lat", "pickup_lon", "drop_lat", "drop_lon",
           "weight_kg", "volume_m3", "temp_controlled", "hazmat", "priority"], orders)


if __name__ == "__main__":
    main()
