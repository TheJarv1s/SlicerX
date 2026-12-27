# Verification

Release 0.3.0 is validated with **104 offline unit tests** (zero `ResourceWarning`s) covering selection, archive and geometry validation, rotated 3MF grounding and in-plane Z-rotation checks, `--warning-policy {no-new,strict,allow}`, `review_alternative` highlighting, `slicerx export-candidate`, round-trip compatibility, tuning policy, compact TOON/JSON formatters, AXI CLI discovery and exit codes, atomic request receipts, workspace boundaries, MCP tool registration, and loopback REST endpoints. The GitHub workflow executes the offline suite only.

- [AXI CLI specification and safety guarantees](docs/axi-cli.md)
- [Project round-trip compatibility and Bambu-mode GUI verification](docs/project-roundtrip.md)
- [Expanded search and multiple-object benchmark](docs/verification-expanded.md)
- [Initial engine regression and two-color benchmark](docs/verification.md)
- [Gothic Castle benchmark](docs/benchmark-castle.md)

No physical printer was connected. Print estimates, material use, mesh preservation and safety-policy checks are not a physical print quality guarantee.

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
