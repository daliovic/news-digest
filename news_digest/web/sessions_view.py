"""Session rows of the Account page: times in the app time zone and a short device name for a user agent.

Kept apart from views.py, which imports the security layer, so auth.py can use it without an import cycle. The
user agent is read with a few substring rules (no parsing library): it is a label, never a security check.
"""

import datetime as dt
import re
from zoneinfo import ZoneInfo


def short_time(iso: str, tz: ZoneInfo) -> str:
    """An ISO timestamp (stored in UTC) in the app time zone, like "Wed 2 Dec, 11:38". Unreadable text is kept."""
    try:
        when = dt.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.UTC)
    when = when.astimezone(tz)
    return f"{when.strftime('%a')} {when.day} {when.strftime('%b')}, {when.strftime('%H:%M')}"


# Browser and system names for `device_label`, in the order they are tried: the first match wins. Most browsers
# copy the "Chrome" and "Safari" tokens, so the specific names come first. Brave sends the same user agent as
# Chrome, so it shows as Chrome.
UA_BROWSERS = (
    ("Edg/", "Edge"),
    ("EdgA/", "Edge"),
    ("EdgiOS/", "Edge"),
    ("OPR/", "Opera"),
    ("SamsungBrowser/", "Samsung Internet"),
    ("Firefox/", "Firefox"),
    ("FxiOS/", "Firefox"),
    ("CriOS/", "Chrome"),
    ("Chrome/", "Chrome"),
    ("Safari/", "Safari"),
)
UA_SYSTEMS = (
    ("Windows", "Windows"),
    ("Android", "Android"),
    ("iPhone", "iPhone"),
    ("iPad", "iPad"),
    ("CrOS", "ChromeOS"),
    ("Mac OS X", "macOS"),
    ("Macintosh", "macOS"),
    ("Linux", "Linux"),
)
UA_PRODUCT = re.compile(r"[A-Za-z][\w.-]{0,39}")


def device_label(user_agent: str) -> str:
    """A short name for a user agent, like "Chrome on Windows" or "Safari on iPhone". The full string stays in
    the page as a title. An unknown agent shows its first product name ("curl"), an empty one "Unknown browser"."""
    ua = (user_agent or "").strip()
    if not ua:
        return "Unknown browser"
    browser = next((name for token, name in UA_BROWSERS if token in ua), "")
    system = next((name for token, name in UA_SYSTEMS if token in ua), "")
    if browser and system:
        return f"{browser} on {system}"
    if browser or system:
        return browser or f"A browser on {system}"
    product = UA_PRODUCT.match(ua)
    return product.group(0) if product else "Unknown browser"
