# Databricks notebook source
# MAGIC %md
# MAGIC # 01 — Healthier dining options
# MAGIC Pulls the HPB Healthier Dining theme from OneMap (`retrieveTheme`) into the UC table `dining_options`
# MAGIC and `raw/healthier_dining_options.csv`. Ported from `src/fetch_dining.py`.
# MAGIC
# MAGIC * `fetch_mode=api` — call OneMap (needs egress + credentials)
# MAGIC * `fetch_mode=volume` — skip the API; load the already-uploaded `raw/healthier_dining_options.csv` into the table

# COMMAND ----------

# MAGIC %pip install -q tenacity==9.1.2

# COMMAND ----------

# MAGIC %run ./_common

# COMMAND ----------

dbutils.widgets.dropdown("fetch_mode", "api", ["api", "volume"], "Fetch mode")
FETCH_MODE = dbutils.widgets.get("fetch_mode")
ensure_dirs()

# COMMAND ----------

if FETCH_MODE == "api":
    dining = fetch_theme_points(OneMapClient(), DINING_THEME_QUERYNAME)
    write_csv_to_volume(dining, DINING_CSV_PATH)
else:
    assert DINING_CSV_PATH.exists(), f"fetch_mode=volume but {DINING_CSV_PATH} is missing - upload data/raw/healthier_dining_options.csv"
    dining = read_csv_str_postal(DINING_CSV_PATH)

# COMMAND ----------

from pyspark.sql.types import DoubleType, StringType, StructField, StructType

DINING_SCHEMA = StructType([
    StructField("name", StringType()),
    StructField("postal_code", StringType()),
    StructField("address", StringType()),
    StructField("lat", DoubleType()),
    StructField("lon", DoubleType()),
    StructField("description", StringType()),
])

dining = dining[["name", "postal_code", "address", "lat", "lon", "description"]]
dining["postal_code"] = dining["postal_code"].astype("string")
write_delta_table(dining, DINING_TABLE, DINING_SCHEMA)
print(f"Wrote {len(dining)} healthier dining options to {DINING_TABLE} (mode={FETCH_MODE})")
display(spark.table(DINING_TABLE).limit(10))
