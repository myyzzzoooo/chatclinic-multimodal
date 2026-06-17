# pgx_detect_tool

Pharmacogenomics (PGx) detection for an uploaded VCF, using **two external
servers**: star-allele definitions are pulled live from the **CPIC REST API**,
and phenotype-specific dosing guidance comes from the **BioMCP MCP server**
(→ CPIC / PharmGKB).

This is the "MCP / agent-to-agent to external servers" capability for ChatClinic:
ChatClinic acts as an **MCP client** to BioMCP for recommendations, and as a
plain REST client to the CPIC API for definitions.

## What it does

```
VCF upload
  → parse genotypes, index by rsID
  → fetch CPIC star-allele definitions      (external: CPIC REST API, api.cpicpgx.org)
  → lightweight diplotype inference         (no phasing/CNV; e.g. CYP2C19 *1/*2)
  → phenotype from CPIC diplotype table     (e.g. Intermediate Metabolizer)
  → query external BioMCP server            (get pgx <drug> recommendations, over MCP stdio)
  → attach phenotype-matched CPIC dosing recommendations
  → grounded answer + Studio "Pharmacogenomics" card
```

Detection is local and deterministic, but the **definitions are not hand-curated
and the recommendations are never invented locally** — both are fetched live from
CPIC/PharmGKB. Matching is by **rsID**, so it is genome-build agnostic (a GRCh37
VCF matches GRCh38-coordinate definitions without liftover).

## Files

| File | Purpose |
|------|---------|
| `tool.json` | Tool metadata, aliases (`@pgx`), help, `direct_chat` wiring. Entrypoint: `logic:run`. |
| `logic.py` | `run(payload) -> dict` (alias `execute`). `detect_pgx_cpic()` (live engine), `detect_pgx()` (dictionary fallback), `detect_pgx_auto()` dispatcher + lightweight diplotype inference. |
| `pgx_variants.json` | Bundled CPIC Level A variant dictionary (8 variants). **Offline fallback only** when the CPIC API is unreachable. |
| `requirements.txt` | `pysam` (VCF parsing) + `mcp` / `biomcp-cli` (external recommendation lookup). CPIC API uses the stdlib `urllib` — no extra dependency. |

The CPIC REST client lives in the platform at `app/services/cpic_api.py`; the
BioMCP MCP client at `app/services/pgx_mcp.py`.

## Entrypoint contract

```python
run({
  "vcf_path": "/path/to.vcf",
  "build":    "grch37" | "grch38" | None,   # display only; matching is rsID-based
  "genes":    "CYP2C19,CYP2C9" | "all" | None,
  "engine":   "auto" | "cpic" | "dictionary",
}) -> dict
```

Returns: `engine`, `build`, `detected[]` (per gene: diplotype, phenotype,
matched_variants[], drugs[], recommendations[]), `actionable_genes[]`,
`gene_drug_queries[]`, `cpic_guidance[]`, `definition_source`, `summary`.

The deterministic detection step needs network only to reach the CPIC API
(definitions are cached after first fetch). If the CPIC API is unreachable,
`detect_pgx_auto` falls back to the bundled dictionary (`engine="dictionary
(fallback)"`). The external recommendation step (`app/services/pgx_mcp`) needs
internet to reach BioMCP / CPIC / PharmGKB; if unreachable, detection still
returns with `cpic_available=false`.

## Usage

- Chat: `@pgx`  (options: `@pgx genes=all`, `@pgx engine=dictionary`, `@pgx help`)
- REST: `POST /api/v1/pgx/run` with `{"vcf_path": "...", "build": null, "lookup": true}`

## Demo data

`examples/pgx_patient_{cardiology,warfarin,oncology,psychiatry,transplant}.vcf`.
Patient genotypes are synthetic, but every variant is a real CPIC Level A PGx
variant (rsID-tagged), so the live CPIC/BioMCP lookups return genuine guidance.

## Scope / assumptions

- **Lightweight diplotype inference** — no statistical phasing and no copy-number
  / structural-variant detection. Accurate for star alleles defined by one or a
  few SNPs (CYP2C19, CYP2C9, DPYD, NUDT15, SLCO1B1, TPMT, …). Genes that need
  phasing or CNV/SV (notably **CYP2D6**) are limited; ambiguous calls are flagged
  (`indeterminate`). Not a clinical-grade star-allele caller.
- Distinguishing variants per allele are computed against CPIC's `*1` reference
  (not the genomic reference), so positions shared with `*1` are not miscounted.
- Sparse (targeted) VCFs are matched leniently: an allele is supported by the
  defining variants present in the VCF.

## Data sources

- Star-allele definitions, gene-drug pairs, diplotype→phenotype: **CPIC REST API**
  (`api.cpicpgx.org`) — fetched live at runtime.
- Live dosing recommendations: **BioMCP** (`biomcp.org`) → CPIC / PharmGKB, over MCP.
- Offline fallback dictionary coordinates: verified vs the Ensembl REST API.
