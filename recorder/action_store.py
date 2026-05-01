"""
Persistent JSON store for recorded actions and sequences.

Schema:
{
  "sources": {
    "<source_key>": {
      "type": "web" | "desktop",
      "name": "Human-readable name",
      "exe_path": "...",          // desktop only
      "actions": {
        "<action_name>": {
          "description": "...",
          "variables": [{"name": "x", "description": "...", "default": ""}],
          "steps": [...]
        }
      }
    }
  },
  "sequences": {
    "<seq_name>": {
      "description": "...",
      "steps": [{"source": "<key>", "action": "<name>"}, ...]
    }
  }
}
"""
import json
from pathlib import Path

STORE_PATH = Path(__file__).parent / "actions.json"

_EMPTY: dict = {"sources": {}, "sequences": {}}


def load() -> dict:
    if STORE_PATH.exists():
        with open(STORE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return json.loads(json.dumps(_EMPTY))


def save(store: dict) -> None:
    with open(STORE_PATH, "w", encoding="utf-8") as f:
        json.dump(store, f, indent=2)


# ── Sources ──────────────────────────────────────────────────────────────────

def get_source_keys(store: dict) -> list[str]:
    return list(store["sources"].keys())


def get_source(store: dict, key: str) -> dict | None:
    return store["sources"].get(key)


def upsert_source(store: dict, key: str, source_info: dict) -> None:
    if key not in store["sources"]:
        store["sources"][key] = {**source_info, "actions": {}}
    else:
        for k, v in source_info.items():
            if k != "actions":
                store["sources"][key][k] = v


# ── Actions ──────────────────────────────────────────────────────────────────

def get_action_names(store: dict, source_key: str) -> list[str]:
    return list(store["sources"].get(source_key, {}).get("actions", {}).keys())


def get_action(store: dict, source_key: str, action_name: str) -> dict | None:
    return store["sources"].get(source_key, {}).get("actions", {}).get(action_name)


def save_action(store: dict, source_key: str, action_name: str, action_data: dict) -> None:
    store["sources"][source_key]["actions"][action_name] = action_data


def delete_action(store: dict, source_key: str, action_name: str) -> None:
    store["sources"].get(source_key, {}).get("actions", {}).pop(action_name, None)


def rename_action(store: dict, source_key: str, old_name: str, new_name: str) -> None:
    actions = store["sources"].get(source_key, {}).get("actions", {})
    if old_name in actions:
        actions[new_name] = actions.pop(old_name)


# ── Sequences ────────────────────────────────────────────────────────────────

def get_sequence_names(store: dict) -> list[str]:
    return list(store["sequences"].keys())


def get_sequence(store: dict, name: str) -> dict | None:
    return store["sequences"].get(name)


def save_sequence(store: dict, name: str, seq_data: dict) -> None:
    store["sequences"][name] = seq_data


def delete_sequence(store: dict, name: str) -> None:
    store["sequences"].pop(name, None)
