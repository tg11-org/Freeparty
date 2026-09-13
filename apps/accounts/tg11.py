# SPDX-License-Identifier: AGPL-3.0-or-later
"""FreeParty's rules for TG11 sign-ins."""
from __future__ import annotations

from tg11_auth.services import AuthError

from apps.accounts.models import TOTPDevice


def refuse_when_local_2fa(user, claims) -> None:
    """Do not let a single TG11 password stand in for password + TOTP.

    TG11 does not do MFA yet (it is schema-ready, not implemented), so for an
    account that has enabled two-factor authentication *here*, signing in
    through TG11 would silently drop a factor. Until the provider can assert a
    second factor, those accounts keep using the local login.
    """
    if TOTPDevice.objects.filter(user=user, verified=True).exists():
        raise AuthError(
            "This account uses two-factor authentication on FreeParty, so it cannot be signed in "
            "with TG11 yet. Use your password and authenticator code here."
        )
