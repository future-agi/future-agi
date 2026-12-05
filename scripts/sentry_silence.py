"""Check the last complete UTC hour of accepted Sentry errors per production project."""

import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

HOUR = timedelta(hours=1)
FIELD = "sum(quantity)"
PROJECTS = {
    "core-backend": "SENTRY_BACKEND_PROJECT_ID",
    "frontend": "SENTRY_FRONTEND_PROJECT_ID",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # Never forward the bearer token to a redirect destination.


def stamp(dt):
    return dt.isoformat().replace("+00:00", "Z")


def instant(text):
    return datetime.fromisoformat(text)


def count(origin, org, token, project, end):
    start = end - HOUR
    params = urlencode(
        {
            "project": project,
            "category": "error",
            "outcome": "accepted",
            "field": FIELD,
            "interval": "10m",
            "start": stamp(start),
            "end": stamp(end),
        }
    )
    req = Request(
        f"{origin}/api/0/organizations/{org}/stats_v2/?{params}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    with build_opener(NoRedirect()).open(req, timeout=15) as response:
        raw = response.read(65537)
        if response.status != 200 or len(raw) > 65536:
            raise ValueError("unexpected response")
    payload = json.loads(raw)
    if instant(payload["start"]) != start or instant(payload["end"]) != end:
        raise ValueError("incorrect time range")
    intervals = payload["intervals"]
    expected = [start + timedelta(minutes=10 * i) for i in range(6)]
    if not isinstance(intervals, list) or [instant(s) for s in intervals] != expected:
        raise ValueError("incomplete interval coverage")
    # Request an ungrouped SUM: zero must be an observed count, not a missing row.
    groups = payload["groups"]
    if not isinstance(groups, list) or len(groups) != 1 or groups[0]["by"] != {}:
        raise ValueError("unexpected groups")
    total = groups[0]["totals"][FIELD]
    series = groups[0]["series"][FIELD]
    if (
        type(total) is not int
        or total < 0
        or not isinstance(series, list)
        or len(series) != len(expected)
        or any(type(n) is not int or n < 0 for n in series)
        or total != sum(series)
    ):
        raise ValueError("invalid count")
    return total


def main(env, now, *, origin=None):
    org = env.get("SENTRY_ORG", "")
    token = env.get("SENTRY_STATS_TOKEN", "")
    region = env.get("SENTRY_REGION", "")
    if (
        not re.fullmatch(r"[a-z0-9-]+", org)
        or not token
        or region not in ("", "us", "de", "us2")
    ):
        print("UNAVAILABLE: check SENTRY_ORG, SENTRY_STATS_TOKEN and SENTRY_REGION")
        return 2
    origin = origin or f"https://{region + '.' if region else ''}sentry.io"
    utc = now.astimezone(UTC)
    end = utc.replace(minute=utc.minute // 10 * 10, second=0, microsecond=0)
    print(f"Sentry accepted errors: {stamp(end - HOUR)} to {stamp(end)} (exclusive)")
    status = 0
    ids = [env.get(key, "") for key in PROJECTS.values()]
    for name, project in zip(PROJECTS, ids):
        if not re.fullmatch(r"[1-9][0-9]*", project) or ids.count(project) != 1:
            print(
                f"UNAVAILABLE {name}: configure a distinct positive numeric project ID"
            )
            status = 2
            continue
        try:
            n = count(origin, org, token, project, end)
        except HTTPError as exc:
            print(f"UNAVAILABLE {name}: Sentry HTTP {exc.code}")
        except (
            HTTPException,
            OSError,
            TypeError,
            KeyError,
            ValueError,
            AttributeError,
            RecursionError,
        ):
            print(
                f"UNAVAILABLE {name}: transport failure or missing/invalid accepted error series"
            )
        else:
            print(f"{'HEALTHY' if n else 'SILENT'} {name}: {n} accepted errors")
            status = max(status, int(n == 0))
            continue
        status = 2
    return status


if __name__ == "__main__":
    sys.exit(main(os.environ, datetime.now(UTC)))
