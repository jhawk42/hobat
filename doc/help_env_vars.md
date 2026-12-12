# Environment Variables

Command-line options take precedence over environment variables. Data-directory
defaults are selected only when neither `--datadir` nor `TD_DATA_DIR` is set.

| module name | environment variable name | default value | description of what the env var does |
| --- | --- | --- | --- |
| `td_logging.py` | `TD_DEBUG_LEVEL` | `INFO` | Sets the default logging level for both entry points. Accepted values are `DEBUG`, `INFO`, `WARNING`, and `ERROR` (case-insensitive; surrounding whitespace is ignored). CLI logging switches take precedence: `--debug`/`-d`, then `--verbose`/`-v`, then this environment variable. Invalid values fail only when no CLI level switch overrides them. |
| `td_logging.py` | `TD_RUN_CMD` | Unset | Optional log-only command correlation ID. The local collection wrapper assigns one run-local ID per child invocation; standalone commands normally omit it. It does not change collection, output files, or secret-redaction policy. See [collector observability](help_td_cli.md#collector-observability). |
| `util_data.py` | `TD_DATA_DIR` | Unset by default; used when `--datadir` is not provided, then `/data` (if present), else `./data` | Sets the data directory path used for reading/writing tdash JSON data files, including composite CLI workflows such as `td_cli otbr-cli topology`. |
| `util_data.py` | `TD_EXT_PAN_ID` | Unset | Collector-only fallback for snapshots with no observed Extended PAN ID. `--ext-pan-id` overrides it where available. Does not select a merge output network. |
| `td_webserver.py` | `HOST` | `""` (bind all interfaces) | Sets the default host/interface that the web server binds to when `--host` is not passed. |
| `td_webserver.py` | `PORT` | `9165` | Sets the default web server port when `--port` is not passed. |
| `td_webserver.py` | `TD_FILE_CACHE_MAX_AGE` | `86400` | Sets the default max-age (seconds) used for data file cache headers and freshness checks when `--file-cache-max-age` is not passed. |
| `td_webserver.py` | `TD_ACTION_COST_FACTOR` | `1.5` | Multiplies each data-file action's map cost to set its subprocess timeout, for both synchronous and asynchronous refreshes. Set a finite number at least `1.5` (for example, `2.5`) that yields finite timeouts before starting the server; invalid values fail startup. Does not change dataset estimates, dispatch selection, or collector-internal timeouts. |
| `td_webserver.py` | `TD_DEVICE_ACTIONS_ENABLED` | Enabled | Enables or disables all active Device Diagnostics actions. Accepted values are `1`, `true`, `yes`, `on`, `0`, `false`, `no`, and `off` (case-insensitive; blank is unset); invalid non-empty values fail startup. `--disable-device-actions` takes precedence. |
| `td_webserver.py` | `TD_DEVICE_RESET_ENABLED` | Enabled | Enables or disables destructive OTBR Reset Counters when device actions are enabled. Accepted values match `TD_DEVICE_ACTIONS_ENABLED`; invalid non-empty values fail startup. `--disable-device-reset` takes precedence. |
| `otbr_restapi_util.py` | `OT_REST_LISTEN_ADDR` | `127.0.0.1` | Sets the default OTBR REST API host used by the OTBR REST CLI/client when `--host` is not provided. Empty values fall back to `127.0.0.1`. |
| `otbr_restapi_util.py` | `OT_REST_LISTEN_PORT` | `8081` | Sets the default OTBR REST API port used by the OTBR REST CLI/client when `--port` is not provided. Invalid or empty values fall back to `8081`. |
| `ha_matter_ws_contract.py` | `TD_HA_MATTER_WS_HOST` | `localhost` | Sets the default Home Assistant Matter WebSocket host when `--host` is not provided. Empty values fall back to `localhost`; `--uri` overrides the complete endpoint. |
| `ha_matter_ws_contract.py` | `TD_HA_MATTER_WS_PORT` | `5580` | Sets the default Home Assistant Matter WebSocket port when `--port` is not provided. Invalid or empty values fall back to `5580`; `--uri` overrides the complete endpoint. |
| `util_ot_ctl.py` | `TD_OTBR_CONTAINER_NAME` | `otbr` | Overrides the OTBR Docker container name used when running `ot-ctl` via `docker exec`, including composite otbr-cli workflows. |
| `util_ot_ctl.py` | `TD_OTBR_CONTAINER_USE` | `1` | Controls whether to use Docker container execution for `ot-ctl` (`1` = use container, `0` = run locally without `docker exec`) across all otbr-cli commands, including `td_cli otbr-cli topology`. |
| `util_ot_ctl.py` | `TD_OT_CTL_TIMEOUT` | `30` | Sets the timeout (seconds) for each `ot-ctl` subprocess execution. A timeout is returned as a command error; `util_ot_ctl.py` does not retry it. |
| `mdns_thread_scopes.py` | `TD_MDNS_BROWSE_TIMEOUT` | `3` | Sets the idle browse timeout (seconds) when `--browse-timeout` is not provided. |

`OT_REST_LISTEN_ADDR` and `OT_REST_LISTEN_PORT` use the same names as OTBR's
container configuration, but here they select the client destination. Use
`--base-url` to override both host and port with a complete URL.
