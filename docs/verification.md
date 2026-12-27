# Verification — SlicerX 0.1.0

## Environment and scope
- Windows, OrcaSlicer 2.5.4 installed; official portable and installer SHA-256 verified against GitHub release metadata.
- Installed OrcaSlicer 2.3.2 crashed with access violation 0xC0000005 on the P1S CLI path. The stable Windows version was updated to 2.5.4, and local user configuration was backed up before updating. See the upstream report: https://github.com/OrcaSlicer/OrcaSlicer/issues/13405.
- No physical printer connection, no upload, no G-code execution. All values are offline estimates.

## Automated checks
- 18 unit tests: metadata validation, exclusion of warned/unplaced/skipped candidates, no overwriting input/output, placement, rigid transform, explicit color-loss detection, selection, and workspace path restrictions.
- MCP stdio: 3 registered tools, actual SDK handshake, inspect, asynchronous submit, polling, real two-color slice result.
- REST: localhost ephemeral authenticated server, rejected unauthenticated and out-of-workspace requests; inspected file and submitted actual two-color job, waited for real result.
- Lockfile synchronized with uv.

## Benchmark: two-color synthetic stacked rectangles (24 × 12 × 4 mm)
Fixture is a local synthetic model, initially oriented upright, using the embedded P1S settings of the public OrcaSlicer test fixture. It is not a production model. The real engine sliced each candidate; both filament slots 1 and 2 were present. Input file hash unchanged, mesh signatures and expected dimensions checked. Unknown or invalid candidates were excluded.

| Candidate | Estimate (s) | Filament (g) | Flush (g) | Prime tower (g) | Changes |
|---|---:|---:|---:|---:|---:|
| Original upright | 5927.946 | 12.295 | 7.924 | 3.174 | 60 |
| X +90° | 662.4 | 1.520 | 0.132 | 0.415 | 1 |
| X −90° | 693.4 | 1.731 | 0.132 | 0.625 | 1 |
| Y +90° | rejected | — | — | — | — | — |

Estimated time reduction 88.83%, material reduction 87.63%. The native temperature warning `bed_temperature_too_high_than_filament` was present across valid candidates, so the benchmark explicitly enabled `--allow-warnings` for analytical comparison only. Normal default policy refuses to recommend warned candidates. Do not treat the benchmark as measured physical printing or a certified ready-to-print result.

Local artifacts: `runs/ams-rigid-v1/report.json`, `report.md`, `best.3mf`; generated artifacts are intentionally excluded from Git. At release 0.1.0, the smoke script depended on those development outputs. The unreleased update instead runs from an explicit native project or exported profiles; see [portable smoke test instructions](project-roundtrip.md). It is an opt-in real-engine integration test, not part of the offline unit-test corpus.

## Additional failures caught
- With legacy CLI rotation applied to a multi-volume project, individual component positions shifted. Corrected by changing the 3MF build-instance transform instead. Rotation + grounding verified on real slices.
- Without grounding, a rotated STL was partially below the bed: the engine estimated falsely low material/time. Now the independent geometry check rejects negative Z and mismatched rotated dimensions.
- A separately constructed two-color assembly produced one filament in actual G-code despite two being listed in the layer plan. The parser rejects this artifact (exit 2) rather than reporting fictional savings.
- The upstream multicolor test file sliced with four filaments and 307 changes in its original orientation; two rotated candidates failed Orca's empty-first-layer validation. SlicerX keeps the errors and does not rank failed candidates.

## Remaining acceptance work
Real physical print and surface/strength testing, GUI re-slice verification across representative models, multi-plate support and physical-print validation. The generic-versus-Bambu estimate discrepancy on Gothic Castle has been reproduced; see [round-trip report](project-roundtrip.md). The expanded search is covered in verification-expanded.md.
