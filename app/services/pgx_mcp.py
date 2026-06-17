"""MCP client for the external pharmacogenomics server (BioMCP).

This is the "MCP to external servers" layer. It connects ChatClinic (as an MCP
*client*) to BioMCP (an external MCP *server* fronting CPIC / PharmGKB / NCBI),
and turns the deterministic ``gene_drug_queries`` produced by
``plugins.pgx_detect_tool`` into live CPIC dosing/guideline evidence.

Transport: stdio. The BioMCP server is spawned as a child process
(``biomcp mcp``) by this client, so collaborators only need ``biomcp-cli``
installed (it is pinned in environment.yml / requirements.txt) — there is no
separate server process to start or port to configure.

BioMCP exposes a single router tool named ``biomcp`` that accepts one argument,
``command`` (the BioMCP CLI grammar). PGx guidance is fetched with
``search pgx -g <gene> -d <drug>`` and returned as markdown, which is suitable
for injection into the grounded-chat context.

Note: BioMCP makes outbound HTTPS calls to CPIC/PharmGKB/NCBI at query time, so
the host running this client must have internet access.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import shlex
from typing import Any

# How to launch the external server. Overridable via env for deployments that
# ship BioMCP elsewhere (e.g. a wrapper script) without code changes.
BIOMCP_COMMAND = os.getenv("BIOMCP_COMMAND", "biomcp")
BIOMCP_ARGS = os.getenv("BIOMCP_ARGS", "mcp").split()
BIOMCP_TIMEOUT_SECONDS = float(os.getenv("BIOMCP_TIMEOUT_SECONDS", "60"))

# The single router tool BioMCP exposes over MCP.
_ROUTER_TOOL = "biomcp"


class PgxMcpError(RuntimeError):
    """Raised when the external PGx server cannot be reached or used."""


def _pgx_command(gene: str, drug: str) -> str:
    return f"search pgx -g {shlex.quote(str(gene))} -d {shlex.quote(str(drug))}"


def _content_to_text(content: Any) -> str:
    parts: list[str] = []
    for chunk in content or []:
        text = getattr(chunk, "text", None)
        parts.append(text if text is not None else str(chunk))
    return "\n".join(parts).strip()


async def _lookup_async(
    queries: list[dict[str, str]],
    *,
    command: str,
    args: list[str],
    timeout: float,
) -> list[dict[str, Any]]:
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise PgxMcpError(
            "The 'mcp' package is required for PGx external lookups. "
            "Install it via environment.yml / requirements.txt."
        ) from exc

    params = StdioServerParameters(command=command, args=args)
    results: list[dict[str, Any]] = []
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout)
                # One session, all queries -> a single child process is spawned.
                for query in queries:
                    gene, drug = query["gene"], query["drug"]
                    cmd = _pgx_command(gene, drug)
                    entry: dict[str, Any] = {"gene": gene, "drug": drug, "command": cmd}
                    try:
                        response = await asyncio.wait_for(
                            session.call_tool(_ROUTER_TOOL, {"command": cmd}),
                            timeout,
                        )
                        entry["ok"] = not bool(response.isError)
                        entry["markdown"] = _content_to_text(response.content)
                    except Exception as call_exc:  # noqa: BLE001 - per-query isolation
                        entry["ok"] = False
                        entry["error"] = str(call_exc)
                    results.append(entry)
    except PgxMcpError:
        raise
    except FileNotFoundError as exc:
        raise PgxMcpError(
            f"Could not launch the BioMCP server ('{command}'). "
            "Is biomcp-cli installed and on PATH?"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - surface a clean error to callers
        raise PgxMcpError(f"PGx MCP session failed: {exc}") from exc
    return results


def _run_sync(coro: Any) -> Any:
    """Run an async coroutine from either a sync or an already-async context."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None and running.is_running():
        # Called from within an event loop (e.g. an async FastAPI handler):
        # offload to a worker thread that owns its own loop.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(coro)).result()
    return asyncio.run(coro)


def lookup_pgx(
    queries: list[dict[str, str]],
    *,
    command: str | None = None,
    args: list[str] | None = None,
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    """Fetch CPIC/PharmGKB guidance for each ``{"gene", "drug"}`` query.

    Returns one result dict per query with ``ok`` and either ``markdown`` (the
    CPIC guidance) or ``error``. Raises :class:`PgxMcpError` only for failures
    that abort the whole session (server unreachable, mcp missing).
    """
    if not queries:
        return []
    return _run_sync(
        _lookup_async(
            queries,
            command=command or BIOMCP_COMMAND,
            args=args if args is not None else BIOMCP_ARGS,
            timeout=timeout or BIOMCP_TIMEOUT_SECONDS,
        )
    )


def _recommendations_command(gene: str) -> str:
    return f"get pgx {shlex.quote(str(gene))} recommendations"


def _extract_table(markdown: str, section_header: str) -> list[list[str]]:
    """Extract data rows of the markdown table under a '## <section_header>' heading."""
    rows: list[list[str]] = []
    in_section = False
    seen_header = False
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            in_section = section_header.lower() in stripped.lower()
            seen_header = False
            continue
        if not in_section or not stripped.startswith("|"):
            continue
        if "---" in stripped:
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if not seen_header:
            seen_header = True  # first '|' row is the column header
            continue
        rows.append(cells)
    return rows


def _parse_interactions(markdown: str) -> list[dict[str, str]]:
    # columns: Drug | Gene | CPIC Level | PGx Testing
    out: list[dict[str, str]] = []
    for cells in _extract_table(markdown, "Interactions (CPIC)"):
        if len(cells) >= 4:
            out.append({"drug": cells[0], "gene": cells[1], "cpic_level": cells[2], "pgx_testing": cells[3]})
    return out


_NO_REC_VALUES = {"", "-", "n/a", "no recommendation"}


def _parse_recommendations(markdown: str) -> list[dict[str, str]]:
    # columns: Drug | Phenotype | Activity Score | Recommendation | Classification
    out: list[dict[str, str]] = []
    for cells in _extract_table(markdown, "Recommendations (CPIC)"):
        if len(cells) >= 5:
            out.append(
                {
                    "drug": cells[0],
                    "phenotype": cells[1],
                    "activity_score": cells[2],
                    "recommendation": cells[3],
                    "classification": cells[4],
                }
            )
    return out


async def _fetch_pgx_async(
    drugs: list[str],
    *,
    command: str,
    args: list[str],
    timeout: float,
) -> dict[str, dict[str, Any]]:
    """For each drug, fetch `get pgx <drug> recommendations` and parse the CPIC
    interaction levels (per gene) and the phenotype-keyed dosing recommendations.

    Drug-keyed (not gene-keyed) because CPIC stores some drug recommendations
    (e.g. clopidogrel) under the drug rather than the gene view.
    """
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise PgxMcpError("The 'mcp' package is required for PGx external lookups.") from exc

    params = StdioServerParameters(command=command, args=args)
    per_drug: dict[str, dict[str, Any]] = {}
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout)
                for drug in drugs:
                    cmd = _recommendations_command(drug)
                    try:
                        response = await asyncio.wait_for(
                            session.call_tool(_ROUTER_TOOL, {"command": cmd}), timeout
                        )
                        markdown = _content_to_text(response.content)
                        per_drug[drug.lower()] = {
                            "interactions": _parse_interactions(markdown),
                            "recommendations": _parse_recommendations(markdown),
                        }
                    except Exception as call_exc:  # noqa: BLE001 - per-drug isolation
                        per_drug[drug.lower()] = {"interactions": [], "recommendations": [], "error": str(call_exc)}
    except PgxMcpError:
        raise
    except FileNotFoundError as exc:
        raise PgxMcpError(
            f"Could not launch the BioMCP server ('{command}'). Is biomcp-cli installed and on PATH?"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise PgxMcpError(f"PGx MCP session failed: {exc}") from exc
    return per_drug


def lookup_drug_recommendations(
    drug: str,
    *,
    command: str | None = None,
    args: list[str] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Fetch `get pgx <drug> recommendations` for a single drug via BioMCP.

    Returns ``{"interactions": [...], "recommendations": [...]}`` (phenotype-keyed
    CPIC dosing). Raises :class:`PgxMcpError` if the server is unreachable.
    """
    per_drug = _run_sync(
        _fetch_pgx_async(
            [drug],
            command=command or BIOMCP_COMMAND,
            args=args if args is not None else BIOMCP_ARGS,
            timeout=timeout or BIOMCP_TIMEOUT_SECONDS,
        )
    )
    return per_drug.get(drug.lower(), {"interactions": [], "recommendations": []})


def enrich_detection(
    detection: dict[str, Any],
    *,
    command: str | None = None,
    args: list[str] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Attach live CPIC data to a ``pgx_detect_tool`` detection result.

    For each actionable gene, queries BioMCP `get pgx <gene> recommendations`
    once. Populates ``cpic_guidance`` (per gene-drug CPIC level/testing) and
    attaches phenotype-matched dosing ``recommendations`` to each finding.
    """
    detected = detection.get("detected", [])
    drugs = sorted({q["drug"] for q in detection.get("gene_drug_queries", [])})
    per_drug = _run_sync(
        _fetch_pgx_async(
            drugs,
            command=command or BIOMCP_COMMAND,
            args=args if args is not None else BIOMCP_ARGS,
            timeout=timeout or BIOMCP_TIMEOUT_SECONDS,
        )
    )

    # Per gene-drug CPIC level/testing summary (from each drug's interaction table).
    guidance: list[dict[str, Any]] = []
    for query in detection.get("gene_drug_queries", []):
        interactions = per_drug.get(query["drug"].lower(), {}).get("interactions", [])
        hit = next((r for r in interactions if r["gene"].lower() == query["gene"].lower()), None)
        guidance.append(
            {
                "gene": query["gene"],
                "drug": query["drug"],
                "ok": hit is not None,
                "cpic_level": hit["cpic_level"] if hit else None,
                "pgx_testing": hit["pgx_testing"] if hit else None,
                "error": None if hit else "no CPIC interaction returned",
            }
        )

    # Phenotype-matched dosing recommendations attached to each finding.
    for finding in detected:
        matched: list[dict[str, Any]] = []
        if finding.get("actionable"):
            phenotype = (finding.get("phenotype") or "").strip().lower()
            seen: set[tuple[str, str]] = set()
            for drug in finding.get("drugs", []):
                for row in per_drug.get(drug.lower(), {}).get("recommendations", []):
                    if not phenotype or row["phenotype"].strip().lower() != phenotype:
                        continue
                    if row["drug"].lower() != drug.lower():
                        continue
                    rec_text = (row.get("recommendation") or "").strip()
                    classification = (row.get("classification") or "").strip()
                    # Drop empty / "No recommendation" rows; dedup identical text.
                    if rec_text.lower() in _NO_REC_VALUES or classification.lower() == "no recommendation":
                        continue
                    key = (drug.lower(), rec_text)
                    if key in seen:
                        continue
                    seen.add(key)
                    matched.append({"gene": finding["gene"], **row})
        # Strongest guidance first, capped to keep the card readable.
        _priority = {"strong": 0, "moderate": 1, "optional": 2}
        matched.sort(key=lambda r: _priority.get((r.get("classification") or "").strip().lower(), 3))
        finding["recommendations"] = matched[:4]

    detection["cpic_guidance"] = guidance
    detection["cpic_source"] = "BioMCP (CPIC/PharmGKB) via MCP stdio"
    return detection
