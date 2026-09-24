"""Whether an inbound webhook is allowed to trigger flows.

``/hooks`` is public, accepts any path under ``/hooks/{slug:path}``, and
the flow matcher reads ``family`` / ``notification_type`` / ``filters``
straight out of the request body. Until this module existed, the
signature was verified, stored on the event for the Explorer to draw a
chip with, and then ignored: ``_enqueue_matching_flows`` ran regardless.

So a configured signing secret bought nothing. Anyone who knew the
hostname could POST a hand-written Verkada envelope and fire whatever
enabled flow matched it -- and ``engine/actions`` contains
``verkada_unlock_door`` and ``verkada_activate_scenario``, both reachable
from templates that ship in this repo (``ocr-triggered-unlock``,
``poi-triggered-lockdown``). Worse, the bypass did not even need a real
org: ``_get_or_autocreate_connection`` returns None for a body with no
``org_id``, which made ``signature_status`` None, which was not checked
either.

That last detail drives the design. Enforcement here is **global, not
per-connection**: once any Verkada connection in the install has a
signing secret, every webhook must verify, including ones that match no
connection at all. Scoping it per-connection would leave the hole open --
omit ``org_id`` and there is no secret to look up, so there would be
nothing to enforce against.

Policies (``VFUSION_WEBHOOK_SIGNATURE_POLICY``):

``auto`` (default)
    Enforce if, and only if, at least one Verkada connection has a
    signing secret. An install that never configured one keeps working
    exactly as before, and is warned rather than broken -- the secret is
    "Optional but recommended" in the Connections UI, so hard-requiring
    it would silently stop flows on installs that took that at its word.
    Configure a secret and enforcement turns itself on.

``required``
    Enforce always. Nothing triggers a flow without a valid signature,
    including when no secret is configured (in which case nothing can
    ever verify -- that is the point; it fails closed).

``off``
    The old behaviour. Here because an operator mid-migration needs a
    way out that is not editing source, and because a flag someone can
    find beats a patch they apply in a hurry.

Blocked events are still recorded. The Explorer keeps showing them with
their signature chip -- an operator debugging "my flow stopped firing"
needs to see the traffic arriving and being refused, which is exactly
the evidence a silent drop destroys.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crypto import decrypt_secret
from app.models import Connection


logger = logging.getLogger(__name__)


Policy = Literal["auto", "required", "off"]
VALID_POLICIES: frozenset[str] = frozenset({"auto", "required", "off"})
DEFAULT_POLICY: Policy = "auto"

ENV_VAR = "VFUSION_WEBHOOK_SIGNATURE_POLICY"


@dataclass(frozen=True)
class Decision:
    """``allow`` is the only field the caller must honour. The rest exist
    so the log line and the API response can explain themselves."""

    allow: bool
    enforced: bool
    policy: Policy
    reason: str
    detail: str


def configured_policy() -> Policy:
    raw = (os.environ.get(ENV_VAR) or "").strip().lower()
    if not raw:
        return DEFAULT_POLICY
    if raw not in VALID_POLICIES:
        logger.warning(
            "%s=%r is not one of %s — falling back to %r",
            ENV_VAR, raw, sorted(VALID_POLICIES), DEFAULT_POLICY,
        )
        return DEFAULT_POLICY
    return raw  # type: ignore[return-value]


# ---- "does any connection have a signing secret" ------------------------
#
# Asked on every inbound webhook, answered from a short-lived cache. The
# query is small but the decrypt is not free, and webhooks arrive in
# bursts. 30s matches settings_store's TTL; set_signing_secret_changed()
# exists so saving a secret takes effect now rather than within half a
# minute.

_cache: bool | None = None
_cache_ts: float = 0.0
_CACHE_TTL = 30.0
_lock = asyncio.Lock()


def invalidate_cache() -> None:
    """Call after any write that could add or remove a signing secret."""
    global _cache_ts
    _cache_ts = 0.0


async def _any_signing_secret(session: AsyncSession) -> bool:
    global _cache, _cache_ts
    if _cache is not None and (time.time() - _cache_ts) < _CACHE_TTL:
        return _cache
    async with _lock:
        if _cache is not None and (time.time() - _cache_ts) < _CACHE_TTL:
            return _cache
        rows = (
            await session.execute(
                select(Connection.encrypted_secret).where(Connection.type == "verkada")
            )
        ).scalars().all()
        found = False
        for blob in rows:
            try:
                secret = decrypt_secret(blob)
            except Exception:  # noqa: BLE001
                # An undecryptable blob means the Fernet key changed. It
                # is not evidence that no secret is configured, so treat
                # it as "cannot rule out" and keep looking.
                continue
            if isinstance(secret, dict) and secret.get("webhook_signing_secret"):
                found = True
                break
        _cache = found
        _cache_ts = time.time()
        return found


async def decide(session: AsyncSession, signature_status: str | None) -> Decision:
    """Should an event with this signature status be allowed to trigger flows?

    ``signature_status`` is what ``_maybe_verify`` produced: ``verified``,
    ``unverified``, ``missing_header``, or None when the body matched no
    connection at all.
    """
    policy = configured_policy()

    if policy == "off":
        return Decision(
            allow=True,
            enforced=False,
            policy=policy,
            reason="policy_off",
            detail=f"{ENV_VAR}=off — signatures are not enforced",
        )

    if policy == "auto" and not await _any_signing_secret(session):
        return Decision(
            allow=True,
            enforced=False,
            policy=policy,
            reason="no_signing_secret_configured",
            detail=(
                "no Verkada connection has a webhook signing secret, so "
                "nothing can be verified and anyone who knows this URL can "
                "trigger flows. Set one under Settings → Connections, and "
                "paste it into Verkada Command → Webhooks."
            ),
        )

    if signature_status == "verified":
        return Decision(
            allow=True,
            enforced=True,
            policy=policy,
            reason="verified",
            detail="signature verified",
        )

    return Decision(
        allow=False,
        enforced=True,
        policy=policy,
        reason=signature_status or "no_connection",
        detail=(
            "refused to trigger flows: signature "
            + (
                "did not verify"
                if signature_status == "unverified"
                else "header was missing"
                if signature_status == "missing_header"
                else f"could not be checked ({signature_status or 'no matching connection'})"
            )
        ),
    )
