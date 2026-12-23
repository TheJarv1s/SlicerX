# Verification — SlicerX 0.1.0

## Implementation
- Bounded modes: orientations, layout, supports, settings, full.
- Two stages: compare orientations under the same baseline profile, then explore the best measured orientation with controlled variants. Full mode can reserve one slot to re-slice a combined support/settings candidate.
- Layout includes in-plane arrangement rotations, sequential printing by object (explicit review), and rigid per-instance rotation for up to two printable instances.
- Auto tree vs normal supports, 0.24 mm layer candidate with a 0.4 mm nozzle and 0.20 mm starting layer, infill patterns at unchanged density, and explicit purge-into-infill comparison. Quality-sensitive variants require --allow-tradeoffs to rank. No disabling support, thinning walls, changing density, hiding warnings or adjusting temperatures.
- New warning relative to baseline excludes a candidate even in analytical warning mode. Effective override and protected settings, per-object metadata digest, mesh/paint signatures, filament use, geometry dimensions and rigid moments are checked. Triangle count for binary STL import is reported, not confused with deliberate simplification.
- New parameters search, budget, allow_tradeoffs are exposed by CLI, MCP and REST. No printer connection.

## Automated and live tests
- 29 unit tests passed, including regression coverage for repeated uniform nozzle-temperature representation.
- Real MCP stdio: three tools, submitted expanded search with budget 4, polled result, inspected two-color slice. Successful actual comparison, calculated 88.83% improvement on the synthetic upright example.
- Real REST: localhost token authentication, path restrictions, inspected archive, submitted expanded search with budget 4, polled successful actual result.
- uv lock synchronized; version 0.1.0.

## Multiple objects, four filaments
Official OrcaSlicer test file p1s_multicolor.3mf, two objects initially upright. Actual OrcaSlicer 2.5.4 run. No physical print. Stored in runs/layout-two-object-v2.

| Candidate | Estimate (s) | Filament (g) | Flush (g) | Changes |
|---|---:|---:|---:|---:|
| Original | 30038.3 | 69.969 | 40.733 | 307 |
| Planar arrange rotation | 30035.6 | 69.967 | 40.733 | 307 |
| By object (review) | 26134.6 | 38.213 | 24.319 | 307 |
| Rotate only first object X90 | 20659.5 | 51.768 | 27.435 | 202 |
| Rotate only first object Y90 | rejected | — | — | — |

The first object's X90 change reduced time by 31.2%, material by 26.0% and filament changes by 105. Sequential mode reduced weight by 45.4% but requires physical clearance and quality review; not authorized to start a print. Original thermal caution was retained in all successful candidates. All three measured alternatives were rechecked using the strengthened object-settings digest and passed; the rejected candidate changed an invariant.

## User-supplied high-detail STL benchmark
Six actual slices of a high-detail STL (1,268,688 input triangles; 1,268,614 after native import, identical mesh signatures thereafter) were compared with a P1S 0.4 mm PETG Basic profile. Baseline 62,659.447 s / 443.9964 g; tree supports at 0.20 mm 63,042.6 s / 342.511 g; combined tree supports and 0.24 mm 53,058.235 s / 337.616 g. The latter saves 15.3% estimated time and 24.0% material, but requires layer-height/physical-quality review. All six retain the same existing bed-temperature warning. Revalidation distinguishes duplicated equal nozzle-temperature values from actual changes. Detailed results, actual sliced projects and warnings are stored in the dedicated local experiment run. The user's model, slicer-run cache and generated artifacts are intentionally excluded from source-control publication.

## Limitations
Single plate only. Candidate search is bounded and not a proof of global optimality. Physical surface/strength, contact areas, and printer clearance must be reviewed in the slicer and on an actual print; numerical preservation of the mesh does not certify FDM quality.

## Desktop GUI recheck

Two separate temporary project copies required the relative-extrusion layer-change reset for GUI validation. New GUI slicing reproduced 444.00 g and 337.58 g, but estimated total times 18h43m and 17h38m (distinct from the CLI timings). See the benchmark documentation. The original CLI outputs are analytical and should not be sent to a physical printer without profile validation.
