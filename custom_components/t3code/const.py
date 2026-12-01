"""Constants for the T3 Code integration."""

from __future__ import annotations

DOMAIN = "t3code"
CONF_BASE_URL = "base_url"
CONF_TOKEN = "token"
CONF_CONNECTION_TYPE = "connection_type"
CONF_ENVIRONMENTS = "environments"
CONF_ENVIRONMENT_ID = "environment_id"
CONF_DPOP_KEY = "dpop_key"
CONF_CLOUD_REFRESH_TOKEN = "cloud_refresh_token"

CONNECTION_TYPE_CONNECT = "connect"
CONNECTION_TYPE_CONNECT_MULTI = "connect_multi"
CONNECTION_TYPE_CONNECT_PAIRING = "connect_pairing"

PLATFORMS = ["sensor", "binary_sensor", "event"]

SCOPE_ORCHESTRATION_READ = "orchestration:read"
SCOPE_DIAGNOSTICS_READ = "diagnostics:read"
# Everything a bearer token supplied by the user may grant. The integration only
# reads, so a token that can also operate or write is refused rather than stored.
BEARER_TOKEN_ALLOWED_SCOPES = frozenset(
    {SCOPE_ORCHESTRATION_READ, SCOPE_DIAGNOSTICS_READ}
)

# Live run phases and finished run statuses from T3 orchestration protocol v2.
ACTIVE_RUN_STATUSES = ("preparing", "queued", "starting", "running", "waiting")
TERMINAL_RUN_STATUSES = (
    "completed",
    "interrupted",
    "failed",
    "cancelled",
    "rolled_back",
)

EVENT_TYPES = (
    "approval_required",
    "user_input_required",
    "run_finished",
    "run_failed",
)
BUS_EVENT = f"{DOMAIN}_event"

RPC_SUBSCRIBE_SHELL = "orchestration.subscribeShell"
RPC_SERVER_GET_USAGE_SUMMARY = "server.getUsageSummary"
RPC_SUBSCRIBE_SERVER_CONFIG = "subscribeServerConfig"
ORCHESTRATION_PROTOCOL_VERSION = 2
ORCHESTRATION_PROTOCOL_HEADER = "x-t3-orchestration-protocol"
