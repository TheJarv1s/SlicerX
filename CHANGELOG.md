# Changelog

## [Unreleased]

- Preserve embedded 3MF settings during OrcaSlicer re-import; reject protected-setting drift even in the baseline.
- Reject embedded external post-processing commands before offline slicing.
- Normalize missing relative-extrusion layer resets in a working copy and re-slice before ranking if an STL import first produces an incompatible project.
- Export a cache-free editable `best-project.3mf` alongside the original sliced evidence.
- Document and reproduce the Bambu-versus-generic estimator discrepancy; keep all native safety warnings.
- Make MCP/REST smoke tests independent of ignored development fixtures, with a choice of explicit 3MF or a generated box.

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
