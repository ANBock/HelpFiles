"""
Load and index orderable items from VistA.

Uses ORWDX WRLST to fetch the write-orders list for a location, parses the
results into OrderableItem objects, and builds a rapidfuzz search index.

The list is cached to disk (~/.cprs_order_search_cache.json) and refreshed
automatically when the cache is older than CACHE_MAX_AGE_HOURS.
"""

import json
import time
import os
from dataclasses import dataclass, asdict
from typing import Optional
from pathlib import Path

try:
    from rapidfuzz import process as fuzz_process, fuzz
    _HAS_RAPIDFUZZ = True
except ImportError:
    _HAS_RAPIDFUZZ = False

CACHE_PATH = Path.home() / ".cprs_order_search_cache.json"
CACHE_MAX_AGE_HOURS = 24

# Maps VistA display group name fragments → human-readable type label
_TYPE_LABELS = {
    "MED":      "Medications",
    "PSO":      "Medications",      # Pharmacy outpatient
    "PSH":      "Medications",      # Pharmacy inpatient
    "PSJ":      "Medications",
    "LAB":      "Labs",
    "LR":       "Labs",
    "RAD":      "Radiology",
    "RA":       "Radiology",
    "CONS":     "Consults",
    "GMRC":     "Consults",
    "PROC":     "Procedures",
    "NURS":     "Nursing",
    "DIET":     "Dietetics",
    "VITAL":    "Vitals",
}


@dataclass
class OrderableItem:
    ien: str          # Orderable item IEN in VistA
    name: str         # Display name
    dialog_ien: str   # Order dialog IEN (used with ORWDXM PROMPTS)
    display_group: str
    order_type: str   # Canonical label: "Medications", "Labs", etc.

    @property
    def search_text(self) -> str:
        return self.name.lower()


def _classify_type(display_group: str) -> str:
    ug = display_group.upper()
    for fragment, label in _TYPE_LABELS.items():
        if fragment in ug:
            return label
    return "Other"


def _parse_wrlst_row(row: str) -> Optional[OrderableItem]:
    """
    Parse one row from ORWDX WRLST response.
    Typical format: IEN^Name^DialogIEN^DisplayGroupIEN^Type^...
    Some rows are menu headers (no IEN / no dialog) — skip those.
    """
    parts = row.split("^")
    if len(parts) < 3:
        return None
    ien = parts[0].strip()
    name = parts[1].strip()
    dialog_ien = parts[2].strip() if len(parts) > 2 else ""
    display_group = parts[3].strip() if len(parts) > 3 else ""

    if not ien or not name or ien in ("0", ""):
        return None

    order_type = _classify_type(display_group or name)
    return OrderableItem(
        ien=ien,
        name=name,
        dialog_ien=dialog_ien,
        display_group=display_group,
        order_type=order_type,
    )


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

def _load_cache() -> Optional[tuple[list[OrderableItem], float]]:
    if not CACHE_PATH.exists():
        return None
    try:
        with open(CACHE_PATH) as f:
            data = json.load(f)
        items = [OrderableItem(**d) for d in data["items"]]
        return items, data["timestamp"]
    except Exception:
        return None


def _save_cache(items: list[OrderableItem]) -> None:
    try:
        with open(CACHE_PATH, "w") as f:
            json.dump({"timestamp": time.time(), "items": [asdict(i) for i in items]}, f)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Main loader
# ---------------------------------------------------------------------------

def load_orderable_items(
    session, location_ien: str = "1", force_refresh: bool = False
) -> list[OrderableItem]:
    """
    Return the list of orderable items for the given location.
    Uses a 24-hour disk cache; set force_refresh=True to bypass it.
    """
    if not force_refresh:
        cached = _load_cache()
        if cached:
            items, ts = cached
            age_hours = (time.time() - ts) / 3600
            if age_hours < CACHE_MAX_AGE_HOURS:
                return items

    rows = session.rpc_list("ORWDX WRLST", location_ien)
    items = []
    for row in rows:
        item = _parse_wrlst_row(row)
        if item:
            items.append(item)

    if items:
        _save_cache(items)
    return items


# ---------------------------------------------------------------------------
# Search index
# ---------------------------------------------------------------------------

class OrderableItemIndex:
    """
    In-memory search index built from a list of OrderableItems.
    Uses rapidfuzz for fuzzy matching; falls back to simple substring search.
    """

    def __init__(self, items: list[OrderableItem]):
        self._items = items
        self._names = [i.name for i in items]

    def search(self, query: str, limit: int = 50) -> list[OrderableItem]:
        if not query:
            return []

        q = query.strip()
        if not q:
            return []

        if _HAS_RAPIDFUZZ:
            matches = fuzz_process.extract(
                q,
                self._names,
                scorer=fuzz.WRatio,
                limit=limit,
                score_cutoff=40,
            )
            # matches: list of (name, score, index)
            results = [self._items[m[2]] for m in matches]
        else:
            # Simple case-insensitive substring fallback
            q_lower = q.lower()
            results = [
                i for i in self._items if q_lower in i.name.lower()
            ][:limit]

        # Sort: exact prefix matches first, then by original score order
        q_lower = q.lower()
        results.sort(key=lambda i: (0 if i.name.lower().startswith(q_lower) else 1))
        return results

    def by_type(self, query: str, limit: int = 50) -> dict[str, list[OrderableItem]]:
        """Return search results grouped by order_type."""
        results = self.search(query, limit=limit)
        grouped: dict[str, list[OrderableItem]] = {}
        for item in results:
            grouped.setdefault(item.order_type, []).append(item)
        return grouped
