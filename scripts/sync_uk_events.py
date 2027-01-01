#!/usr/bin/env python3
"""Daily UK Nepali events sync.

1. Finds candidate pages from three sources:
   - Gemini's built-in Google Search grounding (works from GitHub's servers, free tier);
   - ddgs (region="uk-en"), which search engines often block on cloud IPs, so it is best-effort;
   - SEED_URLS: known UK Nepali event listing pages, fetched directly every run.
2. Fetches the result pages and extracts structured events with Gemini (gemini-2.5-flash),
   validated with Pydantic.
3. Drops links to blocked sites, past events and links Gemini did not actually see.
4. Deduplicates by (lower(title), lower(city)) and POSTs the batch to the PHP site:
       POST {SITE_URL}/index.php?action=api_sync_events   (header X-Sync-Token)
   The PHP endpoint deduplicates again against the SQLite database.

Env vars (GitHub Actions secrets, or a local .env file):
    SITE_URL         e.g. https://example.co.uk
    SYNC_API_TOKEN   same value as 'sync_token' in hub-config.php
    GEMINI_API_KEY   Google AI Studio key (free tier is enough)
    GEMINI_MODEL     optional override; by default the newest stable Flash model the key can use

Usage:
    python scripts/sync_uk_events.py            # search, extract, post
    python scripts/sync_uk_events.py --dry-run  # print the JSON instead of posting
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from ddgs import DDGS
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, ValidationError, field_validator

load_dotenv()

BLOCKED_HOSTS = ("belayat.uk",)
TICKET_HOSTS = (
    "dice.fm", "tickettailor.com", "eventbrite.co.uk", "eventbrite.com", "teestream.co.uk",
    "skiddle.com", "seetickets.com", "ticketmaster.co.uk", "fatsoma.com", "ticketsource.co.uk",
    "universe.com", "billetto.co.uk", "facebook.com",
)
CATEGORIES = ["Festival/Mela", "Concert/Party", "Charity/Samaj", "Sports/Tournament", "Student/Networking", "Other"]
CITIES = ["Aldershot", "Farnborough", "Reading", "London", "Swindon", "Basingstoke", "Fleet", "Camberley", "Woking",
          "Oxford", "Ashford", "Folkestone", "Plymouth", "Birmingham", "Manchester", "Leeds", "Hounslow", "Woolwich"]

QUERY_TEMPLATES = [
    "Nepali event UK {year}",
    "Nepali mela UK {year}",
    "Nepalese community event {month} {year}",
    "Dashain Tihar celebration UK {year}",
    "Nepali New Year Baisakh celebration UK {year}",
    "Teej event UK Nepali {year}",
    "Nepali concert London tickets {year}",
    "Nepali dohori night UK",
    "Nepali event Aldershot Farnborough",
    "Nepali event Reading Swindon",
    "Nepali community event Ashford Folkestone Plymouth",
    "Nepali site:dice.fm",
    "Nepali site:tickettailor.com",
    "Nepali site:eventbrite.co.uk",
    "Nepali site:teestream.co.uk",
    "Gurkha Nepali charity fundraiser UK {year}",
    "Nepali football volleyball tournament UK {year}",
    "Nepalese students society event UK {year}",
]

# Listing pages fetched directly every run (each is sent to Gemini on its own, with more text).
SEED_URLS = [
    "https://nepaluk.com/events",
]

# Questions answered by Gemini with Google Search grounding; the pages it cites become candidates.
GROUNDED_QUERIES = [
    "upcoming Nepali community events in the UK with tickets in the next 3 months",
    "Dashain, Tihar, Lhosar, Sonam Lhosar, Teej or Nepali New Year celebrations in the UK {year}",
    "Nepali concerts, dohori nights and Nepali singers touring the UK {year}",
    "Nepali community events in Aldershot, Farnborough, Reading, Swindon or Basingstoke",
    "Nepali community events in London, Birmingham, Plymouth, Ashford or Folkestone",
    "Nepali charity fundraisers, Gurkha samaj events, sports tournaments or Nepalese student society events in the UK {year}",
]

# Instagram: only what search engines have indexed (titles + snippets of public posts) is read.
# Instagram itself is never opened or logged into. Every event found must show its date in that text.
IG_HANDLES = ["parchaproduction", "lgassociationuk", "bfestuk", "eflexentertainment", "tamangsocietyuk",
              "gurungcommunityuk", "nepalisocietyuk", "magarsanghuk"]
IG_QUERIES = [
    'site:instagram.com/p/ Nepali UK event {year}',
    'site:instagram.com/p/ Nepali Aldershot OR Farnborough OR Reading OR London {year}',
    'site:instagram.com/reel/ Nepali "live in UK" {year}',
    'site:instagram.com Lhosar OR Dashain OR Tihar OR Teej UK {year}',
    'site:instagram.com #uknepali OR #nepalieventsuk OR #nepaliinuk {year}',
    'site:instagram.com ' + " OR ".join(IG_HANDLES[:4]) + ' tickets {year}',
    'site:instagram.com ' + " OR ".join(IG_HANDLES[4:]) + ' {year}',
]

MAX_RESULTS_PER_QUERY = 10
MAX_PAGES = 40           # search pages fetched and sent to Gemini (seed pages are extra)
DOCS_PER_GEMINI_CALL = 6
PAGE_CHARS = 3500
SEED_CHARS = 40000
UA = "Mozilla/5.0 (compatible; UKNepaliHubBot/1.0; community events aggregator)"


# ----------------------------------------------------------------------------- models
class RawEvent(BaseModel):
    """Schema handed to Gemini: plain types only."""
    title: str
    start_date: str = Field(description="YYYY-MM-DD")
    start_time: Optional[str] = Field(default=None, description="HH:MM 24h, UK local time")
    end_date: Optional[str] = Field(default=None, description="YYYY-MM-DD for multi-day events")
    city: str = Field(description="UK city or town, e.g. Aldershot, Reading, London")
    venue: Optional[str] = None
    category: str = Field(description="One of: " + ", ".join(CATEGORIES))
    price: Optional[str] = None
    organiser: Optional[str] = None
    description: Optional[str] = Field(default=None, description="1-3 factual sentences")
    ticket_url: str = Field(description="Direct ticket or official event URL copied exactly from the source")
    source_url: str = Field(description="URL of the document the event was found in")


class RawEventList(BaseModel):
    events: list[RawEvent]


class Event(BaseModel):
    """Strict validation applied after Gemini responds."""
    title: str = Field(min_length=3, max_length=200)
    start_date: date
    start_time: Optional[str] = None
    end_date: Optional[date] = None
    city: str = Field(min_length=2, max_length=80)
    venue: Optional[str] = Field(default=None, max_length=200)
    category: str = "Other"
    price: Optional[str] = Field(default=None, max_length=60)
    organiser: Optional[str] = Field(default=None, max_length=120)
    description: Optional[str] = Field(default=None, max_length=2000)
    ticket_url: str
    source_url: Optional[str] = None

    @field_validator("title", "city", "venue", "price", "organiser", "description", mode="before")
    @classmethod
    def _strip(cls, v):
        return re.sub(r"\s+", " ", v).strip() or None if isinstance(v, str) else v

    @field_validator("start_time", mode="before")
    @classmethod
    def _time(cls, v):
        if not v:
            return None
        m = re.match(r"^(\d{1,2})(?:[:.](\d{2}))?\s*([ap])?\.?m?\.?$", str(v).strip().lower())
        if not m:
            return None
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        if ampm == "p" and hour < 12:
            hour += 12
        elif ampm == "a" and hour == 12:
            hour = 0
        return f"{hour:02d}:{minute:02d}" if hour < 24 and minute < 60 else None

    @field_validator("end_date", mode="before")
    @classmethod
    def _end(cls, v):
        return v or None

    @field_validator("category", mode="before")
    @classmethod
    def _category(cls, v):
        v = (v or "").strip()
        for c in CATEGORIES:
            if v.lower() == c.lower() or any(p.lower() in v.lower() for p in c.split("/")):
                return c
        return "Other"

    @field_validator("city", mode="after")
    @classmethod
    def _city(cls, v):
        if v.strip().lower() in {"uk", "united kingdom", "england", "britain", "great britain", "various", "online",
                                 "tbc", "tba", "unknown", "n/a", "multiple"}:
            raise ValueError("city must be a real UK town")
        for c in CITIES:
            if v.lower() == c.lower():
                return c
        return v.title()


# ----------------------------------------------------------------------------- url helpers
def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def is_blocked(url: str) -> bool:
    h = host_of(url)
    return any(h == b or h.endswith("." + b) for b in BLOCKED_HOSTS)


def clean_url(url: str | None) -> str | None:
    if not url:
        return None
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url.lstrip("/")
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if not p.hostname or "." not in p.hostname or is_blocked(url):
        return None
    query = urlencode([(k, v) for k, v in parse_qsl(p.query) if not re.match(r"^(utm_|fbclid$|gclid$|mc_)", k, re.I)])
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path, "", query, ""))


def url_key(url: str) -> str:
    p = urlparse(url)
    return (p.hostname or "").lower().removeprefix("www.") + p.path.rstrip("/").lower()


# ----------------------------------------------------------------------------- admin sources
def admin_sources(site: str, token: str, kind: str) -> list[str]:
    """Pages admins added under Admin -> Scraper sources (kind 'events'/'businesses', or 'both')."""
    if not site or len(token) < 24:
        return []
    req = urllib.request.Request(f"{site}/index.php?action=api_sources", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "X-Sync-Token": token, "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            rows = json.loads(resp.read().decode()).get("sources", [])
    except Exception as exc:  # older site version or network problem: carry on without them
        print(f"  could not load admin sources: {exc}", file=sys.stderr)
        return []
    urls = [clean_url(r.get("url")) for r in rows if r.get("kind") in (kind, "both")]
    urls = list(dict.fromkeys(u for u in urls if u))
    print(f"admin sources for {kind}: {len(urls)}")
    return urls


# ----------------------------------------------------------------------------- search + fetch
def search(today: date) -> list[dict]:
    month = today.strftime("%B")
    seen, results = set(), []
    with DDGS() as ddgs:
        for tpl in QUERY_TEMPLATES:
            for year in sorted({today.year, (today + timedelta(days=120)).year}):
                q = tpl.format(year=year, month=month)
                if q in seen:
                    continue
                seen.add(q)
                try:
                    hits = ddgs.text(q, region="uk-en", safesearch="moderate", max_results=MAX_RESULTS_PER_QUERY) or []
                except Exception as exc:  # ddgs raises on rate limits / no results
                    print(f"  search failed for {q!r}: {exc}", file=sys.stderr)
                    hits = []
                for h in hits:
                    url = clean_url(h.get("href"))
                    if url:
                        results.append({"url": url, "title": h.get("title", ""), "snippet": h.get("body", ""), "query": q})
                time.sleep(1.5)
    uniq = {}
    for r in results:
        uniq.setdefault(url_key(r["url"]), r)
    print(f"search: {len(seen)} queries, {len(results)} hits, {len(uniq)} unique non-blocked URLs")
    return list(uniq.values())


def instagram_search(today: date) -> list[dict]:
    """Search-engine results for public Instagram posts (title + snippet only)."""
    years = sorted({today.year, (today + timedelta(days=120)).year})
    queries = [q.format(year=y) for q in IG_QUERIES for y in years]
    hits, empty = [], 0
    with DDGS() as ddgs:
        for q in queries:
            if empty >= 4:
                print("  instagram search looks blocked on this server; skipping the rest", file=sys.stderr)
                break
            try:
                res = ddgs.text(q, region="uk-en", safesearch="moderate", max_results=MAX_RESULTS_PER_QUERY) or []
            except Exception as exc:
                print(f"  instagram search failed for {q!r}: {exc}", file=sys.stderr)
                res = []
            empty = 0 if res else empty + 1
            for r in res:
                url = clean_url(r.get("href"))
                if url and host_of(url) == "instagram.com" and re.search(r"/(p|reel)/", url):
                    hits.append({"url": url, "title": r.get("title", ""), "snippet": r.get("body", ""), "query": "instagram"})
            time.sleep(1.5)
    uniq = {}
    for h in hits:
        uniq.setdefault(url_key(h["url"]), h)
    print(f"instagram: {len(queries)} queries, {len(uniq)} unique posts")
    return list(uniq.values())


MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]


def date_mentioned(d: date, text: str) -> bool:
    """True when the text states this date (e.g. "19 Dec", "Dec 19th", "19/12", "2026-12-19", "Saturday 19th")."""
    t = text.lower()
    day, mon = d.day, MONTHS[d.month - 1]
    names = rf"(?:{mon}|{mon[:3]})"
    pats = [rf"\b{day}(?:st|nd|rd|th)?(?:\s+of)?[\s,.-]*{names}\b", rf"\b{names}\.?\s+{day}(?:st|nd|rd|th)?\b",
            rf"\b0?{day}[/.-]0?{d.month}(?:[/.-](?:20)?\d\d)?\b", re.escape(d.isoformat())]
    return any(re.search(p, t) for p in pats)


def is_ticket_host(url: str) -> bool:
    h = host_of(url)
    return any(h == t or h.endswith("." + t) for t in TICKET_HOSTS)


def rank(r: dict) -> int:
    h = r.get("host_hint") or host_of(r["url"])
    text = (r["title"] + " " + r["snippet"]).lower()
    score = 0
    score += 5 if any(h == t or h.endswith("." + t) for t in TICKET_HOSTS) else 0
    score += 3 if re.search(r"nepal|nepali|nepalese|dashain|tihar|teej|gurkha|dohori|lhosar|losar", text) else 0
    score += 1 if re.search(r"20\d\d|tickets|event", text) else 0
    return score


RUN_BUDGET_SECONDS = 22 * 60          # leave time to post results inside the 30-minute job limit
_START = time.monotonic()


def time_left() -> float:
    return RUN_BUDGET_SECONDS - (time.monotonic() - _START)


CALL_TIMEOUT_SECONDS = 150            # one Gemini answer: good ones took up to about 3 minutes, stuck ones 10 to 15
GENERATE_MAX_SECONDS = 5 * 60         # one question, over all models and retries

TRANSIENT = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "overloaded", "500", "INTERNAL", "DEADLINE_EXCEEDED",
             "504", "timed out", "timeout", "disconnected")


def generate(client: genai.Client, models: list[str], contents: str, config) -> object | None:
    """Calls Gemini; when a model is busy, rate-limited or too slow, moves on to the next available model."""
    give_up = time.monotonic() + GENERATE_MAX_SECONDS
    for round_ in range(2):
        for m in list(models):
            if time_left() < 45:
                print("  time budget reached; skipping Gemini call", file=sys.stderr)
                return None
            left = min(CALL_TIMEOUT_SECONDS, time_left() - 15, give_up - time.monotonic())
            if left < 15:
                print("  Gemini too slow for this one; moving on", file=sys.stderr)
                return None
            timed = config.model_copy(update={"http_options": types.HttpOptions(timeout=int(left * 1000))})
            try:
                return client.models.generate_content(model=m, contents=contents, config=timed)
            except Exception as exc:
                fail_fast(exc)
                msg = str(exc) or type(exc).__name__
                if any(t.lower() in msg.lower() for t in TRANSIENT):
                    print(f"  {m} busy ({msg[:90]}); trying next model", file=sys.stderr)
                    models.remove(m)
                    models.append(m)  # busy model goes to the back of the queue
                    time.sleep(3)
                    continue
                print(f"  gemini error on {m}: {msg[:300]}", file=sys.stderr)
                return None
        time.sleep(20)
    return None


def grounded_search(client: genai.Client, models: list[str], today: date) -> list[dict]:
    """Uses Gemini + Google Search grounding to find pages (cloud-IP friendly)."""
    hits = []
    for tpl in GROUNDED_QUERIES:
        q = tpl.format(year=today.year)
        prompt = (f"Today is {today.isoformat()}. Search the web for: {q}. List each upcoming in-person event "
                  "with its title, exact date, town/city, venue and the official ticket or event page.")
        if time_left() < 15 * 60:  # keep most of the budget for extraction
            print("  skipping remaining grounded searches to save time", file=sys.stderr)
            break
        resp = generate(client, models, prompt,
                        types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())], temperature=0.2))
        if resp is None:  # usually the free tier has no grounding quota left: don't waste the time budget
            print("  grounded search unavailable (quota/busy); skipping it for this run", file=sys.stderr)
            break
        answer = (resp.text or "")[:1500]
        n, search_queries = 0, []
        for cand in resp.candidates or []:
            gm = getattr(cand, "grounding_metadata", None)
            search_queries += list(getattr(gm, "web_search_queries", None) or [])
            for ch in (getattr(gm, "grounding_chunks", None) or []):
                web = getattr(ch, "web", None)
                if web and web.uri:
                    title = web.title or ""
                    hits.append({"url": web.uri, "title": title, "snippet": answer, "query": "gemini: " + q,
                                 "host_hint": title.lower().removeprefix("www.") if "." in title else ""})
                    n += 1
        print(f"  grounded: {n} sources, {len(answer)} chars answer, searched {search_queries[:3]} for {q!r}")
        time.sleep(7)
    return hits


HREF_RE = re.compile(r"""href=["']([^"'#\s>]+)""", re.I)


def fetch_page(url: str, max_chars: int = PAGE_CHARS) -> dict | None:
    """Fetches a page (following redirects). Returns final url, visible text and links, or None."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-GB,en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            final = resp.geturl()
            if "html" not in (resp.headers.get("Content-Type") or ""):
                return {"final": final, "text": "", "ticket_links": [], "site_links": [], "all_links": []}
            raw = resp.read(800_000).decode(resp.headers.get_content_charset() or "utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        print(f"  fetch failed {url[:120]}: {exc}", file=sys.stderr)
        return None
    all_links = []
    for href in HREF_RE.findall(raw):
        href = html.unescape(href)
        if href.lower().startswith(("mailto:", "tel:", "javascript:", "data:")):
            continue
        u = clean_url(urljoin(final, href))
        if u:
            all_links.append(u)
    all_links = list(dict.fromkeys(all_links))
    site = host_of(final)
    raw = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", raw)
    text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", raw))
    text = re.sub(r"\s+", " ", text).strip()
    return {
        "final": final,
        "text": text[:max_chars],
        "ticket_links": [u for u in all_links if is_ticket_host(u)][:40],
        "site_links": [u for u in all_links if host_of(u) == site and re.search(r"event|ticket|whats-?on", u, re.I)][:60],
        "all_links": all_links,
    }


# ----------------------------------------------------------------------------- gemini
PROMPT = """You extract UK Nepali community events from web documents.
Today is {today}. Return ONLY events that:
- are clearly aimed at the Nepali / Nepalese / Gurkha community (festivals, melas, Dashain, Tihar, Teej, Lhosar,
  Nepali New Year, concerts, dohori, charity/samaj events, sports tournaments, student/networking events);
- take place in the United Kingdom, in person;
- start between {today} and {until};
- have an explicit date in the document (never guess a date or year).
Rules:
- ticket_url MUST be copied exactly from the document's URL, its "Ticket links" list or its "Event pages" list.
  Never invent URLs. Prefer the organiser's own ticket page (dice.fm, tickettailor.com,
  eventbrite.co.uk, teestream.co.uk, etc.); otherwise use the event's own page.
- source_url = the DOC url the event came from.
- city = the UK town/city of the venue (e.g. Aldershot, Farnborough, Reading, London, Swindon).
- category = one of: {categories}.
- description = 1-3 short factual sentences from the document, no marketing hype.
- If a document has no qualifying event, return nothing for it. Return {{"events": []}} if nothing qualifies.

Documents:
{docs}
"""


def extract(client: genai.Client, models: list[str], docs: list[dict], today: date) -> list[dict]:
    blob = "\n\n".join(
        f"=== DOC {i + 1}\nURL: {d['url']}\nSEARCH TITLE: {d['title']}\nSNIPPET: {d['snippet']}\n"
        f"Ticket links: {', '.join(d['ticket_links']) or 'none'}\n"
        f"Event pages: {', '.join(d['site_links']) or 'none'}\nPAGE TEXT: {d['text'] or '(not fetched)'}"
        for i, d in enumerate(docs)
    )
    prompt = PROMPT.format(today=today.isoformat(), until=(today + timedelta(days=365)).isoformat(),
                           categories=", ".join(CATEGORIES), docs=blob)
    resp = generate(client, models, prompt, types.GenerateContentConfig(
        response_mime_type="application/json", response_schema=RawEventList, temperature=0.1))
    if resp is None:
        return []
    try:
        data = json.loads(resp.text or '{"events": []}')
    except json.JSONDecodeError as exc:
        print(f"  gemini returned invalid JSON: {exc}", file=sys.stderr)
        return []
    return data.get("events", []) if isinstance(data, dict) else []


def fail_fast(exc: Exception) -> None:
    """Errors that retrying cannot fix (retired model, bad key) abort the run immediately."""
    msg = str(exc)
    if any(s in msg for s in ("NOT_FOUND", "PERMISSION_DENIED", "API_KEY_INVALID", "UNAUTHENTICATED")):
        raise SystemExit(f"Gemini error that retrying cannot fix: {msg[:400]}")


def pick_models(client: genai.Client, preferred: str | None) -> list[str]:
    """Orders the stable Flash models this API key can use, best first (Google retires model names over time)."""
    try:
        names = [m.name.removeprefix("models/") for m in client.models.list()
                 if "generateContent" in (getattr(m, "supported_actions", None) or [])]
    except Exception as exc:
        fail_fast(exc)
        print(f"  could not list models ({exc}); using {preferred or 'gemini-flash-latest'}", file=sys.stderr)
        return [preferred or "gemini-flash-latest"]
    if preferred and preferred not in names:
        print(f"  GEMINI_MODEL={preferred!r} is not available to this key; choosing automatically", file=sys.stderr)

    def score(n: str) -> tuple:
        v = re.match(r"gemini-(\d+(?:\.\d+)?)-", n)
        return (0 if "lite" in n else 1, float(v.group(1)) if v else 0.0)

    skip = re.compile(r"preview|exp|image|tts|audio|live|embedding|thinking|computer|robotics|native|\d{3,}")
    flash = [n for n in names if n.startswith("gemini-") and "flash" in n and not skip.search(n)]
    ordered = sorted(flash, key=score, reverse=True)[:4]
    if "gemini-flash-latest" in names:
        ordered.append("gemini-flash-latest")
    if preferred in names:
        ordered = [preferred] + [m for m in ordered if m != preferred]
    ordered = list(dict.fromkeys(ordered))
    if ordered:
        return ordered
    raise SystemExit(f"No usable Gemini Flash model for this key. Available: {', '.join(sorted(names))[:800]}")


# ----------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print payload instead of posting")
    args = ap.parse_args()

    site = (os.getenv("SITE_URL") or "").rstrip("/")
    token = os.getenv("SYNC_API_TOKEN") or ""
    gemini_key = os.getenv("GEMINI_API_KEY") or ""
    preferred_model = os.getenv("GEMINI_MODEL") or None  # optional override; otherwise auto-picked
    if not gemini_key:
        print("GEMINI_API_KEY is required", file=sys.stderr)
        return 2
    if not args.dry_run and (not site or len(token) < 24):
        print("SITE_URL and SYNC_API_TOKEN (24+ chars) are required unless --dry-run", file=sys.stderr)
        return 2

    today = date.today()
    client = genai.Client(api_key=gemini_key)
    models = pick_models(client, preferred_model)
    print(f"Gemini models (in order of preference): {models}")

    extra = admin_sources(site, token, "events")[:20]
    grounded = grounded_search(client, models, today)
    ddg_hits = search(today)
    ig_hits = instagram_search(today) if time_left() > 15 * 60 else []
    ig_text = {url_key(h["url"]): f"{h['title']} {h['snippet']}" for h in ig_hits}
    hits = sorted(grounded + ddg_hits, key=rank, reverse=True)
    hits = [h for h in hits if rank(h) >= 3]
    print(f"candidates: {len(grounded)} from Gemini search, {len(ddg_hits)} from ddgs, {len(SEED_URLS)} seed pages")

    docs, seed_docs, known_urls, seen_pages = [], [], set(), set()

    source_results = {u: {"url": u, "found": 0} for u in extra}

    def add_doc(h: dict, max_chars: int, target: list) -> None:
        page = fetch_page(h["url"], max_chars)
        if page is None:
            if h["url"] in source_results:
                source_results[h["url"]]["error"] = "page could not be fetched"
            return
        final = clean_url(page["final"])  # resolves Gemini's grounding redirect links
        if not final or url_key(final) in seen_pages:
            return
        seen_pages.add(url_key(final))
        known_urls.add(url_key(final))
        known_urls.update(url_key(u) for u in page["all_links"])
        target.append({**h, "url": final, "text": page["text"], "ticket_links": page["ticket_links"],
                       "site_links": page["site_links"], "orig": h["url"]})

    for u in SEED_URLS:
        add_doc({"url": u, "title": "UK Nepali events listing", "snippet": "", "query": "seed"}, SEED_CHARS, seed_docs)
    for u in extra:
        add_doc({"url": u, "title": "Admin-added source", "snippet": "", "query": "admin"}, SEED_CHARS, seed_docs)
    for h in hits:
        if len(docs) >= MAX_PAGES or time_left() < 12 * 60:
            break
        add_doc(h, PAGE_CHARS, docs)
        time.sleep(0.5)
    print(f"fetched {len(seed_docs)} seed pages and {len(docs)} search pages")

    raw_events: list[dict] = []
    known_urls.update(ig_text)
    ig_docs = [{**h, "text": f"{h['title']}. {h['snippet']}", "ticket_links": [], "site_links": []} for h in ig_hits]
    for d in seed_docs:  # listing pages and admin sources come first: one Gemini call each
        got = extract(client, models, [d], today)
        print(f"gemini seed {d['url']}: {len(got)} candidate events")
        if d.get("orig") in source_results:
            source_results[d["orig"]]["found"] = len(got)
        raw_events.extend(got)
        time.sleep(7)
    for i in range(0, len(ig_docs), 12):  # snippets are short: 12 posts per Gemini call
        if time_left() < 5 * 60:
            break
        got = extract(client, models, ig_docs[i:i + 12], today)
        print(f"gemini instagram batch {i // 12 + 1}: {len(got)} candidate events")
        raw_events.extend(got)
        time.sleep(7)
    for i in range(0, len(docs), DOCS_PER_GEMINI_CALL):
        batch = docs[i:i + DOCS_PER_GEMINI_CALL]
        if time_left() < 60:
            print("time budget reached; posting what was found so far")
            break
        got = extract(client, models, batch, today)
        print(f"gemini batch {i // DOCS_PER_GEMINI_CALL + 1}: {len(got)} candidate events")
        raw_events.extend(got)
        time.sleep(7)  # stay under free-tier requests-per-minute

    events, seen, dropped = [], set(), []
    until = today + timedelta(days=365)
    for raw in raw_events:
        try:
            ev = Event.model_validate(raw)
        except ValidationError as exc:
            dropped.append(f"invalid: {raw.get('title')!r}: {exc.errors()[0]['msg']}")
            continue
        ticket = clean_url(ev.ticket_url)
        if not ticket:
            dropped.append(f"blocked/invalid url: {ev.title!r} {ev.ticket_url}")
            continue
        if url_key(ticket) not in known_urls:  # anti-hallucination: link must have been seen
            dropped.append(f"unseen url: {ev.title!r} {ticket}")
            continue
        ig_src = ig_text.get(url_key(ticket)) or ig_text.get(url_key(clean_url(ev.source_url) or ""))
        if ig_src is not None and not date_mentioned(ev.start_date, ig_src):  # Instagram snippets are short: no guessing
            dropped.append(f"date not in Instagram post text: {ev.title!r} {ev.start_date}")
            continue
        if not (today <= ev.start_date <= until):
            dropped.append(f"out of range date: {ev.title!r} {ev.start_date}")
            continue
        key = (ev.title.lower().strip(), ev.city.lower().strip())
        if key in seen:
            continue
        seen.add(key)
        item = ev.model_dump(mode="json")
        item["ticket_url"] = ticket
        item["source_url"] = clean_url(ev.source_url)
        events.append(item)

    print(f"{len(raw_events)} candidates -> {len(events)} events after validation/dedupe ({len(dropped)} dropped)")
    for d in dropped[:25]:
        print("  drop:", d)

    run_url = None
    if os.getenv("GITHUB_RUN_ID"):
        run_url = f"{os.getenv('GITHUB_SERVER_URL')}/{os.getenv('GITHUB_REPOSITORY')}/actions/runs/{os.getenv('GITHUB_RUN_ID')}"
    payload = {
        "events": events,
        "run": {
            "github_run_url": run_url,
            "model": models[0],
            "queries": len(QUERY_TEMPLATES),
            "pages_sent_to_gemini": len(docs) + len(seed_docs),
            "grounded_sources": len(grounded),
            "ddgs_hits": len(ddg_hits),
            "instagram_posts": len(ig_hits),
            "candidates": len(raw_events),
            "dropped_by_scraper": len(dropped),
            "dropped_samples": dropped[:10],
            "source_results": list(source_results.values()),
        },
    }
    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    req = urllib.request.Request(
        f"{site}/index.php?action=api_sync_events",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "X-Sync-Token": token, "User-Agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            print(resp.status, resp.read().decode()[:4000])
    except urllib.error.HTTPError as exc:
        print(f"sync endpoint returned {exc.code}: {exc.read().decode()[:2000]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
