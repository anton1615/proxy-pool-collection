"""The gateway's stderr log: every request and relay line is formatted here.

A leaf module, so each gateway component logs the same way without
importing the server. A line never carries the prefix, a query, or a credential.
"""
import re
import sys
from datetime import datetime, timezone

# A method token the log repeats: plain uppercase letters, so an unknown client
# cannot stretch a line or put control bytes into it; anything else is logged as -.
_METHOD = re.compile(r"[A-Z]{1,16}")


def _stamp():
    now = datetime.now(timezone.utc)
    return "ppc gateway %s.%03dZ" % (now.strftime("%Y-%m-%dT%H:%M:%S"), now.microsecond // 1000)


def log_event(event, method, route, status, duration, path="", pool=None, uid=None):
    """One line per request or relay event.

    A proxy line carries the forwarded path (prefix stripped, query dropped)
    and a relay line the pool and uid; the other routes carry neither.
    """
    line = "%s event=%s method=%s route=%s status=%s dur=%.3f" % (
        _stamp(), event, method if isinstance(method, str) and _METHOD.fullmatch(method) else "-",
        route, status, duration)
    if route == "proxy":
        line += " path=" + path
    elif route == "relay":
        line += " pool=%s uid=%s" % (pool, uid)
    sys.stderr.write(line + "\n")


def log_note(event, pool=None, uid=None):
    """One line for an event outside a request: an instance left out, a reload
    refused, a child that did not start. repr keeps an odd uid on one line."""
    sys.stderr.write("%s event=%s pool=%r uid=%r\n" % (_stamp(), event, pool, uid))
