# T3 Code Monitor for Home Assistant

Monitor an **already-running** T3 Code environment from Home Assistant. This is a HACS custom integration, not a Home Assistant add-on: it does not install or run T3 Code, and it does not publish activity to T3 Connect. It can connect directly to a local environment or through an already-configured T3 Connect route.

## MVP

- One environment per integration entry, configured in the HA UI.
- Read-only aggregate sensors for running/waiting threads, pending approvals/input, failed and settled threads, subagents, and archived threads.
- A connection-health binary sensor.
- Push-based events for approval requests, user-input requests, finished runs, and failed runs (event entity plus a `t3code_event` bus event).
- Read-only aggregate and per-environment usage and estimated-cost history for the current month and rolling 90 days, plus provider-reported quota windows.
- No control or command services.
- Snapshot plus resumable live shell updates; snapshots on initial setup/reconnect are baselines.

This integration speaks T3 **orchestration protocol 2** (T3 Code server 0.1.5 and later); servers that only speak protocol 1 are not supported. The protocol is sent as the `x-t3-orchestration-protocol: 2` header on the shell snapshot and as `orchestrationProtocol=2` on the WebSocket.

T3 Code's shell RPC is currently an in-source client/server contract, not a documented stable third-party API. Compatibility with future T3 versions is not guaranteed. `orchestration:read` cannot mutate T3 state, but it can read files accessible to the T3 server account; protect the integration credentials accordingly.

## Install with HACS

Until this repository is accepted into HACS's default store, add it as a custom repository:

1. In HACS, open **Integrations → ⋮ → Custom repositories**.
2. Add `https://github.com/ijtan/ha-t3code-monitor` and choose **Integration** as the category.
3. Install **T3 Code Monitor**, restart Home Assistant, then add it from **Settings → Devices & services**.

Manual installation is also possible: copy `custom_components/t3code` into Home Assistant's `custom_components` directory and restart.

## Pair and configure

On the T3 host, create a one-time pairing credential, for example:

```sh
t3 auth pairing create --label "Home Assistant"
```

Run this for the target environment and copy the credential from the output. In Home Assistant, enter the environment's base URL (for example `http://192.168.1.20:3773` or the base URL of its existing T3 Connect route) and the one-time pairing credential. Do not append `/api` or `/ws`. The host must already be reachable from HA; this integration does not sign in to T3 Connect or create tunnels.

The integration exchanges the one-time credential for a bearer session narrowed to **only** `orchestration:read`. T3 Code currently issues these bearer sessions for 30 days; when one expires, use the integration's **Configure** option with a newly created pairing credential to renew. Pairing credentials are short-lived and single-use. T3's `orchestration:read` scope is still broader than status telemetry because it permits reading files accessible to the server account.

### Bearer token instead of a pairing credential

To avoid renewing every 30 days, or to enable the usage sensors on servers that require `diagnostics:read` for them, issue a bearer token on the T3 host and enter it in the same field, during setup or later through **Configure**:

```sh
t3 auth session issue --scope orchestration:read --scope diagnostics:read --ttl 365d --label "Home Assistant" --token-only
```

Leave out `--scope diagnostics:read` if you do not want the usage sensors. Always pass `--scope`: without it `t3 auth session issue` grants its full default set, including operating, terminal, and filesystem-write access.

The token is used exactly as issued and is never exchanged, so it expires when its `--ttl` runs out. Before accepting it, the integration asks T3 (`GET /api/auth/session`) which scopes it carries and refuses it unless it grants `orchestration:read` and nothing other than `orchestration:read` and `diagnostics:read`; a broader token is never stored. Anything of 32 characters or more in the credential field is treated as a bearer token, anything shorter as a pairing credential.

A bearer token is a long-lived secret stored in Home Assistant's configuration storage. Prefer an HTTPS or otherwise private (for example tailnet) environment URL, and revoke a token you no longer use with `t3 auth session list` and `t3 auth session revoke <session-id>`.

## Entities

Each environment creates these count sensors, all describing visible (not archived, not deleted) T3 threads rather than operating-system processes:

| Sensor | Counts |
| --- | --- |
| Visible threads | Top-level threads (subagents excluded) |
| Running threads | Top-level threads whose run is preparing, queued, starting, or running |
| Waiting threads | Top-level threads whose run is waiting |
| Pending approvals | Threads, including subagents, with a pending approval (command, file read/change, permission, MCP elicitation, ...) |
| Pending input | Threads, including subagents, waiting for user input |
| Failed threads | Threads, including subagents, whose latest run failed |
| Settled threads | Top-level threads marked settled |
| Subagent threads | Subagent threads |
| Running subagents | Subagent threads with an active run |
| Archived threads | Archived threads included in the shell snapshot |

The connection binary sensor reflects whether the integration can reach and synchronize with the environment. Upgrading from the protocol-1 release leaves its old `Sessions ...` and `Running turns` sensors orphaned; remove them from **Settings → Entities**.

## Events

Each entry has an **Activity** event entity with the event types below. Every event is also fired on the Home Assistant event bus as `t3code_event`, with the event type in `type`, which is usually the easiest trigger for automations.

| Event type | When |
| --- | --- |
| `approval_required` | A thread gets a new pending approval request |
| `user_input_required` | A thread gets a new pending user-input request |
| `run_finished` | A run ends as `completed`, `interrupted`, `cancelled`, or `rolled_back` (see `run_status`) |
| `run_failed` | A run ends as `failed` |

Event data: `environment_id`, `environment_name`, `thread_id`, `thread_title`, `project_id`, `project_name`, `is_subagent`, `parent_thread_id`, `run_id`, `run_status`, `run_started_at`, `run_completed_at`, `request_id`, `request_kind`, `error`, `error_class`, `error_code`, `usage_limit_reset_at` (plus `type` and `entry_id` on the bus event). Fields that do not apply are `null`.

Events are derived from per-thread transitions, not aggregate counts, and are deduplicated: each request id and each run id is announced at most once per thread. The first snapshot after Home Assistant starts or the entry reloads is a silent baseline, so already-pending requests and already-finished runs do not fire. After that, periodic snapshot polls and reconnect snapshots also announce transitions the stream missed, still at most once each. T3's stream is a coalesced state projection rather than an audit log: a request that is raised and resolved entirely during a disconnect, or between two updates, cannot be observed.

Example automation that forwards events to a `script.notify` script (adjust the script's fields to your own):

```yaml
alias: T3 Code notifications
triggers:
  - trigger: event
    event_type: t3code_event
conditions:
  # Skip subagent runs finishing; keep their approvals, input requests, and failures.
  - condition: template
    value_template: >
      {{ not (trigger.event.data.is_subagent and trigger.event.data.type == 'run_finished') }}
actions:
  - action: script.notify
    data:
      title: >
        {% set labels = {
          'approval_required': 'Approval required',
          'user_input_required': 'Input required',
          'run_finished': 'Run finished',
          'run_failed': 'Run failed'} %}
        T3 {{ labels.get(trigger.event.data.type, trigger.event.data.type) }}
      message: >
        {{ trigger.event.data.thread_title or trigger.event.data.thread_id }}
        ({{ trigger.event.data.project_name or 'no project' }},
        {{ trigger.event.data.environment_name }})
        {%- if trigger.event.data.type == 'run_finished' and trigger.event.data.run_status != 'completed' %}: {{ trigger.event.data.run_status }}{% endif %}
        {%- if trigger.event.data.error %}: {{ trigger.event.data.error }}{% endif %}
mode: queued
```

To trigger on the event entity instead, use a state trigger on `event.<name>_activity` and read `trigger.to_state.attributes.event_type` and the same data attributes.

Usage sensors report provider token totals and estimated API-equivalent cost for the current calendar month and rolling 90 days. They refresh every 30 minutes, use the Home Assistant time zone, and combine selected environments while deduplicating matching physical transcript sources. Attributes expose input/cache/output breakdowns, provider totals, pricing quality, and source coverage. This data comes from provider transcript usage on the monitored hosts and can include CLI or other application activity, not just T3 Code sessions. Estimated API-equivalent cost is not a subscription bill; records without known prices are included in token totals and identified as unpriced.

When a T3 Connect entry contains multiple environments, the entry-level sensors remain aggregates and each selected environment also gets its own Home Assistant device with per-environment shell counters, usage totals, provider-limit window count, and connection status. The aggregate connection sensor is on only when every selected environment is reachable; per-environment connection sensors identify which host is unavailable. These per-environment entities are omitted for single-environment entries to avoid duplicating the aggregate sensors.

Provider limit sensors are created when T3 reports quota windows for configured providers or usage-limit sources. Each reports **remaining percent**, with used percent, provider/window, last check, and reset time in attributes. A diagnostic sensor reports how many windows T3 currently exposes and how many environment limit streams are connected. Limit updates use T3's server-config push stream. Limits are provider-reported and provider-dependent; some accounts provide no quota window, and remaining token counts are not available unless the provider itself reports them.

## Limitations

- One-time pairing must currently be created on each T3 host; T3 Connect account OAuth is used for environment discovery only.
- The WebSocket stream is a coalesced state projection, not an audit log. A 30-second snapshot refresh reconciles missed updates; brief intermediate states may not appear.
- Reconnect and poll snapshots announce missed request and run transitions (once each) but cannot recover intermediate states that were already gone.
- Usage history and quota coverage depend on T3 Code's provider support and accessible transcript sources.
- T3 Code 0.1.5 requires the `diagnostics:read` permission for `server.getUsageSummary`. A pairing credential is only ever exchanged for `orchestration:read`, so with one the usage token/cost sensors stay unavailable on such servers (logged once at info level); a bearer token that also carries `diagnostics:read` enables them. Provider limit windows from `subscribeServerConfig` work either way.

## Connection troubleshooting

The setup form shows the latest connection diagnostic. Home Assistant logs initial setup failures and later connection changes under `custom_components.t3code.coordinator`, with the affected environment name and ID. Repeated reconnect failures are reduced to debug-level messages until the connection recovers. Config-flow and credential renewal issues are logged under `custom_components.t3code.config_flow`. The URL must be the T3 environment's API origin, such as `http://192.168.1.20:3773` or the direct environment hostname provided by T3 Connect. Do not enter `app.t3.codes`, a T3 account page, or a `/pair` URL. Also confirm the HA host itself can resolve and reach that address. Diagnostics intentionally omit credentials, URL paths, and query strings. If setup still fails, share the relevant warning and error lines, but never share the pairing credential, bearer token, or access token.

### T3 Connect account setup

Choose **T3 Connect account** during setup to authorize Home Assistant with T3's OAuth device flow and discover environments already linked to the account. Select one or more environments, then create and enter a one-time pairing credential on each selected T3 host. Home Assistant uses the discovered managed endpoint URL to exchange each credential directly for `orchestration:read`; it does not use the relay DPoP connection exchange. The aggregate sensors sum counts across selected environments. Pairing credentials are single-use, and the resulting access tokens can be renewed from the integration's **Configure** action using newly created pairing credentials. A read-only bearer token is accepted in place of a pairing credential here too. This flow does not create environment links or change T3 settings.

## License

This project is licensed under **GNU GPL version 3 only**. See [LICENSE](LICENSE).
