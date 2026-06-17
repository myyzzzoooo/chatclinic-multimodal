"""PGx detection — bridge between an uploaded VCF and the external PGx servers.

Deterministic, no LLM. Two engines, dispatched by :func:`detect_pgx_auto`:

* ``detect_pgx_cpic`` (default) — fetches star-allele definitions live from the
  CPIC REST API (``app.services.cpic_api``), matches the VCF by **rsID**
  (build-agnostic), runs a lightweight diplotype inference (no phasing/CNV), and
  reads the phenotype from CPIC's own diplotype table. Covers every CPIC gene.
* ``detect_pgx`` (fallback) — matches against the bundled ``pgx_variants.json``
  dictionary by genomic coordinate (single-defining-SNP model). Used offline
  when the CPIC API is unreachable.

Either way the output ``gene_drug_queries`` is what the MCP client layer feeds to
BioMCP to retrieve live CPIC/PharmGKB dosing guidance.

The lightweight inference is accurate for star alleles defined by one or a few
SNPs; it is NOT a full clinical star-allele caller (genes needing phasing or
copy-number/structural variants, e.g. CYP2D6, are limited and flagged).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import pysam

DICTIONARY_PATH = Path(__file__).resolve().parent / "pgx_variants.json"

# chr1 length is build-diagnostic and cheap to read from the VCF header.
_CHR1_LENGTH_BUILD = {249250621: "grch37", 248956422: "grch38"}
_SUPPORTED_BUILDS = ("grch37", "grch38")


@lru_cache(maxsize=1)
def load_dictionary() -> dict[str, Any]:
    return json.loads(DICTIONARY_PATH.read_text(encoding="utf-8"))


def _norm_chrom(chrom: str) -> str:
    """Normalize contig names so 'chr10' and '10' compare equal."""
    text = str(chrom).strip()
    return text[3:] if text.lower().startswith("chr") else text


def _build_index(build: str) -> dict[tuple[str, int, str, str], dict[str, Any]]:
    index: dict[tuple[str, int, str, str], dict[str, Any]] = {}
    for variant in load_dictionary()["variants"]:
        coords = variant[build]
        key = (_norm_chrom(coords["chrom"]), int(coords["pos"]), variant["ref"], variant["alt"])
        index[key] = variant
    return index


def _guess_build(vcf: pysam.VariantFile) -> str | None:
    for name in ("1", "chr1"):
        contig = vcf.header.contigs.get(name)
        if contig is not None and contig.length in _CHR1_LENGTH_BUILD:
            return _CHR1_LENGTH_BUILD[contig.length]
    return None


def _diplotype(star_allele: str, alt_dose: int) -> str:
    ref_label = "*1" if star_allele.startswith("*") else "ref"
    if alt_dose <= 0:
        return f"{ref_label}/{ref_label}"
    if alt_dose == 1:
        return f"{ref_label}/{star_allele}"
    return f"{star_allele}/{star_allele}"


# Transporter genes use function-based phenotype terms; enzymes use metabolizer
# terms. VKORC1 warfarin guidance is combinatorial (CYP2C9 + VKORC1), so it has
# no single-gene phenotype and is left None (matched only at the gene/level layer).
_FUNCTION_PHENOTYPE_GENES = {"SLCO1B1"}
_NO_PHENOTYPE_GENES = {"VKORC1"}


def _infer_phenotype(gene: str, function: str | None, alt_dose: int) -> str | None:
    """Infer the CPIC phenotype term from the simple single-SNP diplotype.

    Approximate, single-defining-SNP model: one variant allele -> intermediate,
    two -> poor (or the function-based equivalent). Used to match the patient
    against CPIC's phenotype-keyed dosing recommendations.
    """
    g = gene.upper()
    if g in _NO_PHENOTYPE_GENES:
        return None
    fn = (function or "").lower()
    if g in _FUNCTION_PHENOTYPE_GENES:
        if alt_dose <= 0:
            return "Normal Function"
        return "Poor Function" if alt_dose >= 2 else "Decreased Function"
    # Enzyme (metabolizer) genes
    if "increased" in fn:
        if alt_dose <= 0:
            return "Normal Metabolizer"
        return "Ultrarapid Metabolizer" if alt_dose >= 2 else "Rapid Metabolizer"
    if alt_dose <= 0:
        return "Normal Metabolizer"
    return "Poor Metabolizer" if alt_dose >= 2 else "Intermediate Metabolizer"


def _scan(vcf_path: str, index: dict[tuple[str, int, str, str], dict[str, Any]]) -> list[dict[str, Any]]:
    """Match every (chrom,pos,ref,alt) in the VCF against the dictionary index."""
    findings: list[dict[str, Any]] = []
    with pysam.VariantFile(vcf_path) as vcf:
        sample_names = list(vcf.header.samples)
        sample = sample_names[0] if sample_names else None
        for record in vcf:
            for alt in record.alts or ():
                variant = index.get((_norm_chrom(record.chrom), int(record.pos), record.ref, alt))
                if variant is None:
                    continue

                alt_dose = 0
                genotype_call = "unknown"
                if sample is not None:
                    gt = record.samples[sample].get("GT")
                    if gt is not None and all(allele is not None for allele in gt):
                        alt_dose = sum(1 for allele in gt if allele == 1)
                        genotype_call = "/".join(str(a) for a in gt)

                zygosity = {0: "reference", 1: "heterozygous", 2: "homozygous_alt"}.get(
                    alt_dose, "unknown"
                )
                findings.append(
                    {
                        "rsid": variant["rsid"],
                        "gene": variant["gene"],
                        "star_allele": variant["star_allele"],
                        "defining_change": variant.get("defining_change"),
                        "function": variant.get("function"),
                        "genotype": genotype_call,
                        "zygosity": zygosity,
                        "diplotype": _diplotype(variant["star_allele"], alt_dose),
                        "phenotype": _infer_phenotype(variant["gene"], variant.get("function"), alt_dose),
                        "actionable": alt_dose > 0,
                        "cpic_level": variant.get("cpic_level"),
                        "drugs": list(variant.get("drugs", [])),
                        "phenotype_hint": variant.get("phenotype_hint"),
                    }
                )
    return findings


def detect_pgx(vcf_path: str, build: str | None = None) -> dict[str, Any]:
    """Detect actionable PGx variants in ``vcf_path`` and emit BioMCP queries.

    ``build`` may be ``grch37`` / ``grch38``; when omitted it is inferred from
    the VCF header and falls back to the dictionary default.
    """
    path = Path(vcf_path)
    if not path.exists():
        raise FileNotFoundError(f"VCF not found: {vcf_path}")

    requested = (build or "").strip().lower() or None
    if requested and requested not in _SUPPORTED_BUILDS:
        raise ValueError(f"Unsupported build {requested!r}; expected one of {_SUPPORTED_BUILDS}.")

    with pysam.VariantFile(vcf_path) as vcf:
        inferred = _guess_build(vcf)
    default_build = load_dictionary().get("build_default", "GRCh37").lower()
    resolved = requested or inferred or default_build
    build_source = "requested" if requested else ("inferred_from_header" if inferred else "default")

    findings = _scan(vcf_path, _build_index(resolved))

    # Robustness: if the resolved build matched nothing and it wasn't explicitly
    # requested, retry against the other build (mixed/unknown-build uploads).
    if not findings and not requested:
        for alternative in _SUPPORTED_BUILDS:
            if alternative == resolved:
                continue
            alt_findings = _scan(vcf_path, _build_index(alternative))
            if alt_findings:
                findings, resolved, build_source = alt_findings, alternative, "fallback_match"
                break

    actionable = [f for f in findings if f["actionable"]]

    # Bridge output for the MCP layer: deduped (gene, drug) pairs to query BioMCP.
    seen: set[tuple[str, str]] = set()
    gene_drug_queries: list[dict[str, str]] = []
    for finding in actionable:
        for drug in finding["drugs"]:
            pair = (finding["gene"], drug)
            if pair not in seen:
                seen.add(pair)
                gene_drug_queries.append({"gene": finding["gene"], "drug": drug})

    genes = sorted({f["gene"] for f in actionable})
    if actionable:
        summary = (
            f"Detected {len(actionable)} actionable PGx variant(s) across "
            f"{len(genes)} gene(s) ({', '.join(genes)}) on {resolved.upper()}; "
            f"prepared {len(gene_drug_queries)} gene-drug quer(ies) for the external PGx server."
        )
    else:
        summary = (
            f"No actionable PGx variants detected on {resolved.upper()} "
            f"(scanned dictionary of {len(load_dictionary()['variants'])} CPIC Level A variants)."
        )

    return {
        "tool": "pgx_detect_tool",
        "build": resolved.upper(),
        "build_source": build_source,
        "detected": findings,
        "actionable_genes": genes,
        "gene_drug_queries": gene_drug_queries,
        "assumption": "single-defining-SNP model; not a full star-allele caller",
        "summary": summary,
    }


# ===========================================================================
# CPIC REST API engine (live, multi-gene)
# ---------------------------------------------------------------------------
# Instead of the bundled single-SNP dictionary, this engine pulls star-allele
# definitions live from the CPIC public API and runs a lightweight diplotype
# inference (no phasing / no CNV). Matching is by rsID, so it is genome-build
# agnostic. The dictionary engine above remains as an offline fallback.
# ===========================================================================

# Actionable CPIC genes scanned by default. ``genes='all'`` widens to every
# gene CPIC defines; an explicit list narrows it. Kept to a sane default so the
# first (uncached) call doesn't fan out to all ~22 genes.
DEFAULT_CPIC_GENES = [
    "CYP2C19", "CYP2C9", "CYP2D6", "CYP2B6", "CYP3A5", "CYP4F2",
    "DPYD", "NUDT15", "TPMT", "SLCO1B1", "UGT1A1", "VKORC1", "ABCG2", "G6PD",
]


def _parse_patient_by_rsid(vcf_path: str) -> dict[str, dict[str, Any]]:
    """Index the patient's VCF by rsID -> {ref, alts:{base:{dose,gt}}}.

    Build-agnostic: we key on the dbSNP ID, not the coordinate, so a GRCh37 VCF
    matches GRCh38-coordinate CPIC definitions without liftover.
    """
    patient: dict[str, dict[str, Any]] = {}
    with pysam.VariantFile(vcf_path) as vcf:
        sample_names = list(vcf.header.samples)
        sample = sample_names[0] if sample_names else None
        for record in vcf:
            rsid = record.id
            if not rsid or not str(rsid).startswith("rs"):
                continue
            entry = patient.setdefault(str(rsid), {"ref": record.ref, "alts": {}})
            gt = record.samples[sample].get("GT") if sample is not None else None
            for index, alt in enumerate(record.alts or (), start=1):
                dose, gt_str = 0, "unknown"
                if gt is not None and all(a is not None for a in gt):
                    dose = sum(1 for a in gt if a == index)
                    gt_str = "/".join(str(a) for a in gt)
                entry["alts"][str(alt).upper()] = {"dose": dose, "gt": gt_str}
    return patient


def _zygosity_label(allele_a: str, allele_b: str) -> str:
    if allele_a == "*1" and allele_b == "*1":
        return "reference"
    if allele_a == allele_b:
        return "homozygous"
    if allele_a != "*1" and allele_b != "*1":
        return "compound heterozygous"
    return "heterozygous"


def _call_gene(gene: str, patient: dict[str, dict[str, Any]], cpic_api) -> dict[str, Any] | None:
    """Lightweight diplotype call for one gene from the patient's variants.

    Returns ``None`` if none of the gene's defining variants were tested in the
    VCF. No phasing/CNV: a heterozygous defining variant -> one allele copy
    (other chromosome assumed *1); homozygous -> two copies; two different het
    alleles -> compound het (assumed trans). Ambiguous calls are flagged.
    """
    definitions = cpic_api.distinguishing_variants(gene)  # allele -> [{rsid, allele}]
    gene_rsids = {v["rsid"] for variants in definitions.values() for v in variants}
    tested = sorted(gene_rsids & set(patient))
    if not tested:
        return None

    candidates: list[dict[str, Any]] = []
    for allele, variants in definitions.items():
        matched: list[dict[str, Any]] = []
        for variant in variants:
            info = patient.get(variant["rsid"])
            alt_info = info["alts"].get(variant["allele"]) if info else None
            if alt_info and alt_info["dose"] > 0:
                matched.append({**variant, "dose": alt_info["dose"], "gt": alt_info["gt"]})
        if matched:
            candidates.append(
                {
                    "allele": allele,
                    "score": len(matched),
                    "total": len(variants),
                    "hom": all(m["dose"] >= 2 for m in matched),
                    "matched": matched,
                }
            )
    # Most defining variants matched first; ties broken toward the more "core"
    # (fewer-variant) allele, then by name for determinism.
    candidates.sort(key=lambda c: (-c["score"], c["total"], c["allele"]))

    # Greedily explain the carried variants with the fewest alleles. This avoids
    # counting one shared variant as two alleles (e.g. SLCO1B1 *5 and *15 both
    # carry rs4149056 -> a single het rs4149056 is *1/*5, not *5/*15).
    indeterminate = False
    if not candidates:
        allele_a, allele_b, matched_all = "*1", "*1", []
    else:
        carried = {(m["rsid"], m["allele"]) for c in candidates for m in c["matched"]}
        primary = candidates[0]
        explained = {(m["rsid"], m["allele"]) for m in primary["matched"]}
        leftover = carried - explained
        matched_all = list(primary["matched"])
        if primary["hom"]:
            # Defining variant(s) homozygous -> allele on both chromosomes.
            allele_a = allele_b = primary["allele"]
            indeterminate = bool(leftover)
        elif not leftover:
            allele_a, allele_b = "*1", primary["allele"]
        else:
            secondary = next(
                (
                    c
                    for c in candidates[1:]
                    if {(m["rsid"], m["allele"]) for m in c["matched"]} & leftover
                ),
                None,
            )
            if secondary is not None:
                allele_a, allele_b = primary["allele"], secondary["allele"]
                matched_all += secondary["matched"]
                indeterminate = bool(
                    leftover - {(m["rsid"], m["allele"]) for m in secondary["matched"]}
                )
            else:
                allele_a, allele_b = "*1", primary["allele"]
                indeterminate = True

    diplotype = f"{allele_a}/{allele_b}"
    actionable = not (allele_a == "*1" and allele_b == "*1")
    phenotype = cpic_api.lookup_phenotype(gene, allele_a, allele_b)
    rsids = sorted({m["rsid"] for m in matched_all}) or tested

    return {
        "rsid": ", ".join(rsids),
        "gene": gene,
        "star_allele": diplotype if actionable else "*1",
        "defining_change": None,
        "function": None,
        "genotype": "; ".join(f"{m['rsid']}:{m['gt']}" for m in matched_all) or "0/0",
        "zygosity": _zygosity_label(allele_a, allele_b),
        "diplotype": diplotype,
        "phenotype": phenotype,
        "actionable": actionable,
        "cpic_level": "A",
        "drugs": cpic_api.gene_drugs(gene),
        "phenotype_hint": None,
        "matched_variants": [
            {
                "rsid": m["rsid"],
                "allele": m["allele"],
                "genotype": m["gt"],
                "zygosity": "homozygous" if m["dose"] >= 2 else "heterozygous",
            }
            for m in matched_all
        ],
        "indeterminate": indeterminate,
    }


def detect_pgx_cpic(
    vcf_path: str, build: str | None = None, genes: Any = None
) -> dict[str, Any]:
    """Detect PGx diplotypes using live CPIC definitions (rsID matching)."""
    from app.services import cpic_api  # lazy: keeps the dictionary engine import-light

    path = Path(vcf_path)
    if not path.exists():
        raise FileNotFoundError(f"VCF not found: {vcf_path}")

    patient = _parse_patient_by_rsid(vcf_path)

    if isinstance(genes, str) and genes.strip().lower() == "all":
        target = sorted(cpic_api.available_genes())
    elif isinstance(genes, (list, tuple)) and genes:
        target = [str(g).upper() for g in genes]
    elif isinstance(genes, str) and genes.strip():
        target = [g.strip().upper() for g in genes.split(",") if g.strip()]
    else:
        target = DEFAULT_CPIC_GENES

    available = cpic_api.available_genes()
    findings: list[dict[str, Any]] = []
    for gene in target:
        if gene not in available:
            continue
        call = _call_gene(gene, patient, cpic_api)
        if call is not None:
            findings.append(call)

    # Display-only build hint (matching itself is rsID-based, build-agnostic).
    try:
        with pysam.VariantFile(vcf_path) as vcf:
            inferred = _guess_build(vcf)
    except Exception:  # noqa: BLE001
        inferred = None
    if build:
        resolved = build.upper()
    elif inferred:
        resolved = inferred.upper()
    else:
        resolved = "rsID-matched (build-agnostic)"

    actionable = [f for f in findings if f["actionable"]]
    seen: set[tuple[str, str]] = set()
    gene_drug_queries: list[dict[str, str]] = []
    for finding in actionable:
        for drug in finding["drugs"]:
            pair = (finding["gene"], drug)
            if pair not in seen:
                seen.add(pair)
                gene_drug_queries.append({"gene": finding["gene"], "drug": drug})

    genes_called = sorted({f["gene"] for f in actionable})
    if actionable:
        summary = (
            f"Detected {len(actionable)} actionable PGx gene(s) "
            f"({', '.join(genes_called)}) via live CPIC star-allele definitions; "
            f"prepared {len(gene_drug_queries)} gene-drug quer(ies) for the external PGx server."
        )
    else:
        summary = (
            f"No actionable PGx diplotypes called from {len(findings)} tested gene(s) "
            f"using live CPIC definitions."
        )

    return {
        "tool": "pgx_detect_tool",
        "engine": "cpic_rest_api",
        "build": resolved,
        "build_source": "rsid_match (build-agnostic)",
        "detected": findings,
        "actionable_genes": genes_called,
        "gene_drug_queries": gene_drug_queries,
        "assumption": (
            "lightweight diplotype inference (no phasing/CNV); rsID-matched against "
            "live CPIC star-allele definitions"
        ),
        "definition_source": "CPIC REST API (api.cpicpgx.org)",
        "summary": summary,
    }


def detect_pgx_auto(
    vcf_path: str,
    build: str | None = None,
    genes: Any = None,
    engine: str = "auto",
) -> dict[str, Any]:
    """Dispatch detection: CPIC live engine (default) with dictionary fallback."""
    mode = (engine or "auto").strip().lower()
    if mode in {"dictionary", "dict", "legacy", "offline"}:
        result = detect_pgx(vcf_path, build=build)
        result["engine"] = "dictionary"
        return result

    try:
        return detect_pgx_cpic(vcf_path, build=build, genes=genes)
    except FileNotFoundError:
        raise
    except Exception as exc:  # noqa: BLE001 - any CPIC/parse failure -> graceful fallback
        if mode == "cpic":
            raise
        result = detect_pgx(vcf_path, build=build)
        result["engine"] = "dictionary (fallback)"
        result["engine_note"] = f"CPIC live engine unavailable, used bundled dictionary: {exc}"
        return result


def run(payload: dict[str, Any]) -> dict[str, Any]:
    """Plugin entrypoint: run(payload) -> dict (AI619 preferred signature)."""
    vcf_path = str(payload["vcf_path"])
    build = payload.get("build")
    return detect_pgx_auto(
        vcf_path,
        build=str(build) if build else None,
        genes=payload.get("genes"),
        engine=str(payload.get("engine") or "auto"),
    )


# Backwards-compatible alias: the platform's other plugins expose `execute`.
execute = run
