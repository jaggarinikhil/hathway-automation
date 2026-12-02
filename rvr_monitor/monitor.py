"""Headless RVR monitor. Logs contain counts only; no credentials or customer data."""
import asyncio
import base64
import copy
from contextlib import contextmanager
import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).parent


class MonitorError(ValueError):
    """Only fixed, non-sensitive diagnostic messages."""



@contextmanager
def stage(name):
    """Fixed labels only: never expose URLs, credentials or portal contents."""
    print("RVR stage: " + name, flush=True)
    try:
        yield
    except MonitorError:
        raise
    except Exception as exc:
        raise MonitorError(name + " failed (" + type(exc).__name__ + ")") from None


async def read_table(page, path, required):
    # Only retry read-only portal collection. Never repeat notification POSTs.
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    label = "accounts table" if path == "/users/allusers" else "online sessions table"
    with stage(label):
        for attempt in range(2):
            try:
                return await _read_table_once(page, path, required)
            except PlaywrightTimeoutError:
                if attempt:
                    raise
                print("RVR table timed out; retrying once", flush=True)
                await asyncio.sleep(2)


def in_window(now):
    local = now.astimezone(IST)
    return 360 <= local.hour * 60 + local.minute < 1440


def assess(groups, accounts, online, previous, now):
    """Unknown accounts invalidate the entire snapshot; never infer an outage."""
    wanted = {u for members in groups.values() for u in members}
    if wanted - accounts.keys():
        raise MonitorError("Configured accounts missing from complete portal list")
    state, alerts = copy.deepcopy(previous), []
    for name, members in groups.items():
        eligible = [u for u in members if accounts[u] == "active"]
        offline = sum(u not in online for u in eligible)
        threshold = math.ceil(len(eligible) / 2)
        old = previous.get(name, {})
        signature = sorted(eligible)
        hit = bool(eligible) and offline >= threshold
        notified = bool(old.get("notified")) if hit else False
        state[name] = {"checked_at": now.isoformat(),
                       "date": now.astimezone(IST).date().isoformat(),
                       "eligible": signature,
                       "notified": notified, "offline": offline,
                       "total": len(eligible), "threshold": threshold}
        if hit and not notified:
            alerts.append(name)
    return state, alerts


def api(method, path, payload=None):
    repo = os.environ["GITHUB_REPOSITORY"]
    request = Request(f"https://api.github.com/repos/{repo}/{path}",
                      data=json.dumps(payload).encode() if payload is not None else None,
                      headers={"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                               "Accept": "application/vnd.github+json",
                               "Content-Type": "application/json"}, method=method)
    with urlopen(request, timeout=30) as response:
        return json.load(response)


class StateStore:
    """Separate repository branch persists notification state without expiring caches."""
    branch = "rvr-monitor-state"
