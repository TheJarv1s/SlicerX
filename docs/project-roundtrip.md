# Project round-trip compatibility (unreleased)

## What changed

- A native 3MF is reopened in a new working copy with its embedded settings protected in the Orca preset-difference groups. This prevents silently replacing custom process settings, such as enabled supports, with installed defaults. Existing difference keys are retained. The source archive is never overwritten.
- For explicit relative extrusion and Marlin flavor, a missing `G92 E0` layer reset is added to the working copy. Existing valid resets remain unchanged; absolute extrusion is not modified, and malformed lower-case resets require review. If the engine first generates an STL-based slice without the reset, SlicerX re-slices a compatible native project before comparing it. The original slice is retained as diagnostic evidence. The extra compatibility slice is not an optimization candidate.
- Embedded external post-processing scripts are refused before passing input to the slicer; an offline optimization does not need to launch arbitrary scripts.
- Each candidate checks protected settings and compares geometry, colors, and warning state. A 3MF baseline must also preserve the input's protected settings, allowing only equivalent uniform expansion of known numeric motion settings. Machine G-code comparisons use digests, not copies of lengthy script text in reports.
- `best.3mf` stays the native sliced archive for `inspect` and numerical evidence. `best-project.3mf` is the same editable project without old G-code/statistics, for opening as a project and re-slicing in the GUI. No custom machine scripts are silently replaced or warnings disabled.

## Why the time estimates differed

OrcaSlicer 2.5.4 sets its Bambu-specific print mode differently for CLI and GUI. The [CLI](https://github.com/OrcaSlicer/OrcaSlicer/blob/v2.5.4/src/OrcaSlicer.cpp#L6523-L6538) uses the `Bambu Lab` model-name prefix, while the [GUI](https://github.com/OrcaSlicer/OrcaSlicer/blob/v2.5.4/src/slic3r/GUI/BackgroundSlicingProcess.cpp#L691-L699) uses its loaded vendor preset. The [validation code](https://github.com/OrcaSlicer/OrcaSlicer/blob/v2.5.4/src/libslic3r/Print.cpp#L2606-L2654) also treats Bambu printers differently for relative-extrusion reset validation. Without the matching vendor installed in the GUI, a flattened external P1S project can be handled in non-Bambu mode. The same geometry and extrusion usage can then have substantially different estimated motion/prepare durations.

Controlled offline experiment: two previously sliced project copies had their embedded configuration preserved and were re-sliced. In a separate diagnostic-only copy of each, the model-name prefix was changed solely to select the generic CLI path. The diagnostics are not production project files and must not be used for printing. No printer was contacted and no system-wide app settings were changed.

| Variant | Bambu-mode seconds | Generic-mode seconds | Generic HH:MM | Total material in both modes | Layers |
| --- | ---: | ---: | ---: | ---: | ---: |
| Normal supports, 0.20 mm | 62669.705 | 67403.759 | 18:43 | 443.9963 g | 1107 |
| Tree supports, 0.24 mm | 53053.391 | 63474.393 | 17:38 | 337.5787 g | 814 |

Generic-mode values reproduce the earlier GUI preview within its display precision. Bambu-mode travel time was 10204.699/11989.598 s; generic mode 13790.533/16567.366 s. Preparation changed from about 20 s to about 280 s. Other motion-feature time differences also contribute. Material and layer counts match. The estimated time savings are about 15.3% in Bambu mode and 5.8% in generic mode, whereas material savings remain about 24.0%. There is no universal time correction factor; use matching engine build and installed vendor preset, and separate numerical estimates from physical measurements.

The pre-fix re-import of the legacy normal-support project without complete difference markers silently disabled supports, changing the result from approximately 444 g to 208 g. This is separate from the vendor-mode time discrepancy. See the upstream report [#16698](https://github.com/OrcaSlicer/OrcaSlicer/issues/16698). Re-import with preserved settings retained normal supports and approximately 444 g. The compatibility reset was added before a fresh slice, never retroactively to a cached toolpath.

## GUI review

Open `best-project.3mf` as a project, not as standalone G-code. The native GUI may require acknowledgment of its customized-preset or modified-G-code warning, especially when the printer vendor is not installed or custom settings are preserved. The conservative difference lists mark explicitly retained settings rather than asserting all of them differ from stock. These safety warnings are not disabled or automatically accepted. Install/select the appropriate official printer preset if it is missing, verify the machine and filament profiles, then re-slice in GUI. An offline estimate is never a certificate that the machine commands are safe. The existing bed-temperature warning on Gothic Castle remains visible.

## Reproducible transport smoke test

After `uv sync --locked --extra mcp`, run from a fresh clone using either a small native local 3MF, with expected filament IDs, or exported compatible profiles. Example paths are placeholders for your real files. A new output folder retains all actual job reports. The generated fixture is an original 12-triangle solid, no private model required.

```powershell
uv run --extra mcp python scripts/smoke_transports.py --fixture sample.3mf --work smoke-two-color --expect-filaments 1 2
uv run --extra mcp python scripts/smoke_transports.py --machine machine.json --process process.json --filament filament.json --work smoke-cube
```

Both modes validate three MCP tools, authenticated loopback REST, out-of-workspace refusal, a real submitted slice, status polling and inspection of the newly generated winner. The `--expect-winner` flag is optional for controlled fixtures. The script does not use ignored development-only files or prior slice results. Physical printer access is not needed.

## Actual GUI acceptance with the correct vendor preset

Both project copies opened in separate OrcaSlicer 2.5.4 GUI instances configured with the bundled Bambu P1S vendor. Preset validation succeeded without manually editing either archive. The sliced `best.3mf` was also opened separately: its GUI window title was `best`, native preset validation succeeded, and no modal window was present. Each received a fresh local **Slice plate** action (not Print plate). The actual G-code headers reported normal 17h 24m 29s, 444.00 g, 1107 layers and tree 0.24 mm 14h 44m 13s, 337.58 g, 814 layers. These match the CLI display precision in both variants. The GUI time discrepancy was vendor classification, not a SlicerX formula error.

| Normal supports | Tree supports, 0.24 mm |
| --- | --- |
| [![Actual GUI, original](assets/bbl-baseline-orca.png)](assets/bbl-baseline-orca.png) | [![Actual GUI, optimized](assets/bbl-optimized-orca.png)](assets/bbl-optimized-orca.png) |

A complete six-candidate CLI comparison with the restored original normal-support profile validated all candidates, selected the combined variant, and reproduced the winner on re-import: 53053.391 s, 337.5787 g and the same protected profile/mesh signatures. Baseline 62669.705 s, 443.9963 g. Estimated reductions: 15.34% time and 23.97% material. The thermal warning is retained. The separate correct-vendor GUI tests are specific to this one-color benchmark; the two-color transport experiment still requires explicit native review if the GUI reports customized G-code. No physical print or printer connection took place.
