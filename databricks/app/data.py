"""Data loading and enrichment for the Databricks App dashboard.

Ported from dashboard/data.py. Differences: the source is the Unity Catalog table written by notebook 03/04, read
through a SQL warehouse with the app's service principal (SDK `Config()`), not a local CSV.

Required environment (set in app.yaml):
  DATABRICKS_WAREHOUSE_ID  - from the `sql-warehouse` app resource (valueFrom)
  HDO_TABLE                - fully qualified table, e.g. workspace.hdo_accessibility.accessibility_by_postal_code
"""

from __future__ import annotations

import os

import h3
import pandas as pd
import streamlit as st
from databricks import sql
from databricks.sdk.core import Config

from districts import SECTOR_TO_DISTRICT, sector_to_label

COUNT_COL = "num_dining_options_within_1km_walk"
WALK_DISTANCE_THRESHOLD_M = 1000  # business rule; matches databricks/notebooks/_common.py

DEFAULT_TABLE = "workspace.hdo_accessibility.accessibility_by_postal_code"


@st.cache_resource
def _connection():
    """One SQL connection per app process (shared across sessions); credentials come from the app's service principal."""
    cfg = Config()  # auto-detects DATABRICKS_HOST / DATABRICKS_CLIENT_ID / DATABRICKS_CLIENT_SECRET in a deployed app
    warehouse_id = os.environ["DATABRICKS_WAREHOUSE_ID"]
    return sql.connect(
        server_hostname=cfg.host,
        http_path=f"/sql/1.0/warehouses/{warehouse_id}",
        credentials_provider=lambda: cfg.authenticate,
    )


@st.cache_data(ttl=3600, show_spinner="Loading accessibility data from Unity Catalog...")
def load_accessibility_data() -> pd.DataFrame:
    """Load the pipeline's final table. postal_code is a STRING column in the table, so leading zeros survive
    (the same leading-zero gotcha as the CSV read in dashboard/data.py); the str cast below is belt and braces."""
    table = os.environ.get("HDO_TABLE", DEFAULT_TABLE)
    with _connection().cursor() as cursor:
        cursor.execute(f"SELECT * FROM {table}")
        df = cursor.fetchall_arrow().to_pandas()
    df["postal_code"] = df["postal_code"].astype(str)
    df["postal_sector"] = df["postal_code"].str[:2]
    df["district_number"] = df["postal_sector"].map(
        lambda s: SECTOR_TO_DISTRICT.get(s, (None, None))[0]
    )
    df["district_label"] = df["postal_sector"].map(sector_to_label)
    return df


@st.cache_data
def assign_h3_hex(df: pd.DataFrame, resolution: int) -> pd.DataFrame:
    """Add an H3 cell id per point at the given resolution."""
    out = df.copy()
    out["h3_cell"] = [
        h3.latlng_to_cell(lat, lon, resolution)
        for lat, lon in zip(out["lat"], out["lon"])
    ]
    return out


def hex_aggregate(df: pd.DataFrame, resolution: int) -> pd.DataFrame:
    """Mean/count of dining options per H3 hex, with hex boundary for pydeck."""
    hexed = assign_h3_hex(df, resolution)
    agg = (
        hexed.groupby("h3_cell")[COUNT_COL]
        .agg(mean_options="mean", num_addresses="count")
        .reset_index()
    )
    return agg


def district_aggregate(df: pd.DataFrame) -> pd.DataFrame:
    """Mean/median dining options per postal district, sorted ascending by mean."""
    agg = (
        df.dropna(subset=["district_number"])
        .groupby(["district_number", "district_label"])[COUNT_COL]
        .agg(mean_options="mean", median_options="median", num_addresses="count")
        .reset_index()
        .sort_values("mean_options")
    )
    return agg
