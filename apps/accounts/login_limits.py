"""Visitor address and sign-in limits.

Apache is the only way in. It appends the address it verified to
X-Forwarded-For, so the last entry is the one to trust; anything before it was
sent by the visitor."""

import hashlib
import ipaddress
import logging

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.core.cache import cache
from django.core.exceptions import PermissionDenied


def client_ip(request) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "").rsplit(",", 1)[-1].strip()
    for candidate in (forwarded, request.META.get("REMOTE_ADDR", "")):
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            continue
    return "0.0.0.0"


def pending_sign_in(group, request) -> str:
    """Key for the second-factor step: the account, whatever address is used."""
    return str(request.session.get("totp_pending_user_id") or client_ip(request))

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 15 * 60
MAX_PER_ACCOUNT_AND_ADDRESS = 10
MAX_PER_ACCOUNT = 50  # from anywhere; higher, so one person cannot easily lock another out


def _attempt_keys(account: str, address: str) -> list[tuple[str, int]]:
    account_id = hashlib.sha256(account.encode()).hexdigest()
    return [
        (f"login-guess:{account_id}:{address}", MAX_PER_ACCOUNT_AND_ADDRESS),
        (f"login-guess:{account_id}", MAX_PER_ACCOUNT),
    ]


def _take(keys) -> bool:
    """Count the attempt before the password is checked, so a burst of parallel
    guesses cannot all get in first. An attempt refused by the narrow limit does
    not count towards the account-wide one."""
    try:
        for key, limit in keys:
            cache.add(key, 0, timeout=WINDOW_SECONDS)
            if cache.incr(key) > limit:
                return False
    except Exception:
        # A cache outage must not stop everybody from signing in.
        logger.exception("Sign-in limit unavailable; attempt allowed")
    return True


def _give_back(keys) -> None:
    for key, _limit in keys:
        try:
            cache.decr(key)
        except Exception:  # expired meanwhile, or the cache is down
            pass


class LimitedModelBackend(ModelBackend):
    """Password sign-in with a limit on wrong guesses. It sits in front of
    ModelBackend, so it covers the sign-in page, the admin and the API alike."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(get_user_model().USERNAME_FIELD)
        if username is None or password is None:
            return None
        if request is None:  # no visitor behind it, such as a command or a test
            return super().authenticate(request, username=username, password=password)
        keys = _attempt_keys(str(username).strip().lower(), client_ip(request))
        if not _take(keys):
            request.sign_in_limited = True
            raise PermissionDenied("Too many sign-in attempts")
        user = super().authenticate(request, username=username, password=password)
        if user is None:
            raise PermissionDenied("Wrong credentials")  # do not check the password again in ModelBackend
        _give_back(keys)
        return user
