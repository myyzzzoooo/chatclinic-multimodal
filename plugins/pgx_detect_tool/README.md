# pgx_detect_tool

Pharmacogenomics (PGx) detection for an uploaded VCF, bridged to an **external
MCP server** (BioMCP → CPIC / PharmGKB) for live, phenotype-specific dosing
guidance.

This is the "MCP / agent-to-agent to external servers" capability for ChatClinic:
ChatClinic acts as an **MCP client** and connects out to BioMCP, an external
biomedical MCP server.

## What it does

```
VCF upload
  → detect actionable PGx variants   (deterministic: coordinate match vs curated dictionary)
  → infer diplotype + CPIC phenotype (e.g. CYP2C19 *1/*2 -> Intermediate Metabolizer)
  → query external BioMCP server     (get pgx <drug> recommendations, over MCP stdio)
  → attach phenotype-matched CPIC dosing recommendations
  → grounded answer + Studio "Pharmacogenomics" card
```

Detection is local and deterministic; the **clinical recommendations are never
invented locally** — they are fetched live from CPIC/PharmGKB through BioMCP.

## Files

| File | Purpose |
|------|---------|
| `tool.json` | Tool metadata, aliases (`@pgx`), help, `workflow`/`direct_chat` wiring. Entrypoint: `logic:run`. |
| `logic.py` | Detection entrypoint `run(payload) -> dict` (alias `execute`). Reusable `detect_pgx()`. |
| `pgx_variants.json` | Curated CPIC Level A variant dictionary (8 variants; GRCh37 + GRCh38 coords verified vs Ensembl REST). |
| `requirements.txt` | `pysam` (detection) + `mcp` / `biomcp-cli` (external lookup). |

The external MCP client lives in the platform at `app/services/pgx_mcp.py`.

## Entrypoint contract

```python
run({"vcf_path": "/path/to.vcf", "build": "grch37" | "grch38" | None}) -> dict
```

Returns: `build`, `detected[]` (rsid, gene, diplotype, phenotype, recommendations[]),
`actionable_genes[]`, `gene_drug_queries[]`, `cpic_guidance[]`, `summary`.

The deterministic detection step runs without network. The external CPIC
enrichment (`app/services/pgx_mcp.enrich_detection`) requires internet access to
reach BioMCP / CPIC / PharmGKB. If unreachable, detection still returns with
`cpic_available=false`.

## Usage

- Chat: `@pgx`  (options: `@pgx build=grch38`, `@pgx lookup=false`, `@pgx help`)
- REST: `POST /api/v1/pgx/run` with `{"vcf_path": "...", "build": null, "lookup": true}`

## Demo data

`examples/pgx_demo_patient.vcf` plus five scenario patients
(`pgx_patient_{oncology,psychiatry,warfarin,transplant,cardiology}.vcf`). Patient
genotypes are synthetic, but every variant is a real CPIC Level A PGx variant, so
the external CPIC lookups return genuine guidance.

## Scope / assumptions

- Single-defining-SNP model: covers the common representative case where one SNP
  marks a star allele. **Not a full star-allele caller** (some alleles are defined
  by multiple variants or structural events).
- Curated dictionary covers 8 CPIC Level A genes
  (CYP2C19, CYP2C9, DPYD, NUDT15, CYP3A5, SLCO1B1, VKORC1).
- VKORC1 warfarin guidance is combinatorial (CYP2C9 + VKORC1) and has no
  single-gene phenotype, so it is surfaced at the gene/level layer only.

## Data sources

- Variant → star-allele definitions: CPIC / PharmGKB / PharmVar
- Coordinates: Ensembl variation REST (GRCh38 + GRCh37)
- Live dosing recommendations at runtime: BioMCP (`biomcp.org`) → CPIC / PharmGKB
