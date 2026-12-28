# Verification

Release 0.5.0 is validated with **175 offline unit tests** covering selection, archive and geometry validation, profile remapping (`--printer-profile`) and stdlib mesh repair (`--repair`), color-aware 6-orientation + non-orthogonal SO(3) support face (`face-1`, `face-2`) pre-ranking, constraints (`--lock-z`, `--no-supports`, `--max-time`, `--max-waste`), first-layer G-code adhesion analysis (`support_cradled`, multi-plate worst-plate aggregation) and auto `adhesion-brim`, `--objective strong`, expanded Stage 2 levers (`ams-tower-compact`, `strong-walls`, `strong-infill`, `infill-light`, `combo-*`), smart per-object orientation (`items-best-orient`), multi-plate AMS splitting (`--multi-plate {auto,off}`, `multi-plate-split`), rotated 3MF grounding and in-plane Z-rotation checks, `--warning-policy {no-new,strict,allow}`, `review_alternative` highlighting, `slicerx export-candidate`, round-trip compatibility, compact TOON/JSON formatters, AXI CLI discovery and exit codes, atomic request receipts, workspace boundaries, MCP tool registration, and loopback REST endpoints. The GitHub workflow executes the offline suite only.

- [AXI CLI specification and safety guarantees](docs/axi-cli.md)
- [Project round-trip compatibility and Bambu-mode GUI verification](docs/project-roundtrip.md)
- [Expanded search and multiple-object benchmark](docs/verification-expanded.md)
- [Initial engine regression and two-color benchmark](docs/verification.md)
- [Gothic Castle benchmark](docs/benchmark-castle.md)

No physical printer was connected. Print estimates, material use, mesh preservation and safety-policy checks are not a physical print quality guarantee.

## 0.5.0 release

- 175 offline tests passed (`uv run --no-sync python -m unittest discover -s tests -v`).
- Wave 1: OrcaSlicer `.opc`/JSON profile indexing, `--printer-profile <name|auto>`, and pure-stdlib mesh repair (`--repair {auto,always,off}`).
- Wave 2: external non-orthogonal SO(3) support faces (`face-1`, `face-2`) and `support_cradled` first-layer adhesion classification.
- Wave 3: `--objective strong`, verified Stage 2 levers (`ams-tower-compact`, `strong-walls`, `strong-infill`, `infill-light`), and `combo-*` auto-combiner.
- Wave 4: smart per-object orientation (`items-best-orient`), multi-plate AMS splitting (`--multi-plate {auto,off}`, `multi-plate-split`), multi-plate metrics/adhesion aggregation, and round-trip export verification.
- Verified live with OrcaSlicer 2.5.5 (mixed 2-object AMS scene, `multi-plate-split` round-trip, `NASA_DSS_Quadrapod` regression) and `scripts/smoke_transports.py` (MCP 7 tools + REST).

## 0.4.0 release

- 131 offline tests passed (`uv run --no-sync python -m unittest discover -s tests -v`).
- Wave 1: single-pass 6-orientation geometric pre-ranker, objectives `{balanced,fast,cheap,low-waste}`, and constraints `--lock-z`, `--no-supports`, `--max-time`, `--max-waste`.
- Wave 2: streaming first-layer G-code parser (`slicerx/adhesion.py`), `adhesion_risk` classification, `--allow-adhesion-risk` gating, and automatic `adhesion-brim` rescue candidate in Stage 2.
- Wave 3: color-aware AMS pre-ranker (`paint_color` + `model_settings.config` extruders, `0.4 mm` axis bitmasks) and Stage 2 AMS waste candidates (`ams-flush-support`, `ams-flush-infill`, `ams-flush-multiplier`) with budget prioritization.
- Verified live with OrcaSlicer 2.5.5 (`Knitted+Duck.3mf`, `AMS.3mf`, `NASA_DSS_Quadrapod`) and `scripts/smoke_transports.py` (MCP 7 tools + REST).

## 0.3.0 release

- 104 offline tests passed (`uv run --no-sync python -m unittest discover -s tests -v`).
- Wave 1: rotated 3MF grounding and in-plane Z-rotation validation from `--arrange` / `--allow-rotations`.
- Wave 2: `--warning-policy {no-new,strict,allow}` (default `no-new`) with `baseline_warnings`, `inherited_warnings`, and `warnings_added`.
- Wave 3: `review_alternative` highlighting when `allow_tradeoffs=false` and `slicerx export-candidate` for cache-free editable project export without re-slicing.

## 0.2.0 release

- 92 offline tests passed (`uv run --no-sync python -m unittest discover -s tests -v`).
- `scripts/smoke_transports.py` updated for 7 MCP tools, compact/full payload checks, and `doctor`/`plan`/`verify` routes, syntax-checked via `py_compile`.
- Actual six-candidate Gothic Castle comparison and re-import reproduced the winner; both original and optimized were freshly sliced in the actual GUI with the correct Bambu P1S vendor preset (17h 24m 29s / 444.00 g -> 14h 44m 13s / 337.58 g, -15.3% time, -24.0% material).
- Physical printing, broad multi-printer verification, and multi-plate support remain unverified/not implemented.

## 0.1.1 maintenance release

Documentation, example configuration and branding updates only; optimization algorithms are unchanged. See the [examples guide](examples/README.md) for path configuration.

## 0.1.0 initial release

Historically validated with 29 offline tests and real OrcaSlicer 2.5.4 runs on Windows.
