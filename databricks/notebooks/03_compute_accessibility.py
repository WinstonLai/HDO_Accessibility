# Databricks notebook source
# MAGIC %md
# MAGIC # 03 — Walking-distance accessibility
# MAGIC How many Healthier Dining options are within 1 km **true walking distance** of each HDB postal code?
# MAGIC Ported from `src/compute_accessibility.py` (same two-stage algorithm).
# MAGIC
# MAGIC 1. Haversine pre-filter (BallTree, radius == 1000 m) narrows candidates per postal code.
# MAGIC 2. OneMap walking routes resolve the surviving pairs on the **driver** with threads sharing one ~4 req/s throttle.
# MAGIC    Do not move this to Spark executors: the rate limit is a server-side aggregate.
# MAGIC
# MAGIC Widgets
# MAGIC * `limit` — first N residential points only (writes `accessibility_by_postal_code_sample`, never the real table)
# MAGIC * `cache_only` — make **no** API calls; use only `cache/walk_route_cache.csv`. Use when OneMap is unreachable.
# MAGIC * `max_runtime_minutes` — stop issuing routing calls after this long (0 = unlimited); re-run to resume from the cache
# MAGIC * `allow_partial` — publish even if some pairs are unresolved (they count as "not within 1 km"). Default false.
# MAGIC
# MAGIC Failed routing calls are left **uncached** so a re-run retries them; only a genuine "no route" response is cached as null.

# COMMAND ----------

# MAGIC %pip install -q tenacity==9.1.2

# COMMAND ----------

# MAGIC %run ./_common

# COMMAND ----------

dbutils.widgets.text("limit", "0", "Limit residential points (0 = all)")
dbutils.widgets.dropdown("cache_only", "false", ["false", "true"], "Cache only (no API calls)")
dbutils.widgets.text("max_runtime_minutes", "0", "Max routing minutes (0 = unlimited)")
dbutils.widgets.dropdown("allow_partial", "false", ["false", "true"], "Publish even if pairs unresolved")

LIMIT = int(dbutils.widgets.get("limit") or 0)
CACHE_ONLY = dbutils.widgets.get("cache_only") == "true"
MAX_RUNTIME_MIN = float(dbutils.widgets.get("max_runtime_minutes") or 0)
ALLOW_PARTIAL = dbutils.widgets.get("allow_partial") == "true"
ensure_dirs()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Route cache (ported)
# MAGIC `postal_code` MUST load as str — otherwise it round-trips as float64 ("190001.0"), every lookup misses, and the whole run recomputes.

# COMMAND ----------

def load_route_cache() -> dict[tuple[str, str], float | None]:
    if not ROUTE_CACHE_PATH.exists():
        return {}
    try:
        cached = read_csv_str_postal(ROUTE_CACHE_PATH)
    except pd.errors.EmptyDataError:
        return {}
    if "dining_id" not in cached.columns:
        print(f"{ROUTE_CACHE_PATH} uses the old dining_idx schema - starting with a cold cache.")
        return {}
    cached["dining_id"] = cached["dining_id"].astype(str)
    return {
        (pc, did): (None if pd.isna(dist) else float(dist))
        for pc, did, dist in zip(cached["postal_code"], cached["dining_id"], cached["walk_distance_m"])
    }


def save_route_cache(cache: dict[tuple[str, str], float | None]) -> None:
    if not cache:  # never write an empty (header-less) cache file
        return
    rows = [{"postal_code": pc, "dining_id": did, "walk_distance_m": dist} for (pc, did), dist in cache.items()]
    write_csv_to_volume(pd.DataFrame(rows), ROUTE_CACHE_PATH)


def dining_ids_for(dining: pd.DataFrame) -> list[str]:
    # Stable content-derived id (postal|name|lat|lon): immune to row-order changes; lat/lon keep same-name outlets in one building distinct.
    return (
        dining["postal_code"].astype(str) + "|" + dining["name"].fillna("").astype(str)
        + "|" + dining["lat"].astype(str) + "|" + dining["lon"].astype(str)
    ).tolist()


def walk_distance_m(client: OneMapClient, start, end) -> float | None:
    payload = client.get(
        "/api/public/routingsvc/route",
        params={"start": f"{start[0]},{start[1]}", "end": f"{end[0]},{end[1]}", "routeType": "walk"},
    )
    summary = payload.get("route_summary")
    if not summary or "total_distance" not in summary:
        return None
    return float(summary["total_distance"])

# COMMAND ----------

# MAGIC %md
# MAGIC ## Load inputs

# COMMAND ----------

residential = read_delta_table(RESIDENTIAL_TABLE)
dining = read_delta_table(DINING_TABLE)
# Spark's row order is not guaranteed: sort so --limit samples and logs are deterministic.
residential = residential.sort_values("postal_code").reset_index(drop=True)
if LIMIT:
    residential = residential.head(LIMIT)
print(f"{len(residential)} residential points x {len(dining)} dining options")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Stage 1 — straight-line prefilter and dedup of routing calls

# COMMAND ----------

tree = build_ball_tree(dining["lat"], dining["lon"])
candidate_indices = radius_candidates(tree, residential["lat"], residential["lon"], radius_m=STRAIGHT_LINE_PREFILTER_RADIUS_M)

cache = load_route_cache()
postal_codes = residential["postal_code"].astype(str).tolist()
dining_ids = dining_ids_for(dining)
res_lat, res_lon = residential["lat"].to_numpy(), residential["lon"].to_numpy()
dine_lat, dine_lon = dining["lat"].to_numpy(), dining["lon"].to_numpy()

# Dedup routing calls by (postal_code, dining coordinate rounded to 6dp): co-located options (food-court stalls)
# have identical start/end coordinates, so one routing call resolves all of them.
dine_coord_key = list(zip(dine_lat.round(6), dine_lon.round(6)))

pending: list[tuple[str, tuple, tuple, list[str]]] = []
pending_index: dict[tuple, int] = {}
already_cached_count = propagated_count = 0
for row_i, dining_idxs in enumerate(candidate_indices):
    postal_code = postal_codes[row_i]
    start = (res_lat[row_i], res_lon[row_i])
    groups: dict[tuple, list[int]] = {}
    for dining_idx in dining_idxs:
        groups.setdefault(dine_coord_key[int(dining_idx)], []).append(int(dining_idx))
    for coord_key, group_idxs in groups.items():
        group_dids = [dining_ids[idx] for idx in group_idxs]
        cached_dist, uncached_dids = None, []
        for did in group_dids:
            if (postal_code, did) in cache:
                cached_dist = cache[(postal_code, did)]
                already_cached_count += 1
            else:
                uncached_dids.append(did)
        if not uncached_dids:
            continue
        if cached_dist is not None:
            for did in uncached_dids:
                cache[(postal_code, did)] = cached_dist
            propagated_count += len(uncached_dids)
            continue
        pk = (postal_code, coord_key)
        if pk in pending_index:
            existing = pending[pending_index[pk]][3]
            existing.extend(d for d in uncached_dids if d not in existing)
            continue
        pending_index[pk] = len(pending)
        pending.append((postal_code, start, (dine_lat[group_idxs[0]], dine_lon[group_idxs[0]]), uncached_dids))

total_pairs = sum(len(idxs) for idxs in candidate_indices)
to_resolve_pairs = sum(len(item[3]) for item in pending)
print(
    f"{total_pairs} candidate pairs within {STRAIGHT_LINE_PREFILTER_RADIUS_M}m straight-line radius "
    f"({already_cached_count} already cached, {propagated_count} via same-coordinate reuse, "
    f"{to_resolve_pairs} pairs to resolve via {len(pending)} deduped routing calls)."
)

# COMMAND ----------

# MAGIC %md
# MAGIC ## Stage 2 — walking routes (driver threads, shared throttle)

# COMMAND ----------

stats = {"resolved": 0, "failed": 0, "skipped": 0}
if pending and CACHE_ONLY:
    stats["skipped"] = len(pending)
    print(f"cache_only=true: skipping {len(pending)} routing calls.")
elif pending:
    client = OneMapClient()
    cache_lock = threading.Lock()
    deadline = time.monotonic() + MAX_RUNTIME_MIN * 60 if MAX_RUNTIME_MIN > 0 else None
    flush_every = 500

    def _resolve(item) -> None:
        postal_code, start, end, did_group = item
        if deadline and time.monotonic() > deadline:
            with cache_lock:
                stats["skipped"] += 1
            return
        try:
            dist = walk_distance_m(client, start, end)
        except Exception as exc:  # noqa: BLE001 - leave uncached so a re-run retries it
            print(f"  routing failed for postal_code={postal_code} dining_ids={did_group}: {exc}")
            with cache_lock:
                stats["failed"] += 1
            return
        with cache_lock:
            for did in did_group:  # one call resolves every dining_id co-located at `end`
                cache[(postal_code, did)] = dist
            stats["resolved"] += 1
            if stats["resolved"] % flush_every == 0:
                try:
                    save_route_cache(cache)
                except OSError as exc:
                    print(f"  warning: periodic route-cache flush failed, will retry: {exc}")

    with ThreadPoolExecutor(max_workers=ROUTING_MAX_WORKERS) as pool:
        futures = [pool.submit(_resolve, item) for item in pending]
        for f in tqdm(as_completed(futures), total=len(futures), desc="Routing calls"):
            f.result()
    save_route_cache(cache)
print(stats)

unresolved_calls = stats["failed"] + stats["skipped"]

# COMMAND ----------

# MAGIC %md
# MAGIC ## Aggregate and publish

# COMMAND ----------

if unresolved_calls and not ALLOW_PARTIAL:
    # Raise so a job task fails visibly and its retry resumes from the cache. Publishing now would silently undercount.
    raise RuntimeError(
        f"INCOMPLETE: {unresolved_calls} routing calls unresolved ({stats}). Cache saved; re-run to resume "
        "(or set allow_partial=true to publish anyway). Output table NOT updated."
    )

dining_names = dining["name"].astype(str).tolist()
counts, names = [], []
for row_i, dining_idxs in enumerate(candidate_indices):
    postal_code = postal_codes[row_i]
    matched = {}  # dedup by dining_id so duplicate source rows can't inflate the count
    for dining_idx in dining_idxs:
        dining_idx = int(dining_idx)
        dist = cache.get((postal_code, dining_ids[dining_idx]))
        if dist is not None and dist <= WALK_DISTANCE_THRESHOLD_M:
            matched[dining_ids[dining_idx]] = dining_idx
    counts.append(len(matched))
    names.append("; ".join(sorted(dining_names[i] for i in matched.values())))

result = residential.copy()
result["num_dining_options_within_1km_walk"] = counts
result["dining_option_names_within_1km_walk"] = names

# COMMAND ----------

from pyspark.sql.types import DoubleType, IntegerType, StringType, StructField, StructType

OUT_SCHEMA = StructType([
    StructField("postal_code", StringType()),
    StructField("address", StringType()),
    StructField("lat", DoubleType()),
    StructField("lon", DoubleType()),
    StructField("source", StringType()),
    StructField("num_dining_options_within_1km_walk", IntegerType()),
    StructField("dining_option_names_within_1km_walk", StringType()),
])

out_table = ACCESSIBILITY_SAMPLE_TABLE if LIMIT else ACCESSIBILITY_TABLE
result["postal_code"] = result["postal_code"].astype("string")
write_delta_table(result[[f.name for f in OUT_SCHEMA]], out_table, OUT_SCHEMA)
print(f"Wrote {len(result)} rows to {out_table}")

print("\nSummary:")
print(result["num_dining_options_within_1km_walk"].describe())
print(f"{(result['num_dining_options_within_1km_walk'] == 0).mean() * 100:.1f}% of postal codes have 0 options within 1 km walk.")
display(result.sort_values("num_dining_options_within_1km_walk", ascending=False).head(10)[["postal_code", "address", "num_dining_options_within_1km_walk"]])
