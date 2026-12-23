"""MCP stdio server. All filesystem access limited to SLICERX_WORKSPACE."""
from mcp.server.fastmcp import FastMCP
from .jobs import from_environment

def main():
    with from_environment() as jobs:
        server=FastMCP("SlicerX")
        @server.tool()
        def slicerx_submit(input: str, orientations: list[str] | None = None, objective: str = "balanced",
                           machine: str | None=None, process: str | None=None, filament: str | None=None,
                           timeout: int=180, allow_warnings: bool=False, search: str="orientation",
                           budget: int=18, allow_tradeoffs: bool=False) -> dict:
            """Start offline slicing and orientation comparison. Paths are workspace-relative. Never sends a print job."""
            return jobs.submit(input,orientations,objective,machine,process,filament,timeout,allow_warnings,search,budget,allow_tradeoffs)
        @server.tool()
        def slicerx_status(job_id: str) -> dict:
            """Get queued/running/completed job and report. Poll until terminal."""
            return jobs.status(job_id)
        @server.tool()
        def slicerx_inspect(path: str) -> dict:
            """Read and validate a sliced 3MF file inside the workspace."""
            return jobs.inspect(path)
        server.run(transport="stdio")

if __name__=="__main__":main()
