"""
ATF UFC Calendar builder.

Key design decisions (learned the hard way):
  1. The FULL schedule lives in ESPN's leagues[0].calendar[] array, each entry
     carrying a UTC startDate. The top-level events[] array only holds the
     current/most-recent card, so reading it gets you one stale event and an
     empty calendar. We read calendar[].  <-- this was THE bug.
  2. calendar[] startDate is already UTC ISO ("...Z"). No timezone guessing.
  3. All ICS events are written in UTC ("Z" timestamps). Every calendar client
     (Google, Apple, Outlook) converts UTC to the viewer's local time itself,
     DST included. No TZID, no VTIMEZONE.
  4. If we can't get a sane schedule from any source, we KEEP the old files but
     exit non-zero so the GitHub Actions run fails loudly and emails you.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup
from dateutil import parser as dateparser
from uuid import uuid5, NAMESPACE_URL
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_ICS = ROOT / "ufc_espn_schedule.ics"
OUTPUT_JSON = ROOT / "events_cache.json"
HEARTBEAT = ROOT / "last_run.txt"

# Bare scoreboard endpoint returns the current season's full calendar[].
ESPN_API_URL = "https://site.api.espn.com/apis/site/v2/sports/mma/ufc/scoreboard"
ESPN_UFC_SCHEDULE_URL = "https://www.espn.com/mma/schedule/_/league/ufc"

ET = ZoneInfo("America/New_York")
CST = ZoneInfo("Asia/Shanghai")
UTC = timezone.utc

CALENDAR_NAME = "UFC 赛程"
CALENDAR_DESC = "UFC 赛事日历（自动从 ESPN 更新）"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
    "Accept": "application/json, text/plain, */*",
}


# --------------------------------------------------------------------------
# Data model. All datetimes are stored timezone-aware in UTC.
# --------------------------------------------------------------------------

@dataclass
class FightEvent:
    title: str
    main_utc: datetime            # main card start, UTC
    location: str
    broadcaster: str
    source_url: str
    prelims_utc: Optional[datetime] = None

    @property
    def uid(self) -> str:
        stable_key = f"{normalise_title(self.title)}|{self.main_utc.date().isoformat()}"
        return f"{uuid5(NAMESPACE_URL, stable_key)}@ufc-calendar"

    @property
    def description(self) -> str:
        main_cst = self.main_utc.astimezone(CST)
        lines = [
            f"主赛时间：{main_cst.strftime('%Y-%m-%d %H:%M')} (北京时间)",
        ]
        if self.prelims_utc:
            pre_cst = self.prelims_utc.astimezone(CST)
            lines.append(
                f"副赛时间：{pre_cst.strftime('%Y-%m-%d %H:%M')} (北京时间)"
            )
        if self.location and self.location not in ("Location TBA", "地点待定"):
            lines.append(f"比赛地点：{self.location}")
        return "\n".join(lines)


FIGHTER_ZH: Dict[str, str] = {
    "oliveira": "奥利维拉",
    "lopes": "洛佩斯",
    "makhachev": "马哈切夫",
    "topuria": "托普里亚",
    "pereira": "佩雷拉",
    "jones": "琼斯",
    "aspinall": "阿斯皮纳尔",
    "adesanya": "阿迪萨亚",
    "du plessis": "杜普莱西斯",
    "chimaev": "奇马耶夫",
    "pantoja": "潘托哈",
    "dvalishvili": "德瓦利什维利",
    "volkanovski": "沃尔卡诺夫斯基",
    "holloway": "霍洛威",
    "poirier": "普瓦里尔",
    "gaethje": "盖奇",
    "tsarukyan": "察鲁基扬",
    "zhang": "张伟丽",
    "weili": "张伟丽",
    "yan": "闫晓楠",
    "song": "宋亚东",
    "li": "李景亮",
    "shevchenko": "舍甫琴科",
    "grasso": "格拉索",
    "edwards": "爱德华兹",
    "muhammad": "穆罕默德",
    "rakhmonov": "拉赫莫诺夫",
    "strickland": "斯特里克兰",
    "whittaker": "惠特克",
    "ankalaev": "安卡拉耶夫",
    "prochazka": "普罗哈兹卡",
    "hill": "希尔",
    "gane": "盖恩",
    "volkov": "沃尔科夫",
    "o'malley": "奥马利",
    "nurmagomedov": "努尔马戈梅多夫",
    "sandhagen": "桑德哈根",
    "evloev": "埃夫洛耶夫",
    "sterling": "斯特林",
    "usman": "乌斯曼",
    "covington": "科温顿",
    "buckley": "巴克利",
    "garry": "加里",
    "della maddalena": "德拉马达莱纳",
    "brady": "布雷迪",
    "imavov": "伊马沃夫",
    "borralho": "博拉略",
    "kopylov": "科皮洛夫",
    "pimblett": "平布雷特",
    "hooker": "胡克",
    "chandler": "钱德勒",
    "mcgregor": "麦格雷戈",
    "rountree": "朗特里",
    "ulberg": "乌尔伯格",
    "blaydes": "布莱兹",
    "almeida": "阿尔梅达",
    "pavlovich": "帕夫洛维奇",
    "moreno": "莫雷诺",
    "royval": "罗伊瓦尔",
    "kara-france": "卡拉-弗朗斯",
    "figueiredo": "菲格雷多",
    "cejudo": "塞胡多",
    "vera": "维拉",
    "rodriguez": "罗德里格斯",
    "ortega": "奥尔特加",
    "allen": "艾伦",
    "emmett": "埃米特",
    "mitchell": "米切尔",
    "silva": "席尔瓦",
    "harrison": "哈里森",
    "pena": "佩尼亚",
    "suarez": "苏亚雷斯",
    "fiorot": "菲奥罗",
    "blanchfield": "布兰奇菲尔德",
}


def translate_fighter_zh(name: str) -> Optional[str]:
    key = name.strip().lower()
    if key in FIGHTER_ZH:
        return FIGHTER_ZH[key]
    try:
        resp = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t", "q": name.strip()},
            timeout=5,
        )
        resp.raise_for_status()
        zh = "".join(seg[0] for seg in resp.json()[0] if seg and seg[0]).strip()
        if zh and zh.lower() != key:
            return zh
    except Exception:
        pass
    return None


def annotate_fighter(name: str) -> str:
    clean = name.strip()
    if not clean or "(" in clean or "（" in clean:
        return clean
    zh = translate_fighter_zh(clean)
    return f"{clean}({zh})" if zh else clean


def format_chinese_title(title: str) -> str:
    t = re.sub(r"^UFC Fight Night:\s*", "UFC 格斗之夜：", title)
    m = re.match(r"^(.*?[:：]\s*)(.+?)\s+(vs\.?)\s+(.+)$", t, flags=re.IGNORECASE)
    if m:
        prefix, f1, vs, f2 = m.groups()
        return f"{prefix}{annotate_fighter(f1)} {vs} {annotate_fighter(f2)}"
    return t


def fmt(dt: datetime) -> str:
    """e.g. '3:00 AM Sun' -- the day marker matters for UK viewers of US cards."""
    return dt.strftime("%-I:%M %p %a")


def normalise_title(title: str) -> str:
    return re.sub(r"\s+", " ", title.lower()).strip()


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", unescape(text or "")).strip()


def fetch(url: str) -> requests.Response:
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    return resp


def is_ufc_card(label: str) -> bool:
    l = label.strip()
    lower = l.lower()
    if any(b in lower for b in ("travel deals", "collectibles", "how to watch", "ticket")):
        return False
    return l.startswith("UFC") or "Fight Night" in l or l.startswith("Noche")


# --------------------------------------------------------------------------
# Source 1 (primary): ESPN scoreboard JSON -> leagues[0].calendar[]
# This holds the FULL announced schedule with UTC start times. The top-level
# events[] array only holds the current card, which is why the old code that
# read events[] produced an empty calendar.
# --------------------------------------------------------------------------

def _overlay_details(data: dict) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
    """Pull venue + broadcaster from events[] for any card that appears there.
    Free (no extra requests); enriches whatever ESPN happens to expose today."""
    out: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    for ev in (data.get("events") or []):
        eid = str(ev.get("id", ""))
        venue_str = None
        comps = ev.get("competitions") or []
        if comps:
            v = comps[0].get("venue") or {}
            addr = v.get("address") or {}
            parts = [v.get("fullName", ""), addr.get("city", ""),
                     addr.get("state", ""), addr.get("country", "")]
            venue_str = ", ".join(p for p in parts if p) or None
        bcast = ev.get("broadcast") or None
        if not bcast:
            for b in (comps[0].get("broadcasts") if comps else []) or []:
                names = b.get("names") or []
                if names:
                    bcast = names[0]
                    break
        out[eid] = (venue_str, bcast)
    return out


def fetch_api_events() -> List[FightEvent]:
    data = fetch(ESPN_API_URL).json()
    leagues = data.get("leagues") or []
    if not leagues:
        return []
    calendar = leagues[0].get("calendar") or []
    overlay = _overlay_details(data)

    events: List[FightEvent] = []
    for entry in calendar:
        label = clean_text(entry.get("label", ""))
        start = entry.get("startDate")
        if not label or not start or not is_ufc_card(label):
            continue
        try:
            main_utc = dateparser.isoparse(start)
            if main_utc.tzinfo is None:
                main_utc = main_utc.replace(tzinfo=UTC)
            main_utc = main_utc.astimezone(UTC)
        except (ValueError, TypeError):
            continue

        ref = ((entry.get("event") or {}).get("$ref")) or ""
        m = re.search(r"/events/(\d+)", ref)
        eid = m.group(1) if m else ""
        venue_str, bcast = overlay.get(eid, (None, None))

        events.append(
            FightEvent(
                title=format_chinese_title(label),
                main_utc=main_utc,
                location=venue_str or "地点待定",
                broadcaster=bcast or "Paramount+",
                source_url=ESPN_UFC_SCHEDULE_URL,
                prelims_utc=None,  # calendar[] gives main-card start only
            )
        )
    return finalise(events)


# --------------------------------------------------------------------------
# Source 2 (fallback): scrape the ESPN schedule page text.
# CRITICAL: ESPN lists these times in US Eastern. Parse as ET, convert to UTC.
# --------------------------------------------------------------------------

def looks_like_date(line: str) -> bool:
    return bool(re.match(r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}$", line))


def looks_like_time(line: str) -> bool:
    return bool(re.match(r"^\d{1,2}:\d{2}\s*[AP]M$", line, flags=re.IGNORECASE))


def looks_like_event_title(line: str) -> bool:
    return is_ufc_card(line)


def looks_like_location(line: str) -> bool:
    venue_words = ["Arena", "Center", "Centre", "APEX", "Apex", "Stadium",
                   "Garden", "Hall", "Coliseum", "Bank", "Forum", "Place"]
    return any(word in line for word in venue_words)


def resolve_year(month_day: str, now: datetime) -> int:
    """Handle the Dec->Jan rollover: a date landing >45 days in the past is next year."""
    year = now.year
    try:
        candidate = dateparser.parse(f"{month_day} {year}")
    except (ValueError, OverflowError):
        return year
    if candidate and candidate.replace(tzinfo=UTC) < now - timedelta(days=45):
        return year + 1
    return year


def parse_espn_schedule_lines(lines: List[str]) -> List[FightEvent]:
    events: List[FightEvent] = []
    now = datetime.now(UTC)
    i = 0
    while i < len(lines):
        line = lines[i]
        if not looks_like_date(line):
            i += 1
            continue

        date_str = line
        window: List[str] = []
        j = i + 1
        while j < len(lines) and not looks_like_date(lines[j]) and len(window) < 12:
            window.append(lines[j])
            j += 1

        times = [x for x in window if looks_like_time(x)]
        titles = [x for x in window if looks_like_event_title(x)]
        locations = [x for x in window if looks_like_location(x)]
        broadcasters = [x for x in window
                        if x in {"Paramount+", "ESPN+", "ESPN", "TNT Sports", "discovery+", "TBA"}]

        if not titles or not times:
            i = j
            continue

        title = format_chinese_title(titles[0])
        location = locations[0] if locations else "地点待定"
        broadcaster = broadcasters[0] if broadcasters else "Paramount+"
        year = resolve_year(date_str, now)

        parsed: List[datetime] = []
        for t in times[:2]:
            try:
                dt = dateparser.parse(f"{date_str} {year} {t}")
            except (ValueError, OverflowError):
                dt = None
            if dt is not None:
                parsed.append(dt.replace(tzinfo=ET).astimezone(UTC))  # ESPN times are ET

        if not parsed:
            i = j
            continue

        parsed.sort()
        if len(parsed) >= 2 and (parsed[-1] - parsed[0]) <= timedelta(hours=6):
            prelims_utc, main_utc = parsed[0], parsed[-1]
        else:
            main_utc, prelims_utc = parsed[-1], None

        events.append(
            FightEvent(title=title, main_utc=main_utc, location=location,
                       broadcaster=broadcaster, source_url=ESPN_UFC_SCHEDULE_URL,
                       prelims_utc=prelims_utc)
        )
        i = j
    return finalise(events)


def fetch_html_events() -> List[FightEvent]:
    html = fetch(ESPN_UFC_SCHEDULE_URL).text
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    lines = [clean_text(l) for l in soup.get_text("\n").splitlines()]
    return parse_espn_schedule_lines([l for l in lines if l])


# --------------------------------------------------------------------------
# Validation, dedupe, output
# --------------------------------------------------------------------------

def finalise(events: List[FightEvent]) -> List[FightEvent]:
    deduped: List[FightEvent] = []
    seen = set()
    cutoff = datetime.now(UTC) - timedelta(days=1)
    for ev in sorted(events, key=lambda x: x.main_utc):
        if ev.main_utc < cutoff:
            continue
        if ev.prelims_utc is not None:
            gap = ev.main_utc - ev.prelims_utc
            if gap <= timedelta(0) or gap > timedelta(hours=6):
                ev.prelims_utc = None
        key = (normalise_title(ev.title), ev.main_utc.date().isoformat())
        if key in seen:
            continue
        seen.add(key)
        deduped.append(ev)
    return deduped


def ics_escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace("\n", "\\n")
                .replace(",", "\\,").replace(";", "\\;"))


def build_calendar(events: List[FightEvent]) -> str:
    lines: List[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//UFC Calendar//UFC Event Schedule//EN",
        f"X-WR-CALNAME:{CALENDAR_NAME}",
        f"X-WR-CALDESC:{CALENDAR_DESC}",
        "X-PUBLISHED-TTL:PT12H",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
    ]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for item in events:
        block_start = item.prelims_utc or item.main_utc
        block_end = item.main_utc + timedelta(hours=3)
        lines += [
            "BEGIN:VEVENT",
            f"UID:{item.uid}",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{block_start.strftime('%Y%m%dT%H%M%SZ')}",
            f"DTEND:{block_end.strftime('%Y%m%dT%H%M%SZ')}",
            f"SUMMARY:{ics_escape(item.title)}",
            f"DESCRIPTION:{ics_escape(item.description)}",
            f"LOCATION:{ics_escape(item.location)}",
            f"URL:{item.source_url}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\n".join(lines) + "\n"


def write_outputs(events: List[FightEvent]) -> None:
    OUTPUT_ICS.write_text(build_calendar(events), encoding="utf-8")
    payload = [
        {
            "title": e.title,
            "main_utc": e.main_utc.isoformat(),
            "prelims_utc": e.prelims_utc.isoformat() if e.prelims_utc else None,
            "location": e.location,
            "broadcaster": e.broadcaster,
            "source_url": e.source_url,
            "uid": e.uid,
        }
        for e in events
    ]
    OUTPUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def main() -> None:
    HEARTBEAT.write_text(f"Last run: {datetime.now(UTC).isoformat()}\n", encoding="utf-8")

    events: List[FightEvent] = []
    print("Trying ESPN scoreboard API (calendar[])...")
    try:
        events = fetch_api_events()
        print(f"API returned {len(events)} upcoming events")
    except Exception as exc:
        print(f"WARNING: ESPN API failed: {exc}")

    if len(events) < 1:
        print("Falling back to ESPN schedule page scrape...")
        try:
            events = fetch_html_events()
            print(f"Scrape returned {len(events)} upcoming events")
        except Exception as exc:
            print(f"WARNING: ESPN scrape failed: {exc}")

    if len(events) < 1:
        print("ERROR: Could not build a trustworthy schedule from any source.")
        print("Existing calendar files left untouched. Failing loudly on purpose.")
        sys.exit(1)

    write_outputs(events)
    print(f"Wrote {len(events)} events to {OUTPUT_ICS.name}")
    for e in events[:8]:
        print(f"  {e.main_utc.astimezone(CST).strftime('%Y-%m-%d %H:%M')} CST | {e.title}")


if __name__ == "__main__":
    main()
