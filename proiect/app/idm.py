"""Client of the Identity service (Lab 2, gRPC): token validation."""
import grpc

from .config import settings
from .proto import idm_pb2, idm_pb2_grpc


class InvalidToken(Exception):
    """The Identity service rejected the token."""


class IdmUnavailable(Exception):
    """The Identity service could not be reached."""


_stub = None


def _get_stub() -> idm_pb2_grpc.IdentityServiceStub:
    global _stub
    if _stub is None:      # created lazily so the channel belongs to the running event loop
        channel = grpc.aio.insecure_channel(settings.idm_grpc_addr)
        _stub = idm_pb2_grpc.IdentityServiceStub(channel)
    return _stub


async def validate(token: str) -> tuple[str, str]:
    """Return (sub, role) of a valid token."""
    try:
        claims = await _get_stub().ValidateToken(idm_pb2.TokenMessage(token=token),
                                                 timeout=settings.idm_grpc_timeout)
    except grpc.aio.AioRpcError as exc:
        if exc.code() in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED,
                          grpc.StatusCode.INVALID_ARGUMENT):
            raise InvalidToken(exc.details())
        raise IdmUnavailable(f"{exc.code().name}: {exc.details()}")
    return claims.sub, claims.role
