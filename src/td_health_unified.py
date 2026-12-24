"""Contracts between Unified datasets and health checks."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from types import MappingProxyType

# Part of every stored check ID, so it must never change.
SAMPLE_CONTRACT = "comparison-v1-unified"
RECIPE_VERSION = "unified-v1"
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def digest(value):
    return hashlib.sha256(json.dumps(plain(value), sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode()).hexdigest()


def plain(value):
    if isinstance(value, Mapping):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(item) for item in value]
    return value


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(freeze(item) for item in value)
    return value


def validate_profile(profile):
    from td_health_manifest import HealthManifestError
    if profile.input_mode == "files" and profile.evidence_report is None:
        return
    if (profile.input_mode != "unified"
            or not isinstance(profile.evidence_report, str)
            or not re.fullmatch(r"td-[a-z0-9-]+\.report\.json", profile.evidence_report)):
        raise HealthManifestError("Invalid Unified health inputMode/evidenceReport")


def validate_recipe(value):
    from td_health_manifest import HealthManifestError
    if (not isinstance(value, Mapping)
            or set(value) != {"version", "recipeDigest", "authorityDigest", "rawInputs"}
            or value["version"] != RECIPE_VERSION
            or any(not isinstance(value[k], str) or not _DIGEST.fullmatch(value[k])
                   for k in ("recipeDigest", "authorityDigest"))
            or not isinstance(value["rawInputs"], (list, tuple)) or not value["rawInputs"]):
        raise HealthManifestError("Invalid retained unifiedRecipe")
    seen = set()
    for item in value["rawInputs"]:
        if (not isinstance(item, Mapping)
                or set(item) != {"file", "role", "required", "extractor", "source"}
                or item["source"] not in {"otbr-cli", "otbr-restapi", "ha-matter-ws", "mdns"}
                or not isinstance(item["file"], str)
                or not re.fullmatch(r"td-(?:otbr-cli|otbr-restapi|ha-matter-ws|mdns-scopes)-[a-z0-9-]+(?:\.outcome)?\.json", item["file"])
                or item["file"] in seen or "unified" in item["file"]
                or item["file"].endswith(("actions-list.json", "server-info.json", "thread-diagnostics.json"))
                or item["role"] not in {"records", "projection", "identity", "outcome"}
                or type(item["required"]) is not bool
                or item["extractor"] not in {"raw-array", "json-api", "identity", "outcome",
                                             "ha-inventory", "ha-border-routers",
                                             "ha-native-topology", "ha-projection"}):
            raise HealthManifestError("Invalid original Unified evidence closure")
        seen.add(item["file"])
        if not item["file"].startswith("td-" + item["source"] + "-"):
            raise HealthManifestError("Unified evidence source/filename mismatch")
    return freeze(plain(value))


def validate_catalog_recipe(raw, entry, profile):
    from td_health_manifest import HealthManifestError
    recipe = entry.get("unified")
    if not isinstance(recipe, dict) or profile.evidence_report != recipe["reportFile"]:
        raise HealthManifestError("Unified evidenceReport must reference its catalog recipe")
    by_file = {d["files"][0]: d for d in raw["datasets"] if "unified" in d}
    dependencies = ([by_file[item["file"]] for item in recipe["inputs"]]
                    if entry["source"] == "multi-source" else [entry])
    expected = [{**item, "source": dependency["source"]}
                for dependency in dependencies for item in dependency["unified"]["inputs"]]
    if plain(entry["unifiedRecipe"]["rawInputs"]) != expected:
        raise HealthManifestError("Retained Unified recipe does not match the catalog raw closure")


def sample_sources(dataset):
    return {item["file"] for item in dataset.unified_recipe["rawInputs"]
            if item["role"] == "records" and item["source"] != "mdns"}


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Original source time must include a timezone")
    return parsed.astimezone(timezone.utc)
