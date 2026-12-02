# Databricks notebook source
# MAGIC %md
# MAGIC # _common — shared config, OneMap client, geo + cache helpers
# MAGIC
# MAGIC Included by every pipeline notebook via `%run ./_common` (shares one namespace). Not meant to be run on its own.
# MAGIC
# MAGIC Ported from `config.py`, `src/onemap_client.py`, `src/geo_utils.py` and the cache helpers in `src/`.
# MAGIC Differences from the local pipeline:
# MAGIC * paths point at a Unity Catalog **Volume** (`/Volumes/<catalog>/<schema>/<volume>/...`), configured by widgets
# MAGIC * OneMap credentials come from a **Databricks secret scope** (env-var fallback for pilots), not `.env`
# MAGIC * the OneMap token is kept in memory (lock-guarded), not in `.token_cache.json`
# MAGIC * cache files are written to local `/tmp` first, then copied onto the Volume (Volumes do not support `os.replace` across filesystems)

# COMMAND ----------

import json
import os
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests
try:
    from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential
except ImportError as exc:  # preinstalled on Free Edition serverless, but not guaranteed elsewhere
    raise ImportError("tenacity is missing: add a first cell `%pip install -q tenacity==9.1.2` to this notebook") from exc

try:
    from tqdm.auto import tqdm
except ImportError:  # not preinstalled on Free Edition serverless; progress bars are cosmetic, so degrade gracefully
    def tqdm(iterable=None, *args, **kwargs):
        return iterable

# COMMAND ----------

# MAGIC %md
# MAGIC ## Where things live (widgets)

# COMMAND ----------

dbutils.widgets.text("catalog", "workspace", "UC catalog")  # Free Edition default catalog; change on enterprise
dbutils.widgets.text("schema", "hdo_accessibility", "UC schema")
dbutils.widgets.text("volume", "hdo_files", "UC volume (raw/cache/processed files)")
dbutils.widgets.text("secret_scope", "hdo", "Secret scope holding onemap_email / onemap_password")

CATALOG = dbutils.widgets.get("catalog").strip()
SCHEMA = dbutils.widgets.get("schema").strip()
VOLUME = dbutils.widgets.get("volume").strip()
SECRET_SCOPE = dbutils.widgets.get("secret_scope").strip()

VOLUME_ROOT = Path(f"/Volumes/{CATALOG}/{SCHEMA}/{VOLUME}")
RAW_DIR = VOLUME_ROOT / "raw"
CACHE_DIR = VOLUME_ROOT / "cache"
PROCESSED_DIR = VOLUME_ROOT / "processed"

THEMES_CATALOG_PATH = RAW_DIR / "themes_catalog.csv"
DINING_CSV_PATH = RAW_DIR / "healthier_dining_options.csv"
RESIDENTIAL_CSV_PATH = RAW_DIR / "residential_locations.csv"
GEOCODE_CACHE_PATH = CACHE_DIR / "hdb_geocode_cache.csv"
ROUTE_CACHE_PATH = CACHE_DIR / "walk_route_cache.csv"
ACCESSIBILITY_CSV_PATH = PROCESSED_DIR / "accessibility_by_postal_code.csv"

DINING_TABLE = f"{CATALOG}.{SCHEMA}.dining_options"
RESIDENTIAL_TABLE = f"{CATALOG}.{SCHEMA}.residential_locations"
ACCESSIBILITY_TABLE = f"{CATALOG}.{SCHEMA}.accessibility_by_postal_code"
ACCESSIBILITY_SAMPLE_TABLE = f"{CATALOG}.{SCHEMA}.accessibility_by_postal_code_sample"  # --limit runs only

# COMMAND ----------

# MAGIC %md
# MAGIC ## Constants (copied from `config.py`)

# COMMAND ----------

DINING_THEME_QUERYNAME = "healthierdining"
RESIDENTIAL_THEME_QUERYNAME = None  # OneMap has no private-residential theme: HDB-only coverage
SG_EXTENTS = "1.144,103.535,1.494,104.502"  # minLat,minLon,maxLat,maxLon

HDB_PROPERTY_INFO_DATASET_ID = "d_17f5382f26140b1fdae0ba2ef6239d2f"
POLL_DOWNLOAD_URL = (
    f"https://api-open.data.gov.sg/v1/public/api/datasets/{HDB_PROPERTY_INFO_DATASET_ID}/poll-download"
)

WALK_DISTANCE_THRESHOLD_M = 1000
# Must equal WALK_DISTANCE_THRESHOLD_M: a walking route is never shorter than straight-line distance,
# so a bigger buffer only wastes routing calls that can never pass the filter.
STRAIGHT_LINE_PREFILTER_RADIUS_M = WALK_DISTANCE_THRESHOLD_M
EARTH_RADIUS_M = 6_371_000

# OneMap documents 250 req/min (~4.17 req/s). The throttle is shared across ALL threads because the limit is a
# server-side aggregate. Keep routing on the driver (threads) -- do NOT fan it out across Spark executors.
MIN_REQUEST_INTERVAL_SECONDS = 0.24
MAX_ATTEMPTS = 5
ROUTING_MAX_WORKERS = 10
GEOCODE_SEARCH_MAX_PAGES = 5

# COMMAND ----------

# MAGIC %md
# MAGIC ## OneMap client (ported from `src/onemap_client.py`)

# COMMAND ----------

BASE_URL = "https://www.onemap.gov.sg"
TOKEN_URL = f"{BASE_URL}/api/auth/post/getToken"


class OneMapAuthError(RuntimeError):
    pass


class RetryableHTTPError(RuntimeError):
    """Raised for 429/5xx responses so tenacity knows to retry."""


def _load_credentials() -> tuple[str, str]:
    """Secret scope first; ONEMAP_EMAIL / ONEMAP_PASSWORD env vars as a pilot-only fallback."""
    try:
        return (
            dbutils.secrets.get(SECRET_SCOPE, "onemap_email"),
            dbutils.secrets.get(SECRET_SCOPE, "onemap_password"),
        )
    except Exception:  # noqa: BLE001 - scope/key missing or secrets unavailable: try env vars
        pass
    email, password = os.environ.get("ONEMAP_EMAIL"), os.environ.get("ONEMAP_PASSWORD")
    if not email or not password:
        raise OneMapAuthError(
            f"OneMap credentials not found. Create secrets '{SECRET_SCOPE}/onemap_email' and "
            f"'{SECRET_SCOPE}/onemap_password' (see docs/DATABRICKS_SETUP.md), or set the "
            "ONEMAP_EMAIL / ONEMAP_PASSWORD environment variables for a throwaway pilot."
        )
    return email, password


def _fetch_new_token() -> dict[str, Any]:
    email, password = _load_credentials()
    resp = requests.post(TOKEN_URL, json={"email": email, "password": password}, timeout=30)
    if resp.status_code != 200:
        raise OneMapAuthError(f"getToken failed ({resp.status_code}): {resp.text[:500]}")
    payload = resp.json()
    if "access_token" not in payload:
        raise OneMapAuthError("getToken response missing access_token")
    return payload


def _is_expiring_soon(expiry_timestamp: Any, buffer_seconds: int = 3600) -> bool:
    try:
        expiry = float(expiry_timestamp)
    except (TypeError, ValueError):
        return True
    return (expiry - datetime.now(timezone.utc).timestamp()) < buffer_seconds


_token_lock = threading.Lock()
_token_state: dict[str, Any] = {}


def get_token(force_refresh: bool = False) -> str:
    """Valid OneMap token (~3 day TTL), cached in memory. Lock-guarded so worker threads don't race to refresh."""
    with _token_lock:
        if not force_refresh and _token_state and not _is_expiring_soon(_token_state.get("expiry_timestamp")):
            return _token_state["access_token"]
        _token_state.clear()
        _token_state.update(_fetch_new_token())
        return _token_state["access_token"]


class OneMapClient:
    """requests wrapper with auth, a shared (cross-thread) throttle, and retries."""

    def __init__(self) -> None:
        self._session = requests.Session()
        self._throttle_lock = threading.Lock()
        self._last_request_time = 0.0

    def _throttle(self) -> None:
        with self._throttle_lock:
            wait = MIN_REQUEST_INTERVAL_SECONDS - (time.monotonic() - self._last_request_time)
            if wait > 0:
                time.sleep(wait)
            self._last_request_time = time.monotonic()

    @retry(
        retry=retry_if_exception_type(RetryableHTTPError),
        stop=stop_after_attempt(MAX_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        reraise=True,
    )
    def get(self, path: str, params: dict[str, Any] | None = None, *, base_url: str = BASE_URL) -> Any:
        self._throttle()
        resp = self._session.get(f"{base_url}{path}", params=params, headers={"Authorization": get_token()}, timeout=30)
        if resp.status_code == 401:
            get_token(force_refresh=True)
            raise RetryableHTTPError(f"401 from {path}, refreshed token and retrying")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise RetryableHTTPError(f"{resp.status_code} from {path}: {resp.text[:200]}")
        resp.raise_for_status()
        return resp.json()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Geo helpers (ported from `src/geo_utils.py`)

# COMMAND ----------

def build_ball_tree(lat: pd.Series, lon: pd.Series):
    from sklearn.neighbors import BallTree  # preinstalled on Databricks runtimes / serverless

    return BallTree(np.radians(np.column_stack([lat.to_numpy(), lon.to_numpy()])), metric="haversine")


def radius_candidates(tree, query_lat: pd.Series, query_lon: pd.Series, radius_m: float = STRAIGHT_LINE_PREFILTER_RADIUS_M):
    """For each query point, indices into the tree's points within radius_m (straight-line)."""
    query_rad = np.radians(np.column_stack([query_lat.to_numpy(), query_lon.to_numpy()]))
    return tree.query_radius(query_rad, r=radius_m / EARTH_RADIUS_M)

# COMMAND ----------

# MAGIC %md
# MAGIC ## File / table helpers
# MAGIC `postal_code` is **always** a string. Every `read_csv` sets `dtype={"postal_code": str}` (leading-zero gotcha, see CLAUDE.md);
# MAGIC Spark writes use an explicit string schema for the same reason.

# COMMAND ----------

def ensure_dirs() -> None:
    for d in (RAW_DIR, CACHE_DIR, PROCESSED_DIR):
        d.mkdir(parents=True, exist_ok=True)


def write_csv_to_volume(df: pd.DataFrame, dest: Path) -> None:
    """Write df to local /tmp, then copy onto the Volume (tmp name + rename, falling back to a direct copy)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / dest.name
        df.to_csv(local, index=False)
        staging = dest.with_name(dest.name + ".tmp")
        try:
            shutil.copyfile(local, staging)
            os.replace(staging, dest)
        except OSError:
            shutil.copyfile(local, dest)  # rename unsupported: overwrite in place


def read_csv_str_postal(path: Path, **kwargs) -> pd.DataFrame:
    return pd.read_csv(path, dtype={"postal_code": str}, **kwargs)


def write_delta_table(df: pd.DataFrame, table: str, schema) -> None:
    """Overwrite a UC Delta table from a pandas frame using an explicit Spark schema."""
    sdf = spark.createDataFrame(df.astype(object).where(df.notna(), None), schema=schema)
    sdf.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(table)


def read_delta_table(table: str) -> pd.DataFrame:
    return spark.table(table).toPandas()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Dining theme parsing (ported from `src/fetch_dining.py`)

# COMMAND ----------

LAT_KEYS = ("LATITUDE", "LAT", "Y")
LON_KEYS = ("LONGITUDE", "LON", "LNG", "X")


def _first_present(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    normalized = {k.upper(): v for k, v in row.items()}
    for k in keys:
        v = normalized.get(k)
        if v not in (None, ""):
            return v
    return None


def _parse_latlng(row: dict[str, Any]) -> tuple[float | None, float | None]:
    for key in row:
        if key.upper() in ("LATLNG", "LAT_LNG"):
            value = row[key]
            if isinstance(value, str) and "," in value:
                lat_str, lon_str = value.split(",", 1)
                try:
                    return float(lat_str.strip()), float(lon_str.strip())
                except ValueError:
                    break
    lat, lon = _first_present(row, LAT_KEYS), _first_present(row, LON_KEYS)
    try:
        return (float(lat) if lat is not None else None), (float(lon) if lon is not None else None)
    except (TypeError, ValueError):
        return None, None


def fetch_theme_points(client: OneMapClient, query_name: str) -> pd.DataFrame:
    payload = client.get(
        "/api/public/themesvc/retrieveTheme",
        params={"queryName": query_name, "extents": SG_EXTENTS},
    )
    results = payload.get("SrchResults", payload if isinstance(payload, list) else [])
    records = [r for r in results if isinstance(r, dict) and "FeatureCount" not in r]

    rows = []
    for r in records:
        lat, lon = _parse_latlng(r)
        rows.append(
            {
                "name": r.get("NAME") or r.get("Name") or r.get("name"),
                "postal_code": r.get("ADDRESSPOSTALCODE") or r.get("POSTAL") or r.get("postal_code"),
                "address": r.get("ADDRESS") or r.get("address"),
                "lat": lat,
                "lon": lon,
                "description": r.get("DESCRIPTION") or r.get("description"),
            }
        )

    df = pd.DataFrame(rows, columns=["name", "postal_code", "address", "lat", "lon", "description"])
    before = len(df)
    df = df.dropna(subset=["lat", "lon"])
    if before - len(df):
        print(f"Dropped {before - len(df)}/{before} dining rows with no parseable coordinates.")
    before = len(df)
    df = df.drop_duplicates(subset=["postal_code", "name", "lat", "lon"])
    if before - len(df):
        print(f"Dropped {before - len(df)}/{before} exact-duplicate dining rows (same postal_code/name/lat/lon).")
    return df.reset_index(drop=True)

print(f"_common loaded. Volume root: {VOLUME_ROOT} | tables in {CATALOG}.{SCHEMA}")
