#!/usr/bin/env python3
"""Collect the week's FPL expert content into one digest.

Pulls each source's feed (RSS/Atom, YouTube channel uploads, podcast feeds, or an HTML index
page for sites without a feed), keeps items from the last few days, tags each with the
gameweek it talks about, stores them in SQLite (deduped by URL) and writes
data/experts/latest.md grouped by tier and source, newest first. For written sources it also
saves a plain-text copy of each new article, and the captions of each new YouTube video, under
data/experts/articles/ so the actual advice can be read without refetching. Podcasts are listed
with their show notes only (no transcript).

It does not summarise or judge the advice; that is done by whoever reads the digest.

    backend/.venv/bin/python backend/scripts/fetch_experts.py            # pull, write digest
    backend/.venv/bin/python backend/scripts/fetch_experts.py --days 10  # look further back
    backend/.venv/bin/python backend/scripts/fetch_experts.py --no-text  # skip article bodies
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "data" / "fpl.db"
OUT_DIR = ROOT / "data" / "experts"
ARTICLE_DIR = OUT_DIR / "articles"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
API_BASE = "https://fantasy.premierleague.com/api"

# tier 1: numbers and elite tracking; tier 2: written analysis; tier 3: video and podcasts.
# kind: rss | youtube | html. For html, `pattern` is a regex whose first group is an article
# path; `base` is prepended to relative paths.
SOURCES = [
    dict(name="Fantasy Football Scout", tier=2, kind="rss", url="https://www.fantasyfootballscout.co.uk/feed", text=True),
    # Rotowire's RSS is player news; their FPL columns are only on the articles index.
    dict(name="Rotowire FPL articles", tier=2, kind="html", url="https://www.rotowire.com/soccer/articles/",
         pattern=re.compile(r'href="(/soccer/article/fpl[^"]+)"'), base="https://www.rotowire.com", text=True),
    dict(name="The False 9", tier=2, kind="rss", url="https://thefalse9.com/feed", text=True,
         keep=re.compile(r"\bFPL\b|Fantasy|Gameweek|\bGW\d", re.I)),
    dict(name="AllAboutFPL", tier=3, kind="rss", url="https://allaboutfpl.com/feed/", text=True),
    dict(name="Fantasy Football Fix blog", tier=2, kind="html", url="https://www.fantasyfootballfix.com/blog-index/",
         pattern=re.compile(r'href="(https://www\.fantasyfootballfix\.com/blog-index/[a-z0-9-]+/|/blog-index/[a-z0-9-]+/)"'),
         base="https://www.fantasyfootballfix.com", text=True),
    # The Hub's article index is script-rendered, so its two standing guides are tracked as pages:
    # a new row is written whenever the page text changes (they are updated daily before deadlines).
    dict(name="Fantasy Football Hub guides", tier=2, kind="page", text=True, urls=[
        "https://www.fantasyfootballhub.co.uk/articles/fantasy-premier-league-ultimate-guide-fpl-tips",
        "https://www.fantasyfootballhub.co.uk/articles/fpl-best-players-gameweek-18-19-20-article-26-27",
    ]),
    # Substacks the household account follows (confirmed via substack_reader.py). Public feeds carry
    # free posts in full and paid posts as previews; substack_reader.py reads the rest signed in.
    dict(name="Elevenify (Substack)", tier=2, kind="rss", url="https://www.elevenify.com/feed", text=True),
    dict(name="The xG Football Club (Substack)", tier=3, kind="rss", url="https://thexgfootballclub.substack.com/feed", text=True),
    dict(name="Expecting Goals (Substack)", tier=3, kind="rss", url="https://expectinggoals.substack.com/feed", text=True),
    dict(name="Cannon Stats (Substack)", tier=3, kind="rss", url="https://cannonstats.substack.com/feed", text=True),
    dict(name="LetsTalkFPL (YouTube)", tier=3, kind="youtube", channel="UCxeOc7eFxq37yW_Nc-69deA"),
    dict(name="FPL Harry (YouTube)", tier=3, kind="youtube", channel="UCcPWnCj5AKC19HaySZjb25g"),
    dict(name="Planet FPL (YouTube)", tier=3, kind="youtube", channel="UC8043oOKTB4uP8Nq15Kz6bg"),
    # Video versions of the podcasts, so their captions stand in for transcripts.
    dict(name="FPL BlackBox (YouTube)", tier=3, kind="youtube", channel="UCGJ8-xqhOLwyJNuPMsVoQWQ"),
    dict(name="Who Got The Assist? (YouTube)", tier=3, kind="youtube", channel="UCkk58co4Qe1A1GFRPVziSGQ"),
    dict(name="Fantasy Football Hub (YouTube)", tier=3, kind="youtube", channel="UCcqEr3DfrRwtoF2a1yW8qgQ"),
    dict(name="Planet FPL (podcast)", tier=3, kind="rss", url="https://feeds.megaphone.fm/COMG5751810297"),
    dict(name="Who Got The Assist? (podcast)", tier=3, kind="rss", url="https://feeds.megaphone.fm/COMG2325258523"),
    dict(name="FPL BlackBox (podcast)", tier=3, kind="rss", url="https://feeds.megaphone.fm/BLU4752868283"),
    dict(name="FPL Pod (podcast)", tier=3, kind="rss", url="https://audioboom.com/channels/5001585.rss"),
]

CAPTION_PAUSE = 8  # seconds between caption requests, so a run stays well inside YouTube's limits
BACKFILL_PER_RUN = 6

# The week's reading list, grouped. An item lands in the first category whose pattern matches its title.
READING = [
    ("Buys, sells and holds", re.compile(r"\b(buy|sell|hold|transfer(?!\s*(window|news))|target|replacement|bandwagon|watchlist|who to)\b", re.I)),
    ("Teams of the week and reveals", re.compile(r"scout picks|scout squad|scout selection|team of the week|best (xi|team|fpl team)|team reveal|template|dream team|wildcard (team|draft)|free hit team|lineup|line-up|my fpl team|team selection", re.I)),
    ("Captaincy", re.compile(r"captain|armband|triple", re.I)),
    ("Team news and injuries", re.compile(r"team news|injur|press conference|predicted|suspend|ban\b|fitness", re.I)),
    ("Prices", re.compile(r"price|riser|faller", re.I)),
    ("Fixtures and chips", re.compile(r"fixture|blank|double gameweek|chip|wildcard|bench boost", re.I)),
]

GW_RE = re.compile(r"\b(?:game\s*week|gameweek|gw)\s*-?\s*(\d{1,2})\b", re.I)
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"[ \t\r\f\v]+")


def fetch(url: str, tries: int = 3, timeout: int = 25) -> bytes:
    """GET with a browser user agent and short backoff; several of these sites 403 plain clients."""
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:  # noqa: PERF203
            last = e
            time.sleep(2 ** attempt)
    raise RuntimeError(f"{url}: {last}")


def strip_html(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"</(p|div|h\d|li|br|tr)>", "\n", s, flags=re.I)
    s = TAG_RE.sub(" ", s)
    s = html.unescape(s)
    s = SPACE_RE.sub(" ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return parsedate_to_datetime(s).astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def parse_feed(raw: bytes) -> list[dict]:
    """RSS 2.0 or Atom -> [{title, url, published, summary}]."""
    root = ET.fromstring(raw)
    ns = {"a": "http://www.w3.org/2005/Atom", "c": "http://purl.org/rss/1.0/modules/content/", "m": "http://search.yahoo.com/mrss/"}
    items = []
    for it in root.iter("item"):
        items.append(dict(
            title=(it.findtext("title") or "").strip(),
            url=(it.findtext("link") or it.findtext("guid") or "").strip(),
            published=parse_date(it.findtext("pubDate")),
            summary=strip_html(it.findtext("description") or it.findtext("c:encoded", namespaces=ns) or "")[:600],
        ))
    for it in root.iter("{http://www.w3.org/2005/Atom}entry"):
        link = it.find("a:link", ns)
        items.append(dict(
            title=(it.findtext("a:title", namespaces=ns) or "").strip(),
            url=(link.get("href") if link is not None else "") or "",
            published=parse_date(it.findtext("a:published", namespaces=ns) or it.findtext("a:updated", namespaces=ns)),
            summary=strip_html(it.findtext("a:summary", namespaces=ns) or it.findtext("m:group/m:description", namespaces=ns) or "")[:600],
        ))
    return items


def parse_html_index(raw: bytes, src: dict) -> list[dict]:
    seen, items = set(), []
    for m in src["pattern"].finditer(raw.decode("utf-8", "replace")):
        path = m.group(1)
        url = path if path.startswith("http") else src["base"] + path
        if url in seen:
            continue
        seen.add(url)
        items.append(dict(title=path.rstrip("/").rsplit("/", 1)[-1].replace("-", " "), url=url, published=None, summary=""))
    return items


def article_text(url: str) -> tuple[str, str | None]:
    """Plain text of an article page plus its published date if the page states one."""
    raw = fetch(url).decode("utf-8", "replace")
    date = None
    for pat in (r'"datePublished"\s*:\s*"([^"]+)"', r'property="article:published_time" content="([^"]+)"',
                r'<time[^>]+datetime="([^"]+)"'):
        m = re.search(pat, raw)
        if m:
            date = m.group(1)
            break
    title = re.search(r"<title>(.*?)</title>", raw, re.S)
    body = strip_html(raw)
    # A one-line summary: the page's own description when it has one, else the first real paragraph.
    desc = re.search(r'<meta[^>]+(?:property="og:description"|name="description")[^>]+content="([^"]+)"', raw, re.I)
    if desc:
        summary = html.unescape(desc.group(1)).strip()
    else:
        summary = next((p.strip() for p in body.split("\n") if len(p.strip()) >= 150), body[:300])
    t = html.unescape(title.group(1)).strip() if title else ""
    t = re.split(r"\s+[|\-–]\s+(?=[A-Z][^|\-–]*$)", t)[0].strip()
    return (t, body, summary), date


class CaptionsRateLimited(Exception):
    """YouTube is declining caption requests from this address for now. Stop for this run and
    pick the remaining videos up on a later scheduled run."""


def youtube_transcript(url: str) -> str | None:
    """Captions of a YouTube video as plain text (the channel's own or YouTube's auto-generated),
    or None when the video has none."""
    m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", url) or re.search(r"youtu\.be/([A-Za-z0-9_-]{11})", url)
    if not m:
        return None
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        from youtube_transcript_api._errors import IpBlocked, RequestBlocked
        try:
            fetched = YouTubeTranscriptApi().fetch(m.group(1), languages=["en", "en-GB", "en-US"])
        except (IpBlocked, RequestBlocked) as e:
            raise CaptionsRateLimited(url) from e
    except CaptionsRateLimited:
        raise
    except Exception as e:  # noqa: BLE001  (no captions, disabled, private)
        print(f"[experts] no transcript for {url}: {type(e).__name__}", file=sys.stderr)
        return None
    text = " ".join(seg.text.strip() for seg in fetched if seg.text.strip())
    if not text:
        return None
    words = text.split()
    return "\n\n".join(" ".join(words[i:i + 120]) for i in range(0, len(words), 120))


def next_gameweek(now: datetime) -> tuple[int, datetime]:
    boot = json.loads(fetch(f"{API_BASE}/bootstrap-static/"))
    for e in boot["events"]:
        d = datetime.fromisoformat(e["deadline_time"].replace("Z", "+00:00"))
        if d > now:
            return e["id"], d
    return 38, now


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS expert_items (
               url TEXT PRIMARY KEY, source TEXT NOT NULL, tier INTEGER NOT NULL, title TEXT,
               published TEXT, fetched_at TEXT NOT NULL, gameweek INTEGER, summary TEXT, text_path TEXT)"""
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7, help="keep items published within this many days")
    ap.add_argument("--no-text", action="store_true", help="do not fetch article bodies")
    ap.add_argument("--out", default=str(OUT_DIR / "latest.md"))
    opts = ap.parse_args()

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=opts.days)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ARTICLE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB)
    ensure_schema(conn)
    try:
        gw, deadline = next_gameweek(now)
    except Exception as e:  # noqa: BLE001
        print(f"[experts] bootstrap unavailable ({e}); gameweek tags only from titles", file=sys.stderr)
        gw, deadline = 0, now

    new, errors, rate_limited = 0, [], False
    for src in SOURCES:
        try:
            if src["kind"] == "youtube":
                raw = fetch(f"https://www.youtube.com/feeds/videos.xml?channel_id={src['channel']}")
                items = parse_feed(raw)
            elif src["kind"] == "rss":
                items = parse_feed(fetch(src["url"]))
            elif src["kind"] == "page":
                items = []
                for u in src["urls"]:
                    (title, body, summary), date = article_text(u)
                    digest = hashlib.sha1(body.encode()).hexdigest()[:10]
                    slug_title = u.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")
                    items.append(dict(title=title or slug_title, url=f"{u}#{digest}", published=parse_date(date) or now,
                                      summary=summary, _body=body, _page=u))
            else:
                items = parse_html_index(fetch(src["url"]), src)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{src['name']}: {e}")
            continue
        keep = src.get("keep")
        for it in items:
            if not it["url"]:
                continue
            if keep and not keep.search(it["title"] + " " + it["summary"]):
                continue
            if it["published"] and it["published"] < cutoff:
                continue
            exists = conn.execute("SELECT 1 FROM expert_items WHERE url = ?", (it["url"],)).fetchone()
            if exists:
                continue
            text_path = None
            if src["kind"] == "youtube" and not opts.no_text and not rate_limited:
                try:
                    body = youtube_transcript(it["url"])
                except CaptionsRateLimited:
                    rate_limited = True
                    errors.append("YouTube declined further caption requests this run; the rest are picked up on later runs")
                    body = None
                if body:
                    slug = re.sub(r"[^a-z0-9]+", "-", it["title"].lower()).strip("-")[:70]
                    p = ARTICLE_DIR / f"{(it['published'] or now).strftime('%Y%m%d')}-{src['name'].split()[0].lower()}-{slug}.txt"
                    p.write_text(f"{it['title']}\n{it['url']}\n{it['published']}\n\n{body}")
                    text_path = str(p.relative_to(ROOT))
                    if not it["summary"]:
                        it["summary"] = body[:300]
                    time.sleep(CAPTION_PAUSE)
            elif "_body" in it and not opts.no_text:
                slug = re.sub(r"[^a-z0-9]+", "-", it["_page"].lower()).strip("-")[-90:]
                p = ARTICLE_DIR / f"{now:%Y%m%d}-{slug}.txt"
                p.write_text(f"{it['title']}\n{it['_page']}\n{it['published']}\n\n{it['_body']}")
                text_path = str(p.relative_to(ROOT))
            elif src.get("text") and not opts.no_text:
                try:
                    (title, body, summary), date = article_text(it["url"])
                    if not it["published"]:
                        it["published"] = parse_date(date)
                        if it["published"] and it["published"] < cutoff:
                            continue
                    if not it["title"] or src["kind"] == "html":
                        it["title"] = title or it["title"]
                    if not it["summary"] or src["kind"] == "html":
                        it["summary"] = summary
                    slug = re.sub(r"[^a-z0-9]+", "-", it["url"].lower()).strip("-")[-90:]
                    p = ARTICLE_DIR / f"{(it['published'] or now).strftime('%Y%m%d')}-{slug}.txt"
                    p.write_text(f"{it['title']}\n{it['url']}\n{it['published']}\n\n{body}")
                    text_path = str(p.relative_to(ROOT))
                    time.sleep(1)
                except Exception as e:  # noqa: BLE001
                    if src["kind"] == "html":
                        continue  # an index link that is not an article (404, redirect loop): not worth a row
                    errors.append(f"{it['url']}: {e}")
            m = GW_RE.search(it["title"]) or GW_RE.search(it["summary"][:300])
            item_gw = int(m.group(1)) if m else None
            conn.execute(
                "INSERT OR IGNORE INTO expert_items VALUES (?,?,?,?,?,?,?,?,?)",
                (it["url"], src["name"], src["tier"], it["title"], it["published"].isoformat() if it["published"] else None,
                 now.isoformat(), item_gw, it["summary"], text_path),
            )
            new += 1
        conn.commit()

    # Videos from earlier runs still without a transcript (a rate limit, or captions published
    # later): a few per run, paced, so the twice-daily timer fills them in over the day.
    if not opts.no_text and not rate_limited:
        pending = conn.execute(
            "SELECT url, title, published, source FROM expert_items WHERE source LIKE '%(YouTube)' "
            "AND text_path IS NULL AND (published IS NULL OR published >= ?) ORDER BY published DESC LIMIT ?",
            (cutoff.isoformat(), BACKFILL_PER_RUN),
        ).fetchall()
        for url, title, published, source in pending:
            try:
                body = youtube_transcript(url)
            except CaptionsRateLimited:
                errors.append("YouTube declined further caption requests this run; backfill continues on a later run")
                break
            if not body:
                continue
            slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:70]
            day = (published or now.isoformat())[:10].replace("-", "")
            p = ARTICLE_DIR / f"{day}-{source.split()[0].lower()}-{slug}.txt"
            p.write_text(f"{title}\n{url}\n{published}\n\n{body}")
            conn.execute("UPDATE expert_items SET text_path = ? WHERE url = ?", (str(p.relative_to(ROOT)), url))
            conn.commit()
            time.sleep(CAPTION_PAUSE)

    rows = conn.execute(
        "SELECT source, tier, title, published, gameweek, summary, url, text_path FROM expert_items "
        "WHERE published IS NULL OR published >= ? ORDER BY tier, source, published DESC",
        (cutoff.isoformat(),),
    ).fetchall()

    lines = [f"_Expert digest generated {now:%Y-%m-%d %H:%M} UTC. Next deadline GW{gw} {deadline:%a %d %b %H:%M} UTC. "
             f"Items from the last {opts.days} days; {new} new this run. Full article text under data/experts/articles/._", ""]
    if errors:
        lines += ["Fetch problems: " + "; ".join(errors[:6]), ""]
    # Reading list for the coming deadline: items that name the next gameweek (or are undated/recent),
    # grouped by what they are, so the week's buys, sells, holds and teams of the week are one scan.
    recent = (now - timedelta(days=4)).isoformat()
    week_rows = [r for r in rows if (r[4] == gw) or (r[4] is None and (r[3] is None or r[3] >= recent))]
    grouped: dict[str, list] = {}
    for r in week_rows:
        title = r[2] or ""
        for label, pat in READING:
            if pat.search(title):
                grouped.setdefault(label, []).append(r)
                break
    lines += [f"## This week's reading (GW{gw})", ""]
    if not grouped:
        lines.append("- Nothing tagged for this gameweek yet.")
    for label, _ in READING:
        items = grouped.get(label)
        if not items:
            continue
        lines.append(f"**{label}**")
        for source, tier, title, published, item_gw, summary, url, text_path in sorted(items, key=lambda r: (r[1], r[0])):
            lines.append(f"- {source}: [{title}]({url.split('#')[0]})" + (f" (text: {text_path})" if text_path else ""))
        lines.append("")
    lines += ["Role watch: data/experts/roles.md (position-versus-role screen and what changed this week).", ""]
    cur = None
    for source, tier, title, published, item_gw, summary, url, text_path in rows:
        if source != cur:
            cur = source
            lines += [f"## {source} (tier {tier})", ""]
        when = published[:10] if published else "undated"
        tag = f" [GW{item_gw}]" if item_gw else ""
        lines.append(f"- {when}{tag} **{title or url}** <{url.split('#')[0]}>")
        if summary:
            one = " ".join(summary.split())
            lines.append(f"  {one[:260]}{'…' if len(one) > 260 else ''}")
        if text_path:
            lines.append(f"  text: {text_path}")
    Path(opts.out).write_text("\n".join(lines) + "\n")
    print(f"experts: {new} new item(s), {len(rows)} in digest -> {opts.out}" + (f"; {len(errors)} fetch problem(s)" if errors else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
