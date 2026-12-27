# Verification

Release 0.1.0 is validated with 29 offline tests and real OrcaSlicer 2.5.4 runs on Windows. The GitHub workflow executes the offline suite only.

- [Expanded search and multiple-object benchmark](docs/verification-expanded.md)
- [Initial engine regression and two-color benchmark](docs/verification.md)
- [Gothic Castle benchmark](docs/benchmark-castle.md)

No physical printer was connected. Print estimates, material use, mesh preservation and safety-policy checks are not a physical print quality guarantee.

## 0.1.1 maintenance release

Documentation, example configuration and branding updates only; optimization algorithms are unchanged. The offline unit tests and packaging are rerun before release. See the [examples guide](examples/README.md) for path configuration.

## Unreleased project round-trip change

- 40 offline tests passed.
- Actual six-candidate Gothic Castle comparison and re-import reproduced the winner; both original and optimized were freshly sliced in the actual GUI with the correct Bambu P1S vendor preset.
- MCP and REST each submitted, polled and inspected a real two-color fixture and a newly generated single-color box.
- [Detailed round-trip report, numerical evidence and screenshots](docs/project-roundtrip.md).
- Physical printing, broad multi-printer verification and multi-plate support remain unverified/not implemented.
