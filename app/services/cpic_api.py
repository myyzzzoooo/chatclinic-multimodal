"""CPIC public REST API client (api.cpicpgx.org).

This is the *external definition source* for PGx detection. Instead of a
hand-curated variant dictionary, the detection engine pulls **live star-allele
definitions, gene-drug pairs, and diplotype->phenotype mappings** from CPIC's
public PostgREST API.

It exposes three things the lightweight caller needs:

* :func:`distinguishing_variants` - per star allele, the variants that separate
  it from the reference ``*1`` allele (rsID + required base). Computed by
  comparing each allele's definition against ``*1`` (NOT the genomic reference,
  because CPIC's ``*1`` itself carries non-reference bases at some positions).
* :func:`gene_drugs` - the CPIC Level A drugs paired with a gene (used to drive
  the BioMCP recommendation queries).
* :func:`diplotype_phenotypes` - CPIC's own diplotype -> phenotype table, so the
  phenotype term (e.g. "Intermediate Metabolizer", "Decreased Function") comes
  straight from CPIC rather than being hardcoded.

All calls are cached (in-memory + on-disk) since CPIC definitions are static.
Network failures raise :class:`CpicApiError`; callers fall back to the bundled
dictionary engine.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from functools import lru_cache
from pathlib import Path
from typing import Any

CPIC_BASE_URL = os.getenv("CPIC_BASE_URL", "https://api.cpicpgx.org/v1")
CPIC_TIMEOUT_SECONDS = float(os.getenv("CPIC_TIMEOUT_SECONDS", "30"))
CPIC_CACHE_DIR = Path(
    os.getenv("CPIC_CACHE_DIR", str(Path(tempfile.gettempdir()) / "chatclinic-cpic-cache"))
)

_USER_AGENT = "chatclinic-pgx/1.0 (+cpic-api-client)"
_CONCRETE_BASE = re.compile(r"^[ACGT]+$")
# Parses the genomic ref/alt out of a CPIC chromosomelocation like "g.94781859G>A".
_REF_ALT = re.compile(r"g\.\d+([ACGT]+)>([ACGT]+)", re.IGNORECASE)


class CpicApiError(RuntimeError):
    """Raised when the CPIC API cannot be reached or returns an error."""


# ---------------------------------------------------------------------------
# HTTP + cache
# ---------------------------------------------------------------------------
def _cache_path(key: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", key)
    return CPIC_CACHE_DIR / f"{safe}.json"


def _get(path: str, *, cache_key: str) -> Any:
    """GET ``{base}/{path}`` as JSON, with a transparent on-disk cache."""
    cache_file = _cache_path(cache_key)
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass  # corrupt cache -> refetch

    url = f"{CPIC_BASE_URL}/{path}"
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=CPIC_TIMEOUT_SECONDS) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - urllib raises many error types
        raise CpicApiError(f"CPIC API request failed ({url}): {exc}") from exc

    try:
        CPIC_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass  # caching is best-effort
    return payload


# ---------------------------------------------------------------------------
# Raw definitions
# ---------------------------------------------------------------------------
@lru_cache(maxsize=64)
def _allele_definitions_raw(gene: str) -> tuple[dict[str, Any], ...]:
    select = (
        "name,allele_location_value(variantallele,"
        "location:sequence_location(dbsnpid,name,chromosomelocation))"
    )
    query = "allele_definition?" + urllib.parse.urlencode(
        {"genesymbol": f"eq.{gene}", "select": select}
    )
    data = _get(query, cache_key=f"alleledef_{gene}")
    if not isinstance(data, list):
        raise CpicApiError(f"Unexpected CPIC allele_definition payload for {gene}.")
    return tuple(data)


def _genomic_ref(location: dict[str, Any]) -> str | None:
    chrom = location.get("chromosomelocation") or ""
    match = _REF_ALT.search(str(chrom))
    if match:
        return match.group(1).upper()
    return None


@lru_cache(maxsize=64)
def distinguishing_variants(gene: str) -> dict[str, list[dict[str, str]]]:
    """Per star allele, the variants that distinguish it from ``*1``.

    Returns ``{allele_name: [{"rsid", "allele"}]}`` where ``allele`` is the base
    the patient must carry for that allele to be supported. Positions where the
    allele's base equals ``*1``'s base (or uses an ambiguity code / lacks an
    rsID) are dropped — only concrete, distinguishing SNPs remain.
    """
    raw = _allele_definitions_raw(gene)

    # Build the *1 reference value at every listed position. Where *1 does not
    # list a position, the reference value is the genomic reference base.
    ref_value: dict[str, str] = {}
    for allele in raw:
        for lv in allele.get("allele_location_value", []):
            loc = lv.get("location") or {}
            rsid = loc.get("dbsnpid")
            if not rsid:
                continue
            gref = _genomic_ref(loc)
            if gref and rsid not in ref_value:
                ref_value[rsid] = gref
    for allele in raw:
        if allele.get("name") != "*1":
            continue
        for lv in allele.get("allele_location_value", []):
            loc = lv.get("location") or {}
            rsid = loc.get("dbsnpid")
            val = (lv.get("variantallele") or "").upper()
            if rsid and _CONCRETE_BASE.match(val):
                ref_value[rsid] = val  # *1's explicit base wins over genomic ref

    out: dict[str, list[dict[str, str]]] = {}
    for allele in raw:
        name = allele.get("name")
        if not name or name == "*1":
            continue
        variants: list[dict[str, str]] = []
        for lv in allele.get("allele_location_value", []):
            loc = lv.get("location") or {}
            rsid = loc.get("dbsnpid")
            val = (lv.get("variantallele") or "").upper()
            if not rsid or not _CONCRETE_BASE.match(val):
                continue  # skip IUPAC ambiguity codes / non-SNP encodings
            if val != ref_value.get(rsid):
                variants.append({"rsid": rsid, "allele": val})
        if variants:
            out[name] = variants
    return out


@lru_cache(maxsize=1)
def available_genes() -> frozenset[str]:
    data = _get(
        "allele_definition?select=genesymbol", cache_key="genes_with_definitions"
    )
    return frozenset(row["genesymbol"] for row in data if row.get("genesymbol"))


@lru_cache(maxsize=64)
def gene_drugs(gene: str, *, level_a_only: bool = True, cap: int = 8) -> list[str]:
    """CPIC drugs paired with ``gene`` (Level A by default), capped for sanity."""
    query = "pair?" + urllib.parse.urlencode(
        {"genesymbol": f"eq.{gene}", "select": "cpiclevel,drugid(name)"}
    )
    data = _get(query, cache_key=f"pairs_{gene}")
    drugs: list[str] = []
    for row in data if isinstance(data, list) else []:
        level = (row.get("cpiclevel") or "").upper()
        if level_a_only and not level.startswith("A"):
            continue
        name = ((row.get("drugid") or {}).get("name") or "").strip().lower()
        if name and name not in drugs:
            drugs.append(name)
    return drugs[:cap]


def _normalize_diplotype(diplotype: str) -> str:
    parts = [p.strip() for p in str(diplotype).split("/") if p.strip()]
    return "/".join(sorted(parts))


@lru_cache(maxsize=64)
def diplotype_phenotypes(gene: str) -> dict[str, str]:
    """CPIC's diplotype -> phenotype (``generesult``) table, key-normalized."""
    query = "diplotype?" + urllib.parse.urlencode(
        {"genesymbol": f"eq.{gene}", "select": "diplotype,generesult"}
    )
    data = _get(query, cache_key=f"diplotype_{gene}")
    out: dict[str, str] = {}
    for row in data if isinstance(data, list) else []:
        dip = row.get("diplotype")
        result = row.get("generesult")
        if dip and result:
            out[_normalize_diplotype(dip)] = result
    return out


def lookup_phenotype(gene: str, allele_a: str, allele_b: str) -> str | None:
    return diplotype_phenotypes(gene).get(_normalize_diplotype(f"{allele_a}/{allele_b}"))


@lru_cache(maxsize=256)
def _drug_id(drug: str) -> str | None:
    query = "drug?" + urllib.parse.urlencode({"name": f"eq.{drug.lower()}", "select": "drugid,name"})
    data = _get(query, cache_key=f"drug_{drug.lower()}")
    if isinstance(data, list) and data:
        return data[0].get("drugid")
    return None


@lru_cache(maxsize=256)
def drug_genes(drug: str, *, level_a_only: bool = True) -> list[str]:
    """Genes CPIC pairs with ``drug`` (Level A by default), highest level first.

    This is the reverse of :func:`gene_drugs` — given a drug, which pharmacogenes
    govern it. Used to decide which diplotypes to inspect for a drug-safety check.
    """
    drug_id = _drug_id(drug)
    if not drug_id:
        return []
    query = "pair?" + urllib.parse.urlencode(
        {"drugid": f"eq.{drug_id}", "select": "genesymbol,cpiclevel"}
    )
    data = _get(query, cache_key=f"drugpairs_{drug_id}")
    ranked: dict[str, str] = {}
    for row in data if isinstance(data, list) else []:
        gene = row.get("genesymbol")
        level = (row.get("cpiclevel") or "").upper()
        if not gene:
            continue
        if level_a_only and not level.startswith("A"):
            continue
        # Keep the strongest level seen per gene.
        if gene not in ranked or level < ranked[gene]:
            ranked[gene] = level
    return [g for g, _ in sorted(ranked.items(), key=lambda kv: (kv[1], kv[0]))]
