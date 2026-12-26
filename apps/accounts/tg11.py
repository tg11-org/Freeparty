# SPDX-License-Identifier: AGPL-3.0-or-later
"""FreeParty's rules for TG11 sign-ins."""
from __future__ import annotations

from tg11_auth.services import AuthError

from apps.accounts.models import TOTPDevice


def refuse_when_local_2fa(user, claims) -> None:
    """An account with a second factor here must not be signed in with one factor.

    TG11 now does MFA itself and says so in the ID token (`amr`/`acr`), so the
    rule is no longer "refuse TG11 entirely" - it is "TG11 must have checked a
    second factor too". Someone with 2FA on FreeParty therefore either enables it on
    their TG11 account, or keeps using the local login. Either way they never
    lose a factor.
    """
    if not TOTPDevice.objects.filter(user=user, verified=True).exists():
        return
    if claims.used_second_factor:
        return
    raise AuthError(
        "This account uses two-factor authentication on FreeParty, so a TG11 sign-in has to use one too. "
        "Turn on two-factor authentication for your TG11 account (Account -> Security), then try again - "
        "or sign in here with your password and authenticator code."
    )
