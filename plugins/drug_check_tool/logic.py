"""Drug-safety check — "can this patient take drug X?".

Composes the existing PGx stack around one drug:

1. Normalize the drug name to its active ingredient (RxNorm; brand -> generic).
2. Find which pharmacogenes govern that drug (CPIC ``drug_genes``).
3. Infer the patient's diplotype/phenotype for those genes (reuses
   ``plugins.pgx_detect_tool.logic.detect_pgx_cpic``).
4. (in chat layer) fetch the drug's CPIC dosing via BioMCP and classify a
   verdict per gene with :func:`classify_verdict`.

This module holds the deterministic part (steps 1-3) plus the pure verdict
classifier. The BioMCP lookup + final verdict assembly live in
``app/services/chat.py::run_drugcheck_analysis`` (mirrors how ``@pgx`` keeps
detection deterministic and the external lookup separate).

Scope: pharmacogenomics only. It does NOT consider allergies, drug-drug
interactions, organ function, pregnancy, or dose duplication.
"""

from __future__ import annotations

from typing import Any

# Verdict vocabulary, most severe first.
VERDICT_AVOID = "avoid"
VERDICT_CAUTION = "caution"
VERDICT_REVIEW = "review"
VERDICT_OK = "ok"
VERDICT_SEVERITY = {VERDICT_AVOID: 3, VERDICT_CAUTION: 2, VERDICT_REVIEW: 1, VERDICT_OK: 0}

_AVOID_KW = (
    "avoid", "contraindicat", "do not use", "not recommended", "alternative drug",
    "alternative agent", "select an alternative", "use an alternative",
)
_CAUTION_KW = (
    "alternative", "reduce", "lower dose", "lower the dose", "decrease", "increase dose",
    "higher dose", "titrate", "adjust", "monitor", "caution", "consider", "50%", "25%",
    "modify", "slow", "warning",
)
_OK_KW = (
    "standard", "label-recommended", "recommended starting dose", "usual", "normal dose",
    "initiate therapy with", "no reason to", "no action", "label recommended",
)


def classify_verdict(recommendation_text: str | None, classification: str | None = None) -> str:
    """Map a CPIC recommendation string to ok / caution / avoid / review.

    Heuristic keyword classifier over the recommendation text — surfaced as such
    in the UI (the authoritative text is always shown alongside the verdict).
    """
    text = (recommendation_text or "").lower()
    if not text:
        return VERDICT_REVIEW
    if any(k in text for k in _AVOID_KW):
        return VERDICT_AVOID
    if any(k in text for k in _CAUTION_KW):
        return VERDICT_CAUTION
    if any(k in text for k in _OK_KW):
        return VERDICT_OK
    return VERDICT_REVIEW


def worst_verdict(verdicts: list[str]) -> str:
    if not verdicts:
        return VERDICT_REVIEW
    return max(verdicts, key=lambda v: VERDICT_SEVERITY.get(v, 1))


def _is_normal_phenotype(phenotype: str | None) -> bool:
    p = (phenotype or "").lower()
    return "normal" in p and "function" in p or p in {
        "normal metabolizer", "normal function", "normal", "favorable response",
    } or ("normal metabolizer" in p)


def detect_for_drug(vcf_path: str, drug: str, build: str | None = None) -> dict[str, Any]:
    """Deterministic core: normalize the drug, find governing genes, and infer
    the patient's phenotype for each (no external recommendation lookup)."""
    from app.services import cpic_api, rxnorm
    from plugins.pgx_detect_tool.logic import detect_pgx_cpic

    query = (drug or "").strip()
    if not query:
        raise ValueError("No drug name provided.")

    # 1) brand/generic -> active ingredient
    try:
        norm = rxnorm.normalize_drug(query)
    except rxnorm.RxNormError:
        norm = {
            "query": query, "ingredient": query.lower(), "is_brand": False,
            "class": None, "rxcui": None, "resolved": False,
        }
    ingredient = norm["ingredient"]

    # 2) which pharmacogenes govern this drug (CPIC Level A)
    genes = cpic_api.drug_genes(ingredient)

    # 3) infer phenotype for just those genes (build-agnostic rsID matching)
    detection: dict[str, Any] = {"detected": [], "build": (build or "rsID-matched (build-agnostic)")}
    if genes:
        detection = detect_pgx_cpic(vcf_path, build=build, genes=genes)
    by_gene = {f["gene"]: f for f in detection.get("detected", [])}

    findings: list[dict[str, Any]] = []
    gene_queries: list[dict[str, str]] = []
    for gene in genes:
        hit = by_gene.get(gene)
        if hit is not None:
            findings.append(
                {
                    "gene": gene,
                    "diplotype": hit.get("diplotype"),
                    "phenotype": hit.get("phenotype"),
                    "matched_variants": hit.get("matched_variants", []),
                    "indeterminate": hit.get("indeterminate", False),
                    "determined": True,
                }
            )
        else:
            # No defining variant for this gene was present in the VCF.
            findings.append(
                {
                    "gene": gene,
                    "diplotype": None,
                    "phenotype": None,
                    "matched_variants": [],
                    "indeterminate": False,
                    "determined": False,
                }
            )
        gene_queries.append({"gene": gene, "drug": ingredient})

    return {
        "tool": "drug_check_tool",
        "drug_query": query,
        "ingredient": ingredient,
        "brand": bool(norm.get("is_brand")),
        "drug_class": norm.get("class"),
        "rxcui": norm.get("rxcui"),
        "pgx_relevant": bool(genes),
        "build": detection.get("build", build or "rsID-matched (build-agnostic)"),
        "genes": genes,
        "findings": findings,
        "gene_drug_queries": gene_queries,
        "definition_source": "CPIC REST API (api.cpicpgx.org)",
        "ingredient_source": "RxNorm (rxnav.nlm.nih.gov)",
    }


def run(payload: dict[str, Any]) -> dict[str, Any]:
    """Plugin entrypoint (deterministic core). Full verdict adds the BioMCP
    recommendation lookup in the chat service layer."""
    vcf_path = str(payload["vcf_path"])
    drug = str(payload.get("drug") or payload.get("query") or "").strip()
    build = payload.get("build")
    return detect_for_drug(vcf_path, drug, build=str(build) if build else None)


execute = run
