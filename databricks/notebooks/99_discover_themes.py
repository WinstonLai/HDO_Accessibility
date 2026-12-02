# Databricks notebook source
# MAGIC %md
# MAGIC # 99 — Discover OneMap themes (optional utility)
# MAGIC Dumps OneMap's theme catalog to `raw/themes_catalog.csv` and keyword-matches it. Run after any OneMap catalog change, then
# MAGIC update `DINING_THEME_QUERYNAME` / `RESIDENTIAL_THEME_QUERYNAME` in `_common.py`. Ported from `src/discover_themes.py`.

# COMMAND ----------

# MAGIC %pip install -q tenacity==9.1.2

# COMMAND ----------

# MAGIC %run ./_common

# COMMAND ----------

KEYWORDS = ["health", "dining", "eatery", "eateries", "hawker", "hdb", "residential", "condo", "housing", "private"]

ensure_dirs()
payload = OneMapClient().get("/api/public/themesvc/getAllThemesInfo", params={"moreInfo": "Y"})
themes = payload.get("Theme_Names") or payload.get("themeNames") or payload
if isinstance(themes, dict):
    for value in themes.values():
        if isinstance(value, list):
            themes = value
            break
df = pd.DataFrame(themes)
write_csv_to_volume(df, THEMES_CATALOG_PATH)
print(f"Wrote {len(df)} themes to {THEMES_CATALOG_PATH}")

# COMMAND ----------

text_cols = [c for c in df.columns if df[c].dtype == object]
mask = pd.Series(False, index=df.index)
for col in text_cols:
    lower = df[col].astype(str).str.lower()
    for kw in KEYWORDS:
        mask |= lower.str.contains(kw, na=False)
display(df[mask])
