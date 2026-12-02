# Databricks notebook source
# MAGIC %md
# MAGIC # 00 — Setup & connectivity probe
# MAGIC
# MAGIC Run this **first** on every new workspace. It:
# MAGIC 1. creates the schema, volume and volume sub-folders (idempotent)
# MAGIC 2. checks the OneMap secrets exist
# MAGIC 3. probes outbound internet to every host the pipeline needs, and recommends `fetch_mode` for notebooks 01/02
# MAGIC
# MAGIC Free Edition restricts outbound internet to an undocumented allowlist, so `onemap.gov.sg` / `api-open.data.gov.sg` may fail here.
# MAGIC If they do, run the fetch stages locally (`python main.py dining` / `residential`), upload `data/raw/*.csv` to the Volume
# MAGIC (`raw/` and `cache/` folders), and use `fetch_mode=volume` — see `docs/DATABRICKS_SETUP.md`.

# COMMAND ----------

# MAGIC %run ./_common

# COMMAND ----------

# MAGIC %md
# MAGIC ## 1. Schema, volume, folders

# COMMAND ----------

catalogs = {r[0] for r in spark.sql("SHOW CATALOGS").collect()}
assert CATALOG in catalogs, f"Catalog '{CATALOG}' not found. Available: {sorted(catalogs)}. Set the `catalog` widget."

spark.sql(f"CREATE SCHEMA IF NOT EXISTS `{CATALOG}`.`{SCHEMA}`")
spark.sql(f"CREATE VOLUME IF NOT EXISTS `{CATALOG}`.`{SCHEMA}`.`{VOLUME}`")
ensure_dirs()
print(f"OK  schema {CATALOG}.{SCHEMA}  volume {VOLUME_ROOT}")
for d in (RAW_DIR, CACHE_DIR, PROCESSED_DIR):
    print(f"  {d}: {sorted(p.name for p in d.iterdir())}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2. Secrets

# COMMAND ----------

secret_status = {}
for key in ("onemap_email", "onemap_password"):
    try:
        dbutils.secrets.get(SECRET_SCOPE, key)
        secret_status[key] = "found in secret scope"
    except Exception as exc:  # noqa: BLE001
        secret_status[key] = "env var" if os.environ.get({"onemap_email": "ONEMAP_EMAIL", "onemap_password": "ONEMAP_PASSWORD"}[key]) else f"MISSING ({type(exc).__name__})"
print(secret_status)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 3. Egress probe

# COMMAND ----------

def probe(name: str, method: str, url: str, **kwargs) -> dict:
    t0 = time.monotonic()
    try:
        resp = requests.request(method, url, timeout=15, **kwargs)
        status, detail = resp.status_code, resp.reason
        reachable = True  # any HTTP response means the host is reachable (even 401/403 from OneMap)
    except Exception as exc:  # noqa: BLE001
        status, detail, reachable = None, f"{type(exc).__name__}: {str(exc)[:120]}", False
    return {"probe": name, "url": url, "reachable": reachable, "status": status,
            "detail": detail, "seconds": round(time.monotonic() - t0, 2)}


results = [
    probe("OneMap auth host", "POST", TOKEN_URL, json={"email": "probe@example.com", "password": "probe"}),
    probe("OneMap API host", "GET", f"{BASE_URL}/api/common/elastic/search", params={"searchVal": "1 Raffles Place", "returnGeom": "Y", "getAddrDetails": "Y"}),
    probe("data.gov.sg poll-download", "GET", POLL_DOWNLOAD_URL),
]

# The data.gov.sg CSV is served from a presigned URL on a different host: probe that host too.
try:
    csv_url = requests.get(POLL_DOWNLOAD_URL, timeout=15).json()["data"]["url"]
    results.append(probe("data.gov.sg presigned CSV host", "HEAD", csv_url))
    print("Presigned CSV host:", requests.utils.urlparse(csv_url).netloc)
except Exception as exc:  # noqa: BLE001
    results.append({"probe": "data.gov.sg presigned CSV host", "url": "(needs poll-download)", "reachable": False,
                    "status": None, "detail": f"{type(exc).__name__}", "seconds": None})

results.append(probe("PyPI", "GET", "https://pypi.org/simple/tenacity/"))

probe_df = pd.DataFrame(results)
display(probe_df)

# COMMAND ----------

onemap_ok = bool(probe_df.loc[probe_df.probe.isin(["OneMap auth host", "OneMap API host"]), "reachable"].all())
datagov_ok = bool(probe_df.loc[probe_df.probe.str.startswith("data.gov.sg"), "reachable"].all())

recommendation = {
    "onemap_reachable": onemap_ok,
    "datagov_reachable": datagov_ok,
    "fetch_mode_01_dining": "api" if onemap_ok else "volume",
    "fetch_mode_02_residential": "api" if (onemap_ok and datagov_ok) else "volume",
    "03_cache_only": (not onemap_ok),
}
print(json.dumps(recommendation, indent=2))
print("\nCopy this table into docs/DATABRICKS_SETUP.md (Pilot results).")

dbutils.notebook.exit(json.dumps(recommendation))
