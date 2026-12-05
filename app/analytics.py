"""Numbers for the performance dashboard, computed from synced data (no API calls here)."""

from __future__ import annotations

import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .db import Database

WEEKDAYS_AR = ["الاتنين", "التلات", "الأربع", "الخميس", "الجمعة", "السبت", "الحد"]
TYPE_AR = {"REELS": "ريل", "CAROUSEL_ALBUM": "كاروسيل", "IMAGE": "صورة", "VIDEO": "فيديو", "FEED": "صورة",
           "STORY": "ستوري"}


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", value.replace("Z", "+00:00"))
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def local_tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("POST_TIMEZONE") or "Africa/Cairo")


def enrich(row: dict) -> dict:
    """Add reach / interactions / rates to one ig_media row."""
    i = row.get("insights") or {}
    likes, comments = row.get("like_count") or 0, row.get("comments_count") or 0
    saves, shares, reach = i.get("saved") or 0, i.get("shares") or 0, i.get("reach") or 0
    interactions = i.get("total_interactions") or likes + comments + saves + shares
    kind = "REELS" if row.get("product_type") == "REELS" else (row.get("media_type") or "")
    return {**row, "reach": reach, "saves": saves, "shares": shares, "likes": likes, "comments": comments,
            "interactions": interactions, "kind": kind, "kind_ar": TYPE_AR.get(kind, kind),
            "when": parse_ts(row.get("timestamp")),
            "engagement": round(interactions / reach * 100, 1) if reach else None,
            # saves and shares are what Instagram rewards most: they say "this was worth keeping/sending"
            "value": round((saves + 2 * shares) / reach * 100, 2) if reach else None,
            "title": (row.get("caption") or "").strip().splitlines()[0][:90] if row.get("caption") else "—"}


def _avg(values: list[float]) -> float | None:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def dashboard(db: Database, days: int = 30, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = [enrich(r) for r in db.query("SELECT * FROM ig_media ORDER BY timestamp DESC")]
    recent = [r for r in rows if r["when"] and r["when"] >= since]
    measured = [r for r in recent if r["reach"]]

    totals = {k: sum(r[k] for r in recent) for k in ("reach", "likes", "comments", "saves", "shares")}
    totals["posts"] = len(recent)
    totals["engagement"] = _avg([r["engagement"] for r in measured])

    ranked = sorted(measured, key=lambda r: (r["value"] or 0, r["engagement"] or 0), reverse=True)
    best, worst = ranked[:3], (ranked[-3:][::-1] if len(ranked) > 3 else [])

    by_type = defaultdict(list)
    for r in measured:
        by_type[r["kind_ar"]].append(r)
    types = sorted(({"name": k, "count": len(v), "reach": _avg([r["reach"] for r in v]),
                     "engagement": _avg([r["engagement"] for r in v]), "value": _avg([r["value"] for r in v])}
                    for k, v in by_type.items()), key=lambda t: t["engagement"] or 0, reverse=True)

    tz = local_tz()
    day_buckets, hour_buckets = defaultdict(list), defaultdict(list)
    for r in rows:  # all history: timing patterns need more data than 30 days
        if r["reach"] and r["when"]:
            local = r["when"].astimezone(tz)
            day_buckets[local.weekday()].append(r["engagement"])
            hour_buckets[local.hour].append(r["engagement"])
    weekdays = [{"name": WEEKDAYS_AR[d], "value": _avg(day_buckets[d]), "count": len(day_buckets[d])}
                for d in (5, 6, 0, 1, 2, 3, 4)]  # Saturday first, like the Egyptian week
    hours = [{"name": f"{h:02d}:00", "value": _avg(v), "count": len(v)} for h, v in sorted(hour_buckets.items())]

    stats = db.query("SELECT * FROM account_stats ORDER BY day")
    followers = [{"day": s["day"], "value": s["followers"]} for s in stats if s["followers"] is not None]
    growth = None
    if followers:
        start = next((f for f in followers if f["day"] >= since.date().isoformat()), followers[0])
        growth = followers[-1]["value"] - start["value"]

    return {"days": days, "totals": totals, "best": best, "worst": worst, "types": types,
            "weekdays": weekdays, "hours": hours, "followers": followers[-60:], "growth": growth,
            "followers_now": followers[-1]["value"] if followers else None,
            "recent": recent[:30], "synced_at": rows[0]["synced_at"] if rows else None,
            "best_day": max((w for w in weekdays if w["value"] is not None), key=lambda w: w["value"], default=None),
            "best_hour": max((h for h in hours if h["value"] is not None), key=lambda h: h["value"], default=None)}


def bars(items: list[dict]) -> list[dict]:
    """Add a 0-100 `pct` for CSS bar charts."""
    top = max((i["value"] or 0 for i in items), default=0)
    return [{**i, "pct": round((i["value"] or 0) / top * 100) if top else 0} for i in items]


def summary_for_ai(db: Database) -> str:
    """Compact performance summary used as context for the agent chat."""
    d = dashboard(db)
    t = d["totals"]
    lines = [f"Last {d['days']} days: {t['posts']} posts, reach {t['reach']}, likes {t['likes']}, "
             f"comments {t['comments']}, saves {t['saves']}, shares {t['shares']}, "
             f"avg engagement {t['engagement']}% of reach. Followers now: {d['followers_now']} "
             f"(change: {d['growth']})."]
    for label, group in (("Best posts", d["best"]), ("Weakest posts", d["worst"])):
        if group:
            lines.append(label + ":")
            lines += [f"- [{r['kind_ar']}] {r['when']:%Y-%m-%d} reach {r['reach']}, saves {r['saves']}, "
                      f"shares {r['shares']}, engagement {r['engagement']}%: {r['title']}" for r in group]
    if d["types"]:
        lines.append("By format: " + "; ".join(f"{x['name']} ({x['count']}): {x['engagement']}%" for x in d["types"]))
    if d["best_day"]:
        lines.append(f"Best weekday so far: {d['best_day']['name']}; best hour: "
                     f"{d['best_hour']['name'] if d['best_hour'] else '-'}")
    return "\n".join(lines)
