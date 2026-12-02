"""Authorization (FR-AUTH-02).

Tokens are issued by the Identity service (Lab 2) and validated here through its gRPC
`ValidateToken` call. This service only enforces RBAC on the returned claims:
sub (the user's id in the Identity service), role ("administrator" | "maintainer").
"""
from dataclasses import dataclass
from enum import Enum

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import idm

bearer_scheme = HTTPBearer(auto_error=False, description="Token issued by the Identity service (validated over gRPC)")


class Role(str, Enum):
    ADMIN = "admin"
    MAINTAINER = "maintainer"


@dataclass(frozen=True)
class Principal:
    username: str
    role: Role

    @property
    def is_admin(self) -> bool:
        return self.role == Role.ADMIN


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, detail=detail,
                         headers={"WWW-Authenticate": "Bearer"})


# role names used by the Identity service -> roles of this service
_ROLES = {"administrator": Role.ADMIN, "admin": Role.ADMIN, "maintainer": Role.MAINTAINER}


async def get_principal(creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)) -> Principal:
    if creds is None:
        raise _unauthorized("Missing bearer token")
    try:
        sub, role_name = await idm.validate(creds.credentials)
    except idm.InvalidToken:
        raise _unauthorized("Invalid token")
    except idm.IdmUnavailable:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Identity service unavailable",
                            headers={"Retry-After": "5"})
    role = _ROLES.get(role_name)
    if role is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Unknown role")
    return Principal(username=sub, role=role)      # `username` holds the token's `sub` (user id)


def require(*roles: Role):
    """Dependency factory: allow only the given roles."""
    def checker(principal: Principal = Depends(get_principal)) -> Principal:
        if principal.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                detail=f"Role '{principal.role.value}' is not allowed to do this")
        return principal
    return checker


any_user = require(Role.ADMIN, Role.MAINTAINER)
admin_only = require(Role.ADMIN)
maintainer_only = require(Role.MAINTAINER)
