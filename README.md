# SlicerX

[![Offline tests](https://github.com/TheJarv1s/SlicerX/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/TheJarv1s/SlicerX/actions/workflows/tests.yml)
[![Windows](https://img.shields.io/badge/Platform-Windows-0078D4?logo=windows&logoColor=white)](#requirements)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Version](https://img.shields.io/badge/Version-0.1.1-2e6e52)](CHANGELOG.md)
[![MIT](https://img.shields.io/badge/License-MIT-298C79)](LICENSE)

**English** · [Русский](README.ru.md)

![SlicerX logo and studio render of the real benchmark model](docs/assets/cover.png)

Optimize 3D print preparation with real OrcaSlicer slicing, rather than a heuristic filament or duration calculator. Compare orientation, layout, supports and selected process settings through a local CLI, MCP server or authenticated loopback REST API. Every recommendation is backed by a sliced project and checked against the baseline. No physical printer connection is required.

## Real benchmark: Gothic Castle

| Before — normal supports | After — tree supports |
| --- | --- |
| [![OrcaSlicer Preview: baseline](docs/assets/before-orca.png)](docs/assets/before-orca-full.png) | [![OrcaSlicer Preview: optimized](docs/assets/after-orca.png)](docs/assets/after-orca-full.png) |

Actual OrcaSlicer Preview screenshots after two new GUI slices of separate test copies. Green = supports. Click either for the full window, including the displayed positive material totals and times.

| GUI re-slice | Estimated time | Total PETG | Supports |
| --- | ---: | ---: | ---: |
| Normal supports, 0.20 mm | 18h 43m | 444.00 g | 236.41 g |
| Tree supports, 0.24 mm | **17h 38m** | **337.58 g** | **126.52 g** |

**24.0% less filament and 5.8% less estimated time (1h 05m)** in the GUI repeat. Original CLI comparison estimated 444.0 → 337.6 g and 17h 24m → 14h 44m; the GUI takes longer and is the more conservative public result. A separate CLI run at 0.20 mm using tree supports saved 22.9% material. GUI test copies needed an explicit relative-extrusion counter reset at each layer for project validation and were re-sliced; original files are unchanged. These remain analytical estimates, not physical measurements. Review the stock printer profile and all warnings before printing. [Complete CLI and GUI benchmark and limitations](docs/benchmark-castle.md).

## Interfaces

| Interface | Best for |
| --- | --- |
| **CLI** | Repeatable experiments and JSON reports |
| **MCP** | Local automation and agent workflows |
| **HTTP** | Local applications through authenticated REST |

## Requirements

- Windows, Python 3.12+ and [uv](https://docs.astral.sh/uv/).
- [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer/releases) installed separately. Live tests used **2.5.4**, with `--export-statistics` support. No Orca executable or profiles are bundled.
- STL with three complete exported JSON presets, or a supported single-plate native project 3MF with embedded settings.

SlicerX is independent of OrcaSlicer and Bambu Lab. It invokes the installed slicer as a separate process.

## How it works

The same model and effective print profiles are sliced in a bounded set of orientations (original, X ±90/180°, Y ±90°). Every candidate is evaluated using **actual slicer statistics**: duration, total grams, model/support/prime tower/flush grams, filament changes. Projects with missing G-code, skipped geometry, out-of-bed geometry, missing filament data, changed profiles, changed mesh/paint signatures or inconsistent dimensions are rejected. For project 3MF, SlicerX changes the whole build-instance transform in a private copy, preserving the relative placement of colored components. For STL it uses native slicer rotation with mandatory grounding. There is no mesh decimation.

The output directory must not exist; the input is hashed before and after the operation. Each candidate gets its own data directory and logs. A recommendation is chosen only relative to a valid baseline. Warnings are preserved, and by default no warned candidate is recommended. `--allow-warnings` is for explicitly requested analytical comparison, **not an authorization or certificate to print**.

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

Output: `report.json`, `report.md`, per-orientation archives/logs, and `best.3mf` (sliced evidence) plus `best-project.3mf` (editable project without cached G-code/statistics) only if a candidate passes policy. Open the editable project in OrcaSlicer with the matching printer vendor; review native profile warnings. See [project round-trip compatibility and estimates](docs/project-roundtrip.md). Exit 0: recommendation; 3: comparison complete, no recommended candidate; 2: invalid input or infrastructure error.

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

Tools: `slicerx_submit` (returns job ID), `slicerx_status` (poll), `slicerx_inspect` (verified slice metrics). One local job at a time; at most 8 active/queued. Separate workspace-owned output directory .slicerx-jobs. Completed reports are persisted; running jobs are not automatically restarted. No printer connectivity or external HTTP endpoint.

## REST API

```powershell
$env:SLICERX_WORKSPACE=(Resolve-Path -LiteralPath (Read-Host 'Existing models folder')).Path; $env:SLICERX_API_TOKEN=[guid]::NewGuid().ToString('N'); uv run python -m slicerx.rest
```

The server is opt-in and listens only on 127.0.0.1:8766. Bearer token is required. Endpoints: GET /health, POST /jobs, GET /jobs/{id}, POST /inspect. Example body for POST /jobs (replace the relative model filename): {"input":"part.3mf","orientations":["original","x90","x-90"],"objective":"balanced"}. No browser origins, no arbitrary output paths or command parameters. Run one transport instance per workspace for this release. Job state shared in-process, not across separately launched processes; completed report is reusable on disk.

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

29 offline tests cover selection, archive and geometry validation, tuning policy and workspace boundaries. The CLI, MCP and REST routes have also been exercised with real OrcaSlicer slices on Windows (see [verification](VERIFICATION.md)). GitHub Actions runs offline tests, not live slicing. [Changelog](CHANGELOG.md) · [MIT License](LICENSE).
