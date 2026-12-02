# Databricks notebook source
# MAGIC %md
# MAGIC # 04 — Validate and publish
# MAGIC Replaces the git pre-commit hook (`scripts/validate_postal_codes.py`):
# MAGIC * asserts every `postal_code` in `accessibility_by_postal_code` is a well-formed 6-digit string
# MAGIC * adds a Delta `CHECK` constraint so a bad write can never land in the table again
# MAGIC * exports `processed/accessibility_by_postal_code.csv` to the Volume (the deliverable that the local Streamlit dashboard reads)
# MAGIC * optionally compares against a reference CSV (e.g. the git-tracked `data/processed/accessibility_by_postal_code.csv` uploaded to the Volume)

# COMMAND ----------

# MAGIC %pip install -q tenacity==9.1.2

# COMMAND ----------

# MAGIC %run ./_common

# COMMAND ----------

dbutils.widgets.text("reference_csv", "", "Optional reference CSV path to diff against (Volume path)")
REFERENCE_CSV = dbutils.widgets.get("reference_csv").strip()
ensure_dirs()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Validate

# COMMAND ----------

df = read_delta_table(ACCESSIBILITY_TABLE)
bad = df[~df["postal_code"].astype(str).str.fullmatch(r"\d{6}")]
dupes = df["postal_code"].duplicated().sum()
nulls = df[["lat", "lon", "num_dining_options_within_1km_walk"]].isna().sum().sum()

print(f"{len(df)} rows | malformed postal codes: {len(bad)} | duplicate postal codes: {dupes} | null lat/lon/count cells: {nulls}")
assert len(bad) == 0, f"Malformed postal codes (first 10): {bad['postal_code'].head(10).tolist()}"
assert dupes == 0, "Duplicate postal codes in output"
assert nulls == 0, "Null lat/lon/count values in output"

# COMMAND ----------

# MAGIC %md
# MAGIC ## Delta CHECK constraint (idempotent)

# COMMAND ----------

props = {r["key"]: r["value"] for r in spark.sql(f"SHOW TBLPROPERTIES {ACCESSIBILITY_TABLE}").collect()}
if "delta.constraints.postal_code_6digit" in props:
    print("CHECK constraint postal_code_6digit already present.")
else:
    spark.sql(f"ALTER TABLE {ACCESSIBILITY_TABLE} ADD CONSTRAINT postal_code_6digit CHECK (postal_code RLIKE '^[0-9]{{6}}$')")
    print("Added CHECK constraint postal_code_6digit.")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Export CSV to the Volume

# COMMAND ----------

write_csv_to_volume(df.sort_values("postal_code").reset_index(drop=True), ACCESSIBILITY_CSV_PATH)
print(f"Exported {len(df)} rows to {ACCESSIBILITY_CSV_PATH}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Optional: compare with a reference CSV

# COMMAND ----------

if REFERENCE_CSV:
    ref = read_csv_str_postal(REFERENCE_CSV)
    col = "num_dining_options_within_1km_walk"
    merged = df.merge(ref[["postal_code", col]], on="postal_code", how="outer", suffixes=("", "_ref"), indicator=True)
    only_here = (merged["_merge"] == "left_only").sum()
    only_ref = (merged["_merge"] == "right_only").sum()
    both = merged[merged["_merge"] == "both"]
    mismatch = both[both[col] != both[f"{col}_ref"]]
    print(f"rows here={len(df)} ref={len(ref)} | only here={only_here} only ref={only_ref} | count mismatches={len(mismatch)}")
    if len(mismatch):
        display(mismatch[["postal_code", col, f"{col}_ref"]].head(50))
    assert only_here == only_ref == len(mismatch) == 0, "Output differs from reference - inspect the diff above"
    print("MATCH: output is identical to the reference on postal codes and counts.")
else:
    print("No reference_csv given - skipping comparison.")
