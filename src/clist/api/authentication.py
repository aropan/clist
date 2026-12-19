import contextlib
import json
import logging

from django.contrib.auth.models import AnonymousUser
from oauth2_provider.settings import oauth2_settings
from oauthlib.common import Request as OAuthRequest
from tastypie.authentication import ApiKeyAuthentication as TastypieApiKeyAuthentication
from tastypie.authentication import Authentication

log = logging.getLogger("tastypie_oauth")
AUTHORIZATION_META_KEYS = ("Authorization", "HTTP_AUTHORIZATION")


class ApiKeyAuthentication(TastypieApiKeyAuthentication):
    def extract_credentials(self, request):
        try:
            data = self.get_authorization_data(request)
        except ValueError:
            return request.POST.get("username"), request.POST.get("api_key")
        username, api_key = data.split(":", 1)
        return username, api_key


class OAuthError(RuntimeError):
    """An invalid access token or scope."""


class OAuth20Authentication(Authentication):
    def __init__(self, realm="API"):
        self.realm = realm

    def is_authenticated(self, request, **kwargs):
        """Verify credentials from the Authorization header or a JSON POST body."""
        try:
            for header in AUTHORIZATION_META_KEYS:
                _, separator, key = (request.META.get(header) or "").partition(" ")
                if separator:
                    break
            if not key and request.method == "POST" and request.META.get("CONTENT_TYPE") == "application/json":
                decoded_body = request.body.decode("utf8")
                with contextlib.suppress(ValueError, KeyError):
                    key = json.loads(decoded_body)["oauth_consumer_key"]
            if not key:
                return None
            token = self.verify_access_token(key, request, **kwargs)
            request.user = token.user or AnonymousUser()
            return True
        except KeyError:
            log.error("Invalid OAuth credential input.")
            request.user = AnonymousUser()
            return False
        except OAuthError:
            return False
        except Exception as error:
            log.error("OAuth authentication failed (%s).", type(error).__name__)
            return False

    def get_identifier(self, request):
        if request.user.is_authenticated:
            return request.user.get_username()
        return super().get_identifier(request)

    def verify_access_token(self, key, request, **kwargs):
        oauth_request = OAuthRequest(request.build_absolute_uri(request.path), http_method=request.method)
        validator = oauth2_settings.OAUTH2_VALIDATOR_CLASS()
        # OAuth2ScopedAuthentication checks alternative scope groups after token validation.
        if not validator.validate_bearer_token(key, scopes=[], request=oauth_request):
            raise OAuthError("Invalid access token.")
        token = oauth_request.access_token
        if token.user_id is not None and not token.user.is_active:
            raise OAuthError("AccessToken owner is inactive.")
        return token


class OAuth2ScopedAuthentication(OAuth20Authentication):
    """Accept any of the configured space-separated scope groups for a method."""

    def __init__(self, realm="API", post=None, get=None, patch=None, put=None, delete=None, use_default=True, **kwargs):
        super().__init__(realm)
        self.POST = post
        if use_default:
            self.GET = get or post
            self.DELETE = delete or post
            self.PATCH = patch or put or post
            self.PUT = put or patch or post
        else:
            self.GET = get
            self.PUT = put
            self.PATCH = patch
            self.DELETE = delete

    def verify_access_token(self, key, request, **kwargs):
        token = super().verify_access_token(key, request, **kwargs)
        if not self.check_scope(token, request):
            raise OAuthError("AccessToken does not meet scope requirement")
        return token

    def check_scope(self, token, request):
        http_method = request.method
        if not hasattr(self, http_method):
            raise OAuthError("HTTP method is not recognized")
        required_scopes = getattr(self, http_method)
        if required_scopes is None:
            return True
        if isinstance(required_scopes, str):
            required_scopes = (required_scopes,)
        return [scope for scope in required_scopes if token.allow_scopes(scope.split())]
