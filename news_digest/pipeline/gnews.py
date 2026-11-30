"""Google News: its host and the pacing its feeds need (task T1.2, W1).

Google News stories are marked "feed text only": their links are opaque ids that do not lead to the publisher.

Google News publishes no rate limit for its RSS feeds. In a live run (2026-11-30), three Google News feeds fetched
at the same moment got two HTTP 429 answers. So requests to news.google.com are spaced by MIN_INTERVAL_S (the
default of `[fetch] host_min_interval_s` for this host). 2.5 s is far from a burst, and with the 3 to 6 Google
News feeds of a usual sources.json it adds at most about 12 s to the fetch step, which other feeds fill anyway
since they are fetched in parallel. A 429 is then retried once (see `fetch.send_with_retry`).
"""

HOST = "news.google.com"
MIN_INTERVAL_S = 2.5
