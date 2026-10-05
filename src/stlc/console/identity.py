"""Who is at the console: the signed-in user, never a name typed into the page.

The person recorded on a checkpoint answer, a chat turn or a started run is the console's
signed-in identity, resolved on the server. Anything the browser sends as an "actor" is
ignored. In a company deployment the identity comes from SSO (an identity-aware proxy in
front of the console, or the IDE's sign-in). This demo has no EverDemo directory, so
:class:`DemoSso` stands in: it signs in one configured login and says so everywhere it is
shown (``verified`` is False). No login configured means nobody is signed in, and the
console refuses every recorded action (fail closed).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Protocol

# a login shaped like an SSO user principal name: local@domain
_LOGIN = re.compile(r"^[A-Za-z0-9._%+-]{1,40}@[A-Za-z0-9.-]{1,30}\.[A-Za-z]{2,10}$")


class IdentityNotConfigured(ValueError):
    pass


@dataclass(frozen=True)
class Identity:
    login: str  # the SSO login, e.g. qa.engineer@everdemo.example
    name: str  # display name
    provider: str  # "demo-sso", later the real IdP
    verified: bool  # False: nobody proved who this is (demo SSO)

    @property
    def actor(self) -> str:
        """The audit and checkpoint actor: ``human:<login>``."""
        return f"human:{self.login}"

    def public(self) -> dict[str, object]:
        return {
            "login": self.login,
            "name": self.name,
            "provider": self.provider,
            "verified": self.verified,
        }


class IdentityProvider(Protocol):
    def current(self) -> Identity | None: ...


class DemoSso:
    """Stand-in SSO for the demo: one configured, unverified login."""

    PROVIDER = "demo-sso"

    def __init__(self, login: str | None, name: str | None = None):
        self._identity: Identity | None = None
        login = (login or "").strip()
        if not login:
            return
        if not _LOGIN.match(login):
            raise IdentityNotConfigured(
                f"GATE_DEMO_USER must look like an SSO login (name@domain), got {login!r}"
            )
        display = (name or "").strip()[:60] or login.split("@")[0].replace(".", " ").title()
        self._identity = Identity(login.lower(), display, self.PROVIDER, verified=False)

    @classmethod
    def from_env(cls) -> DemoSso:
        return cls(os.environ.get("GATE_DEMO_USER"), os.environ.get("GATE_DEMO_NAME"))

    def current(self) -> Identity | None:
        return self._identity
