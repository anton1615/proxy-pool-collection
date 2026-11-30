"""The gateway's stderr log: the only place a log line is formatted.

A leaf module, so the server, the profile builder, the mihomo manager,
and the relay all log the same way without importing each other. A line
never carries the prefix, a query, or a credential.
"""
import sys
from datetime import datetime, timezone


def _stamp():
    now = datetime.now(timezone.utc)
    return "ppc gateway %s.%03dZ" % (now.strftime("%Y-%m-%dT%H:%M:%S"), now.microsecond // 1000)


def log_event(event, method, route, status, duration, path="", pool=None, uid=None):
    """One line per request or relay event.

    A proxy line carries the forwarded path (prefix stripped, query dropped)
    and a relay line the pool and uid; the other routes carry neither.
    """
    line = "%s event=%s method=%s route=%s status=%s dur=%.3f" % (
        _stamp(), event, method or "-", route, status, duration)
    if route == "proxy":
        line += " path=" + path
    elif route == "relay":
        line += " pool=%s uid=%s" % (pool, uid)
    sys.stderr.write(line + "\n")


def log_note(pool, uid, event):
    """One line for an event outside a request: an instance left out, a reload
    refused, a child that did not start. repr keeps an odd uid on one line."""
    sys.stderr.write("%s event=%s pool=%r uid=%r\n" % (_stamp(), event, pool, uid))
