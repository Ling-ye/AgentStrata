"""Public Gateway API shared by protocol clients and the application host."""
from importlib import import_module
from typing import Any

# Protocol-only clients must not load the host's Agent and media dependencies.
_EXPORTS = {
    "AuthorizationDecisionRecord": ".state_store",
    "ActorTurnExecutorPort": ".coordinator",
    "GatewayIngressPort": ".channels",
    "CLIENT_CHANNEL": ".application",
    "ChannelOutboundPort": ".coordinator",
    "ChannelRuntimeError": ".channels",
    "ChannelRuntimeHealth": ".channels",
    "ChannelRuntimeManager": ".channels",
    "ChannelRuntimeState": ".channels",
    "DeliveryEventSinkPort": ".channels",
    "GATEWAY_EVENTS": ".protocol",
    "GATEWAY_METHODS": ".protocol",
    "GATEWAY_SCOPES": ".protocol",
    "PROTOCOL_MAX_VERSION": ".protocol",
    "PROTOCOL_MIN_VERSION": ".protocol",
    "GatewayCredentialAuthority": ".protocol",
    "GatewayCredentialBinding": ".protocol",
    "GatewayHandshakeAuthority": ".protocol",
    "GatewayProtocolError": ".protocol",
    "GatewayClientContext": ".server",
    "GatewayApplicationDispatcher": ".dispatcher",
    "GatewayApplicationError": ".application",
    "GatewayDispatchError": ".server",
    "GatewayEventVisibilityPolicy": ".server",
    "GatewayMutationReconciliation": ".server",
    "GatewayEventRecord": ".state_store",
    "GatewayEventPublisher": ".events",
    "GatewayEventReplay": ".state_store",
    "GatewayPublishResult": ".server",
    "GatewayReplayBatch": ".server",
    "GatewayRequestDispatcher": ".server",
    "GatewaySessionEventVisibility": ".events",
    "GatewaySessionService": ".application",
    "GatewayServerConfig": ".server",
    "GatewayServerHealth": ".server",
    "GatewayServerLifecycleError": ".server",
    "GatewayStateError": ".state_store",
    "GatewayStateStore": ".state_store",
    "GatewayWebSocketServer": ".server",
    "IdempotencyConflict": ".state_store",
    "IdempotencyReservation": ".state_store",
    "IngressConflict": ".state_store",
    "IngressRecord": ".state_store",
    "IngressReservation": ".state_store",
    "OutboundConflict": ".state_store",
    "OutboundRecord": ".state_store",
    "RunConflict": ".state_store",
    "RunOutcome": ".state_store",
    "RunRecord": ".state_store",
    "RunState": ".state_store",
    "SessionPage": ".application",
    "SessionConflict": ".state_store",
    "SessionRecord": ".state_store",
    "StaticGatewayCredentialAuthority": ".protocol",
    "StaleWriterGeneration": ".state_store",
    "GatewayTurnCoordinator": ".coordinator",
    "GatewayTurnCoordinatorError": ".coordinator",
    "LiveEventSink": ".events",
    "client_account": ".application",
    "conversation_authority_ref": ".application",
    "decode_frame": ".protocol",
    "encode_frame": ".protocol",
    "request_fingerprint": ".protocol",
    "is_gateway_admin": ".application",
    "validate_request_access": ".protocol",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
