# Gothic Castle: before / after

| Before — normal supports | After — tree supports |
| --- | --- |
| [![Actual OrcaSlicer Preview — baseline](assets/before-orca.png)](assets/before-orca-full.png) | [![Actual OrcaSlicer Preview — optimized](assets/after-orca.png)](assets/after-orca-full.png) |

Click for uncropped application screenshots of the new GUI slices.

Initial offline CLI slicing by OrcaSlicer 2.5.4 on a single high-detail Gothic Castle STL, 227.968 × 129.973 × 195.382 mm. P1S, 0.4 mm nozzle, PETG Basic, Textured PEI, automatic normal supports and 0.20 mm standard process as the control. Same source, same protected profiles, upright geometry, automatic arrangement. No source geometry or print files are distributed.

| Candidate | Estimate | Total (g) | Supports (g) |
| --- | ---: | ---: | ---: |
| original | 17h 24m | 444.0 | 236.4 |
| layout-rotate | 17h 24m | 444.0 | 236.4 |
| support-tree | 17h 31m | 342.5 | 134.8 |
| layer-024 | 15h 23m | 444.8 | 233.9 |
| infill-gyroid | 17h 56m | 441.7 | 236.4 |
| combined-support-settings | 14h 44m | 337.6 | 126.6 |

The initial CLI balanced variant reduces estimated time by 15.3% (2 h 40 min) and material by 24.0% (106.4 g). Tree supports alone save 101.5 g while preserving the original 0.20 mm layer. Combined 0.24 mm height may reduce fine detail; both changes require manual review.

## Method and caveats

- The images are real OrcaSlicer 2.5.4 Preview screenshots of a **second benchmark run in the desktop GUI** on two test project copies, not the standalone G-code viewer. Both copies contain the same imported geometry and intended process settings; the missing relative-extrusion layer-change reset was added to the temporary copy so the GUI accepts the project, and the previous slice cache was removed before re-slicing. No printer was contacted.
- The standalone G-code viewer showed zero total and negative model mass for the original CLI exports despite accurate archive statistics. Re-slicing in the GUI displays positive totals; its time estimates differ from CLI and are reported separately. Do not equate either estimate to real duration.
- GUI project validation rejected the flattened machine profile's missing relative-extrusion reset. The original CLI projects are analytical only; use a trusted printer profile and validate generated machine G-code, warning state and actual print settings before any physical use. See upstream issue [#12890](https://github.com/OrcaSlicer/OrcaSlicer/issues/12890).
- Input STL contains 1,268,688 triangles; Orca's import produced 1,268,614, a difference of 74 (0.0058%). No deliberate mesh decimation. All six output mesh signatures and rigid shapes matched, with the same object and filament use. Temperature, wall count and infill density were preserved.
- Every run retained `bed_temperature_too_high_than_filament [level 3]`. The explicit analytical switches were enabled; default policy excludes warned or quality-sensitive candidates. Check the plate temperature profile, support interface and overhang finish before printing.
- All six runs were revalidated after correcting comparison of repeated equal nozzle-temperature values during Orca re-import. The sixth was an extra combination of independently tested variants.
- Numerical estimates are not physical measurements. The search is bounded, not proof of global optimum.

[Machine-readable benchmark data](benchmark-castle.json). To reproduce the method on your own STL with complete matching profiles:

```powershell
uv run slicerx optimize model.stl --out comparison --machine machine.json --process process.json --filament filament.json --orientations original --search full --budget 6 --timeout 650 --allow-tradeoffs --allow-warnings
```

Review warnings and compare effective settings; the analytical flags are not print authorization. Actual outcomes vary by model, slicer build and profiles.


## Independent desktop GUI recheck

| Variant | GUI estimated total | Total (g) | Model (g) | Support + interface (g) | Layers |
| --- | ---: | ---: | ---: | ---: | ---: |
| Original, 0.20 mm | 18h 43m | 444.00 | 207.59 | 236.41 | 1107 |
| Tree, 0.24 mm | 17h 38m | 337.58 | 211.06 | 126.52 | 814 |

Savings at displayed GUI precision: 106.42 g (24.0%) and 65 minutes (5.8%). A subsequent controlled experiment reproduced both times by selecting OrcaSlicer’s Bambu versus generic internal mode. See [the round-trip compatibility report](project-roundtrip.md); these are distinct engine estimates. The GUI supports and material use independently reproduce the CLI material improvement within 0.04 g. Project copies include G-code compatibility metadata for the GUI experiment only; the original benchmark artifacts are unchanged and neither set is certified for physical printing.

## Matched Bambu vendor GUI recheck (after round-trip fix)

| Before: original 0.20 mm | After: tree 0.24 mm |
| --- | --- |
| [![Real OrcaSlicer GUI baseline](assets/bbl-baseline-orca.png)](assets/bbl-baseline-orca.png) | [![Real OrcaSlicer GUI winner](assets/bbl-optimized-orca.png)](assets/bbl-optimized-orca.png) |
| 17h 24m 29s / 444.00 g | 14h 44m 13s / 337.58 g |

Both fresh GUI slices exactly match the rounded CLI estimates with the native Bambu P1S vendor installed. See [the full diagnosis and regression procedure](project-roundtrip.md). The older screenshots above are the earlier generic-mode experiment, not contradictory estimates. Neither run represents physical printing.
