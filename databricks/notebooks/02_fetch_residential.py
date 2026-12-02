# Databricks notebook source
# MAGIC %md
# MAGIC # 02 — HDB residential postal codes
# MAGIC data.gov.sg "HDB Property Information" (block + street, no coordinates) → geocoded block-by-block via OneMap Search
# MAGIC → UC table `residential_locations` + `raw/residential_locations.csv`. Ported from `src/fetch_residential.py`.
# MAGIC
# MAGIC * `fetch_mode=api` — download + geocode (resumable; resolved addresses are cached in `cache/hdb_geocode_cache.csv`)
# MAGIC * `fetch_mode=volume` — skip download/geocoding; load the uploaded `raw/residential_locations.csv` into the table
# MAGIC * `max_runtime_minutes` — stop geocoding cleanly after this long (0 = no limit); re-run to resume from the cache.
# MAGIC   The table is only (re)written when every block is resolved, so a partial run never overwrites a good table.
# MAGIC
# MAGIC Cold geocoding is serial at ~4 req/s (~45 min for ~10.8k blocks). With the warm cache uploaded it is seconds.

# COMMAND ----------

# MAGIC %pip install -q tenacity==9.1.2

# COMMAND ----------

# MAGIC %run ./_common

# COMMAND ----------

dbutils.widgets.dropdown("fetch_mode", "api", ["api", "volume"], "Fetch mode")
dbutils.widgets.text("max_runtime_minutes", "0", "Max geocoding minutes (0 = unlimited)")
FETCH_MODE = dbutils.widgets.get("fetch_mode")
MAX_RUNTIME_MIN = float(dbutils.widgets.get("max_runtime_minutes") or 0)
ensure_dirs()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Helpers (ported)

# COMMAND ----------

def download_hdb_property_info() -> pd.DataFrame:
    resp = requests.get(POLL_DOWNLOAD_URL, timeout=30)
    resp.raise_for_status()
    csv_url = resp.json()["data"]["url"]
    df = pd.read_csv(csv_url)
    df.columns = [c.strip().lower() for c in df.columns]
    if "residential" in df.columns:
        df = df[df["residential"].astype(str).str.upper() == "Y"]
    return df[["blk_no", "street"]].drop_duplicates().reset_index(drop=True)


def load_geocode_cache() -> dict[str, dict]:
    if GEOCODE_CACHE_PATH.exists():
        try:
            cached = read_csv_str_postal(GEOCODE_CACHE_PATH)
        except pd.errors.EmptyDataError:
            return {}
        return {row["query"]: row.to_dict() for _, row in cached.iterrows()}
    return {}


def save_geocode_cache(cache: dict[str, dict]) -> None:
    if cache:  # never write an empty (header-less) cache file
        write_csv_to_volume(pd.DataFrame(cache.values()), GEOCODE_CACHE_PATH)


def geocode_hdb_blocks(client: OneMapClient, blocks: pd.DataFrame, flush_every: int = 200):
    """Returns (geocoded frame, number of blocks left unresolved)."""
    cache = load_geocode_cache()
    queries = (blocks["blk_no"].astype(str) + " " + blocks["street"].astype(str)).tolist()
    to_resolve = [q for q in queries if q not in cache]
    print(f"{len(queries) - len(to_resolve)}/{len(queries)} addresses already cached; resolving {len(to_resolve)} remaining.")

    deadline = time.monotonic() + MAX_RUNTIME_MIN * 60 if MAX_RUNTIME_MIN > 0 else None
    for i, query in enumerate(tqdm(to_resolve, desc="Geocoding HDB blocks")):
        if deadline and time.monotonic() > deadline:
            print(f"Time budget ({MAX_RUNTIME_MIN} min) reached - stopping; re-run to resume.")
            break
        try:
            match, page_num, total_pages = None, 1, 1
            while page_num <= total_pages:
                payload = client.get(
                    "/api/common/elastic/search",
                    params={"searchVal": query, "returnGeom": "Y", "getAddrDetails": "Y", "pageNum": page_num},
                )
                results = payload.get("results", [])
                total_pages = min(int(payload.get("totalNumPages") or 1), GEOCODE_SEARCH_MAX_PAGES)
                # first result with a real postal code (OneMap can return same-address facilities with POSTAL "NIL" first)
                match = next((r for r in results if r.get("POSTAL") not in (None, "", "NIL")), None)
                if match is not None:
                    break
                page_num += 1
            cache[query] = {
                "query": query,
                "postal_code": match.get("POSTAL") if match else None,
                "address": match.get("ADDRESS") if match else None,
                "lat": float(match["LATITUDE"]) if match and match.get("LATITUDE") else None,
                "lon": float(match["LONGITUDE"]) if match and match.get("LONGITUDE") else None,
            }
        except Exception as exc:  # noqa: BLE001 - deliberately NOT cached so the next run retries it
            print(f"  geocode failed for {query!r}: {exc}")
        if (i + 1) % flush_every == 0:
            save_geocode_cache(cache)

    save_geocode_cache(cache)

    unresolved = sum(1 for q in queries if q not in cache)
    rows = [cache[q] for q in queries if q in cache]
    df = pd.DataFrame(rows, columns=["query", "postal_code", "address", "lat", "lon"])
    before = len(df)
    df = df.dropna(subset=["lat", "lon", "postal_code"])
    if before - len(df):
        print(f"Dropped {before - len(df)}/{before} HDB blocks that failed to geocode.")
    df["source"] = "hdb"
    return df[["postal_code", "address", "lat", "lon", "source"]].drop_duplicates(subset=["postal_code"]), unresolved

# COMMAND ----------

# MAGIC %md
# MAGIC ## Build the residential frame

# COMMAND ----------

if FETCH_MODE == "api":
    print("Downloading HDB Property Information from data.gov.sg...")
    blocks = download_hdb_property_info()
    print(f"{len(blocks)} unique residential HDB blocks to geocode.")
    hdb_df, unresolved = geocode_hdb_blocks(OneMapClient(), blocks)

    if RESIDENTIAL_THEME_QUERYNAME:
        condo_df = fetch_theme_points(OneMapClient(), RESIDENTIAL_THEME_QUERYNAME).rename(columns={"name": "building_name"})
        condo_df["source"] = "condo"
        condo_df = condo_df.dropna(subset=["postal_code"])[["postal_code", "address", "lat", "lon", "source"]]
    else:
        print("RESIDENTIAL_THEME_QUERYNAME is None - residential coverage is HDB-only.")
        condo_df = hdb_df.iloc[0:0]

    frames = [f for f in (hdb_df, condo_df) if not f.empty]
    residential = pd.concat(frames, ignore_index=True) if frames else hdb_df.iloc[0:0]
    residential = residential.drop_duplicates(subset=["postal_code"]).reset_index(drop=True)

    if unresolved:
        # Raise (not notebook.exit) so a job task fails visibly and its retry resumes from the cache.
        raise RuntimeError(f"INCOMPLETE: {unresolved} blocks still to geocode. Re-run notebook 02 to resume (table not updated).")
    write_csv_to_volume(residential, RESIDENTIAL_CSV_PATH)
else:
    assert RESIDENTIAL_CSV_PATH.exists(), f"fetch_mode=volume but {RESIDENTIAL_CSV_PATH} is missing - upload data/raw/residential_locations.csv"
    residential = read_csv_str_postal(RESIDENTIAL_CSV_PATH)

# COMMAND ----------

from pyspark.sql.types import DoubleType, StringType, StructField, StructType

RESIDENTIAL_SCHEMA = StructType([
    StructField("postal_code", StringType()),
    StructField("address", StringType()),
    StructField("lat", DoubleType()),
    StructField("lon", DoubleType()),
    StructField("source", StringType()),
])

residential = residential[["postal_code", "address", "lat", "lon", "source"]]
residential["postal_code"] = residential["postal_code"].astype("string")
write_delta_table(residential, RESIDENTIAL_TABLE, RESIDENTIAL_SCHEMA)
print(f"Wrote {len(residential)} residential locations to {RESIDENTIAL_TABLE} (mode={FETCH_MODE})")
display(spark.table(RESIDENTIAL_TABLE).limit(10))
