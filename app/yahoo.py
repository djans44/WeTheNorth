"""The league's Yahoo connection: consent, tokens, and read-only calls.

Its own module because it is a client for somebody else's service, the way
summaries.py is, and because main.py is long enough. Nothing here knows about
routes; the two things the app needs are consent_url() to start and token() to
have a live access token.

Why OAuth at all: Yahoo's fantasy API requires it, where Sleeper's requires
nothing. That one difference is most of the cost of staying on Yahoo.

The secret only ever lives in Render. consent_url and exchange and refresh all
want it, and all three run in production; anything else -- a laptop, a script
-- calls token(), finds a valid access token already in the table and uses it
without the secret existing on that machine.
"""
import datetime
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("wtn.yahoo")

AUTHORIZE = "https://api.login.yahoo.com/oauth2/request_auth"
TOKEN = "https://api.login.yahoo.com/oauth2/get_token"
API = "https://fantasysports.yahooapis.com/fantasy/v2"

# Must match what is registered on the Yahoo app character for character.
# Yahoo compares it exactly and a mismatch fails consent with a message that
# does not say which part is wrong.
REDIRECT = "https://wethenorth.onrender.com/yahoo/callback"

TIMEOUT = 30

# Refreshed this long before it actually expires, so a call that takes a
# moment cannot start valid and arrive expired.
EARLY = datetime.timedelta(minutes=5)


class YahooError(Exception):
    """Something Yahoo said no to, with enough of it to act on."""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


def configured():
    """Whether this deployment has the credentials to refresh a token.

    False on a laptop, where the secret deliberately does not live. The admin
    page uses it to explain itself rather than offering a button that cannot
    work.
    """
    return bool(os.environ.get("YAHOO_CLIENT_ID")
                and os.environ.get("YAHOO_CLIENT_SECRET"))


def consent_url(state):
    """Where to send an admin to approve the connection.

    state is checked when Yahoo sends them back. Without it the callback
    would accept an authorization code from anywhere -- a link in an email
    could connect this league to somebody else's Yahoo account.
    """
    return AUTHORIZE + "?" + urllib.parse.urlencode({
        "client_id": os.environ["YAHOO_CLIENT_ID"],
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "state": state,
    })


def _post_token(payload):
    """Ask the token endpoint for tokens. Client credentials go in the body.

    Yahoo accepts either HTTP Basic or the body; the body is used here so
    there is one place to look when it refuses, rather than a header that
    does not appear in a log line.
    """
    payload = dict(payload,
                   client_id=os.environ["YAHOO_CLIENT_ID"],
                   client_secret=os.environ["YAHOO_CLIENT_SECRET"],
                   redirect_uri=REDIRECT)
    req = urllib.request.Request(
        TOKEN, data=urllib.parse.urlencode(payload).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:400]
        # The body is the useful half. A bare 400 from here is almost always
        # a redirect_uri that does not match the registered one.
        raise YahooError("Yahoo refused the token request: %s" % body,
                         status=e.code, body=body)
    except Exception as e:
        raise YahooError("Could not reach Yahoo: %s" % e)


def _store(conn, data, owner_id=None):
    """Write what came back, replacing whatever was there.

    refresh_token is only replaced when Yahoo sends one. It does so on
    connection and sometimes on refresh, and when it does the old one is
    revoked -- so keeping the original would eventually authenticate with a
    token Yahoo has thrown away. But a refresh that returns none means the
    existing one still stands, and overwriting it with null would end the
    connection.
    """
    expires = (datetime.datetime.now(datetime.timezone.utc)
               + datetime.timedelta(seconds=int(data.get("expires_in", 3600))))
    fresh = data.get("refresh_token")
    with conn.cursor() as cur:
        cur.execute("""
            insert into yahoo_auth (only_one, access_token, refresh_token,
                                    expires_at, connected_by, yahoo_guid)
            values (true, %s, %s, %s, %s, %s)
            on conflict (only_one) do update
               set access_token  = excluded.access_token,
                   refresh_token = coalesce(excluded.refresh_token,
                                            yahoo_auth.refresh_token),
                   expires_at    = excluded.expires_at,
                   refreshed_at  = now(),
                   yahoo_guid    = coalesce(excluded.yahoo_guid,
                                            yahoo_auth.yahoo_guid)
        """, (data["access_token"], fresh, expires, owner_id,
              data.get("xoauth_yahoo_guid")))
    return expires


def connect(conn, code, owner_id):
    """Turn the authorization code from the callback into stored tokens."""
    data = _post_token({"grant_type": "authorization_code", "code": code})
    if not data.get("refresh_token"):
        # Without one there is no connection, only an hour of access, and
        # saying so now beats discovering it in an hour.
        raise YahooError("Yahoo returned no refresh token, so the connection "
                         "would last an hour. Try connecting again.")
    return _store(conn, data, owner_id)


def refresh(conn):
    """Swap the refresh token for a new access token. Needs the secret."""
    rows = _read(conn)
    if not rows:
        raise YahooError("Yahoo is not connected.")
    data = _post_token({"grant_type": "refresh_token",
                        "refresh_token": rows["refresh_token"]})
    return _store(conn, data)


def _read(conn):
    from app.main import query
    rows = query(conn, """
        select access_token, refresh_token, expires_at, connected_at,
               refreshed_at, connected_by, yahoo_guid
          from yahoo_auth where only_one
    """)
    return rows[0] if rows else None


def state(conn):
    """What the admin page shows: connected, expiring, or not connected."""
    row = _read(conn)
    if not row:
        return {"connected": False, "configured": configured()}
    now = datetime.datetime.now(datetime.timezone.utc)
    return {"connected": True, "configured": configured(),
            "expires_at": row["expires_at"],
            "expired": row["expires_at"] - EARLY <= now,
            "connected_at": row["connected_at"],
            "refreshed_at": row["refreshed_at"],
            "connected_by": row["connected_by"],
            "guid": row["yahoo_guid"]}


def token(conn):
    """A live access token, refreshing first if it is close to expiring.

    The one call the rest of the app makes. On a machine without the secret a
    stale token cannot be refreshed, so it says so plainly rather than
    failing inside a Yahoo request with a 401 that reads like a bug.
    """
    row = _read(conn)
    if not row:
        raise YahooError("Yahoo is not connected. Connect it on "
                         "/admin/yahoo.")
    now = datetime.datetime.now(datetime.timezone.utc)
    if row["expires_at"] - EARLY > now:
        return row["access_token"]
    if not configured():
        raise YahooError(
            "The Yahoo access token expired at %s and this machine has no "
            "YAHOO_CLIENT_SECRET to refresh it with. Refresh it from "
            "/admin/yahoo, which runs where the secret is."
            % row["expires_at"])
    refresh(conn)
    return _read(conn)["access_token"]


def get(conn, path, params=None):
    """One read-only GET against the fantasy API, as JSON.

    Yahoo answers XML unless asked otherwise, and its JSON is that XML with
    numeric keys, so callers still have to dig. Nothing here flattens it --
    that belongs with whatever is reading a particular resource, which knows
    what shape it wants.
    """
    query_s = dict(params or {})
    query_s["format"] = "json"
    url = "%s/%s?%s" % (API, path.strip("/"), urllib.parse.urlencode(query_s))
    req = urllib.request.Request(
        url, headers={"Authorization": "Bearer " + token(conn),
                      "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:400]
        raise YahooError("Yahoo returned %d for %s: %s" % (e.code, path, body),
                         status=e.code, body=body)
    except Exception as e:
        raise YahooError("Could not reach Yahoo for %s: %s" % (path, e))
