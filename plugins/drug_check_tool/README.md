# drug_check_tool

Answers **"can this patient take drug X?"** from an uploaded VCF, by composing the
existing pharmacogenomics stack around a single drug and returning an
**ok / caution / avoid** verdict.

## What it does

```
@drugcheck Plavix   (with a VCF active)
  → normalize drug name -> active ingredient     (RxNorm: Plavix -> clopidogrel)
  → which genes govern this drug?                 (CPIC: clopidogrel -> CYP2C19)
  → patient's diplotype/phenotype for those genes (reuses pgx_detect_tool, live CPIC defs)
  → live CPIC dosing for the drug                 (external BioMCP MCP server)
  → classify verdict per gene                     (ok / caution / avoid / review)
  → Studio "Drug Safety Check" card
```

It is a **composition** of the other tools: `@drug-check = ingredient (RxNorm) +
phenotype (@pgx machinery) + dosing (BioMCP) + verdict`.

## External servers / sources

| Source | Role | Protocol |
|--------|------|----------|
| RxNorm (`rxnav.nlm.nih.gov`) | brand/generic → active ingredient, drug class | REST |
| CPIC REST API (`api.cpicpgx.org`) | drug→gene pairs, star-allele defs, diplotype→phenotype | REST |
| BioMCP (`biomcp.org`) | phenotype-specific CPIC/PharmGKB dosing | **MCP** (stdio) |

## Files

| File | Purpose |
|------|---------|
| `tool.json` | Metadata, `@drugcheck` alias, help, `direct_chat` wiring (entrypoint `logic:run`). |
| `logic.py` | `run(payload) -> dict` (alias `execute`): deterministic core (`detect_for_drug`) + pure verdict classifier (`classify_verdict`). |

The BioMCP lookup + final verdict assembly live in
`app/services/chat.py::run_drugcheck_analysis` (mirrors how `@pgx` keeps
detection deterministic and the external lookup separate). RxNorm client:
`app/services/rxnorm.py`.

## Usage

- Chat: `@drugcheck <drug>` — e.g. `@drugcheck clopidogrel`, `@drugcheck Plavix`, `@drugcheck codeine`
- REST: `POST /api/v1/drugcheck/run` with `{"vcf_path": "...", "drug": "Plavix"}`

## Verdicts

| Verdict | Meaning |
|---------|---------|
| ✅ `ok` | Normal phenotype / standard-dose recommendation, or no PGx guideline for the drug |
| ⚠️ `caution` | CPIC advises an alternative, dose change, or extra monitoring |
| ⛔ `avoid` | CPIC advises avoiding the drug / using an alternative |
| ❓ `review` | Governing gene not covered by the VCF, or recommendation could not be classified |

The verdict is a **keyword classification of the CPIC recommendation text** and is
always shown next to the authoritative recommendation.

## Scope / limitations

- **Pharmacogenomics only.** Does NOT consider allergies, drug-drug interactions,
  organ (renal/hepatic) function, pregnancy, or dose duplication. Not a clinical
  decision system — confirm with a clinician.
- Phenotype calling inherits `pgx_detect_tool`'s limits (no phasing / no CNV-SV;
  CYP2D6 limited).
