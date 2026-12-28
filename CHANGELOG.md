# Changelog

## [0.5.0] - 2026-12-28

- **Wave 1 (profile remapping & stdlib mesh repair)**:
  - Index local OrcaSlicer `.opc`/JSON printer profiles and add `--printer-profile <name|auto>` to remap 3MF projects onto local printer presets (e.g. `dragon.3mf`).
  - Add pure-stdlib mesh health inspection and repair pipeline (`--repair {auto,always,off}`).
- **Wave 2 (non-orthogonal SO(3) support faces & support-cradled adhesion)**:
  - Extend the single-pass geometric pre-ranker to detect up to 2 external non-orthogonal planar support faces (`face-1`, `face-2`) using exact Rodrigues SO(3) rotations and vertex-exact bed grounding (`--no-non-orthogonal` disables).
  - Add support-cradled first-layer adhesion classification (`support_cradled`, `combined_min_span_mm`, `combined_tipping_ratio`).
- **Wave 3 (`--objective strong`, expanded Stage 2 levers & `combo-*` auto-combiner)**:
  - Add `--objective strong` (alias `strength`), prioritizing lower Z-height, stronger walls/infill, and adhesion safety while keeping `structural_strength` in `UNVERIFIED`.
  - Add verified Stage 2 levers: `ams-tower-compact` (`prime_tower_width=20`, `wipe_tower_wall_type=rectangle`, `prime_tower_brim_width=0`), `strong-walls` (`wall_loops=4`), `strong-infill` (`gyroid` 25%), and `infill-light` (`lightning` / `10%`).
  - Add universal `combo-*` auto-combiner merging the top 2 compatible improving Stage 2 candidates.
- **Wave 4 (smart per-object orientation & multi-plate AMS splitting)**:
  - Add `rank_item_orientations` and `rotate_project_items` to evaluate each independent `<item>` separately and produce `items-best-orient` with bed grounding (`z_min = 0.0`) and non-overlapping AABB packing.
  - Add `--multi-plate {auto,off}` (default `auto`), `plan_multi_plate_split`, and `split_project_plates` using OrcaSlicer's verified plate-grid origins (`--arrange 0`). Emits `multi-plate-split` (`group: "plate"`, `review_required: True`) to separate multicolor and monocolor items (or distinct monocolor filaments) across 2–4 plates, eliminating cross-part filament changes.
  - Extend `read_metrics`, `inspect_first_layer`, `assess_adhesion_risk`, `formatters.py`, and `report.md` to aggregate multi-plate statistics and first-layer adhesion risk (worst plate governs, with fail-closed checks on every plate).
  - Preserve backward compatibility with saved `v0.2`–`v0.5-w2` plans (`v05` digest includes `multi_plate`).

## [0.4.0] - 2026-12-28

- **Wave 1 (smart Stage 1 pre-ranker, objectives & constraints)**:
  - Add fast deterministic single-pass 6-orientation geometric pre-ranker (`rank_orientations`) evaluating bottom contact area, overhang area ratio (> 45°), Z height, and footprint ratio across `.3mf` and binary/ASCII `.stl` inputs.
  - Add `--objective {balanced,fast,cheap,low-waste}` (aliases `time`, `material`, `waste`) with automatic fallback to `balanced` for `low-waste` on monocolor models.
  - Add print constraints `--lock-z`, `--no-supports`, `--max-time <sec>`, and `--max-waste <g>` with `constraint_violations` reporting and receipt conflict enforcement (`v0.2`/`v0.3` saved plans remain compatible).
- **Wave 2 (first-layer G-code adhesion analysis)**:
  - Add streaming first-layer G-code parser (`slicerx/adhesion.py`) supporting Bambu/Orca and Marlin/PrusaSlicer flavors (`M83`/`M82`/`G2`/`G3`) and stopping right after layer 1.
  - Classify geometric `adhesion_risk` (`low`/`medium`/`high`), block candidates with *new* `high` risk by default unless `--allow-adhesion-risk` is passed, and automatically add a review-only `adhesion-brim` rescue candidate (`brim_type=outer_only`, `brim_width=5`) in Stage 2 when risk is `medium` or `high`.
- **Wave 3 (color-aware AMS pre-ranker & deep AMS optimization)**:
  - Upgrade `rank_orientations` to detect multicolor `.3mf` projects from both triangle `paint_color` attributes and `Metadata/model_settings.config` part/object `extruder` assignments, counting multicolor slices along `X`/`Y`/`Z` (`0.4 mm` bins) in the same single pass. Prioritize minimal `multicolor_slices` under `low-waste` and boost it under `balanced`, leaving monocolor scoring unchanged.
  - Add review-required Stage 2 AMS candidates (`group: "ams"`): `ams-flush-support` (`flush_into_support=1` when `support_grams > 0.5`), `ams-flush-infill` (`flush_into_infill=1`), and `ams-flush-multiplier` (`flush_multiplier=0.8` when original `>= 0.95`), prioritizing them right after `layout-rotate` when `changes > 0` with `low-waste` or `waste_grams > 10 g`.
  - Surface `is_multicolor`, `multicolor_slices` (`mc_slices`), `waste_saved_percent`, `flush_grams`, and AMS review notes in `report.json`, compact JSON, TOON, and `report.md`.

## [0.3.0] - 2026-12-27

- **Wave 1 (geometry & grounding)**: fix grounding of rotated 3MF objects and verify in-plane Z-rotations produced by `--arrange` / `--allow-rotations` without weakening rigid-shape or mesh-signature checks.
- **Wave 2 (warning policy)**: add `--warning-policy {no-new,strict,allow}` with default `no-new` (baseline-inherited warnings are allowed while new warnings block ranking), keeping `--allow-warnings` as a compatibility alias for `allow`; record `baseline_warnings`, `inherited_warnings`, and `warnings_added` in reports and formatters.
- **Wave 3 (`review_alternative` & `export-candidate`)**:
  - Highlight the best eligible `review: yes` candidate in `report.json` (`review_alternative`), compact JSON, TOON (single concise line with savings, `profile_diff`, and export hint), `report.md`, MCP `slicerx_status`, and REST `GET /jobs/{id}` when `allow_tradeoffs=false` and it strictly outperforms the current reference (`winner` or `original` baseline).
  - Add `slicerx export-candidate <run_dir> <candidate> [--out <path.3mf>] [--format toon|json]` to build a cache-free editable `*-project.3mf` from an already-sliced, geometry-verified candidate without re-running OrcaSlicer.

## [0.2.0] - 2026-12-27

- Add AXI-style CLI (`docs/axi-cli.md`) with compact TOON output by default, `--format json`, and `--full` expansion.
- Add agent discovery commands: `home` (no-args default), `--version`, `doctor`, `operations [--query]`, and `schema <operation>`.
- Add two-phase `plan --save-plan` -> `execute --confirm --request-id` workflow with atomic `at-most-once` receipts (`.slicerx-receipts`), replay, conflict (`exit 2`), and `outcome-unknown` (`exit 4`) handling.
- Add `verify`, `diff`, `jobs` (`list`, `status`, `receipt`), and parallel candidate slicing via `--workers 1..4` while preserving deterministic plan order.
- Expand MCP stdio server to 7 tools (`slicerx_submit`, `slicerx_status`, `slicerx_inspect`, `slicerx_doctor`, `slicerx_plan`, `slicerx_verify`, `slicerx_diff`) with compact default payloads and `full=True`.
- Expand loopback REST API with `GET /doctor`, `GET /jobs`, `POST /plan`, `POST /verify`, `POST /diff`, `Idempotency-Key` header support (`400` on body mismatch, `409` on conflict/`outcome-unknown`), and `?full=1` on `GET /jobs`, `GET /jobs/{id}`, `POST /inspect`, `POST /jobs`.
- Preserve embedded 3MF settings during OrcaSlicer re-import; reject protected-setting drift even in the baseline.
- Reject embedded external post-processing commands before offline slicing.
- Normalize missing relative-extrusion layer resets in a working copy and re-slice before ranking if an STL import first produces an incompatible project.
- Export a cache-free editable `best-project.3mf` alongside the original sliced evidence.
- Document and reproduce the Bambu-versus-generic estimator discrepancy; keep all native safety warnings.
- Update `scripts/smoke_transports.py` for 7 MCP tools, compact/full payload checks, `doctor`/`plan`/`verify` endpoints, and independence from ignored development fixtures.

## [0.1.1] - 2026-12-23

- Clarify relative, absolute and JSON-escaped Windows paths in English and Russian usage instructions.
- Add a PowerShell command to generate MCP configuration with real installation and workspace paths, and clarify REST workspace setup.
- Label sample configuration files as templates; include the examples guide and branded SVG/PNG assets in the source package.
- Include the updated repository branding without changing optimization algorithms.

## [0.1.0] - 2026-12-23

- Add bounded two-stage orientation, arrangement, support and process-setting search.
- Compare per-instance rigid rotations, sequential printing, tree supports, layer height, infill patterns and purge into infill.
- Validate effective settings, part metadata, mesh/paint signatures, filament use, rigid shape and new warnings.
- Include Pareto options, explicit review flags and source/import triangle counts in reports.
- Expose search mode, budget and tradeoff controls through CLI, MCP and REST.
- Verify six actual slices on a high-detail Gothic Castle STL and document the benchmark.

- Add offline rotation comparison based on real OrcaSlicer statistics, CLI, MCP stdio and localhost REST.
- Preserve whole-project transforms and reject invalid geometry or missing colors.
