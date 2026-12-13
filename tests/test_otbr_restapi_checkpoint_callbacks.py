from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import otbr_cli_meshdiag_childip6 as cli_childip6
import otbr_cli_meshdiag_childtable as cli_childtable
import otbr_cli_meshdiag_routerneighbortable as cli_neighbors
import otbr_restapi_devices as devices_module
import otbr_restapi_diagnostics as diagnostics_module
import otbr_restapi_mesh_diagnostics as mesh_module
import otbr_restapi_topology as topology_module
import otbr_restapi_cli as cli_module
from td_const import OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME
from otbr_restapi_util import CHILD_MEDIUM_DIAGNOSTIC_TLVS, OTBRRestApiClient


@pytest.fixture(autouse=True)
def _unicast_only_fetch_all(monkeypatch):
    """These tests cover the unicast sweep; multicast hybrid has its own tests."""
    monkeypatch.setattr(diagnostics_module, "_default_multicast_hybrid", lambda *_args: False)
    monkeypatch.setattr(topology_module, "_default_multicast_hybrid", lambda *_args: False)


def test_devices_fetch_skips_checkpoint_when_output_path_is_resolved_and_complete() -> None:
    client = Mock()
    client.fetch_device_collection.return_value = [{"id": "dev-1"}]
    args = SimpleNamespace(
        devices_command="fetch",
        device_count=255,
        max_age=60,
        max_retries=2,
        task_timeout=8,
        poll_interval=2.0,
        poll_timeout=8.0,
        resolved_output_path="/tmp/td-otbr-restapi-devices-fetch.json",
    )

    with patch.object(
        devices_module, "_write_checkpoint_best_effort"
    ) as checkpoint_write, patch.object(
        devices_module,
        "emit_rest_command_output",
        side_effect=lambda payload, *_args, **_kwargs: payload,
    ) as final_write:
        result = devices_module.dispatch_devices(client, args, raw_arg=False, fields=None)

    assert result == [{"id": "dev-1"}]
    checkpoint_write.assert_not_called()
    final_write.assert_called_once()
    assert final_write.call_args.args[1] == args.resolved_output_path


def test_diagnostics_fetch_all_invokes_checkpoint_callback_when_output_path_is_resolved() -> None:
    client = Mock()
    client.list_devices.return_value = [{"id": "dev-1"}]

    args = SimpleNamespace(
        diagnostics_command="fetch-all",
        no_enrich_mac_counters=True,
        no_update_devices=True,
        device_ids=None,
        destination_type="extended",
        task_timeout=8,
        poll_interval=2.0,
        poll_timeout=13.0,
        no_progress=True,
        no_fallback=True,
        preset="recommended",
        types=None,
        resolved_output_path="/tmp/td-otbr-restapi-diagnostics-fetch-all.json",
        items_only=True,
    )

    def _fake_fetch_all_devices_diagnostics(*_args, **kwargs):
        on_checkpoint = kwargs.get("on_checkpoint")
        assert on_checkpoint is not None
        on_checkpoint([{"id": "diag-1"}], 1, 1, "dev-1", "completed")
        return {
            "items": [{"id": "diag-1"}],
            "deviceResults": [{"deviceId": "dev-1", "status": "completed"}],
            "partial": False,
        }

    client.fetch_all_devices_diagnostics.side_effect = _fake_fetch_all_devices_diagnostics
    with patch.object(
        diagnostics_module, "_write_checkpoint_best_effort"
    ) as checkpoint_write, patch.object(
        diagnostics_module,
        "emit_rest_command_output",
        side_effect=lambda payload, *_args, **_kwargs: payload,
    ) as final_write:
        result = diagnostics_module.dispatch_diagnostics(client, args, raw_arg=False, fields=None)

    assert isinstance(result, list)
    checkpoint_write.assert_called_once()
    payload, checkpoint_path, command_name, stage = checkpoint_write.call_args.args
    assert payload == [{"id": "diag-1"}]
    assert checkpoint_path == Path("/tmp/td-otbr-restapi-diagnostics-fetch-all.partial.json")
    assert command_name == "otbr-restapi diagnostics fetch-all"
    assert stage == "device"
    final_write.assert_called_once()
    assert final_write.call_args.args[1] == args.resolved_output_path


def test_fast_pass_checkpoint_survives_detail_interruption(tmp_path, monkeypatch) -> None:
    client = OTBRRestApiClient(base_url="http://example.test")
    client.list_devices = lambda **_kwargs: [
        {
            "id": "1111111111111111",
            "role": "child",
            "mode": {"fullThreadDevice": False},
        }
    ]
    fetch = Mock(
        side_effect=[
            {
                "item": {"id": "diag-fast"},
                "action": {"id": "action-fast"},
                "diagnosticId": "diag-fast",
            },
            KeyboardInterrupt(),
        ]
    )
    monkeypatch.setattr(client, "fetch_device_diagnostics", fetch)
    args = cli_module.build_parser().parse_args(
        [
            "diagnostics",
            "fetch-all",
            "--no-update-devices",
            "--preserve-diagnostics",
            "--children-fetch-detail",
        ]
    )
    output_path = tmp_path / "td-otbr-restapi-diagnostics-fetch-all.json"
    args.resolved_output_path = str(output_path)

    with pytest.raises(KeyboardInterrupt):
        diagnostics_module.dispatch_diagnostics(
            client, args, raw_arg=False, fields=None
        )

    checkpoint_path = tmp_path / "td-otbr-restapi-diagnostics-fetch-all.partial.json"
    assert json.loads(checkpoint_path.read_text(encoding="utf-8")) == [
        {"id": "diag-fast"}
    ]
    assert not output_path.exists()
    assert [call.kwargs["types"] for call in fetch.call_args_list] == [
        diagnostics_module.BASIC_DIAGNOSTIC_TLVS,
        CHILD_MEDIUM_DIAGNOSTIC_TLVS,
    ]


def test_topology_wires_fast_pass_checkpoint_to_canonical_snapshot(tmp_path) -> None:
    args = cli_module.build_parser().parse_args(
        [
            "--no-progress",
            "topology",
            "--skip-devices",
            "--no-update-devices",
            "--skip-mesh-diagnostics",
        ]
    )
    args.td_data_dir = tmp_path
    client = Mock()
    client.list_devices.return_value = [
        {
            "id": "1111111111111111",
            "role": "child",
            "mode": {"device": "MTD"},
        }
    ]
    client.fetch_all_devices_diagnostics.side_effect = lambda *_args, **kwargs: (
        kwargs["on_pass_checkpoint"](
            [{"id": "diag-fast"}], 1, 1, "1111111111111111", "fast"
        )
        or {
            "items": [{"id": "diag-fast"}],
            "deviceResults": [],
            "partial": False,
        }
    )

    with patch.object(
        diagnostics_module, "_write_checkpoint_best_effort"
    ) as checkpoint_write, patch.object(
        topology_module,
        "emit_rest_payload_output",
        wraps=topology_module.emit_rest_payload_output,
    ):
        topology_module.dispatch_topology(client, args, raw_arg=False)

    checkpoint_write.assert_called_once()
    payload, checkpoint_path, command_name, stage = checkpoint_write.call_args.args
    assert payload == [{"id": "diag-fast"}]
    assert checkpoint_path == tmp_path / "td-otbr-restapi-diagnostics-fetch-all.partial.json"
    assert command_name == "topology"
    assert stage == "diagnostics.pass:fast"


def test_mesh_diagnostics_fetch_all_invokes_checkpoint_callback_when_output_path_is_resolved(tmp_path) -> None:
    client = Mock()
    client.list_devices.return_value = [{"id": "dev-1", "rloc16": "0x4000"}]

    args = SimpleNamespace(
        mesh_diag_command="fetch-all",
        poll_timeout=8.0,
        poll_interval=2.0,
        destination_type="extended",
        task_timeout=8,
        types=None,
        no_update_devices=True,
        routers_only=False,
        device_ids=None,
        no_progress=True,
        items_only=True,
        resolved_output_path=str(tmp_path / "td-otbr-restapi-mesh-diagnostics-fetch-all.json"),
    )

    def _fake_fetch_mesh_all(*_args, **kwargs):
        on_checkpoint = kwargs.get("on_checkpoint")
        assert on_checkpoint is not None
        assert kwargs.get("items_only") is False
        on_checkpoint([{"id": "mesh-1"}], 1, 1, "dev-1", "completed")
        return {"items": [{"id": "mesh-1"}], "deviceResults": [], "partial": False}

    client.fetch_mesh_diagnostics_all_devices.side_effect = _fake_fetch_mesh_all

    with patch.object(
        mesh_module, "_write_checkpoint_best_effort"
    ) as checkpoint_write, patch.object(
        mesh_module,
        "emit_rest_command_output",
        side_effect=lambda payload, *_args, **_kwargs: payload,
    ) as final_write:
        result = mesh_module.dispatch_mesh_diagnostics(client, args, raw_arg=False)

    assert result == [{"id": "mesh-1"}]
    checkpoint_write.assert_called_once()
    payload, checkpoint_path = checkpoint_write.call_args.args
    assert payload == [{"id": "mesh-1"}]
    assert checkpoint_path == tmp_path / "td-otbr-restapi-mesh-diagnostics-fetch-all.partial.json"
    final_write.assert_called_once()
    assert final_write.call_args.args[1] == args.resolved_output_path


@pytest.mark.parametrize(
    ("module", "helper_args"),
    [
        (devices_module, ([{"id": "dev-1"}], Path("/tmp/devices.partial.json"))),
        (
            diagnostics_module,
            (
                [{"id": "diag-1"}],
                Path("/tmp/diagnostics.partial.json"),
                "otbr-restapi diagnostics fetch-all",
                "device",
            ),
        ),
        (mesh_module, ([{"id": "mesh-1"}], Path("/tmp/mesh.partial.json"))),
        (cli_childip6, ([{"id": "childip6-1"}], Path("/tmp/childip6.partial.json"))),
        (cli_childtable, ([{"id": "childtable-1"}], Path("/tmp/childtable.partial.json"))),
        (cli_neighbors, ([{"id": "neighbor-1"}], Path("/tmp/neighbors.partial.json"))),
    ],
)
def test_best_effort_checkpoint_write_failures_warn_and_continue(
    caplog, module, helper_args
):
    with patch.object(
        module, "save_json_atomic", side_effect=OSError("checkpoint disk full")
    ):
        module._write_checkpoint_best_effort(*helper_args)

    assert "checkpoint_write_failed" in caplog.text
    assert "action=continue_best_effort" in caplog.text


@pytest.mark.parametrize("module,extra", [
    (diagnostics_module, ("diagnostics fetch-all", "initial")),
    (mesh_module, ()),
])
@pytest.mark.parametrize("payload,disposition", [
    ([], "skipped_unusable"), ([{"id": "one"}], "written"),
])
def test_rest_checkpoint_reports_actual_write(tmp_path, caplog, module, extra, payload, disposition):
    import logging

    path = tmp_path / "checkpoint.json"
    with caplog.at_level(logging.INFO):
        module._write_checkpoint_best_effort(payload, path, *extra)
    assert f'disposition="{disposition}"' in caplog.text
    assert path.exists() is bool(payload)


@pytest.mark.parametrize("module,extra", [
    (diagnostics_module, ("diagnostics fetch-all", "initial")),
    (mesh_module, ()),
])
def test_rest_checkpoint_failure_event_is_safe(tmp_path, caplog, module, extra):
    import logging

    with caplog.at_level(logging.INFO), patch.object(
        module, "save_checkpoint_json", side_effect=OSError("networkKey=sentinel-secret")
    ):
        module._write_checkpoint_best_effort(
            [{"id": "one"}], tmp_path / "password=path-secret\ncheckpoint.json", *extra
        )
    event = next(record.message for record in caplog.records if record.message.startswith('event="checkpoint"'))
    assert 'disposition="failed"' in event
    assert "sentinel-secret" not in caplog.text
    assert "path-secret" not in caplog.text
    assert "\ncheckpoint.json" not in caplog.text


def test_rest_fetch_dispatchers_do_not_checkpoint_without_output_path() -> None:
    devices_client = Mock()
    devices_client.fetch_device_collection.return_value = [{"id": "dev-1"}]
    devices_args = SimpleNamespace(
        devices_command="fetch",
        device_count=255,
        max_age=60,
        max_retries=2,
        task_timeout=8,
        poll_interval=2.0,
        poll_timeout=8.0,
        resolved_output_path=None,
    )

    diagnostics_client = Mock()
    diagnostics_client.list_devices.return_value = [{"id": "dev-1"}]
    diagnostics_client.fetch_all_devices_diagnostics.return_value = {
        "items": [{"id": "diag-1"}],
        "deviceResults": [],
        "partial": False,
    }
    diagnostics_args = SimpleNamespace(
        diagnostics_command="fetch-all",
        no_enrich_mac_counters=True,
        no_update_devices=True,
        device_ids=None,
        destination_type="extended",
        task_timeout=8,
        poll_interval=2.0,
        poll_timeout=13.0,
        no_progress=True,
        no_fallback=True,
        preset="recommended",
        types=None,
        resolved_output_path=None,
        items_only=True,
    )

    mesh_client = Mock()
    mesh_client.list_devices.return_value = [{"id": "dev-1", "rloc16": "0x4000"}]
    mesh_client.fetch_mesh_diagnostics_all_devices.return_value = {
        "items": [{"id": "mesh-1"}], "deviceResults": [], "partial": False,
    }
    mesh_args = SimpleNamespace(
        mesh_diag_command="fetch-all",
        poll_timeout=8.0,
        poll_interval=2.0,
        destination_type="extended",
        task_timeout=8,
        types=None,
        no_update_devices=True,
        routers_only=False,
        device_ids=None,
        no_progress=True,
        items_only=True,
        resolved_output_path=None,
    )

    with patch.object(devices_module, "_write_checkpoint_best_effort") as devices_write, patch.object(
        diagnostics_module, "_write_checkpoint_best_effort"
    ) as diagnostics_write, patch.object(
        mesh_module, "_write_checkpoint_best_effort"
    ) as mesh_write:
        assert devices_module.dispatch_devices(
            devices_client, devices_args, raw_arg=False, fields=None
        ) == [{"id": "dev-1"}]
        assert diagnostics_module.dispatch_diagnostics(
            diagnostics_client, diagnostics_args, raw_arg=False, fields=None
        ) == [{"id": "diag-1"}]
        assert mesh_module.dispatch_mesh_diagnostics(
            mesh_client, mesh_args, raw_arg=False
        ) == [{"id": "mesh-1"}]

    devices_write.assert_not_called()
    diagnostics_write.assert_not_called()
    mesh_write.assert_not_called()
    diagnostics_client.list_devices.assert_called_once_with(raw=False)
    diagnostics_client.fetch_device_collection.assert_not_called()
    mesh_client.list_devices.assert_called_once_with(raw=False)
    mesh_client.fetch_device_collection.assert_not_called()


@pytest.mark.parametrize("resource", ["diagnostics", "mesh-diagnostics"])
def test_rest_fetch_all_refreshes_device_collection_by_default(resource):
    client = Mock()
    client.fetch_device_collection.return_value = [{"id": "dev-1", "rloc16": "0x4000"}]
    client.fetch_all_devices_diagnostics.return_value = {
        "items": [],
        "deviceResults": [],
        "partial": False,
    }
    client.fetch_mesh_diagnostics_all_devices.return_value = {
        "items": [],
        "deviceResults": [],
        "partial": False,
    }

    if resource == "diagnostics":
        args = SimpleNamespace(
            diagnostics_command="fetch-all",
            no_enrich_mac_counters=True,
            no_update_devices=False,
            device_ids=None,
            destination_type="extended",
            task_timeout=8,
            poll_interval=2.0,
            poll_timeout=13.0,
            no_progress=True,
            no_fallback=True,
            preset="recommended",
            types=None,
            items_only=True,
            resolved_output_path=None,
        )
        module = diagnostics_module
        dispatch = lambda: module.dispatch_diagnostics(
            client, args, raw_arg=False, fields=None
        )
    else:
        args = SimpleNamespace(
            mesh_diag_command="fetch-all",
            poll_timeout=8.0,
            poll_interval=2.0,
            destination_type="extended",
            task_timeout=8,
            types=None,
            no_update_devices=False,
            routers_only=False,
            device_ids=None,
            no_progress=True,
            no_fallback=True,
            items_only=True,
            resolved_output_path=None,
        )
        module = mesh_module
        dispatch = lambda: module.dispatch_mesh_diagnostics(
            client, args, raw_arg=False
        )

    with patch.object(module, "emit_rest_command_output", side_effect=lambda payload, *_args, **_kwargs: payload):
        dispatch()

    if resource == "diagnostics":
        client.fetch_device_collection.assert_called_once_with(
            device_count=255, items_only=True
        )
    else:
        client.fetch_device_collection.assert_called_once_with(items_only=True)
    client.list_devices.assert_not_called()


def test_rloc_expansion_checkpoints_use_expansion_stages(tmp_path) -> None:
    client = Mock()
    client.list_devices.return_value = []

    def fetch_all(_selected, **kwargs):
        kwargs["on_checkpoint"]([{"id": "base"}], 1, 1, "1111111111111111", "completed")
        kwargs["on_pass_checkpoint"]([{"id": "fast"}], 1, 1, "rloc:00382a", "fast")
        kwargs["on_checkpoint"]([{"id": "child"}], 1, 1, "rloc:00382a", "completed")
        return {"items": [{"id": "child"}], "deviceResults": [], "partial": False}

    client.fetch_all_devices_diagnostics.side_effect = fetch_all
    args = cli_module.build_parser().parse_args(
        ["diagnostics", "fetch-all", "--no-update-devices", "--children-expand-by-rloc"]
    )
    args.resolved_output_path = str(tmp_path / OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME)

    with patch.object(
        diagnostics_module, "_write_checkpoint_best_effort"
    ) as write_checkpoint, patch.object(diagnostics_module, "emit_rest_command_output"):
        diagnostics_module.dispatch_diagnostics(client, args, raw_arg=False, fields=None)

    assert [call.args[3] for call in write_checkpoint.call_args_list] == [
        "device",
        "expansion-pass:fast",
        "expansion",
    ]
