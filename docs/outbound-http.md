# External URL downloads

Use `REQ.get_safe` for external URLs. Pass `with_cookies=True` only when the parser needs its session.
Use `with_proxy=True` for HTTPS downloads that need the requester's configured HTTP proxy.

Before enabling downloads, populate `Resource.info["outbound_origins"]` for each
used workflow: `icons`, `solutions`, `avatars`, or `standings`.
Missing settings have no fallback.

Allow only independently trusted origins. Templates may reference trusted
resource or contest fields; never derive an allowlist from the URL being fetched.

An empty list blocks all origins. For unauthenticated downloads, an explicit
`null` permits any public HTTP(S) origin; use it only when a fixed allowlist is unsuitable.
