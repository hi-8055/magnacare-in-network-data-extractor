# MagnaCare PPO In-Network Data Extractor

Streaming extractor for the CMS Transparency-in-Coverage (TiC) file
`data/raw/MagnaCarePPO_In-Network.json` (~451 MB). The JSON is never loaded
fully into memory; all passes use `ijson` with `use_float=True`.

## Project layout

```
data/raw/MagnaCarePPO_In-Network.json   # input (not committed)
data/processed/magnacare.db             # standardized SQLite DB (not committed)
output/magnacare_raw.xlsx               # raw Excel workbook (not committed)
output/magnacare_scrubbed.xlsx          # scrubbed Excel workbook (not committed)
scripts/download.py                     # download raw MRF JSON (zip/gz/json)
scripts/json_to_excel.py                # raw streaming export to Excel
scripts/scrub_to_excel.py               # scrubbed streaming export to Excel
scripts/load_standard.py                # clean + load SQLite
app.py                                  # Streamlit browser (read-only DB)
Makefile                                # cross-platform GNU make targets
requirements.txt
```

## Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

With GNU make available, `make install` runs the same pip install. On Windows,
activate `.venv` first (or pass `PYTHON=.venv/Scripts/python.exe` to make).
GNU make can be installed with e.g. `choco install make`, Scoop, or MSYS2.

## Make targets

Run `make` (or `make help`) to print the target list. All targets are
`.PHONY`. Override the interpreter with `PYTHON=...`; default is `python`.

| Target | Command run |
|---|---|
| `make help` | Show targets (default) |
| `make install` | `$(PYTHON) -m pip install -r requirements.txt` |
| `make download` | `$(PYTHON) scripts/download.py` |
| `make extract` | `$(PYTHON) scripts/json_to_excel.py` |
| `make scrub` | `$(PYTHON) scripts/scrub_to_excel.py` |
| `make pipeline` | `$(PYTHON) scripts/load_standard.py` |
| `make app` | `$(PYTHON) -m streamlit run app.py` |
| `make all` | `download`, then `extract`, then `pipeline` |

```powershell
make install
make download
make extract
make scrub
make pipeline
make app
make all

# Windows with a venv that is not activated:
make PYTHON=".venv/Scripts/python.exe" all
```

### Direct Python commands (without make)

```powershell
python -m pip install -r requirements.txt
python scripts/download.py
python scripts/json_to_excel.py
python scripts/scrub_to_excel.py
python scripts/load_standard.py
python -m streamlit run app.py

# Windows venv without activation:
.venv\Scripts\python.exe scripts\download.py
.venv\Scripts\python.exe scripts\json_to_excel.py
.venv\Scripts\python.exe scripts\scrub_to_excel.py
.venv\Scripts\python.exe scripts\load_standard.py
.venv\Scripts\python.exe -m streamlit run app.py
```

## Run

### 1. Download the raw file (`scripts/download.py`)

Saves the uncompressed JSON to `data/raw/MagnaCarePPO_In-Network.json`.
Chunks are streamed to a `.part` file and renamed only after the complete
download/extraction succeeds. `.zip` and `.gz` sources are decompressed by
streaming as well. If the output file already exists it is skipped unless
`--force` is passed. HTTP errors and HTML responses fail with a clear error.

**How to get the URL:** open the official MagnaCare Transparency page:

```
https://clm.magnacare.com/transparency
```

Click **MagnaCare In Network File**. The portal actually serves a ZIP named
`MagnaCarePPO_In-Network.zip` through a short-lived signed blob URL; do not
hard-code that signed URL because it expires. The stable public portal page
above is the default for `scripts/download.py` and is confirmed for this
project. When given the portal URL, the script reads the portal's
`/Transparency/magnacare/quick-links` endpoint, finds the MagnaCare PPO
In-Network entry, requests a fresh signed download URL from the portal's
`/Transparency/magnacare/download-file` endpoint, then streams the download.

URL precedence: `--url`, then the `MRF_URL` environment variable, then the
default stable portal URL. A direct `.json`, `.json.gz`, or `.zip` URL from
the portal also works with `--url` or `MRF_URL`.

```powershell
# download using the default stable portal URL -> data/raw/MagnaCarePPO_In-Network.json
python scripts/download.py

# explicit URL / MRF_URL
python scripts/download.py --url "https://clm.magnacare.com/transparency"
$env:MRF_URL = "https://clm.magnacare.com/transparency"
python scripts/download.py

# overwrite an existing file; or write to a temporary path
python scripts/download.py --force
python scripts/download.py --output "C:\Temp\magnacare_test.json"
```

`--url` can be the MagnaCare portal page or a direct `.json` / `.gz` / `.zip`
file URL. `--output` defaults to `data/raw/MagnaCarePPO_In-Network.json`.

### 2. Raw JSON -> Excel (`scripts/json_to_excel.py`)

No cleaning or renaming. Sheets: `Metadata`, `Rates_1..n`, `Providers`.

```powershell
# quick test on the first 5 billing items
python scripts/json_to_excel.py --limit 5

# full run -> output/magnacare_raw.xlsx
python scripts/json_to_excel.py
```

- One `Rates` row per `negotiated_prices` entry; lists such as
  `service_code`, `billing_code_modifier` and `provider_references` are joined
  with `|` in source order.
- `Providers` has one row per `provider_group_id` + TIN + NPI.
- `Rates_1..n` are split at a maximum of 1,000,000 data rows per sheet.
- Workbook options: `constant_memory=True`, `strings_to_formulas=False`.
  `negotiated_rate` is written as a numeric cell; codes, TINs and NPIs are
  written as text strings.

### 3. Scrubbed JSON -> Excel (`scripts/scrub_to_excel.py`)

Streams the raw JSON with `ijson` and writes
`output/magnacare_scrubbed.xlsx` using `xlsxwriter` with
`constant_memory=True`. The existing scripts, database and dashboard are not
modified.

```powershell
# quick test on the first 5 billing items
python scripts/scrub_to_excel.py --limit 5

# full run -> output/magnacare_scrubbed.xlsx
python scripts/scrub_to_excel.py
```

Sheets:

- `PR`: one row per unique `provider_group_id` + `npi` + `tinT` + `tin`
  combination.
- `NR_1..n`: one row per negotiated price **per referenced**
  `provider_group_id`, split at a maximum of 1,000,000 data rows per sheet.
  Repeated rows are kept, rows whose `provider_group_id` is missing from `PR`
  are kept, and `negR` is never changed.

If a `bCls`, `negA`, `negT` or `tinT` value is outside the supported lists
below, the script stops with an error naming the field/value and does not write
output. No value is guessed. Unlisted `bCT` values are kept exactly as in the
source (text) and reported as a warning with their item and NR row counts.

#### Scrubbed column mapping

`PR` columns:

| Excel column | Rule |
|---|---|
| `provider_group_id` | `provider_references[].provider_group_id` (text, trimmed) |
| `npi` | `provider_groups[].npi[]` (text, trimmed; one row per unique combination) |
| `tinT` | `provider_groups[].tin.type` code (number, see below) |
| `tin` | `provider_groups[].tin.value` (text, trimmed, hyphens removed) |

`NR_1..n` columns:

| Excel column | Source / rule |
|---|---|
| `provider_group_id` | `negotiated_rates[].provider_references[]` (text, trimmed, one row per referenced group) |
| `bC` | item `billing_code` (text) |
| `bCT` | item `billing_code_type` (text, unchanged) |
| `bCls` | `negotiated_prices[].billing_class` code (number) |
| `bCModifier` | `negotiated_prices[].billing_code_modifier[]` trimmed, sorted, joined with `\|` (text; empty cell when missing) |
| `svcCode` | `negotiated_prices[].service_code[]` trimmed, sorted, joined with `\|` (text; empty cell when missing) |
| `negT` | `negotiated_prices[].negotiated_type` code (number) |
| `negR` | `negotiated_prices[].negotiated_rate` (number, unchanged; empty cell when missing) |
| `negA` | item `negotiation_arrangement` code (number) |

Cleaning rules: text values are trimmed; TINs have hyphens removed and are
never padded; missing values are empty cells (never the text `"null"`).
`provider_group_id`, `bC`, `bCT`, `npi`, `tin`, `svcCode` and `bCModifier` are
written as text; `negR` and the `bCls`, `negT`, `negA` and `tinT` codes are
written as numbers. Any EIN whose cleaned TIN is not 9 digits or NPI that is
not 10 digits is counted in the report but the row is kept.

#### Code mappings

| Field | Allowed source values -> output code |
|---|---|
| `bCls` | `institutional` = 1, `professional` = 2 |
| `negA` | `ffs` = 1, `bundle` = 2, `capitation` = 3 |
| `negT` | `negotiated` = 1, `derived` = 2, `fee schedule` = 3, `percentage` = 4, `per diem` = 5 |
| `tinT` | `ein` = 1, `npi` = 2 (case-insensitive) |
| `bCT` | text unchanged; expected values: `CPT`, `HIPPS`, `MS-DRG`, `RC`, `LOCAL`, `ICD`, `HCPCS`, `CDT`, `APC`; unlisted values are kept as source text and reported as a warning |

Unlisted `bCls`, `negA`, `negT` or `tinT` values stop the run with an error.
Unlisted `bCT` values are kept and reported with item and NR row counts. The
script prints PR rows, NR rows, sheet counts, repeated NR rows (counted with a
temporary SQLite table), NR rows with no `PR` match, invalid EIN/NPI counts,
unlisted `bCT` warnings, output size and runtime.

#### Verified full scrub run

| Check | Result |
|---|---|
| `PR` rows | 202,433 |
| `NR` rows | 5,909,607 |
| `NR` sheets | `NR_1..NR_5` (1,000,000 each), `NR_6` (909,607) |
| Repeated `NR` rows (temporary SQLite table) | 0 |
| `NR` rows with no `PR` match | 301,983 |
| Invalid EINs (not 9 digits, rows kept) | 3 |
| Invalid NPIs (not 10 digits, rows kept) | 1 in `npi`, 0 in `tin` |
| Unlisted `bCT` values (rows kept as source text) | `CSTM-ALL` (1 item, 33 NR rows), `TOB` (2 items, 36 NR rows) |
| `magnacare_scrubbed.xlsx` size | 186,768,479 bytes (178.12 MB) |
| Full runtime | 895.7s |

### 4. Standardized SQLite load (`scripts/load_standard.py`)

Rebuilds `data/processed/magnacare.db` on every run. Providers are loaded
first, then rates. Rows are inserted in transactions of 50,000.

```powershell
# quick test on the first 5 billing items
python scripts/load_standard.py --limit 5

# full run -> data/processed/magnacare.db
python scripts/load_standard.py
```

Both scripts also accept `--json PATH`. `load_standard.py` accepts `--db PATH`.

The run prints the reconciliation:

```
read = inserted + duplicates + rejected
```

### 5. Streamlit viewer (`app.py`)

Reads only `data/processed/magnacare.db` in read-only mode (`mode=ro`).
The rates grid is ordered by `rate_id` and paginated with parameterized
`LIMIT/OFFSET`; page sizes are 50 / 100 / 500. Filters: billing code, code
type, setting, TIN, NPI. Provider details are queried only for the selected
rate and are paginated separately; all rates are never joined to all providers.

```powershell
streamlit run app.py
```

## Database schema and column mapping

### `providers`

One row per `provider_group_id` + TIN + NPI (`provider_groups[].npi[]`).

| DB column | Source / rule |
|---|---|
| `provider_group_id` | `provider_references[].provider_group_id` (text, trimmed) |
| `network_name` | `provider_references[].network_name[]` trimmed, sorted, joined with `\|` |
| `plan_type` | constant `"PPO"` |
| `provider_name` | `provider_groups[].tin.business_name` (trimmed; empty if missing) |
| `tin_type` | `provider_groups[].tin.type` |
| `tin` | `provider_groups[].tin.value` (text) |
| `npi` | `provider_groups[].npi[]` (text) |

### `rates`

One row per `negotiated_prices` entry. Rows with no `billing_code` or no
`negotiated_rate` are rejected (not inserted). Exact duplicates are dropped
using a SHA-256 hash of all cleaned fields.

| DB column | Source / rule |
|---|---|
| `rate_id` | sequential integer assigned to inserted rows (1..N) |
| `payer_name` | top-level `reporting_entity_name` |
| `last_updated_on` | top-level `last_updated_on`, normalized to `YYYY-MM-DD` |
| `billing_code_type` | item `billing_code_type` |
| `billing_code_type_version` | item `billing_code_type_version` (text) |
| `billing_code` | item `billing_code` (text) |
| `name` | item `name` |
| `description` | item `description` |
| `negotiation_arrangement` | item `negotiation_arrangement` |
| `setting` | `negotiated_prices[].setting` |
| `billing_class` | `negotiated_prices[].billing_class` |
| `place_of_service_code` | `negotiated_prices[].service_code[]` sorted, joined with `\|` |
| `modifier` | `negotiated_prices[].billing_code_modifier[]` sorted, joined with `\|` |
| `negotiated_type` | `negotiated_prices[].negotiated_type` |
| `negotiated_rate` | `negotiated_prices[].negotiated_rate` (REAL, unchanged) |
| `expiration_date` | `negotiated_prices[].expiration_date`, normalized to `YYYY-MM-DD` |
| `additional_information` | `negotiated_prices[].additional_information` (optional, empty if missing) |
| `provider_group_id` | `negotiated_rates[].provider_references[]` sorted, joined with `\|` |
| `dq_flag` | `;`-joined data-quality flags (see below) |
| `row_hash` | SHA-256 of all cleaned fields (UNIQUE, used for exact dedupe) |

Cleaning rules: trim surrounding spaces; codes, TINs and NPIs remain text;
lists are sorted and joined with `|`; dates are `YYYY-MM-DD`; missing values
are empty strings. Values flagged as data-quality issues are never modified.

### `rate_providers`

Bridge table linking each inserted rate to every referenced
`provider_group_id` (one row per group in the joined list). Indexed on
`(rate_id, provider_group_id)` and `provider_group_id`.

### `rejected`

Rejected input rows with `source` (`"rates"`), `reason`
(`missing_billing_code`, `missing_negotiated_rate`, `invalid_negotiated_rate`)
and `raw_json` (the raw item fields, price and references).

### `dq_flag` values (flag, never change)

| Flag | Condition |
|---|---|
| `zero_rate` | `negotiated_rate == 0` |
| `percentage_gt_1` | `negotiated_type == "percentage"` and `negotiated_rate > 1` |
| `unknown_provider_group_id` | referenced `provider_group_id` not present in `provider_references` (or no references) |
| `npi_not_10_digits` | the rate references a provider group containing a non-10-digit NPI |

Multiple flags are joined with `;`.

### Excel column names (raw workbook)

`Rates_1..n` use original JSON field names: `negotiation_arrangement`, `name`,
`billing_code_type`, `billing_code_type_version`, `billing_code`,
`description`, `setting`, `negotiated_type`, `negotiated_rate`,
`expiration_date`, `service_code`, `billing_class`, `billing_code_modifier`,
`additional_information`, `provider_references`.

`Providers` columns: `provider_group_id`, `network_name`, `npi`, `tin_type`,
`tin`, `business_name`.

`Metadata` columns: `field`, `value` (top-level metadata keys plus
`source_file` and `file_size_mb`).

## Expected full-file counts

- Billing items (`in_network`): 35,194
- Negotiated prices (`negotiated_prices`): 1,887,431
- Provider references: 621
- Provider groups (TIN groups): 41,688
- Provider NPI rows: 202,441

See the script output for the actual `read = inserted + duplicates + rejected`
reconciliation and any data-quality flags.

## Verified full run

| Check | Result |
|---|---|
| Billing items (`in_network`) | 35,194 |
| Prices read | 1,887,431 |
| Rates inserted | 1,887,431 |
| Exact duplicates dropped | 0 |
| Rejected rows | 0 |
| `rate_providers` rows | 5,909,607 |
| Provider references | 621 |
| Provider groups (TIN groups) | 41,688 |
| Provider NPI rows | 202,441 |
| `magnacare_raw.xlsx` sheets | `Metadata`, `Rates_1` (1,000,000), `Rates_2` (887,431), `Providers` (202,441) |

`read = inserted + duplicates + rejected`: `1,887,431 = 1,887,431 + 0 + 0`.

Full runtimes on the test machine: `json_to_excel.py` ~375s (latest run),
`load_standard.py` ~205s.

Data-quality flags observed (rows kept unchanged): 196,828 rates reference a
provider group not present in `provider_references` (179,729 of them with no
other flag), 16,792 rates reference a provider group containing a non-10-digit
NPI, 7 percentage rates exceed 1, and zero-rate flags occur on 1,488 rows.

### Independently verified missing provider_group_ids

A standalone `ijson` streaming pass over the raw JSON (without
`load_standard.py`) found 621 `provider_group_id` values in
`provider_references` and **26** referenced IDs that are missing from it.
Those missing IDs affect **196,828** negotiated price rows (each in a rate
group whose `provider_references` contains at least one missing ID):

`10006001`, `10053001`, `10120001`, `10165001`, `10329001`, `10354001`,
`10428001`, `10429001`, `10430001`, `10431001`, `10432001`, `10433001`,
`10434001`, `10435001`, `10436001`, `10437001`, `10438001`, `10439001`,
`10440001`, `10441001`, `10442001`, `10443001`, `10444001`, `10445001`,
`10446001`, `10447001`.

The source also contains 1 NPI that is not 10 digits.
