# Awards Scraper

A Python scraper for EU procurement contract award notices from [TED Europa](https://ted.europa.eu/) and other national procurement portals. Extracts contract award notices from XML-formatted data, covering **January 2011 to present**.

## Quick Start

```bash
# Install dependencies
uv sync

# Start PostgreSQL database
docker compose up -d

# Download and import a year (skips already processed packages)
uv run awards sync --start-year 2024 --end-year 2024
```

`sync` accepts `--start-year` and `--end-year`; with no year arguments it processes the current UTC year. `download` and `import` remain available as separate steps.

### Configuration

Environment variables (set in `.env`):

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql://awards:awards@localhost:5432/awards` | PostgreSQL connection string |
| `TED_DATA_DIR` | `./data` | Directory for downloaded packages |
| `LOG_LEVEL` | `INFO` | Logging level |

## Deploying on Dokploy

The root `Dockerfile` builds from `uv.lock` and runs a single private worker (`CMD ["sleep", "infinity"]`). It exposes no ports and needs no domain; Dokploy runs jobs inside the live container.

1. Create an **Application** in Dokploy from this repository using the **Dockerfile** build type ([applications](https://docs.dokploy.com/docs/core/applications), [build types](https://docs.dokploy.com/docs/core/applications/build-type)).
2. Set `DATABASE_URL` to the existing PostgreSQL instance's internal host and set `TED_DATA_DIR=/data` (optionally `LOG_LEVEL`). Do not add a database service. Mount a named volume at `/data` under **Advanced → Volumes** ([volumes](https://docs.dokploy.com/docs/core/applications/advanced)).
3. Keep one replica and configure no ports or domains.
4. Add an **Application Job** under **Schedule Jobs** ([docs](https://docs.dokploy.com/docs/core/schedule-jobs)), for example daily at `0 4 * * *`, with command:

   ```bash
   awards sync
   ```

   This sequentially downloads and imports missing packages for the current UTC year. Run the same command manually in Dokploy for the first run.

**Verify before scheduling:** the app creates missing tables but does not migrate an existing schema. Take and restore-test a database backup first, and validate the deployment against staging before pointing it at production.

**Backfill and reprocess:** run these as manual Dokploy Application Jobs or container commands:

```bash
awards sync --start-year 2024 --end-year 2024
awards import --reprocess --start-year 2024 --end-year 2024
```

Both accept `--portal` (for example `--portal ted`). A PostgreSQL advisory lock rejects overlapping scheduled and manual scraper commands against the same database.

Each package gets a `processed_packages` marker in the same transaction as its notices. `awards sync` skips marked packages and retries unmarked ones. If an older database has notices but no package markers, the first run may revisit those packages to populate the table; existing `doc_id`s are still skipped. `import --reprocess` reparses cached packages in the selected years, but does not overwrite existing notices.

## Database

PostgreSQL 18 via Docker Compose, managed with SQLAlchemy ORM.

### Schema

- `documents` — Award notice metadata
- `contracting_bodies` — Buyer organizations (deduplicated lookup table)
- `contracts` — Procurement contracts
- `cpv_codes` / `contract_cpv_codes` — CPV classification codes and junction table
- `awards` — Award decisions, values, and tender counts
- `contractors` — Winning companies (deduplicated lookup table)
- `award_contractors` — Award-contractor junction table

### Dump & Restore

```bash
make dump
make restore FILE=dumps/awards_20260211_120000.dump
```

## Data Methodology

- **Entity deduplication**: Contractors and contracting bodies use shared lookup tables with exact-match deduplication (all fields must match). No fuzzy matching — further entity resolution belongs in a separate analysis layer.
- **Monetary values**: Parsed as-is with no size caps. TED contains nonsensical placeholder values (e.g. strings of 9s) — outlier filtering is left to the analysis stage.
- **Language**: All documents processed regardless of language. Names and titles stored in the original submission language.

## Architecture

- **Portals** — Data source modules (`portals/ted/` for TED Europa):
  - Format auto-detection via `try_parse_award()` (reads first 3KB)
  - `ted_v2` — TED 2.0 R2.0.7/R2.0.8/R2.0.9 (2011–2024)
  - `eforms_ubl` — eForms UBL ContractAwardNotice (2025+)
- **Package numbering** — TED uses sequential Official Journal (OJ S) issue numbers, not calendar dates. Format: `{year}{issue:05d}` (e.g. `202400001`). A typical year has ~250 issues. The scraper stops after 10 consecutive 404s.
- **Idempotent imports** — Re-importing a document is a no-op (skipped if `doc_id` exists).
