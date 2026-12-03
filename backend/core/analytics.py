"""
Visitor analytics for the gallery: who clicked or shared which photo, and from which city.

The frontend never sends an IP address. Its server turns the IP (plus a coarse device) into a keyed
hash, the "visitor", and takes the city from the host's geo headers, so this module only ever sees
that hash, a city, a country and a device name.

Everything lives in Redis and expires after RETENTION_DAYS:

- `gallery:an:ev:{photo}`   sorted set (score = time) of the photo's events, newest kept up to a cap
- `gallery:an:v:{visitor}`  sorted set of one visitor's events across photos, for their journey
- `gallery:an:d:{day}`      hash of that UTC day's counters: totals, per photo and per city
- `gallery:an:u:{day}`      HyperLogLog of that day's visitors

Writing is one non-transactional pipeline (a single round trip); reading happens only for the admin.
"""

import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

RETENTION_DAYS = 90
# Events kept per photo / per visitor, on top of the time limit. A photo past the cap reports on its
# latest events only (and says so).
MAX_EVENTS_PER_PHOTO = 2000
MAX_EVENTS_PER_VISITOR = 300

_PREFIX = "gallery:an"
_TTL = (RETENTION_DAYS + 1) * 86400  # a day's keys outlive their last write by a day, for time zones

ACTIONS = ("click", "share")
METHODS = ("copy_link", "original")

_VISITOR_RE = re.compile(r"^[0-9a-f]{12,32}$")
UNKNOWN = "Unknown"


def photo_key(image_id: str) -> str:
    return f"{_PREFIX}:ev:{image_id}"


def visitor_key(visitor: str) -> str:
    return f"{_PREFIX}:v:{visitor}"


def _day_key(day: str) -> str:
    return f"{_PREFIX}:d:{day}"


def _visitors_key(day: str) -> str:
    return f"{_PREFIX}:u:{day}"


def is_visitor_id(value: str) -> bool:
    return bool(_VISITOR_RE.match(value or ""))


def _text(value: Any, limit: int = 64) -> Optional[str]:
    """A short clean string, or None. `|` and `:` are the separators of the stored keys."""
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"[|:\x00-\x1f]", " ", value).strip()[:limit]
    return cleaned or None


def clean_context(raw: Any) -> Optional[Dict[str, str]]:
    """The visitor fields of an interaction, validated; None when there is no usable visitor."""
    if not isinstance(raw, dict):
        return None
    visitor = raw.get("visitor")
    if not isinstance(visitor, str) or not _VISITOR_RE.match(visitor):
        return None
    ctx: Dict[str, str] = {"v": visitor}
    for key, field in (("co", "country"), ("r", "region"), ("ci", "city"), ("d", "device")):
        value = _text(raw.get(field))
        if value:
            ctx[key] = value
    return ctx


def _loc(event: Dict[str, Any]) -> str:
    return "|".join(event.get(k) or "" for k in ("co", "r", "ci"))


def _split_loc(loc: str) -> Dict[str, Optional[str]]:
    country, region, city = (loc.split("|") + ["", "", ""])[:3]
    return {"country": country or None, "region": region or None, "city": city or None}


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d")


def _dump(value: Dict[str, Any]) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _load(raw: str) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


async def record(
    redis_client,
    image_id: str,
    action: str,
    method: Optional[str],
    ctx: Dict[str, str],
    now: Optional[float] = None,
) -> None:
    """Write one interaction everywhere it is read from, in a single round trip."""
    now = time.time() if now is None else now
    ms = int(now * 1000)
    event: Dict[str, Any] = {"t": ms, "a": action, **ctx}
    if method in METHODS:
        event["m"] = method

    day = _day(now)
    day_key, hll_key = _day_key(day), _visitors_key(day)
    loc = _loc(event)
    cutoff = now - RETENTION_DAYS * 86400

    pipe = redis_client.pipeline(transaction=False)

    key = photo_key(image_id)
    pipe.zadd(key, {_dump(event): now})
    pipe.zremrangebyscore(key, "-inf", cutoff)
    pipe.zremrangebyrank(key, 0, -(MAX_EVENTS_PER_PHOTO + 1))
    pipe.expire(key, _TTL)

    vkey = visitor_key(ctx["v"])
    pipe.zadd(vkey, {_dump({**event, "i": image_id}): now})
    pipe.zremrangebyscore(vkey, "-inf", cutoff)
    pipe.zremrangebyrank(vkey, 0, -(MAX_EVENTS_PER_VISITOR + 1))
    pipe.expire(vkey, _TTL)

    pipe.hincrby(day_key, f"n:{action}", 1)
    pipe.hincrby(day_key, f"i:{image_id}:{action}", 1)
    pipe.hincrby(day_key, f"c:{loc}:{action}", 1)
    pipe.expire(day_key, _TTL)
    pipe.pfadd(hll_key, ctx["v"])
    pipe.expire(hll_key, _TTL)

    await pipe.execute()


def forget_photo(pipe, image_id: str) -> None:
    """Queue the removal of a deleted photo's events on `pipe` (its daily counters age out)."""
    pipe.delete(photo_key(image_id))


async def overview(redis_client, days: int, now: Optional[float] = None) -> Dict[str, Any]:
    """The last `days` UTC days (today included): daily totals, top cities and top photos."""
    now = time.time() if now is None else now
    days = max(1, min(days, RETENTION_DAYS))
    stamps = [now - n * 86400 for n in range(days - 1, -1, -1)]
    labels = [_day(ts) for ts in stamps]

    pipe = redis_client.pipeline(transaction=False)
    for label in labels:
        pipe.hgetall(_day_key(label))
    pipe.pfcount(*[_visitors_key(label) for label in labels])
    *hashes, unique = await pipe.execute()

    daily: List[Dict[str, Any]] = []
    cities: Dict[str, Dict[str, int]] = {}
    photos: Dict[str, Dict[str, int]] = {}
    for label, fields in zip(labels, hashes):
        clicks = int(fields.get("n:click", 0))
        shares = int(fields.get("n:share", 0))
        daily.append({"day": f"{label[:4]}-{label[4:6]}-{label[6:]}", "clicks": clicks, "shares": shares})
        for field, count in fields.items():
            if field.startswith(("i:", "c:")):
                body, _, action = field[2:].rpartition(":")
                if action not in ACTIONS:
                    continue
                bucket = photos if field[0] == "i" else cities
                bucket.setdefault(body, {"click": 0, "share": 0})[action] += int(count)

    def ranked(bucket: Dict[str, Dict[str, int]], limit: int) -> List[tuple]:
        return sorted(bucket.items(), key=lambda kv: (-(kv[1]["click"] + kv[1]["share"]), kv[0]))[:limit]

    return {
        "days": days,
        "retention_days": RETENTION_DAYS,
        "clicks": sum(d["clicks"] for d in daily),
        "shares": sum(d["shares"] for d in daily),
        "unique_visitors": int(unique or 0),
        "daily": daily,
        "top_cities": [
            {**_split_loc(loc), "clicks": c["click"], "shares": c["share"]} for loc, c in ranked(cities, 20)
        ],
        "top_photos": [{"id": pid, "clicks": c["click"], "shares": c["share"]} for pid, c in ranked(photos, 30)],
    }


def _event_out(event: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "at": event.get("t", 0) / 1000,
        "action": event.get("a"),
        "method": event.get("m"),
        "visitor": event.get("v"),
        "country": event.get("co"),
        "region": event.get("r"),
        "city": event.get("ci"),
        "device": event.get("d"),
        "image_id": event.get("i"),
    }


async def photo_detail(redis_client, image_id: str) -> Dict[str, Any]:
    """Who interacted with one photo within the retention window (its latest events, up to the cap)."""
    key = photo_key(image_id)
    pipe = redis_client.pipeline(transaction=False)
    pipe.zrevrange(key, 0, -1)
    pipe.zcard(key)
    raw, total = await pipe.execute()
    events = [e for e in map(_load, raw) if e]

    visitors: Dict[str, Dict[str, Any]] = {}
    cities: Dict[str, Dict[str, Any]] = {}
    devices: Dict[str, int] = {}
    for e in events:  # newest first, so the first sighting of a visitor is their latest
        v = e.get("v")
        who = visitors.setdefault(v, {**_event_out(e), "clicks": 0, "shares": 0})
        who["clicks" if e.get("a") == "click" else "shares"] += 1
        place = cities.setdefault(_loc(e), {"clicks": 0, "shares": 0, "visitors": set()})
        place["clicks" if e.get("a") == "click" else "shares"] += 1
        place["visitors"].add(v)
        if e.get("d"):
            devices[e["d"]] = devices.get(e["d"], 0) + 1

    for who in visitors.values():
        for field in ("action", "method", "image_id"):
            who.pop(field, None)

    return {
        "id": image_id,
        "retention_days": RETENTION_DAYS,
        "events_kept": total,
        # Past the cap, older events are gone: everything below is about the latest ones
        "truncated": total >= MAX_EVENTS_PER_PHOTO,
        "unique_visitors": len(visitors),
        "first_at": events[-1]["t"] / 1000 if events else None,
        "cities": sorted(
            (
                {**_split_loc(loc), "clicks": p["clicks"], "shares": p["shares"], "visitors": len(p["visitors"])}
                for loc, p in cities.items()
            ),
            key=lambda c: (-(c["clicks"] + c["shares"]), c["city"] or ""),
        ),
        "devices": sorted(
            ({"device": d, "count": n} for d, n in devices.items()), key=lambda d: (-d["count"], d["device"])
        ),
        "visitors": sorted(visitors.values(), key=lambda w: -w["at"])[:100],
        "events": [_event_out(e) for e in events[:50]],
    }


async def visitor_journey(redis_client, visitor: str) -> Dict[str, Any]:
    """What one visitor did across photos, newest first."""
    raw = await redis_client.zrevrange(visitor_key(visitor), 0, -1)
    events = [_event_out(e) for e in map(_load, raw) if e]
    latest = events[0] if events else {}
    return {
        "visitor": visitor,
        "retention_days": RETENTION_DAYS,
        "country": latest.get("country"),
        "region": latest.get("region"),
        "city": latest.get("city"),
        "device": latest.get("device"),
        "first_at": events[-1]["at"] if events else None,
        "last_at": latest.get("at"),
        "events": events,
    }
