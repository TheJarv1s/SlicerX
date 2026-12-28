# SlicerX

[![Offline tests](https://github.com/TheJarv1s/SlicerX/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/TheJarv1s/SlicerX/actions/workflows/tests.yml)
[![Windows](https://img.shields.io/badge/Platform-Windows-0078D4?logo=windows&logoColor=white)](#requirements)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Version](https://img.shields.io/badge/Version-0.5.0-2e6e52)](CHANGELOG.md)
[![MIT](https://img.shields.io/badge/License-MIT-298C79)](LICENSE)

**English** · [Русский](README.ru.md)

![SlicerX logo and studio render of the real benchmark model](docs/assets/cover.png)

Optimize 3D print preparation with real OrcaSlicer slicing, rather than a heuristic filament or duration calculator. Compare orientation, layout, supports and selected process settings through a local CLI, MCP server or authenticated loopback REST API. Every recommendation is backed by a sliced project and checked against the baseline. No physical printer connection is required.

## Real benchmark: Gothic Castle

| Before — normal supports | After — tree supports |
| --- | --- |
| [![OrcaSlicer Preview: baseline](docs/assets/before-orca.png)](docs/assets/before-orca-full.png) | [![OrcaSlicer Preview: optimized](docs/assets/after-orca.png)](docs/assets/after-orca-full.png) |

Actual OrcaSlicer Preview screenshots after two new GUI slices of separate test copies. Green = supports. Click either for the full window, including the displayed positive material totals and times.

| Bambu-mode CLI / GUI | Estimated time | Total PETG | Supports | Layers |
| --- | ---: | ---: | ---: | ---: |
| Normal supports, 0.20 mm | 17h 24m 29s | 444.00 g | 236.41 g | 1107 |
| Tree supports, 0.24 mm | **14h 44m 13s** | **337.58 g** | **126.52 g** | 814 |

**24.0% less filament (23.97%) and 15.3% less estimated time (15.34%)** in both OrcaSlicer 2.5.4 CLI and GUI with the matching Bambu P1S vendor preset (`62669.7 s -> 53053.4 s`, `444.00 g -> 337.58 g`). Earlier generic-mode GUI preview without the matching vendor preset reported `18h 43m -> 17h 38m` (**−5.8% time**, same **−24.0% material**); see [project round-trip compatibility](docs/project-roundtrip.md) and [complete CLI and GUI benchmark](docs/benchmark-castle.md). A separate CLI run at 0.20 mm using tree supports saved 22.9% material. These remain analytical estimates, not physical measurements. Review the stock printer profile and all warnings before printing.

## Live OrcaSlicer 2.5.5 Preview Benchmarks (Before / After)

Actual OrcaSlicer 2.5.5 Preview captures (`Before` top, `After` bottom) showing sliced toolpaths, supports, prime towers and native slicer statistics at full panel width.

| Case | Printer / Objective | Before (`original`) | After (candidate) | Time | Total filament | Key delta |
| --- | --- | --- | --- | ---: | ---: | --- |
| **Knitted Duck** | P1S · `low-waste` | `5h 21m`, `88.8 g`, `113` changes | `x90` (winner): `3h 54m`, `65.4 g`, `65` changes | **−26.9%** | **−26.3%** | AMS waste `50.9 → 24.0 g` (**−52.8%**); `ams-flush-multiplier` (`review_alternative`): `3h 50m` (−28.2%), `62.1 g` (−30.1%) |
| **AMS.3mf** | A1 · `low-waste` | `14h 10m`, `215.5 g`, `380` changes | `combo-flush-multiplier+flush-support` (`review_alternative`): `12h 25m`, `163.4 g`, `341` changes | **−12.4%** | **−24.2%** | AMS waste `158.7 → 102.4 g` (**−35.5%**, `flush_multiplier: 0.8`, `flush_into_support: 1`) |
| **Quadrapod** | P1S · `balanced` | `1h 29m`, `24.4 g`, `normal(auto)`, `0.20 mm` | `combo-support-tree+layer-024` (`review_alternative`): `0h 52m`, `10.4 g`, `tree(auto)`, `0.24 mm` | **−41.7%** | **−57.6%** | Supports `21.5 → 7.4 g` (**−65.7%**, single-color) |
| **Multi-Plate Split**\* | P1S · `low-waste` | `4h 57m`, `48.9 g`, `176` changes, `1` plate | `multi-plate-split` (`review_required`): `0h 42m`, `16.3 g`, `0` changes, `2` plates | **−86.0%** | **−66.6%** | AMS waste `32.4 → 0.0 g` (**−100.0%**); Plate 1 `0h 18m` / `9.0 g`, Plate 2 `0h 23m` / `7.4 g` |

> \* **Note on Multi-Plate Split:** this is a controlled 2-object multicolor test scene demonstrating automatic splitting across 2 plates (`--multi-plate auto`, `review_required`).

### Quadrapod (`combo-support-tree+layer-024`)

![Quadrapod before and after in OrcaSlicer 2.5.5 Preview](docs/assets/v05-quadrapod-orca-gui.jpg)

### Knitted Duck (`x90` winner)

![Knitted Duck before and after in OrcaSlicer 2.5.5 Preview](docs/assets/v05-knitted-duck-orca-gui.jpg)

<details>
<summary>AMS.3mf — <code>combo-flush-multiplier+flush-support</code> (Bambu Lab A1, AMS waste −35.5%)</summary>

![AMS.3mf before and after in OrcaSlicer 2.5.5 Preview](docs/assets/v05-ams-combo-orca-gui.jpg)

</details>

<details>
<summary>Multi-Plate Split — controlled 2-object AMS scene (<code>--multi-plate auto</code>, <code>review_required</code>, 2 plates)</summary>

![Multi-Plate Split before and after in OrcaSlicer 2.5.5 Preview](docs/assets/v05-multi-plate-split-orca-gui.jpg)

</details>

## Interfaces

| Interface | Best for |
| --- | --- |
| **AXI CLI** | Agent-facing discovery, compact TOON/JSON reports, and idempotent two-phase runs ([guide](docs/axi-cli.md)) |
| **MCP** | Local automation and agent workflows (7 tools) |
| **HTTP** | Local applications through authenticated loopback REST |

## Requirements

- Windows, Python 3.12+ and [uv](https://docs.astral.sh/uv/).
- [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer/releases) installed separately. Live tests used **2.5.4+** and **2.5.5**, with `--export-statistics` support. No Orca executable or profiles are bundled.
- STL with three complete exported JSON presets, or a supported single-plate native project 3MF with embedded settings.

SlicerX is independent of OrcaSlicer and Bambu Lab. It invokes the installed slicer as a separate process.

## How it works

The same model and effective print profiles are sliced in a bounded set of orientations (original, X ±90/180°, Y ±90°). Every candidate is evaluated using **actual slicer statistics**: duration, total grams, model/support/prime tower/flush grams, filament changes. Projects with missing G-code, skipped geometry, out-of-bed geometry, missing filament data, changed profiles, changed mesh/paint signatures or inconsistent dimensions are rejected. For project 3MF, SlicerX changes the whole build-instance transform in a private copy, preserving the relative placement of colored components. For STL it uses native slicer rotation with mandatory grounding. There is no mesh decimation.

The output directory must not exist; the input is hashed before and after the operation. Each candidate gets its own data directory and logs. A recommendation is chosen only relative to a valid baseline. Warnings are preserved, and by default `--warning-policy no-new` allows warnings inherited from the baseline while blocking any candidate that introduces a new warning (`strict` blocks all warnings; `allow` permits all for analytical comparison). `--allow-warnings` is a compatibility alias for `--warning-policy allow`, **not an authorization or certificate to print**.

The balanced objective minimizes the sum of time and total weight normalized to the original orientation. Other objectives: time, material, waste (flush + prime tower). The results are estimates, not actual elapsed print times or strength tests. A lower score can have poorer surface finish or mechanical strength; inspect the saved project in Orca before printing.

## Install / run locally

With Python 3.12+ and uv:
```powershell
git clone https://github.com/TheJarv1s/SlicerX.git
cd SlicerX
uv sync --locked --extra mcp
uv run slicerx --help
```

**Paths in these examples:** run the CLI commands from the cloned SlicerX folder after `cd SlicerX`. The filenames `part.3mf`, `part.stl`, and `machine.json` / `process.json` / `filament.json` are examples – replace them with your existing model or exported presets. You can use relative paths (relative to the current directory) or your own absolute Windows paths. Quote paths containing spaces. The output folder must not already exist. No particular drive letter or installation directory is required.

A native Orca or Bambu-format project 3MF with embedded print settings:
```powershell
uv run slicerx optimize ".\part.3mf" --out ".\comparison-01" --objective balanced
```

An STL with three complete exported JSON presets (machine, process, filament), including the matching plate type in the process configuration:
```powershell
uv run slicerx optimize ".\part.stl" --out ".\comparison-02" --machine ".\machine.json" --process ".\process.json" --filament ".\filament.json"
```

`--orca` can set an exact executable. Otherwise the Windows installed Orca program is selected, then an optional locally provisioned portable copy, then PATH. A compatible build with `--export-statistics` is required. No cloud API keys or subscription.

Output: `report.json`, `report.md`, per-orientation archives/logs, and `best.3mf` (sliced evidence) plus `best-project.3mf` (editable project without cached G-code/statistics) only if a candidate passes policy. By default, CLI stdout uses **compact TOON** format for token efficiency; pass `--format json` for JSON and `--full` for complete embedded profiles and geometry hashes. Open the editable project in OrcaSlicer with the matching printer vendor; review native profile warnings. See [project round-trip compatibility and estimates](docs/project-roundtrip.md). Exit codes: `0` recommendation, `3` comparison complete with no recommended candidate, `2` invalid input/conflict/infrastructure error, `4` `outcome-unknown`.

## AXI CLI

SlicerX 0.5.0 ships an agent-ergonomic CLI built for shell automation (prepared for the `axi.md` community catalog; not officially certified). See [docs/axi-cli.md](docs/axi-cli.md) for exit codes, HTTP status mappings, safety guarantees, and a PowerShell workflow.

- Discovery: `slicerx` / `slicerx home`, `slicerx --version`, `slicerx doctor`, `slicerx operations [--query <term>]`, `slicerx schema <operation>`.
- Smart Stage 1 & constraints: single-pass 6-orientation + non-orthogonal SO(3) planar face (`face-1`, `face-2`) pre-ranker (`is_multicolor` + `multicolor_slices` along X/Y/Z for painted and multi-part AMS `.3mf` projects), `--objective {balanced,fast,cheap,low-waste,strong}` (aliases `time`, `material`, `waste`, `strength`), `--lock-z`, `--no-supports`, `--max-time <sec>`, `--max-waste <g>`, `--no-non-orthogonal`, `--printer-profile <name|auto>`, `--repair {auto,always,off}`, `--multi-plate {auto,off}` (default `auto`).
- First-layer adhesion gating: streaming layer-1 G-code parser classifies `adhesion_risk` (`low`/`medium`/`high`, including `support_cradled` across single and multi-plate archives), blocks *new* `high` risk unless `--allow-adhesion-risk` is set, and auto-adds review-only `adhesion-brim` rescue candidate in Stage 2 when risk is `medium` or `high`.
- Two-phase execution & receipts: `slicerx plan ... --save-plan plan.json`, then `slicerx execute --plan plan.json --out <new-dir> --confirm --request-id <id>` (atomic `at-most-once` receipts, `--workers 1..4` parallel slicing, `--warning-policy {no-new,strict,allow}`).
- Inspection, export & queue: `slicerx inspect <file>`, `slicerx verify <target> [--source <input>]`, `slicerx diff <baseline> <candidate>`, `slicerx export-candidate <run_dir> <candidate> [--out <path.3mf>]`, `slicerx jobs list|status|receipt`.
- Review alternatives, multi-object & multi-plate AMS optimization: Stage 2 evaluates per-object orientations (`items-best-orient`), generates `multi-plate-split` (`group: "plate"`, `review: yes`) for mixed/distinct-filament AMS scenes, adds verified levers (`ams-flush-support`, `ams-flush-infill`, `ams-flush-multiplier`, `ams-tower-compact`, `strong-walls`, `strong-infill`, `infill-light`), and auto-combines the top 2 compatible improving levers (`combo-*`). When `--allow-tradeoffs` is off and a valid `review: yes` candidate strictly beats the current winner (or baseline), `report.json`, compact JSON, TOON, `report.md`, MCP `slicerx_status`, and REST `GET /jobs/{id}` highlight `review_alternative` so you can export it with `slicerx export-candidate` without re-slicing.
- Output flags: default compact **TOON**, `--format json` for raw JSON, `--full` for complete profiles/hashes/reports.

```powershell
uv run slicerx optimize ".\part.3mf" --out ".\comparison-01" --format json --workers 2
```

## MCP stdio

Set `SLICERX_WORKSPACE` to an existing folder containing your models. Every model/preset path passed to MCP is relative to that workspace, not necessarily to the SlicerX installation. The optional MCP SDK is installed via the extra above.

**Recommended:** generate the configuration with your actual paths automatically. Run this from the cloned SlicerX folder after `uv sync --locked --extra mcp`. When prompted, enter the path to your existing model folder. Copy the resulting JSON into your MCP client's configuration (merge the `slicerx` entry if other servers are already configured).

```powershell
$root=(Get-Location).Path; $workspace=(Resolve-Path -LiteralPath (Read-Host 'Existing models folder')).Path; @{mcpServers=@{slicerx=@{command=(Join-Path $root '.venv\Scripts\python.exe');args=@('-m','slicerx.mcp_server');env=@{SLICERX_WORKSPACE=$workspace}}}} | ConvertTo-Json -Depth 6
```

**Manual example (replace both paths):** `C:\path\to\SlicerX` is a placeholder for your installation, and `C:\path\to\models` is a placeholder for your existing model folder. JSON escapes Windows backslashes as `\\`; the actual filesystem path uses a single `\`.

```json
{
  "mcpServers": {
    "slicerx": {
      "command": "C:\\path\\to\\SlicerX\\.venv\\Scripts\\python.exe",
      "args": ["-m", "slicerx.mcp_server"],
      "env": {"SLICERX_WORKSPACE": "C:\\path\\to\\models"}
    }
  }
}
```

Tools (7): `slicerx_submit` (returns job ID), `slicerx_status` (poll; compact by default, `full=True` for full report), `slicerx_inspect` (verified slice metrics; compact by default, `full=True` for full profile), `slicerx_doctor`, `slicerx_plan`, `slicerx_verify`, and `slicerx_diff`. One local job at a time; at most 8 active/queued. Separate workspace-owned output directory `.slicerx-jobs`. Completed reports are persisted; running jobs are not automatically restarted. No printer connectivity or external HTTP endpoint.

## REST API

```powershell
$env:SLICERX_WORKSPACE=(Resolve-Path -LiteralPath (Read-Host 'Existing models folder')).Path; $env:SLICERX_API_TOKEN=[guid]::NewGuid().ToString('N'); uv run python -m slicerx.rest
```

The server is opt-in and listens only on `127.0.0.1:8766`. Bearer token is required (browser `Origin` headers rejected with `403`). Endpoints: `GET /health`, `GET /doctor`, `GET /jobs`, `GET /jobs/{id}`, `POST /jobs` (supports `Idempotency-Key` header; `400` on body mismatch, `409` on conflict/`outcome-unknown`), `POST /inspect`, `POST /plan`, `POST /verify`, `POST /diff`. Responses are compact by default; append `?full=1` on `GET /jobs`, `GET /jobs/{id}`, `POST /inspect`, or `POST /jobs` for full payloads. Example body for `POST /jobs` (replace the relative model filename): `{"input":"part.3mf","orientations":["original","x90","x-90"],"objective":"balanced"}`. No arbitrary output paths or command parameters. Run one transport instance per workspace for this release. Job state shared in-process, not across separately launched processes; completed report is reusable on disk.

## Expanded search

`--search full` runs a bounded orientation stage and explores the best measured orientation with layout, support and settings variants. Other modes: `layout`, `supports`, `settings`, or legacy `orientation`. `--budget` (1–32) bounds the total number of actual slices. Each candidate gets a separate folder. `full` may test a combined support/settings candidate if both independent variants were measured and budget remains.

- Layout: permit planar rotations during native arrangement, compare by-object sequential mode (review only), rotate individual build instances as entire rigid assemblies. Automatic arrangement is the baseline; no unverified head-clearance override.
- Supports: compare normal and tree automatic supports without disabling support.
- Settings: compare 0.24 mm layer on 0.4 mm nozzle / 0.20 mm base, alternative infill pattern at the original density, and purge into infill on multicolor projects. Walls, density and shell counts stay unchanged. These variants require explicit `--allow-tradeoffs` to rank because strength, details, surface appearance and support removal cannot be certified by slicing.
- Validate actual effective settings, part metadata digest, mesh/paint signatures, object counts, used filaments, dimensions and rigid geometric moments. A new warning relative to the original excludes a variant even with `--allow-warnings`; that flag permits only baseline warnings for analytical comparison.
- JSON now includes search mode, budget, Pareto options, review flags, overrides, and binary STL import triangle counts. All comparisons are limited to one plate and six global quarter-turn orientations, with per-object trials for the first two printable instances.

Example (native 3MF): `uv run slicerx optimize model.3mf --out runs/expanded-01 --search full --budget 12 --objective balanced`. Add `--allow-tradeoffs` only when explicitly comparing quality-affecting alternatives; use `--search supports` to hold layer height and infill fixed. MCP `slicerx_submit` and REST POST `/jobs` accept `search`, `budget`, and `allow_tradeoffs` as fields.

## Current limitations / next milestones

- Supports single-plate native project 3MF, or STL with explicit profiles, global and bounded individual rotations. It rejects rather than guesses when multi-plate, unsupported projects or missing slice statistics occur.
- Expanded mode varies only the documented allowlisted settings. It does not change walls, density, nozzle, temperature, purge matrix, fuzzy skin or seams; it is not a general parameter optimizer. It does not silently simplify models. Orca may remove or repair triangles while importing an STL; the report records input and baseline counts.
- Geometry is independently checked in the output archive. The current checks cannot certify adhesion, load strength, overhang finish, or all arbitrary 3MF extension semantics. A physical print is required for such validation.
- OrcaSlicer 2.3.2 crashed on the stock P1S CLI path; 2.5.4 succeeded. Some built-in source profile/bed combinations generated a temperature warning. The engine also exhibited color-loss on one synthetic assembly with incomplete filament variant metadata; SlicerX explicitly rejects mismatched layer-vs-G-code filament lists. A properly configured native multicolor project is required.
- Do not feed untrusted arbitrary G-code or slicer profiles. Inputs may have custom embedded G-code; SlicerX only slices locally and never transmits it.
- First follow-ups: imported profile resolver/current preset capture, larger multi-plate benchmarks, independent GUI parity checks, adaptive AMS-aware layout search across additional instances, reproducible regression corpus, and release packaging.

```powershell
uv run python -m unittest discover -s tests -v
```

## Verification & license

131 offline tests cover selection, archive and geometry validation, color-aware 6-orientation pre-ranking, constraints (`--lock-z`, `--no-supports`, `--max-time`, `--max-waste`), first-layer G-code adhesion analysis and auto `adhesion-brim`, AMS Stage 2 optimization (`ams-flush-support`, `ams-flush-infill`, `ams-flush-multiplier`), rotated 3MF grounding and in-plane Z-rotation checks, warning policies (`no-new`, `strict`, `allow`), `review_alternative` highlighting, `export-candidate`, round-trip compatibility, tuning policy, TOON/JSON formatters, AXI CLI exit codes, atomic request receipts, workspace boundaries, MCP tools, and loopback REST endpoints. The CLI, MCP and REST routes have also been exercised with real OrcaSlicer slices on Windows (see [verification](VERIFICATION.md)). GitHub Actions runs offline tests, not live slicing. [Changelog](CHANGELOG.md) · [MIT License](LICENSE).
