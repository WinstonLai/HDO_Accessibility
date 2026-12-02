# Databricks setup log

How the HDO Accessibility pipeline runs on Databricks, what must be configured, and what to repeat by hand on the **enterprise** workspace after the **Free Edition** pilot.

Status legend: ✅ done/verified · ⬜ not yet done · ⚠️ needs checking on your workspace.

## 1. What was migrated

| Local | Databricks |
|---|---|
| `main.py` CLI (`dining`, `residential`, `accessibility`) | Notebooks `01_fetch_dining`, `02_fetch_residential`, `03_compute_accessibility` (widgets replace argparse flags) |
| `discover` | `99_discover_themes` |
| pre-commit hook + `scripts/validate_postal_codes.py` | `04_validate_and_publish` (assertions + Delta `CHECK` constraint) |
| `config.py`, `src/onemap_client.py`, `src/geo_utils.py` | `_common` (included with `%run ./_common`) |
| `.env` credentials | Databricks secret scope `hdo` (`onemap_email`, `onemap_password`) |
| `.token_cache.json` | in-memory token (lock-guarded, ~3 day TTL) |
| `data/raw/*.csv` and caches | UC Volume `<catalog>.<schema>.<volume>`: `raw/`, `cache/`, `processed/` |
| `data/processed/accessibility_by_postal_code.csv` | UC Delta table `accessibility_by_postal_code` (+ CSV export in the Volume) |
| `dashboard/` (Streamlit Community Cloud) | `databricks/app/` Databricks App reading the UC table through a SQL warehouse |
| manual runs | `databricks/databricks.yml` + `resources/` bundle: serverless job `01 → 04` and the app |

The local pipeline (`main.py`, `src/`, `dashboard/`) is unchanged and still works. The notebooks duplicate its logic, so a change to the algorithm must be made in both places.

Layout: `databricks/notebooks/*.py` (Databricks source format), `databricks/app/`, `databricks/databricks.yml`, `databricks/resources/`. Code reaches the workspace through a **Git folder** (and job `git_source`), never through a bundle upload.

## 2. Pipeline behaviours you must keep

* **Rate limit:** OneMap allows ~250 requests/min. Routing runs on the **driver** with threads sharing one throttle. Do not distribute it over Spark executors, because every executor would run at the limit independently.
* **Resumability:** routing and geocoding results are cached in the Volume (`cache/walk_route_cache.csv`, `cache/hdb_geocode_cache.csv`). Failed calls are left uncached so a re-run retries them.
* **Incomplete runs never publish:** if routing calls are unresolved (`max_runtime_minutes` hit, `cache_only=true` with missing pairs, or failures), notebook 03 raises and leaves the output table untouched. `allow_partial=true` overrides this and undercounts.
* **`postal_code` is always a string:** every `read_csv` sets `dtype={"postal_code": str}` and Spark writes use an explicit `StringType` schema. Do not infer schemas.
* **`limit > 0` writes to `accessibility_by_postal_code_sample`,** never the real table.
* **Prefilter radius must equal the 1000 m threshold** (`_common.py`).

## 3. Free Edition pilot: steps

Free Edition constraints that shaped the design: serverless compute only (no clusters, no init scripts), outbound internet restricted to an undocumented allowlist, daily compute quota, limited apps and warehouses. ⚠️ Confirm each against the current docs: https://docs.databricks.com/aws/en/getting-started/free-edition-limitations

1. ✅ **CLI.** Install the Databricks CLI (need >= 0.270): `brew tap databricks/tap && brew trust databricks/tap && brew install databricks` (recent Homebrew refuses untrusted taps, so the `brew trust` step is required). Then log in: `databricks auth login --host <free-edition-url> --profile free`.
2. ✅ **Code into the workspace: a Git folder, not a bundle upload.** Code is managed through Git; the bundle only deploys the job, app and variables.
   ```bash
   databricks repos create https://github.com/WinstonLai/HDO_Accessibility gitHub \
     --path /Workspace/Users/<you>/HDO_Accessibility --profile free      # or: Workspace > Create > Git folder
   ```
   The repo is public, so cloning needs no credentials (pushing from the workspace needs a GitHub token). Pull new commits with the Git folder's *Pull* button or `databricks repos update <id> --branch main`. The first pilot iteration used `bundle deploy` to upload notebooks into `/Workspace/Users/<you>/.bundle/.../files`; that copy is a one-way upload that never syncs with GitHub, which is why it was replaced. The bundle now sets `sync.exclude` for `notebooks/**` and `app/**`, so nothing but definitions is uploaded.
3. ✅ **Secrets** (the secrets API works on Free Edition; the pilot piped values from `.env` via stdin so they never appear in shell history):
   ```bash
   databricks secrets create-scope hdo --profile free
   databricks secrets put-secret hdo onemap_email    --string-value '<email>'    --profile free
   databricks secrets put-secret hdo onemap_password --string-value '<password>' --profile free
   ```
   If secrets are unavailable, set `ONEMAP_EMAIL` / `ONEMAP_PASSWORD` environment variables in the notebook for a throwaway pilot only. Never commit them, and rotate the OneMap password afterwards.
4. ✅ **Run `00_setup_and_connectivity`.** It creates the schema, volume and folders, checks secrets, probes egress, and returns the recommended `fetch_mode` / `cache_only`. Record the probe table in section 4. (The pilot created the schema and volume with the CLI first, since the caches had to be uploaded before the run.)
5. ✅ **Upload the warm caches and raw files** to the Volume (catalog UI → Volume → *Upload*, or `databricks fs cp`). Local `data/raw/` is gitignored, so it must be uploaded:

   | Local file | Volume path |
   |---|---|
   | `data/raw/healthier_dining_options.csv` | `raw/` |
   | `data/raw/residential_locations.csv` | `raw/` |
   | `data/raw/hdb_geocode_cache.csv` | `cache/` |
   | `data/raw/walk_route_cache.csv` (17 MB, 213k rows) | `cache/` |
   | `data/processed/accessibility_by_postal_code.csv` | `processed/reference.csv` (for the regression check) |

   ```bash
   databricks fs cp data/raw/walk_route_cache.csv dbfs:/Volumes/<catalog>/<schema>/<volume>/cache/walk_route_cache.csv --profile free
   ```
6. ✅ **Smoke test:** run 01 → 02 → 03 with `limit=50` (and `fetch_mode=volume` / `cache_only=true` if egress is blocked). Check `accessibility_by_postal_code_sample`.
7. ✅ **Full run:** same notebooks with `limit=0`, then `04_validate_and_publish` with `reference_csv=/Volumes/<catalog>/<schema>/<volume>/processed/reference.csv`. With the warm cache this must reproduce the tracked CSV exactly (10,786 rows, identical counts). **Gotcha:** data.gov.sg has since grown to 10,807 residential postal codes, so a live `fetch_mode=api` run no longer matches the reference (+21 rows). For the regression check, first run 02 with `fetch_mode=volume` (loads your uploaded 10,786-row CSV), then 03 with `cache_only=true`, then 04 with `reference_csv`. A live `fetch_mode=api` 02 run overwrites `raw/residential_locations.csv` in the Volume. Pilot result: exact match on the 10,786-row regression; the live run produced 10,807 rows (608 with zero options).
8. ✅/⬜ **Job and app:** `cd databricks && databricks bundle deploy -t dev --profile free --var="warehouse_id=<id>"` creates the job (tasks run from GitHub via `git_source`, branch `git_branch`, default `main`) and the app (source: `<git_folder>/databricks/app`, default `/Workspace/Users/<you>/HDO_Accessibility`). Run the job with `databricks bundle run hdo_pipeline -t dev ...` (pilot: all four tasks from Git source succeeded in about 5 minutes with the warm caches). `databricks bundle run hdo_dashboard -t dev ...` starts/redeploys the app (the deploy only creates it). Then grant the app's service principal access (section 5, step 9; done in the pilot). The app is RUNNING. ⬜ First browser load needs a one-time OAuth *Authorize* click by the user, and the tab rendering is not yet visually verified.

## 4. Pilot results (fill in while testing)

| Check | Result | Notes |
|---|---|---|
| OneMap auth + API reachable from serverless | ✅ | `onemap_reachable: true`; live geocoding and routing calls worked. Free Edition's allowlist did not block it |
| data.gov.sg poll-download + presigned CSV host reachable | ✅ | `datagov_reachable: true`; 02 in `api` mode ran. The presigned host name was not recorded: read it from the 00 run output |
| PyPI reachable (`%pip install tenacity`) | ✅ | the 00 probe and the `%pip` cells succeeded |
| `dbutils.secrets` available | ✅ | the scope and keys were created via CLI and read by the notebooks |
| Preinstalled packages (serverless) | ⚠️ | `tenacity` is preinstalled; **`tqdm` is not**. `_common` now degrades gracefully without it |
| Volume write + rename (`os.replace`) works | ⬜ | not isolated: `write_csv_to_volume` ran without error, but which path (rename or direct-copy fallback) it took is unknown |
| `limit=50` sample run | ✅ | succeeded and wrote `accessibility_by_postal_code_sample`; the exact run time was not recorded |
| Full cache-only run matches tracked CSV | ✅ | 04's assertion passed: identical postal codes and counts (10,786 rows) |
| Live full run | ✅ | 10,807 rows, 608 with zero options; 04 validation and `CHECK` constraint passed |
| Notebook runtime / quota issues | ✅ | none hit across the pilot runs (all runs succeeded, no quota errors) |
| Databricks Apps available on Free Edition | ✅ | app created and RUNNING; the service principal needs the 3 UC grants in 5.9 |
| SQL warehouse | ✅ | `Serverless Starter Warehouse` (id `25fe4bae2fe13704`) exists; the app uses it |
| Databricks Apps available on Free Edition | ⬜ | |
| Preinstalled `scikit-learn` / `tenacity` versions | ⬜ | pin if needed |

## 5. Enterprise workspace checklist (manual configuration)

Do these in order. Replace `<catalog>`, `<schema>`, `<volume>` with the enterprise names and pass them as job/widget parameters or bundle variables. No code change is needed.

1. **Unity Catalog:** a catalog you can create schemas in (the notebooks do not create catalogs). Create schema `<schema>` and volume `<volume>` (notebook 00 does this if you have `CREATE SCHEMA` / `CREATE VOLUME`). Decide MANAGED vs EXTERNAL volume per your storage policy.
2. **Privileges for the pipeline identity** (user or service principal that runs the job): `USE CATALOG`, `USE SCHEMA`, `CREATE TABLE`, `CREATE VOLUME` (first run), `READ VOLUME` + `WRITE VOLUME` on the volume, and `MODIFY`/`SELECT` on the tables.
3. **Network egress (the usual blocker).** Allow serverless compute / the workspace network policy to reach:
   * `www.onemap.gov.sg` (HTTPS 443): auth, search, themes, routing
   * `api-open.data.gov.sg` (HTTPS 443): dataset poll-download
   * the presigned download host returned by data.gov.sg (an S3 domain; read it from the 00 probe)
   * `pypi.org` and `files.pythonhosted.org` for `%pip install tenacity` (or mirror the package internally)

   If egress cannot be opened, run the fetch stages elsewhere, upload raw files and caches to the Volume, and run with `fetch_mode=volume` and `cache_only=true`.
4. **OneMap credentials:** create secret scope `<secret_scope>` with `onemap_email` and `onemap_password` (use a service/team OneMap account, not a personal one). Grant the pipeline identity `READ` on the scope. Prefer Key Vault / Secrets Manager–backed scopes if policy requires.
5. **Compute:** serverless notebook/job compute is assumed (no cluster config exists in the job). If serverless is not available, add a `job_clusters` entry with a current LTS runtime and `scikit-learn` available. One small driver is enough; routing is rate-limited, not CPU-bound. Check any compute policy that blocks `%pip`.
6. **Code deployment (everything via Git):**
   * Create a Git folder on the repo (a shared path such as `/Workspace/Shared/HDO_Accessibility`, owned by a service principal if policy requires; private repos need a Git credential for that identity) and set the bundle variable `git_folder` to it.
   * Pin what runs: set `git_branch` to a release branch, or switch `git_source` in `resources/hdo_pipeline.job.yml` to `git_tag`, so a merge to `main` does not change production silently.
   * Deploy job/app definitions with `databricks bundle deploy -t prod` from `databricks/` (set `catalog`, `warehouse_id`, `app_name`, `git_folder` in `targets.prod`). Redeploy the app after pulling the Git folder: `databricks bundle run hdo_dashboard -t prod`.
   * Recommended: automate with CI on merge to `main`: `databricks repos update <git-folder-id> --branch main`, then `databricks bundle deploy -t prod`, then `databricks bundle run hdo_dashboard -t prod`, authenticating as a service principal (OAuth M2M).
7. **Seed the caches** (section 3, step 5). Without a warm `walk_route_cache.csv`, the first full run makes about 10^5 routing calls at ~4/s (several hours) and a cold geocode takes ~45 min. The job has `timeout_seconds: 43200` and 3 retries per long task, each resuming from the cache.
8. **Job:** `hdo-accessibility-pipeline` (tasks 01 → 04, `performance_target: STANDARD`, serverless). Set owner / run-as service principal, failure notifications, and optionally the commented monthly schedule (source data changes slowly). Pass `fetch_mode` and `cache_only` per section 3.
9. **App:** needs a SQL warehouse (serverless is fine) and the table `HDO_TABLE` in `app/app.yaml`. Add the `sql-warehouse` app resource with `CAN USE` (the bundle does this), then grant the app's service principal:
   ```sql
   GRANT USE CATALOG ON CATALOG <catalog> TO `<app service principal>`;
   GRANT USE SCHEMA  ON SCHEMA  <catalog>.<schema> TO `<app service principal>`;
   GRANT SELECT      ON TABLE   <catalog>.<schema>.accessibility_by_postal_code TO `<app service principal>`;
   ```
   Users need `CAN USE` on the app. App names are workspace-global, max 30 characters, lowercase letters, digits and hyphens.
10. **Data quality:** run notebook 04 after every publish. The Delta `CHECK` constraint `postal_code_6digit` is added automatically.
11. **Verification on the new workspace:** `limit=50` smoke run, full run, 04 with `reference_csv` pointing at the tracked CSV. Confirm app tabs render.
12. **Retire / keep local:** the Streamlit Community Cloud app can stay as a public view fed from the exported CSV, or be retired.

## 6. Free Edition vs enterprise: what differs

| Area | Free Edition pilot | Enterprise |
|---|---|---|
| Compute | serverless only, daily quota | serverless or classic, policies apply |
| Outbound internet | undocumented allowlist | your network policy / firewall: allowlist the hosts in 5.3 |
| Catalog | default `workspace` | your governed catalog and grants |
| Secrets | may be limited, env-var fallback for pilot | secret scope (optionally Key Vault–backed) |
| Apps / warehouses | small limits (⚠️ verify) | per workspace admin settings |
| Job schedule / alerts | optional | schedule, run-as SP, notifications |
| Cache seeding | upload from laptop | upload once, or copy from the pilot Volume |

## 7. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| 00 shows OneMap unreachable | egress blocked: use `fetch_mode=volume`, `cache_only=true` and upload caches |
| `INCOMPLETE: ... routing calls unresolved` in 03 | time budget hit, cache-only gap or API failures: re-run (resumes), or fix egress |
| 100% routing cache misses | `postal_code` loaded as float (`190001.0`): never drop `dtype={"postal_code": str}` |
| `OneMap credentials not found` | secret scope/keys missing or the identity lacks `READ` on the scope |
| `[DELTA_VIOLATE_CONSTRAINT...]` on 03 | malformed postal code in the output: inspect the residential table |
| 429s from OneMap | more than one pipeline run at once, or a lowered `MIN_REQUEST_INTERVAL_SECONDS` in `_common.py` |
| App shows no data / permission error | missing `sql-warehouse` resource or UC grants for the app service principal (5.9) |
