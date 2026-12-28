"""MCP stdio server. All filesystem access limited to SLICERX_WORKSPACE."""
from mcp.server.fastmcp import FastMCP

from .formatters import compact_job, compact_metrics
from .jobs import from_environment


def build_server(jobs) -> FastMCP:
    """Create a FastMCP server bound to an existing Jobs instance."""
    server = FastMCP("SlicerX")

    @server.tool()
    def slicerx_submit(
        input: str,
        orientations: list[str] | None = None,
        objective: str = "balanced",
        machine: str | None = None,
        process: str | None = None,
        filament: str | None = None,
        timeout: int = 180,
        allow_warnings: bool = False,
        search: str = "orientation",
        budget: int = 18,
        allow_tradeoffs: bool = False,
        request_id: str | None = None,
        workers: int = 1,
        warning_policy: str | None = None,
        lock_z: bool = False,
        no_supports: bool = False,
        max_time: float | None = None,
        max_waste: float | None = None,
        allow_adhesion_risk: bool = False,
        allow_non_orthogonal: bool = True,
        multi_plate: str = "auto",
        printer_profile: str | None = None,
        repair: str = "auto",
    ) -> dict:
        """Start offline slicing and orientation comparison. Paths are workspace-relative. Never sends a print job."""
        result = jobs.submit(
            input,
            orientations,
            objective,
            machine,
            process,
            filament,
            timeout,
            allow_warnings,
            search,
            budget,
            allow_tradeoffs,
            request_id=request_id,
            workers=workers,
            warning_policy=warning_policy,
            lock_z=lock_z,
            no_supports=no_supports,
            max_time=max_time,
            max_waste=max_waste,
            allow_adhesion_risk=allow_adhesion_risk,
            allow_non_orthogonal=allow_non_orthogonal,
            multi_plate=multi_plate,
            printer_profile=printer_profile,
            repair=repair,
        )
        return compact_job(result) if isinstance(result.get("report"), dict) else result

    @server.tool()
    def slicerx_status(job_id: str, full: bool = False) -> dict:
        """Get queued/running/completed job and report. Poll until terminal."""
        result = jobs.status(job_id)
        return result if full else compact_job(result)

    @server.tool()
    def slicerx_inspect(path: str, full: bool = False) -> dict:
        """Read and validate a sliced 3MF file inside the workspace."""
        result = jobs.inspect(path)
        return result if full else compact_metrics(result)

    @server.tool()
    def slicerx_doctor() -> dict:
        """Check Python, workspace writability and OrcaSlicer capabilities."""
        return jobs.doctor()

    @server.tool()
    def slicerx_plan(
        input: str,
        orientations: list[str] | None = None,
        objective: str = "balanced",
        machine: str | None = None,
        process: str | None = None,
        filament: str | None = None,
        timeout: int = 180,
        allow_warnings: bool = False,
        search: str = "orientation",
        budget: int = 18,
        allow_tradeoffs: bool = False,
        warning_policy: str | None = None,
        lock_z: bool = False,
        no_supports: bool = False,
        max_time: float | None = None,
        max_waste: float | None = None,
        allow_adhesion_risk: bool = False,
        allow_non_orthogonal: bool = True,
        multi_plate: str = "auto",
        printer_profile: str | None = None,
        repair: str = "auto",
    ) -> dict:
        """Validate workspace inputs and plan candidate slices without executing OrcaSlicer."""
        return jobs.plan(
            input,
            orientations=orientations,
            objective=objective,
            machine=machine,
            process=process,
            filament=filament,
            timeout=timeout,
            allow_warnings=allow_warnings,
            search=search,
            budget=budget,
            allow_tradeoffs=allow_tradeoffs,
            warning_policy=warning_policy,
            lock_z=lock_z,
            no_supports=no_supports,
            max_time=max_time,
            max_waste=max_waste,
            allow_adhesion_risk=allow_adhesion_risk,
            allow_non_orthogonal=allow_non_orthogonal,
            multi_plate=multi_plate,
            printer_profile=printer_profile,
            repair=repair,
        )

    @server.tool()
    def slicerx_verify(target: str, source: str | None = None) -> dict:
        """Verify a workspace job directory or 3MF project artifact."""
        return jobs.verify(target, source)

    @server.tool()
    def slicerx_diff(baseline: str, candidate: str) -> dict:
        """Compare two sliced 3MF plates inside the workspace."""
        return jobs.diff(baseline, candidate)

    return server


def main():
    with from_environment() as jobs:
        build_server(jobs).run(transport="stdio")


if __name__ == "__main__":
    main()
