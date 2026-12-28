# Find the Plot — Polish Cadastral & Aerial Property Locator

[![Validate skills](https://github.com/gh-patrickr/skills/actions/workflows/validate.yml/badge.svg)](https://github.com/gh-patrickr/skills/actions/workflows/validate.yml)

Agent skill and stdlib-only Python CLI ([`scripts/find_plot.py`](scripts/find_plot.py)) that locates the exact Polish cadastral parcel (`ID_DZIALKI`), building record (`ID_BUDYNKU`), street address (EMUiA / PRG / UUG), and GUGiK High-Resolution aerial orthophoto match for a house or land listing, then writes the verified exact pin and a token-accounted trace comment back to DreamHome.

- **Agent instructions & rules:** [`SKILL.md`](SKILL.md)
- **Geospatial API reference (TERYT, WFS/WMS, CRS axis rules):** [`references/polish-egib-apis.md`](references/polish-egib-apis.md)
- **Accuracy regression harness:** [`scripts/benchmark_auto.py`](scripts/benchmark_auto.py)
- **Offline unit tests:** [`scripts/test_find_plot.py`](scripts/test_find_plot.py)

---

## Complete Skill Architecture & Workflow

```mermaid
flowchart TD
    TRIG["Trigger: /find-the-plot or /find_the_plot URL\n(Interactive Antigravity or headless BACKEND / agy-bridge)"]
    GUARD["Budget Guardrails\nSoft stop: 30 turns / 12 min\nBACKEND hard cap: 36 turns / 15 min / 2.8M tokens"]

    TRIG --> GUARD --> AUTO_START

    subgraph P1["Phase 1 — Deterministic Fast Path (find_plot.py auto, ~30–45 s)"]
        AUTO_START["Fetch Listing + Grouped Duplicate Offers in Parallel\nRepair portal plot-area typos from Polish text\nCheck existing exact pin & prior Antigravity comment"]
        PHOTOS["Download Photos in Parallel\nTag floor plans → render photos_contact_sheet.svg.png"]
        FP["Text Fingerprinting\nproperty_type, storeys + attic, off-plan flag, usable_2dec,\nyear_built, features (pool/PV/garage), street stems, district/suburb"]
        MODE{"Warsaw vs Nationwide?\n(deduplicated grouped pins\n+ title / suburb check)"}
        WAW["Warsaw BGiK GeoServer WFS\n(EPSG:2178 — CQL area & BBOX)"]
        NAT["Nationwide GUGiK EGiB WFS\n(EPSG:2180 — Northing/Easting)"]

        POOL["Merge 7 Parallel Candidate Sources\n(1) Tight area (±2.5%) · (2) Wide area (±13%)\n(3) 2x area (undivided twins) · (4) Building footprint (usable/storeys)\n(5) Local parcels (<= 260 m) · (6) Tight district · (7) Mentioned streets"]
        RCN_BG["Parallel GUGiK RCN WFS (500 m)\nNotarised sales matching plot or usable area"]

        ENRICH["Preselect Top ~260–400 Candidates\nOR-batched BBOX WFS enrichment:\nbuildings (RODZAJ, floors, footprint, residential attached, share),\nEMUiA addresses, composite A+B / split sums, off-plan empty plots"]
        SCORE["Rank & Score Candidates\nArea fit (single/composite/2x/off-plan), storeys, footprint vs usable,\nattachment vs type, street match, min pin distance,\nRCN usable-area hit, prior Antigravity result"]
        ORTHO["Render Top 12 (4x3) → ortho_sheet.svg.png\nGUGiK HighResolution WMS (auto StandardResolution fallback)\nCyan = parcel · Yellow dashed = EGiB building · Red = address"]
        OUTS["Write summary.json, matches.json, candidates_grid.svg.png\n+ suggested search_web queries if off-plan estate"]

        AUTO_START --> PHOTOS
        AUTO_START --> FP --> MODE
        MODE -->|"Warsaw"| WAW --> POOL
        MODE -->|"Suburbs / Nationwide"| NAT --> POOL
        AUTO_START -.->|"parallel thread"| RCN_BG
        POOL --> ENRICH --> SCORE
        RCN_BG -->|"usable-area boost"| SCORE
        SCORE --> ORTHO --> OUTS
    end

    subgraph P2["Phase 2 — Agent Visual Verification & Scripted Escalation"]
        VIS["Read photos_contact_sheet.svg.png + ortho_sheet.svg.png\n(+ at most 2–3 single photos / floor plans)\nCheck roof shape, ridge, dormers, PV, pool, garage handedness & twins"]
        DEC{"Match confirmed at\nhigh / very-high confidence?"}
        OFFPLAN{"Off-plan / Developer\nestate detected?"}
        WEB_OFF["Run suggested search_web queries immediately\n(developer site + dane.gov.pl price register)\n→ around + rcn on parent parcel"]
        ESC["Scripted Escalation Ladder (never ad-hoc sweeps)\n(1) ortho --from-matches --offset 12 / 24 (ranks 13–36)\n(2) auto --tol 40 / --area / --radius-m 4000 / --district / --lat --lon\n(3) street --name ... --as-matches · (4) around --ortho\n(5) buildings --footprint --floors --type · (6) rcn · (7) focused search_web"]
        BUDGET{"Budget left?\n(< 30 turns & < 12 min)"}
        STOP["Hard Stop — No DreamHome Pin Overwrite\nReport best runner-ups & honest medium/low confidence"]

        OUTS --> VIS
        PHOTOS --> VIS
        VIS --> DEC
        DEC -->|"No"| OFFPLAN
        OFFPLAN -->|"Yes"| WEB_OFF --> VIS
        OFFPLAN -->|"No"| BUDGET
        BUDGET -->|"Yes"| ESC --> VIS
        BUDGET -->|"No"| STOP
    end

    subgraph P3["Phase 3 — Authoritative Parcel Dossier (find_plot.py parcel-info)"]
        DOSSIER["Resolve Parcel & Building Metadata\nID_DZIALKI, area, gmina/obreb, ID_BUDYNKU (share, attached),\ntouching neighbour parcels, parcel/building/address RCN sales"]
        ADDR["Address Cascade\nEMUiA inside parcel → nearest EMUiA <= 40 m\n→ GUGiK UUG reverse geocode (with postcode)"]
        POINT["WGS84 Exact Pin Point\nMain residential building centroid\n(or local-origin parcel inner_point if unbuilt)"]

        DEC -->|"Yes (high / very-high)"| DOSSIER
        DOSSIER --> ADDR --> POINT
    end

    subgraph P4["Phase 4 — DreamHome Write-Back (find_plot.py update-dreamhome) & Report"]
        GATE["Safety Gate\nRefuse confidence < high\nFetch live listing page & check existing exact pin"]
        OLD_PIN{"Existing exact pin\n>= 50 m away?"}
        KEEP["Append old pin link to comment\n(from Antigravity, comment: old exact link ...)"]
        TOKENS["Read Conversation Token Usage\nAuto-detect conversation_id & transcript.jsonl\n(Desktop/IDE or antigravity-cli BACKEND)\nSum cache_read_tokens, input_tokens, output_tokens, turns & model"]
        POST_LOC["POST /location (omit location= field)\nPersist lat, lon, address, google_maps_url, note, use_exact=1"]
        POST_COM["POST /comment (author=Antigravity)\nAddress, Parcel/Building IDs, Geoportal & Google Maps links,\nTrace: conversation://id, Tokens: cached | uncached | output, Evidence"]
        REPORT["Verify HTTP 303 (no flash_error=)\nEmit 5-Section Final Report\n(Address/IDs · Coords/Links · Evidence · DreamHome status · Confidence)"]

        POINT --> GATE --> OLD_PIN
        OLD_PIN -->|"Yes"| KEEP --> TOKENS
        OLD_PIN -->|"No"| TOKENS
        TOKENS --> POST_LOC --> POST_COM --> REPORT
    end
```

---

## DreamHome Write-Back & Token Accounting Sequence

When `find_plot.py update-dreamhome` saves a verified `high` / `very-high` match, it preserves conflicting human pins, aggregates exact token usage from Antigravity's live transcript log, and writes both `/location` and `/comment` to the same DreamHome host:

```mermaid
sequenceDiagram
    autonumber
    participant Agent as Antigravity Agent (Desktop or BACKEND)
    participant CLI as find_plot.py update-dreamhome
    participant EGiB as Warsaw BGiK / GUGiK EGiB + UUG
    participant Log as transcript.jsonl (.system_generated/logs)
    participant DH as DreamHome Server (/listing/portal/id)

    Agent->>CLI: update-dreamhome --listing-url URL --parcel-id ID --confidence high --summary "..."
    CLI->>CLI: Validate confidence in {high, very-high} & detect conversation_id
    CLI->>Log: Locate transcript.jsonl (ANTIGRAVITY_APP_DATA_DIR, PWD /brain/id, or ~/.gemini/*/brain/id)
    Log-->>CLI: Sum cache_read_tokens (cached), input_tokens (uncached), output_tokens, turns, model
    opt lat / lon / address omitted
        CLI->>EGiB: resolve_parcel(ID) → centroid + EMUiA/UUG address + building_id
        EGiB-->>CLI: lat, lon, address, building_id
    end
    CLI->>DH: GET /listing/portal/id
    DH-->>CLI: Live HTML (extract existing exact pin)
    CLI->>CLI: If existing pin >= 50 m away, include old link in comment
    CLI->>DH: POST /location (lat, lon, address, google_maps_url, note, use_exact=1; omit location=)
    DH-->>CLI: HTTP 303 (verify no flash_error=)
    CLI->>DH: POST /comment (author=Antigravity, IDs, links, Trace: conversation://id, Tokens: cached | uncached | output, Evidence)
    DH-->>CLI: HTTP 303
    CLI-->>Agent: Confirmation + printed payloads
```

---

## CLI Subcommands

| Subcommand | Role in the pipeline |
| --- | --- |
| `auto <URL> --out <dir>` | Full fast path: inspect listing + duplicates, fingerprint, 7-source candidate merge, parallel RCN, OR-batched enrichment, composite detection, scoring, and top-12 `ortho_sheet.svg.png`. |
| `inspect-url <URL>` | Fetch listing + grouped offers, repair plot-area typos, download photos & contact sheet, parse prior Antigravity comments. |
| `parcel-info --parcel-id <ID>` | Full authoritative dossier: parcel/building metadata, touching neighbours, EMUiA/UUG address, WGS84 point, and parcel RCN sales. |
| `ortho` | Render GUGiK aerial overlays for explicit `--parcel-id`s, paginated `--from-matches` (`--offset 12`, `--offset 24`), or a free `--lat/--lon` area. |
| `street` | Enumerate Warsaw parcels & buildings along a named street (`--as-matches` chains into `ortho`). |
| `around` | Numbered map & table of every parcel, building, and address within a radius around a point. |
| `buildings` | Building-first sweep by footprint range, floor count, and detached/semi/terraced type (for rentals or missing plot areas). |
| `rcn` | Query GUGiK RCN notarised sales near a point with plot/usable-area matching. |
| `update-dreamhome` | Confidence-gated write-back to DreamHome `/location` and `/comment` with old-pin preservation and automatic `transcript.jsonl` token accounting. |
| `api` | Print the stable Python helper API so callers never guess internal function names. |

---

## Verification & Provenance

- **Offline unit tests:** `python3 -m unittest discover -s find-the-plot/scripts -p 'test_*.py'`
- **Repository validation & privacy scan:** `python3 scripts/validate_skills.py && python3 scripts/check_privacy.py --all`
- **Conversation trace (token accounting & documentation):** [conversation://78c1fb48-f986-406c-9568-9c057e3b6e1c](conversation://78c1fb48-f986-406c-9568-9c057e3b6e1c)
