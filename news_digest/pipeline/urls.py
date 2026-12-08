"""Canonical URLs: one form for the same page, so runs and stories can be matched by URL.

`canonical_url` keeps the scheme and host in lowercase and drops the default port, user info, fragment, trailing
slash and tracking parameters (`fetch.TRACKING_PARAMS` and MORE_TRACKING); the other query parameters are sorted.
`compare-runs` uses it to match the stories of two runs.
"""

import re
import urllib.parse

from news_digest.pipeline.fetch import TRACKING_PARAMS

# Tracking parameters on top of fetch.TRACKING_PARAMS (which the raw.json dedupe uses, unchanged).
MORE_TRACKING = re.compile(r"^(mc_cid|mc_eid|igshid|_ga|_gl|ocid|smid|sr_share|spm|mkt_tok|cmp|share)$", re.IGNORECASE)
DEFAULT_PORTS = {"http": 80, "https": 443}


def canonical_url(url: str) -> str:
    """The URL in its canonical form: lowercase scheme and host, no default port, no user info, no fragment, no
    trailing slash, no tracking parameters, and the other query parameters sorted."""
    try:
        p = urllib.parse.urlsplit(url.strip())
        port = p.port
    except ValueError:
        return url.strip()
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    if port is not None and port != DEFAULT_PORTS.get(scheme):
        host = f"{host}:{port}"
    query = sorted(
        (k, v)
        for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        if not TRACKING_PARAMS.match(k) and not MORE_TRACKING.match(k)
    )
    path = p.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit((scheme, host, path, urllib.parse.urlencode(query), ""))
