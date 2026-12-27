# Changelog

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
