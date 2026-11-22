from bugsink_conf import *  # ruff: ignore[undefined-local-with-import-star]
from bugsink_conf import BUGSINK

BUGSINK["EXTRA_URLCONF_MODULES"] = [*BUGSINK.get("EXTRA_URLCONF_MODULES", []), "clist_api"]

# CLIST's Django session cookie is domain-wide (.clist.by) and also named
# "sessionid"; use a distinct name so the two don't clash on this subdomain
# (a clashing cookie breaks the nginx auth_request gate with a redirect loop).
SESSION_COOKIE_NAME = "bugsink_sessionid"
