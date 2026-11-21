uwsgi_cache service_auth_cache;
uwsgi_cache_key "$host:$cookie_sessionid";
uwsgi_cache_valid 200 15m;
uwsgi_cache_use_stale off;
uwsgi_cache_revalidate off;
uwsgi_ignore_headers X-Accel-Expires Expires Cache-Control;
