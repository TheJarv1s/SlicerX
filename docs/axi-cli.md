# SlicerX AXI CLI

SlicerX exposes a single offline slicing and validation engine (`slicerx.engine` / `slicerx.jobs`) through three local interfaces:

| Interface | Entry point | Purpose |
| --- | --- | --- |
| **AXI CLI** | `slicerx` | Token-efficient agent-facing CLI prepared for the [axi.md](https://axi.md) community catalog |
| **MCP stdio** | `slicerx-mcp` (`python -m slicerx.mcp_server`) | 7 tools: `slicerx_submit`, `slicerx_status`, `slicerx_inspect`, `slicerx_doctor`, `slicerx_plan`, `slicerx_verify`, `slicerx_diff` |
| **Loopback REST** | `slicerx-api` (`python -m slicerx.rest`) | Bearer-authenticated HTTP API bound to `127.0.0.1:8766` (no browser origins) |

All three interfaces execute OrcaSlicer locally as a separate process. No printer connection, cloud API, or extra runtime dependencies are required.

## Agent discovery

Agents can orient themselves in a single command before slicing:

| Command | Behavior |
| --- | --- |
| `slicerx` / `slicerx home` | Compact AXI home card listing version, operations, and next step (`slicerx doctor`) |
| `slicerx --version` | Prints `slicerx 0.5.0` and exits `0` |
| `slicerx doctor [--workspace <dir>] [--orca <exe>]` | Checks Python, workspace writability, and OrcaSlicer capabilities (`--export-statistics`, version) |
| `slicerx operations [--query <term>]` | Lists discoverable operations with mutation flags and summaries |
| `slicerx schema <operation>` | Prints input JSON Schema, exit codes, and summary fields for an operation |

## Output format and execution controls

- **Compact TOON by default**: stdout defaults to compact [TOON](https://toonformat.dev/) (Token-Oriented Object Notation) to minimize agent token usage while keeping candidate tables and status readable.
- **`--format json`**: emits structured JSON instead of TOON (accepted both globally and after a subcommand).
- **`--full`**: expands compact summaries to include full embedded profiles, geometry hashes, and complete `report.json` / `metrics` payloads.
- **`--workers <1..4>`**: runs independent slicing candidates in parallel on `optimize` and `execute` while preserving deterministic plan order in the output report.
- **`--warning-policy {no-new,strict,allow}`**: defaults to `no-new` (allows warnings inherited from the baseline while blocking any candidate with new warnings); `strict` blocks all warnings; `allow` (or compatibility alias `--allow-warnings`) allows all warnings for analytical comparison.
- **`--objective {balanced,fast,cheap,low-waste,strong}`** (aliases `time`, `material`, `waste`, `strength`): `low-waste` prioritizes `waste_grams` (`flush + tower`) and `changes` on multicolor projects (falling back to `balanced` on monocolor models); `strong` prioritizes lower Z-height, stronger walls/infill, and adhesion safety.
- **Stage 1 pre-ranker & AMS color awareness**: single-pass 6-orientation + non-orthogonal SO(3) planar face (`face-1`, `face-2`) pre-ranker detects multicolor `.3mf` projects from `paint_color` attributes and `Metadata/model_settings.config` extruders, recording `is_multicolor` and `multicolor_slices` (`mc_slices` in TOON). Disable non-orthogonal faces with `--no-non-orthogonal`.
- **Profile remapping & mesh repair**: `--printer-profile <name|auto>` remaps 3MF projects onto local OrcaSlicer `.opc`/JSON profiles; `--repair {auto,always,off}` runs stdlib mesh repair when defects are detected.
- **Print constraints & adhesion gating**: `--lock-z` (no X/Y tilts in Stage 1), `--no-supports` (`support_grams <= 0.01g`), `--max-time <sec>`, `--max-waste <g>`, and `--allow-adhesion-risk` (default `false`; blocks candidates with *new* `high` first-layer adhesion/tipping risk while supporting `support_cradled` detection and auto-generating review-only `adhesion-brim` in Stage 2).
- **Per-object orientation & multi-plate AMS splitting**: on multi-object `.3mf` scenes, `rank_item_orientations` scores each `<item>` independently and emits `items-best-orient`; `--multi-plate {auto,off}` (default `auto`) emits review-required `multi-plate-split` (`group: "plate"`, `review_required: true`) separating multicolor/monocolor or distinct-filament items across 2–4 build plates (`--arrange 0`).
- **Stage 2 levers & `combo-*` auto-combiner**: adds verified review-required candidates (`ams-flush-support`, `ams-flush-infill`, `ams-flush-multiplier`, `ams-tower-compact`, `strong-walls`, `strong-infill`, `infill-light`) and automatically combines the top 2 compatible improving levers (`combo-*`).
- **`review_alternative` & `export-candidate`**: when `allow_tradeoffs` is `false` and an eligible `review: yes` candidate strictly beats the current winner (or baseline), it is surfaced as `review_alternative` in `report.json`, compact JSON, TOON, `report.md`, MCP `slicerx_status`, and REST `GET /jobs/{id}`. Export it to a cache-free editable `.3mf` without re-slicing via `slicerx export-candidate <run_dir> <candidate> [--out <path.3mf>]`.

## Safety guarantees

- **Read-only source inputs**: source `.3mf` and `.stl` files are never modified in place; SHA-256 digests are verified before and after slicing (and again before publishing a winner).
- **No embedded external scripts**: inputs or presets containing `post_process` scripts are refused before OrcaSlicer is launched.
- **Protected 3MF settings**: embedded project settings are preserved via `different_settings_to_system` in a private working copy so OrcaSlicer does not silently replace custom process settings with defaults.
- **Two-phase execution**: agents should run `slicerx plan ... --save-plan plan.json` first (no slicing, no writes outside the plan file) and then `slicerx execute --plan plan.json --out <new-dir> --confirm --request-id <id>`.
- **Atomic `at-most-once` receipts**: `execute` (and `optimize --request-id`) records request state in `.slicerx-receipts` (inside `SLICERX_WORKSPACE/.slicerx-jobs` when set, otherwise `<out>/../.slicerx-receipts`). Replaying the same `request_id` with identical hashes returns the stored outcome without re-running OrcaSlicer; mismatched hashes are rejected as a conflict; a crashed in-flight process is reported as `outcome-unknown`.
- **Verification and explicit unknowns**: `slicerx verify <target> [--source <input>]` validates run directories or 3MF artifacts and always returns an explicit `unverified` list (`physical_adhesion`, `surface_finish`, `overhang_quality`, `structural_strength`).

## CLI exit codes

| Code | Meaning |
| ---: | --- |
| `0` | Success (including replayed `complete` receipt, `doctor` OK, `verify` OK, `plan`, `inspect`, `diff`) |
| `2` | Invalid input, usage error, missing `--confirm`/`--request-id`, `ReceiptConflictError`, failed `doctor`/`verify`, replayed `failed` receipt, or engine/infrastructure error |
| `3` | Comparison completed cleanly, but no candidate passed selection policy (`winner: null`, including replayed `no_winner` receipt) |
| `4` | `OutcomeUnknownError` — previous request receipt is still in flight or its owner process exited before recording a terminal status |

## REST HTTP status codes

All endpoints require `Authorization: Bearer <SLICERX_API_TOKEN>` (minimum 24 characters) and reject requests carrying an `Origin` header.

| Status | Meaning |
| ---: | --- |
| `200` | Read or synchronous operation succeeded (`GET /health`, `GET /doctor`, `GET /jobs`, `GET /jobs/{id}`, `POST /inspect`, `POST /plan`, `POST /verify`, `POST /diff`) |
| `202` | Asynchronous job accepted or replayed (`POST /jobs`) |
| `400` | Invalid JSON/arguments, unsupported file extension, path outside `SLICERX_WORKSPACE`, or `Idempotency-Key` header conflicting with `request_id` in the request body |
| `401` | Missing or invalid Bearer token |
| `403` | Browser `Origin` header present (forbidden) |
| `404` | Unknown route or job ID |
| `409` | `ReceiptConflictError` (reused `Idempotency-Key` with different payload) or `OutcomeUnknownError` |
| `413` | Missing or oversized request body (> 65,536 bytes) |

### Compact vs full REST payloads

By default, REST returns compact reports and metrics (no full `baseline_profile`, `profile`, or mesh signatures). Pass `?full=1` on:

- `GET /jobs?full=1`
- `GET /jobs/{id}?full=1`
- `POST /inspect?full=1`
- `POST /jobs?full=1`

## Minimal PowerShell agent workflow

```powershell
# 1. Check environment and discover available operations
uv run slicerx doctor
uv run slicerx operations --query verify

# 2. Plan without running OrcaSlicer (saves immutable hashes + profile paths)
uv run slicerx plan ".\part.3mf" `
  --search full --budget 12 --objective balanced `
  --save-plan ".\runs\plan-01.json"

# 3. Execute with explicit confirmation and idempotent request ID
uv run slicerx execute `
  --plan ".\runs\plan-01.json" `
  --out ".\runs\run-01" `
  --confirm --request-id "castle-run-01" `
  --workers 2

# 4. Verify saved artifacts against the untouched source input
uv run slicerx verify ".\runs\run-01" --source ".\part.3mf"

# 5. Compare two sliced plates (add --format json for raw JSON)
uv run slicerx diff ".\part.3mf" ".\runs\run-01\best.3mf"
# 6. Export a highlighted review alternative without re-running OrcaSlicer
uv run slicerx export-candidate ".\runs\run-01" "support-tree"
```

## Honest limitations

- SlicerX v0.5.0 is **not officially certified** by AXI or `axi.md`; this document describes its compatibility design for community catalog submission.
- Live slicing currently targets **Windows** with an installed **OrcaSlicer 2.5.4+ / 2.5.5** build supporting `--export-statistics`.
- Multi-plate splitting supports 2–4 plates via `--multi-plate auto` (`multi-plate-split`, `review_required: true`, requires manual plate swap between prints).
- Slicer estimates and archive checks cannot guarantee physical bed adhesion, structural strength, overhang finish, or support removal. Always review `best-project.3mf` in OrcaSlicer GUI before printing.
- No printer connectivity, remote upload, or print-start command exists anywhere in SlicerX.
