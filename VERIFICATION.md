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

### Live OrcaSlicer 2.5.5 Preview verification

All four screenshots below are unedited `Graphics.CopyFromScreen` captures of **OrcaSlicer 2.5.5** Preview (`Before` top, `After` bottom) with visible toolpaths, supports, prime towers, and native slicer statistics.

#### 1. Knitted Duck (`Bambu Lab P1S`, `low-waste`)
- Command flags: `--search full --budget 6 --objective low-waste --warning-policy no-new`
- `original`: `5h 21m`, `88.8 g` (model `36.1 g`, supports `1.9 g`), AMS waste `50.9 g` (`38.0 g` flush + `12.9 g` tower), `113` changes, `1` plate.
- `x90` (winner): `3h 54m` (**−26.9%**), `65.4 g` (**−26.3%**, supports `6.2 g`), AMS waste `24.0 g` (**−52.8%**, `18.6 g` flush + `5.4 g` tower), `65` changes (`−48`), `1` plate.
- Best `review_alternative`: `ams-flush-multiplier` (`flush_multiplier: 1 -> 0.8`) -> `3h 50m` (**−28.2%**), `62.1 g` (**−30.1%**), AMS waste `20.6 g` (**−59.5%**), `65` changes.

![Knitted Duck before and after in OrcaSlicer 2.5.5 Preview](docs/assets/v05-knitted-duck-orca-gui.jpg)

#### 2. AMS.3mf (`Bambu Lab A1`, `low-waste`)
- Command flags: `--search full --budget 8 --objective low-waste --warning-policy no-new`
- `original`: `14h 10m`, `215.5 g` (model `44.3 g`, supports `12.5 g`), AMS waste `158.7 g` (`131.3 g` flush + `27.3 g` tower), `380` changes, `1` plate.
- `combo-flush-multiplier+flush-support` (`review_alternative`, `flush_multiplier: 1 -> 0.8`, `flush_into_support: 0 -> 1` on `x90`): `12h 25m` (**−12.4%**), `163.4 g` (**−24.2%**, supports `16.9 g`), AMS waste `102.4 g` (**−35.5%**, `83.4 g` flush + `19.0 g` tower), `341` changes (`−39`), `1` plate.

![AMS.3mf before and after in OrcaSlicer 2.5.5 Preview](docs/assets/v05-ams-combo-orca-gui.jpg)

#### 3. Quadrapod (`NASA_DSS_Quadrapod`, `Bambu Lab P1S`, single-color `balanced`)
- Command flags: `--search full --budget 7 --objective balanced --warning-policy no-new`
- `original`: `1h 29m`, `24.4 g` (model `3.0 g`, supports `21.5 g`), `normal(auto)`, `0.20 mm` layer, `1` plate.
- `combo-support-tree+layer-024` (`review_alternative`, `tree(auto)`, `0.24 mm` layer): `0h 52m` (**−41.7%**), `10.4 g` (**−57.6%**, supports `7.4 g`, **−65.7%**), `1` plate.

![Quadrapod before and after in OrcaSlicer 2.5.5 Preview](docs/assets/v05-quadrapod-orca-gui.jpg)

#### 4. Multi-Plate Split (`Bambu Lab P1S`, controlled 2-object AMS scene)
- Command flags: `--search full --budget 7 --objective low-waste --multi-plate auto --warning-policy no-new`
- Note: controlled 2-object multicolor test scene demonstrating automatic splitting across 2 plates (`--multi-plate auto`, `review_required`).
- `original`: `4h 57m`, `48.9 g` (model `16.5 g`), AMS waste `32.4 g` (`23.2 g` flush + `9.1 g` tower), `176` changes, `1` plate.
- `multi-plate-split` (`review_required`): `0h 42m` (**−86.0%**), `16.3 g` (**−66.6%**), AMS waste `0.0 g` (**−100.0%**), `0` changes (`−176`), `2` plates (Plate 1 `tall_plate_ext1`: `0h 18m`, `9.0 g`, `0` changes; Plate 2 `tall_plate_ext2`: `0h 23m`, `7.4 g`, `0` changes).

![Multi-Plate Split before and after in OrcaSlicer 2.5.5 Preview](docs/assets/v05-multi-plate-split-orca-gui.jpg)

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
