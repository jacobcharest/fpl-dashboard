#!/usr/bin/env python3
"""Read the Substacks the household account subscribes to, signed in, GET only.

The session cookie is never stored in this repo: it is loaded in-process through
~/fantasy-football/scripts/secret_store.py (SUBSTACK_SID in that repo's gitignored .env) and sent
only to https://substack.com and https://*.substack.com. Requests that carry it never follow a
redirect (custom-domain publications redirect off substack.com, and urllib would otherwise carry
the header along). Nothing here prints, logs or writes the cookie.

    substack_reader.py subscriptions            # publication names + subdomains on the account
    substack_reader.py archive <subdomain|url>  # recent post list (public endpoint)
    substack_reader.py post <post_id> [--save]  # one post, full body if the account can read it
    substack_reader.py since <subdomain> 2026-12-26 --save   # every post since a date, saved as text

Saved text goes under data/substack/<publication>/ (gitignored: paid prose).
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "substack"
SECRET_STORE = Path.home() / "fantasy-football" / "scripts"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(req.full_url, code, f"redirect refused (to {urllib.parse.urlsplit(newurl).netloc})", headers, fp)


_PLAIN = urllib.request.build_opener()
_SIGNED = urllib.request.build_opener(_NoRedirect)


def _cookie() -> str:
    sys.path.insert(0, str(SECRET_STORE))
    from secret_store import get  # type: ignore
    value = get("SUBSTACK_SID")
    if not value:
        sys.exit("SUBSTACK_SID is not set in ~/fantasy-football/.env; stopping (no sign-in attempted).")
    return value


def _get(url: str, signed: bool = False):
    host = urllib.parse.urlsplit(url).netloc
    if signed and not (host == "substack.com" or host.endswith(".substack.com")) or not url.startswith("https://"):
        raise ValueError(f"refusing to send the session cookie to {host}")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    if signed:
        req.add_header("Cookie", f"substack.sid={_cookie()}")
    opener = _SIGNED if signed else _PLAIN
    with opener.open(req, timeout=60) as r:
        raw = r.read().decode("utf-8")
    return json.loads(raw) if "json" in r.headers.get("Content-Type", "") or raw[:1] in "[{" else raw


class _Text(HTMLParser):
    BLOCK = {"p", "div", "li", "br", "tr", "blockquote", "figure", "figcaption", "pre"}
    HEAD = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.out, self.skip, self.links = [], 0, []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.HEAD:
            self.out.append("\n\n## ")
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.HEAD or tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)

    def text(self):
        s = html.unescape("".join(self.out))
        s = re.sub(r"[ \t]+", " ", s)
        s = re.sub(r" *\n *", "\n", s)
        return re.sub(r"\n{3,}", "\n\n", s).strip() + "\n"


def to_text(body_html: str) -> tuple[str, list[str]]:
    p = _Text()
    p.feed(body_html or "")
    return p.text(), p.links


def pub_base(ref: str) -> str:
    """'elevenify' -> https://elevenify.substack.com ; a URL -> its origin."""
    if ref.startswith("http"):
        u = urllib.parse.urlsplit(ref)
        return f"{u.scheme}://{u.netloc}"
    return f"https://{ref}.substack.com"


PAGE = 12  # Substack rejects larger archive pages with a 400


def archive(ref: str, limit: int = 30) -> list[dict]:
    """Newest-first post list from the publication's public archive endpoint, paged."""
    out: list[dict] = []
    offset = 0
    while len(out) < limit:
        r = _get(f"{pub_base(ref)}/api/v1/archive?sort=new&search=&offset={offset}&limit={min(PAGE, limit - len(out))}")
        page = r.get("posts", []) if isinstance(r, dict) else r
        if not page:
            break
        out.extend(page)
        offset += len(page)
        if len(page) < PAGE:
            break
    return out[:limit]


def subscriptions() -> list[dict]:
    r = _get("https://substack.com/api/v1/subscriptions", signed=True)
    subs = r.get("subscriptions", []) if isinstance(r, dict) else r
    out = []
    for s in subs:
        pub = s.get("publication") or {}
        out.append(dict(name=pub.get("name"), subdomain=pub.get("subdomain"), domain=pub.get("custom_domain"),
                        publication_id=pub.get("id"), paid=bool(s.get("membership_state") not in (None, "free", "free_signup"))))
    return out


def post_by_id(post_id: int) -> dict:
    """The post read as the account: Substack nests it under "post", alongside "publication" and
    "subscription" (whose membership_state says whether the account follows the publication).
    Returned flattened: the post's fields plus "_publication" and "_subscription"."""
    r = _get(f"https://substack.com/api/v1/posts/by-id/{int(post_id)}", signed=True)
    post = dict(r.get("post") or {})
    post["_publication"] = r.get("publication") or {}
    post["_subscription"] = r.get("subscription") or {}
    return post


def membership(ref: str) -> str | None:
    """The account's membership of a publication (free_signup, paid, ... or None), found by reading
    its newest post signed in; works for custom-domain publications where the cookie itself does not."""
    posts = archive(ref, 1)
    if not posts:
        return None
    sub = post_by_id(posts[0]["id"])["_subscription"]
    return sub.get("membership_state") if isinstance(sub, dict) else None


def save_post(pub: str, post: dict, body_html: str) -> Path:
    d = OUT / re.sub(r"[^a-z0-9-]+", "-", pub.lower()).strip("-")
    d.mkdir(parents=True, exist_ok=True)
    text, links = to_text(body_html)
    day = (post.get("post_date") or "")[:10] or date.today().isoformat()
    p = d / f"{day}_{post.get('slug', post.get('id'))}.txt"
    p.write_text(f"{post.get('title', '')}\n{post.get('canonical_url', '')}\n{day}\n\n{text}\n\nLinks:\n" + "\n".join(links))
    return p


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("subscriptions")
    a = sub.add_parser("archive"); a.add_argument("ref"); a.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("post"); p.add_argument("post_id", type=int); p.add_argument("--save", action="store_true"); p.add_argument("--pub", default="post")
    m = sub.add_parser("membership"); m.add_argument("ref")
    s = sub.add_parser("since"); s.add_argument("ref"); s.add_argument("date"); s.add_argument("--save", action="store_true"); s.add_argument("--limit", type=int, default=40)
    opts = ap.parse_args()

    if opts.cmd == "subscriptions":
        for x in subscriptions():
            print(f"{x['name']!s:45s} {x['subdomain']!s:22s} {x['domain'] or '':28s} id={x['publication_id']} {'paid' if x['paid'] else 'free'}")
    elif opts.cmd == "archive":
        for post in archive(opts.ref, opts.limit):
            print(f"{(post.get('post_date') or '')[:10]} id={post.get('id')} {post.get('audience'):10s} {post.get('title')!s:70s} {post.get('canonical_url')}")
    elif opts.cmd == "membership":
        print(opts.ref, "->", membership(opts.ref))
    elif opts.cmd == "post":
        post = post_by_id(opts.post_id)
        body = post.get("body_html") or ""
        text, links = to_text(body)
        print(f"{post.get('title')}  [{post.get('audience')}]  {post.get('canonical_url')}  body {len(text.split())} words, paywalled={'paywall' in body.lower() and len(text) < 2500}")
        print([l for l in links if "docs.google.com" in l or "sheets" in l])
        if opts.save:
            print("saved", save_post(opts.pub, post, body))
        else:
            print(text[:1500])
    elif opts.cmd == "since":
        posts = [x for x in archive(opts.ref, opts.limit) if (x.get("post_date") or "") >= opts.date]
        for post in posts:
            full = post_by_id(post["id"]) if post.get("audience") != "everyone" else post
            body = full.get("body_html") or ""
            if not body:  # free posts from the archive list carry no body; fetch it the same way
                full = post_by_id(post["id"]); body = full.get("body_html") or ""
            text, _ = to_text(body)
            line = f"{(post.get('post_date') or '')[:10]} [{post.get('audience')}] {post.get('title')} ({len(text.split())} words)"
            if opts.save:
                line += f" -> {save_post(opts.ref.split('//')[-1].split('.')[0], post, body)}"
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
