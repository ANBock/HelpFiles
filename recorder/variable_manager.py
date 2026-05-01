"""
Variable substitution for recorded steps.

Values wrapped in {{double_braces}} are replaced at playback time.
"""
import re

_PATTERN = re.compile(r"\{\{([^}]+)\}\}")


def substitute(value: str, variables: dict) -> str:
    """Replace every {{name}} in value with the matching entry from variables."""
    if not isinstance(value, str):
        return value
    return _PATTERN.sub(
        lambda m: str(variables.get(m.group(1).strip(), m.group(0))),
        value,
    )


def substitute_step(step: dict, variables: dict) -> dict:
    """Return a deep copy of step with all string values substituted."""
    import copy
    step = copy.deepcopy(step)
    _walk(step, variables)
    return step


def _walk(obj, variables: dict):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str):
                obj[k] = substitute(v, variables)
            else:
                _walk(v, variables)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if isinstance(item, str):
                obj[i] = substitute(item, variables)
            else:
                _walk(item, variables)


def extract_variable_names(steps: list) -> set[str]:
    """Scan all steps and return every {{name}} placeholder found."""
    found: set[str] = set()

    def search(obj):
        if isinstance(obj, str):
            for m in _PATTERN.finditer(obj):
                found.add(m.group(1).strip())
        elif isinstance(obj, dict):
            for v in obj.values():
                search(v)
        elif isinstance(obj, list):
            for item in obj:
                search(item)

    for step in steps:
        search(step)
    return found


def build_variable_defs(names: set[str], existing: list[dict] | None = None) -> list[dict]:
    """
    Build the variables list for an action, preserving any existing defaults
    and descriptions while adding entries for newly discovered names.
    """
    existing_map = {v["name"]: v for v in (existing or [])}
    result = []
    for name in sorted(names):
        if name in existing_map:
            result.append(existing_map[name])
        else:
            result.append({"name": name, "description": "", "default": ""})
    return result
