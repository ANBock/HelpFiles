"""
Detect the active patient from the open CPRS window.

Primary method: parse the CPRS window title bar, which has the format:
    "CPRS Chart - LASTNAME,FIRSTNAME (###) DOB mm/dd/yyyy"
or sometimes:
    "CPRS Chart - LASTNAME,FIRSTNAME"

The parsed name is then resolved to a patient DFN via ORWPT LIST.

Fallback: if no CPRS window is found, returns None so the GUI can
show its own patient search widget.
"""

import re
import platform
from typing import Optional

# pywin32 is Windows-only; import lazily so the module loads on any OS
_win32gui = None

def _load_win32():
    global _win32gui
    if _win32gui is None and platform.system() == "Windows":
        try:
            import win32gui as _w
            _win32gui = _w
        except ImportError:
            pass
    return _win32gui


# CPRS title bar formats seen in practice:
#   "CPRS Chart - DOE,JOHN A (1234) DOB 01/01/1950"
#   "CPRS Chart - DOE,JOHN A (1234)"
#   "CPRS Chart - DOE,JOHN"
_TITLE_RE = re.compile(
    r"CPRS\s+Chart\s+-\s+([A-Z][A-Z0-9 ,'\-\.]+?)(?:\s*\(\d+\)|\s*DOB|\s*$)",
    re.IGNORECASE,
)


def find_cprs_window_title() -> Optional[str]:
    """
    Return the full title of the first CPRS Chart window found, or None.
    Works on Windows only; returns None on other platforms.
    """
    win32 = _load_win32()
    if win32 is None:
        return None

    titles: list[str] = []

    def _enum(hwnd, _):
        if win32.IsWindowVisible(hwnd):
            title = win32.GetWindowText(hwnd)
            if title.startswith("CPRS Chart"):
                titles.append(title)

    win32.EnumWindows(_enum, None)
    return titles[0] if titles else None


def parse_patient_name(window_title: str) -> Optional[str]:
    """
    Extract the patient name from a CPRS window title.
    Returns the name string (e.g. "DOE,JOHN A") or None if it can't be parsed.
    """
    m = _TITLE_RE.search(window_title)
    if m:
        return m.group(1).strip()
    return None


def get_active_cprs_patient() -> Optional[str]:
    """
    Return the active CPRS patient name, or None if CPRS is not open / not on Windows.
    The name is in the format VistA expects for ORWPT LIST (LASTNAME,FIRST...).
    """
    title = find_cprs_window_title()
    if title is None:
        return None
    return parse_patient_name(title)


def resolve_patient_dfn(session, patient_name: str) -> Optional[tuple[str, str]]:
    """
    Search VistA for a patient by name and return (dfn, full_name), or None.

    Uses ORWPT LIST which takes a partial name and returns matches as:
        DFN^Name^DOB^SSN-last4^...

    If the search returns exactly one result, returns it.
    If multiple, returns the first.
    """
    rows = session.rpc_list("ORWPT LIST ALL", patient_name, "1")
    if not rows:
        return None
    # Each row: DFN^Name^DOB^SSN^...
    first = rows[0]
    parts = first.split("^")
    if len(parts) < 2:
        return None
    return parts[0].strip(), parts[1].strip()


def search_patients(session, query: str) -> list[tuple[str, str]]:
    """
    Return a list of (dfn, name) tuples matching the query string.
    Used by the fallback patient-search widget in the GUI.
    """
    rows = session.rpc_list("ORWPT LIST ALL", query, "44")  # up to 44 results
    results = []
    for row in rows:
        parts = row.split("^")
        if len(parts) >= 2:
            results.append((parts[0].strip(), parts[1].strip()))
    return results
