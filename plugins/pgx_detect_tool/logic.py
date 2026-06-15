"""PGx detection — bridge between an uploaded VCF and the external PGx server.

Deterministic, no LLM. Matches VCF records against a curated CPIC Level A
pharmacogenomic variant dictionary (``pgx_variants.json``) by genomic
coordinate, then infers a simple diplotype from the genotype (GT). The output
``gene_drug_queries`` is what the MCP client layer feeds to BioMCP
(``search pgx -g <gene> -d <drug>``) to retrieve live CPIC/PharmGKB guidance.

This uses a single-defining-SNP model: it covers the common, representative
case where one SNP marks a star allele. It is NOT a full star-allele caller
(some alleles are defined by multiple variants / structural events).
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


def run(payload: dict[str, Any]) -> dict[str, Any]:
    """Plugin entrypoint: run(payload) -> dict (AI619 preferred signature)."""
    vcf_path = str(payload["vcf_path"])
    build = payload.get("build")
    return detect_pgx(vcf_path, build=str(build) if build else None)


# Backwards-compatible alias: the platform's other plugins expose `execute`.
execute = run
