"""RxNorm REST client (rxnav.nlm.nih.gov).

Normalizes a free-text drug name (brand or generic) to its **active
ingredient(s)** so the rest of the PGx stack can reason about it: CPIC and
BioMCP are keyed by ingredient (e.g. "clopidogrel"), but users type brand names
("Plavix"). This is the "fetch the drug's ingredients" step.

External, public. Uses the stdlib ``urllib`` (no new dependency).
On any network/parse failure it raises :class:`RxNormError`; callers degrade by
falling back to the raw user input as the ingredient.
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from functools import lru_cache
from typing import Any

RXNORM_BASE_URL = os.getenv("RXNORM_BASE_URL", "https://rxnav.nlm.nih.gov/REST")
RXNORM_TIMEOUT_SECONDS = float(os.getenv("RXNORM_TIMEOUT_SECONDS", "20"))
_USER_AGENT = "chatclinic-pgx/1.0 (+rxnorm-client)"


class RxNormError(RuntimeError):
    """Raised when the RxNorm API cannot be reached or returns no usable data."""


def _get(path: str) -> Any:
    url = f"{RXNORM_BASE_URL}/{path}"
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=RXNORM_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - urllib raises many error types
        raise RxNormError(f"RxNorm request failed ({url}): {exc}") from exc


def _rxcui_for_name(name: str) -> str | None:
    data = _get("rxcui.json?" + urllib.parse.urlencode({"name": name}))
    ids = (data.get("idGroup") or {}).get("rxnormId") or []
    return ids[0] if ids else None


def _approx_rxcui(name: str) -> str | None:
    """Fuzzy fallback when the exact name isn't found (typos, dose strings)."""
    data = _get("approximateTerm.json?" + urllib.parse.urlencode({"term": name, "maxEntries": 1}))
    candidates = (data.get("approximateGroup") or {}).get("candidate") or []
    return candidates[0].get("rxcui") if candidates else None


def _tty(rxcui: str) -> str | None:
    data = _get(f"rxcui/{rxcui}/property.json?" + urllib.parse.urlencode({"propName": "TTY"}))
    props = (data.get("propConceptGroup") or {}).get("propConcept") or []
    return props[0].get("propValue") if props else None


def _ingredients(rxcui: str) -> list[str]:
    """Ingredient (IN) / precise-ingredient (PIN) names related to an rxcui."""
    data = _get(f"rxcui/{rxcui}/related.json?" + urllib.parse.urlencode({"tty": "IN PIN"}))
    names: list[str] = []
    for group in (data.get("relatedGroup") or {}).get("conceptGroup") or []:
        for concept in group.get("conceptProperties") or []:
            nm = (concept.get("name") or "").strip()
            if nm and nm not in names:
                names.append(nm)
    return names


def _atc_class(rxcui: str) -> str | None:
    """Best-effort ATC drug class label (RxClass). Never raises."""
    try:
        data = _get(
            "rxclass/class/byRxcui.json?"
            + urllib.parse.urlencode({"rxcui": rxcui, "relaSource": "ATC"})
        )
    except RxNormError:
        return None
    infos = (data.get("rxclassDrugInfoList") or {}).get("rxclassDrugInfo") or []
    for info in infos:
        name = ((info.get("rxclassMinConceptItem") or {}).get("className") or "").strip()
        if name:
            return name
    return None


@lru_cache(maxsize=256)
def normalize_drug(name: str) -> dict[str, Any]:
    """Resolve a brand/generic name to its active ingredient(s).

    Returns ``{query, rxcui, tty, is_brand, ingredients[], ingredient, class}``.
    ``ingredient`` is the primary lowercase ingredient used to key CPIC/BioMCP;
    it falls back to the cleaned query when RxNorm has no match.
    """
    query = (name or "").strip()
    if not query:
        raise RxNormError("No drug name provided.")

    rxcui = _rxcui_for_name(query) or _approx_rxcui(query)
    if not rxcui:
        # Unknown to RxNorm — let the caller try the raw text against CPIC.
        return {
            "query": query,
            "rxcui": None,
            "tty": None,
            "is_brand": False,
            "ingredients": [],
            "ingredient": query.lower(),
            "class": None,
            "resolved": False,
        }

    tty = _tty(rxcui)
    ingredients = _ingredients(rxcui)
    # If the concept is itself an ingredient, related-IN may be empty -> use it.
    if not ingredients and tty in {"IN", "PIN", "MIN"}:
        data = _get(f"rxcui/{rxcui}/property.json?" + urllib.parse.urlencode({"propName": "RxNorm Name"}))
        props = (data.get("propConceptGroup") or {}).get("propConcept") or []
        if props:
            ingredients = [props[0].get("propValue", query)]
    primary = (ingredients[0] if ingredients else query).lower()

    return {
        "query": query,
        "rxcui": rxcui,
        "tty": tty,
        "is_brand": tty == "BN",
        "ingredients": ingredients,
        "ingredient": primary,
        "class": _atc_class(rxcui),
        "resolved": True,
    }
