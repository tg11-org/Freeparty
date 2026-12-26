# SPDX-License-Identifier: AGPL-3.0-or-later
"""Campaign attribution for ads.tg11.org, without tracking anyone.

Inert unless ADS_REPORT_URL and ADS_REPORT_TOKEN are both set: with either missing,
Django drops this middleware at startup (MiddlewareNotUsed), so a self-hosted copy of
Freeparty never reports anything to anyone.

  landing : a visit carrying ?ads_c=<campaign id> sets a first-party cookie on this origin
            holding ONLY that number (30 days). No user id, no device id.
  signup  : when a brand-new account row is committed during a request that carries that
            cookie, the campaign id is reported once, server to server. Nothing about the
            person is sent. Covers password signup and TG11 single sign-on alike.

Reporting never blocks or fails a signup: after-commit, background thread, short timeout,
errors swallowed. Accounts created by staff in /admin are not counted.
"""
import contextvars
import json
import logging
import os
import re
import threading
import urllib.request

from django.contrib.auth import get_user_model
from django.core.exceptions import MiddlewareNotUsed
from django.db import transaction
from django.db.models.signals import post_save

COOKIE = "ads_c"
MAX_AGE = 30 * 24 * 3600
_ID = re.compile(r"^[0-9]{1,9}$")
_campaign = contextvars.ContextVar("ads_campaign", default="")
log = logging.getLogger("ads_attribution")


def _cfg():
    return os.environ.get("ADS_REPORT_URL", "").strip(), os.environ.get("ADS_REPORT_TOKEN", "").strip()


def _post(url: str, token: str, body: bytes) -> None:
    try:
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception as exc:  # attribution must never break anything
        log.info("ads conversion not reported (%s)", type(exc).__name__)


def _report(campaign_id: str, kind: str = "signup", value: float = 0.0) -> None:
    try:
        url, token = _cfg()
        if url and token and _ID.match(campaign_id):
            body = json.dumps({"campaign_id": int(campaign_id), "kind": kind, "value": value}).encode()
            threading.Thread(target=_post, args=(url, token, body), daemon=True).start()
    except Exception:
        pass


def _on_user_saved(sender, instance, created=False, raw=False, **kwargs):
    cid = _campaign.get()
    if created and not raw and cid:
        transaction.on_commit(lambda: _report(cid))


class AdsAttributionMiddleware:
    def __init__(self, get_response):
        url, token = _cfg()
        if not (url and token):
            raise MiddlewareNotUsed()
        self.get_response = get_response
        post_save.connect(_on_user_saved, sender=get_user_model(), dispatch_uid="ads_attribution_signup")

    def __call__(self, request):
        landing = request.GET.get(COOKIE, "") if request.method in ("GET", "HEAD") else ""
        landing = landing if _ID.match(landing) else ""
        cid = landing or request.COOKIES.get(COOKIE, "")
        use = cid if _ID.match(cid) and not request.path.startswith("/admin") else ""
        token = _campaign.set(use)
        try:
            response = self.get_response(request)
        finally:
            _campaign.reset(token)
        if landing:
            response.set_cookie(COOKIE, landing, max_age=MAX_AGE, secure=True, httponly=True, samesite="Lax", path="/")
        return response
