import hashlib
import json
import secrets
import time
from functools import lru_cache
from urllib.parse import urlencode, urlsplit

import jwt
import requests
from jwt.utils import base64url_encode

from notification.providers import NOTIFICATION_PROVIDERS


def _https_url(value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return url.scheme == "https" and url.hostname and not url.username and not url.fragment


def is_configured(service):
    args = service.oidc_args
    client_id, secret = service.oidc_credentials
    scope = args.get("scope")
    if "notification_provider" in args:
        if not all(
            isinstance(args.get(field), str) and args[field].strip()
            for field in ("notification_provider", "notification_scope", "notification_id_field")
        ):
            return False
        if args["notification_provider"] not in NOTIFICATION_PROVIDERS:
            return False
    return (
        service.is_oidc
        and client_id
        and secret
        and service.signed_field
        and service.signed_method in {"RS256", "ES256"}
        and service.user_id_field == "sub"
        and service.state_field == "state"
        and _https_url(service.code_uri)
        and _https_url(service.token_uri)
        and _https_url(service.signed_args.get("issuer"))
        and _https_url(service.signed_args.get("jwks_uri"))
        and isinstance(scope, str)
        and "openid" in scope.split()
    )


class _JWKClient(jwt.PyJWKClient):
    def fetch_data(self):
        # Telegram sometimes serves gzip even when urllib requests identity encoding.
        response = requests.get(self.uri, timeout=self.timeout, allow_redirects=False)
        if response.status_code != requests.codes.ok:
            raise jwt.PyJWKClientConnectionError("JWKS request failed")
        data = response.json()
        self._last_successful_fetch = time.monotonic()  # Preserve PyJWT's refresh cooldown.
        return data


@lru_cache(maxsize=8)
def _keys(uri):
    return _JWKClient(uri, timeout=5)


def authorization_url(request, service, redirect_uri, state, *, connect, code_args=None):
    client_id, _ = service.oidc_credentials
    args = service.oidc_args
    form = json.loads(code_args or "{}")
    if not isinstance(form, dict) or not all(isinstance(value, str) for value in form.values()):
        raise ValueError("Invalid OIDC form parameters")
    scope = form.get("scope", args["scope"])
    if "openid" not in scope.split():
        scope = f"openid {scope}"
    if connect and args.get("notification_provider"):
        scope += " " + args["notification_scope"]
    verifier = secrets.token_urlsafe(48)
    request.session["oidc_attempt"] = {
        "service": service.pk,
        "client_id": client_id,
        "modified": service.modified.isoformat(),
        "user": request.user.pk,
        "verifier": verifier,
    }
    params = {
        **{key: form[key] for key in ("prompt", "login_hint", "ui_locales") if key in form},
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "state": state,
        "code_challenge": base64url_encode(hashlib.sha256(verifier.encode()).digest()).decode(),
        "code_challenge_method": "S256",
    }
    return f"{service.code_uri}?{urlencode(params)}"


def exchange_code(service, code, redirect_uri, verifier):
    client_id, secret = service.oidc_credentials
    response = requests.post(
        service.token_uri,
        auth=(client_id, secret),
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code": code,
            "code_verifier": verifier,
        },
        timeout=10,
        allow_redirects=False,
    )
    if response.status_code != requests.codes.ok:
        raise ValueError("OIDC code exchange failed")
    payload = response.json()
    token = payload[service.signed_field]
    key = _keys(service.signed_args["jwks_uri"]).get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token,
        key=key,
        algorithms=[service.signed_method],
        audience=client_id,
        issuer=service.signed_args["issuer"],
        options={"require": ["iss", "aud", "sub", "iat", "exp"]},
    )
    return claims, payload.get("scope")
