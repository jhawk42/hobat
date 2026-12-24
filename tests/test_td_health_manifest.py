"""Tests for the approved health dataset manifest."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from td_health_manifest import MANIFEST_PATH, HealthManifestError, load_health_manifest


EXPECTED_DATASETS = {
    "otbr_cli_unified",
    "otbr_restapi_unified",
    "ha_matter_ws_unified",
    "multi_source_unified",
}


def test_manifest_contains_only_approved_datasets() -> None:
    manifest = load_health_manifest()

    assert manifest.schema_version == 2
    assert manifest.roster_policy.digest == "3e6c56be6544c17ef36b9ed722fd49668c65eebada697bd4cc9db21a11887c54"
    assert set(manifest.datasets) == EXPECTED_DATASETS
    with pytest.raises(HealthManifestError, match="not health eligible"):
        manifest.dataset("otbr_cli_topology")
    matter_topology = manifest.ineligible_datasets["ha_matter_ws_topology_merge"]
    assert matter_topology.datasource_id == "ha-matter-ws"
    assert "separate stable identity context" in matter_topology.reason
    assert matter_topology.required_evidence == (
        "A dedicated cached identity file with one canonical extPanId and networkName",
        "Processor-owned normalization of native topology nodes and connections into canonical devices and relationships",
        "A merge outcome proving all required Matter inputs were collected successfully for one observation",
    )
    assert "ha_matter_ws_topology_merge" not in manifest.datasets


def test_manifest_rejects_unknown_dataset() -> None:
    with pytest.raises(HealthManifestError, match="not health eligible"):
        load_health_manifest().dataset("unsupported")


def test_schema_two_keeps_health_subset_and_roster_digest(tmp_path: Path) -> None:
    baseline = load_health_manifest()
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    raw["schemaVersion"] = 2
    extra = next(entry for entry in raw["datasets"] if entry["source"] == "mdns"
                 and "unified" not in entry).copy()
    extra["value"] = "mdns_scopes_test"
    extra.pop("mergeGroups", None)
    extra.pop("mergeInputs", None)
    raw["datasets"].append(extra)
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(raw), encoding="utf-8")

    expanded = load_health_manifest(path)

    assert expanded.schema_version == 2
    assert expanded.datasets == baseline.datasets
    assert expanded.roster_policy.digest == baseline.roster_policy.digest


def test_manifest_rejects_unsafe_filename(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "datasets": [
                    {
                        "source": "otbr-cli",
                        "value": "unsafe",
                        "files": ["../secret.json"],
                        "mergeStrategy": "none",
                        "rowExtractor": "raw-array",
                        "adaptor": "raw-array",
                        "healthEligible": True,
                        "healthProfile": "profile-v1",
                    }
                ],
                "healthProfiles": {
                    "profile-v1": {
                        "identityFile": "identity.json",
                        "requiredOutcomes": [],
                            "coverage": {
                                "availability": "sufficient",
                                "connectivity": "limited",
                                "delivery": "sufficient",
                                "resilience": "missing",
                                "externalRouting": "missing",
                            },
                            "topologyAuthority": False,
                            "borderRouterAuthority": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(HealthManifestError, match="path-safe"):
        load_health_manifest(manifest_path)


def test_browser_registry_health_metadata_matches_shared_manifest(node_run) -> None:
    root = Path(__file__).resolve().parents[1]
    node_run(
        root / "tests/js/run-health-manifest-contract.mjs",
        str(root / "src/td-dataset-manifest.json"),
    )


@pytest.mark.parametrize("mode", ["cached-files", "unified-originals-v1"])
def test_unshipped_health_input_mode_spellings_are_not_contract_aliases(mode):
    from dataclasses import replace
    from td_health_unified import validate_profile
    profile = load_health_manifest().dataset("otbr_cli_unified").health_profile
    with pytest.raises(HealthManifestError, match="inputMode"):
        validate_profile(replace(profile, input_mode=mode))


def test_device_identity_is_canonical_and_rejects_placeholders() -> None:
    from td_health_observation_model import device_id_from_ext_address

    assert device_id_from_ext_address("86:72:76:6A:E0:57:81:87") == "extaddr:8672766ae0578187"
    with pytest.raises(ValueError, match="non-placeholder"):
        device_id_from_ext_address("0000000000000000")
