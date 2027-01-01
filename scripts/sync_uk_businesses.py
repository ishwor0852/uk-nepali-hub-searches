#!/usr/bin/env python3
"""Daily UK Nepali business directory sync.

Finds Nepali / Nepalese restaurants, groceries, mortgage advisers, solicitors, driving instructors and
similar businesses in the UK town hubs, extracts them with Gemini, verifies every detail against the
fetched page, and POSTs them to the site as *pending* listings for an admin to check:

    POST {SITE_URL}/index.php?action=api_sync_businesses   (header X-Sync-Token)

Anti-hallucination rules (a detail that fails is dropped, not guessed):
- phone: its digits must appear in the page text;
- postcode: must appear in the page text;
- website: must be a link (or the page) we actually fetched, and not a directory/social/delivery site;
- room rentals (kotha) are never scraped: those come only from signed-in members.

Uses the same env vars as sync_uk_events.py (SITE_URL, SYNC_API_TOKEN, GEMINI_API_KEY, GEMINI_MODEL).

Usage:
    python scripts/sync_uk_businesses.py            # search, extract, post
    python scripts/sync_uk_businesses.py --dry-run  # print the JSON instead of posting
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date
from typing import Optional

from ddgs import DDGS
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, ValidationError, field_validator

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sync_uk_events import (UA, admin_sources, clean_url, fetch_page, generate, host_of, pick_models,  # noqa: E402
                            time_left, url_key)

CATEGORIES = ["Restaurant / Takeaway", "Mortgage & Finance", "Solicitor / Immigration", "Driving Instructor",
              "Grocery / Butcher", "Other"]
TOWNS = ["Aldershot", "London", "Reading", "Camberley", "Farnborough", "Ashford", "Folkestone", "Swindon", "Edinburgh"]
# (query, towns it is run for: None = once, UK-wide)
QUERIES = [
    ("Nepalese restaurant {town}", TOWNS),
    ("Nepali grocery shop {town}", TOWNS),
    ("Nepali speaking driving instructor {town}", TOWNS),
    ("Nepali speaking mortgage adviser {town}", ["Aldershot", "London", "Reading", "Farnborough", "Ashford", "Swindon"]),
    ("Nepali speaking solicitor immigration {town}", ["Aldershot", "London", "Reading", "Ashford", "Folkestone"]),
    ("Nepali speaking accountant UK", None),
    ("Gurkha community mortgage broker UK", None),
    ("Nepalese momo takeaway UK", None),
]
# Never accepted as a business's own website.
NOT_OWN_SITE = ("belayat.uk", "yell.com", "tripadvisor.", "just-eat.", "justeat.", "deliveroo.", "ubereats.",
                "facebook.com", "instagram.com", "tiktok.com", "x.com", "twitter.com", "linkedin.com", "youtube.com",
                "google.", "goo.gl", "yelp.", "thomsonlocal.", "cylex", "freeindex.", "scoot.co.uk", "opentable.",
                "restaurantguru.", "foodhub.", "wikipedia.org", "companieshouse", "find-and-update.company-information",
                "nepaluk.com", "192.com", "checkatrade.", "trustpilot.", "bing.com", "duckduckgo.com", "amazon.",
                "gov.uk", "sra.org.uk", "fca.org.uk", "rightmove.", "zoopla.", "gumtree.", "spareroom.",
                "solicitors.guru", "findglocal.", "reviewbritain.", "toplocalplaces.", "lawyerlocator.",
                "solicitors.com", "reviewsolicitors.", "hotfrog.", "brownbook.", "192.", "endole.", "opencorporates.",
                "bizdb.", "uk.trustpilot.", "menulist.", "sluurpy.", "wanderlog.", "happycow.", "squaremeal.")
MAX_RESULTS_PER_QUERY = 8
MAX_PAGES = 60
DOCS_PER_GEMINI_CALL = 6
PAGE_CHARS = 5000
POSTCODE_RE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$")


class RawBusiness(BaseModel):
    name: str
    category: str
    city: str
    address: Optional[str] = None
    postcode: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    tagline: Optional[str] = None
    description: Optional[str] = None
    source_url: str


class RawBusinessList(BaseModel):
    businesses: list[RawBusiness]


class Suggestion(BaseModel):
    name: str
    town: str
    website: str


class SuggestionList(BaseModel):
    suggestions: list[Suggestion]


class Business(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    category: str
    city: str = Field(min_length=2, max_length=80)
    address: Optional[str] = Field(default=None, max_length=200)
    postcode: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    tagline: Optional[str] = Field(default=None, max_length=70)
    description: Optional[str] = Field(default=None, max_length=1000)
    source_url: str

    @field_validator("category")
    @classmethod
    def known_category(cls, v: str) -> str:
        for c in CATEGORIES:
            if v.strip().lower() == c.lower():
                return c
        return "Other"

    @field_validator("city")
    @classmethod
    def real_town(cls, v: str) -> str:
        v = v.strip()
        if v.lower() in {"uk", "united kingdom", "england", "britain", "online", "various", "nationwide", "tbc", "unknown"}:
            raise ValueError("no real UK town")
        return v.title() if v.islower() else v

    @field_validator("postcode")
    @classmethod
    def uk_postcode(cls, v: Optional[str]) -> Optional[str]:
        if not v:
            return None
        v = re.sub(r"\s+", " ", v.strip().upper())
        return v if POSTCODE_RE.match(v) else None

    @field_validator("tagline", "description", "address", mode="before")
    @classmethod
    def strip_text(cls, v):
        return (str(v).strip() or None) if v is not None else None


def digits(s: str) -> str:
    d = re.sub(r"\D", "", s or "")
    return "0" + d[2:] if d.startswith("44") else d  # +44 1234 ... == 01234 ...


def own_site(url: str | None) -> str | None:
    u = clean_url(url)
    if not u:
        return None
    h = host_of(u)
    return None if any(b in h for b in NOT_OWN_SITE) else u


def host_matches_name(url: str, name: str) -> bool:
    """True when the site's domain contains a distinctive word of the business name (e.g. gurkhapalace.co.uk)."""
    h = re.sub(r"[^a-z0-9]", "", host_of(url).split(".")[0])
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower())
             if len(w) >= 4 and w not in {"restaurant", "nepalese", "nepali", "limited", "takeaway", "kitchen", "solicitors", "the"}]
    return any(w in h for w in words)


def search() -> list[dict]:
    queries = []
    for tpl, towns in QUERIES:
        queries += [tpl.format(town=t) for t in towns] if towns else [tpl]
    results, empty_in_a_row = [], 0
    with DDGS() as ddgs:
        for q in queries:
            if time_left() < 11 * 60:
                print("  search time budget reached", file=sys.stderr)
                break
            if empty_in_a_row >= 8:  # search engines are blocking this server: save the time for the fallback
                print("  web search looks blocked on this server; moving on to suggestions", file=sys.stderr)
                break
            try:
                hits = ddgs.text(q, region="uk-en", safesearch="moderate", max_results=MAX_RESULTS_PER_QUERY) or []
            except Exception as exc:
                print(f"  search failed for {q!r}: {exc}", file=sys.stderr)
                hits = []
            empty_in_a_row = 0 if hits else empty_in_a_row + 1
            for h in hits:
                url = clean_url(h.get("href"))
                if url:
                    results.append({"url": url, "title": h.get("title", ""), "snippet": h.get("body", ""), "query": q})
            time.sleep(1.5)
    uniq = {}
    for r in results:
        uniq.setdefault(url_key(r["url"]), r)
    print(f"search: {len(queries)} queries, {len(results)} hits, {len(uniq)} unique URLs")
    return list(uniq.values())


SUGGEST_PROMPT = """List real, currently trading {what} in the United Kingdom, especially in or near: {towns}.
Only include businesses you are confident exist, with their OFFICIAL website (their own domain, not Facebook,
Yell, TripAdvisor, Just Eat, Deliveroo or any directory). Skip any business whose website you do not know.
Return up to {n} as {{"suggestions": [{{"name": ..., "town": ..., "website": ...}}]}}."""

SUGGEST_TOPICS = [
    "Nepalese / Nepali / Himalayan restaurants and momo takeaways",
    "Nepali grocery shops and Nepali/Asian butchers run by Nepalese owners",
    "mortgage advisers and financial advisers with Nepali-speaking staff serving the Nepali/Gurkha community",
    "solicitors and immigration advisers with Nepali-speaking staff serving the Nepali/Gurkha community",
    "driving instructors and driving schools offering lessons in Nepali",
    "Nepali-run accountants, travel agents and money transfer services",
]


def suggest(client: genai.Client, models: list[str]) -> list[dict]:
    """Fallback when web search is blocked: Gemini names candidate businesses + websites.
    Nothing is trusted from this step; each website is fetched and every detail is verified on the page."""
    hits = []
    for topic in SUGGEST_TOPICS:
        if time_left() < 11 * 60:  # one slow question can take 5 minutes: keep time to read the pages
            break
        resp = generate(client, models, SUGGEST_PROMPT.format(what=topic, towns=", ".join(TOWNS), n=20),
                        types.GenerateContentConfig(response_mime_type="application/json",
                                                    response_schema=SuggestionList, temperature=0.2))
        try:
            items = json.loads(resp.text or "{}").get("suggestions", []) if resp else []
        except json.JSONDecodeError:
            items = []
        n = 0
        for it in items:
            url = own_site(it.get("website"))
            if url and it.get("name"):
                hits.append({"url": url, "title": it["name"], "snippet": f"Nepali business suggestion: {topic}",
                             "query": "gemini-suggest"})
                n += 1
        print(f"  suggestions: {n} websites for {topic[:50]!r}")
        time.sleep(7)
    return hits


def rank(r: dict) -> int:
    text = (r["title"] + " " + r["snippet"]).lower()
    score = 3 if re.search(r"nepal|nepali|nepalese|gurkha|himalaya|everest|momo|kathmandu", text) else 0
    score += 2 if own_site(r["url"]) else 0  # a business's own site beats a listing page
    score += 1 if re.search(r"\b0\d{3,4}\s?\d{3}\s?\d{3,4}\b|\b[A-Z]{1,2}\d[A-Z\d]? \d[A-Z]{2}\b", r["snippet"]) else 0
    return score


PROMPT = """You extract UK businesses that serve the Nepali / Nepalese / Gurkha community from web documents.
Return ONLY real businesses that:
- are Nepali/Nepalese/Gurkha-run, OR clearly advertise Nepali-speaking staff or a Nepali/Gurkha customer focus
  (e.g. a Nepalese restaurant, a Nepali grocery, a Nepali-speaking mortgage adviser, solicitor or driving instructor);
- have a physical presence in a named UK town or city.
Never return: private individuals, room/flat rentals, community associations, temples, events, news articles,
or businesses that are not tied to the Nepali community.
Rules:
- Copy every detail EXACTLY as written in the document. If a detail is not in the document, leave it null.
  Never guess phone numbers, postcodes, addresses or websites.
- website = the business's own website, copied from the document URL or its "Links" list. Never a directory,
  delivery app, review site or social network. Null if not present.
- city = the UK town of the business premises. category = one of: {categories}.
- tagline = optional short factual highlight from the document, max 60 characters
  (e.g. "Nepali-speaking advisers", "Authentic momo & thali", "Halal goat meat"). Null if nothing factual.
- description = 1-2 short factual sentences from the document, no marketing hype.
- source_url = the DOC url the business came from.
Return {{"businesses": []}} if nothing qualifies.

Documents:
{docs}
"""


def extract(client: genai.Client, models: list[str], docs: list[dict]) -> list[dict]:
    blob = "\n\n".join(
        f"=== DOC {i + 1}\nURL: {d['url']}\nSEARCH TITLE: {d['title']}\nSNIPPET: {d['snippet']}\n"
        f"Links: {', '.join(d['links'][:40]) or 'none'}\nPAGE TEXT: {d['text'] or '(not fetched)'}"
        for i, d in enumerate(docs)
    )
    resp = generate(client, models, PROMPT.format(categories=", ".join(CATEGORIES), docs=blob),
                    types.GenerateContentConfig(response_mime_type="application/json",
                                                response_schema=RawBusinessList, temperature=0.1))
    if resp is None:
        return []
    try:
        data = json.loads(resp.text or '{"businesses": []}')
    except json.JSONDecodeError as exc:
        print(f"  gemini returned invalid JSON: {exc}", file=sys.stderr)
        return []
    return data.get("businesses", []) if isinstance(data, dict) else []


def verify(raw: dict, by_url: dict[str, dict], known_urls: set[str]) -> tuple[dict | None, str]:
    """Keeps only details that appear in the source document. Returns (business, reason-if-dropped)."""
    try:
        b = Business.model_validate(raw)
    except ValidationError as exc:
        return None, f"invalid: {raw.get('name')!r}: {exc.errors()[0]['msg']}"
    src = clean_url(b.source_url)
    doc = by_url.get(url_key(src)) if src else None
    if not doc:
        return None, f"unknown source: {b.name!r} {b.source_url}"
    text = doc["full_text"]
    if b.name.lower()[:12] not in text.lower():
        return None, f"name not in source: {b.name!r}"
    item = b.model_dump()
    if b.phone and (len(digits(b.phone)) < 10 or digits(b.phone) not in digits(text)):
        item["phone"] = None
    elif item["phone"]:
        item["phone"] = re.sub(r"^\+0", "0", item["phone"].strip())
    if b.postcode and b.postcode.replace(" ", "") not in text.upper().replace(" ", ""):
        item["postcode"] = None
    site = own_site(b.website)
    item["website"] = site if site and url_key(site) in known_urls else None
    if not item["website"] and own_site(doc["url"]) and host_matches_name(doc["url"], b.name):
        item["website"] = clean_url("https://" + host_of(doc["url"]))  # the page we read is the business's own site
    if not (item["phone"] or item["website"] or item["address"]):
        return None, f"no verifiable contact details: {b.name!r}"
    item["source_url"] = src
    return item, ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print payload instead of posting")
    args = ap.parse_args()
    site = (os.getenv("SITE_URL") or "").rstrip("/")
    token = os.getenv("SYNC_API_TOKEN") or ""
    gemini_key = os.getenv("GEMINI_API_KEY") or ""
    if not gemini_key:
        print("GEMINI_API_KEY is required", file=sys.stderr)
        return 2
    if not args.dry_run and (not site or len(token) < 24):
        print("SITE_URL and SYNC_API_TOKEN (24+ chars) are required unless --dry-run", file=sys.stderr)
        return 2

    client = genai.Client(api_key=gemini_key)
    models = pick_models(client, os.getenv("GEMINI_MODEL") or None)
    print(f"Gemini models (in order of preference): {models}")

    extra = admin_sources(site, token, "businesses")[:30]
    source_results = {u: {"url": u, "found": 0} for u in extra}
    docs, known_urls, by_url = [], set(), {}
    raw: list[dict] = []

    def read_pages(hits: list[dict], keep_seconds: int) -> None:
        """Fetches pages into docs, stopping while keep_seconds are still left for Gemini to read them."""
        for h in hits:
            if len(docs) >= MAX_PAGES or time_left() < keep_seconds:
                break
            page = fetch_page(h["url"], 200_000)
            if page is None or not page["text"]:
                if h["url"] in source_results:
                    source_results[h["url"]]["error"] = "page could not be fetched"
                continue
            if h["query"] == "gemini-suggest" and not re.search(r"nepal|gurkha|himalaya|momo|everest|kathmandu", page["text"], re.I):
                print(f"  skip {h['url'][:80]}: page does not mention Nepal", file=sys.stderr)
                continue
            final = clean_url(page["final"])
            if not final or url_key(final) in by_url:
                continue
            known_urls.add(url_key(final))
            known_urls.update(url_key(u) for u in page["all_links"])
            d = {**h, "url": final, "orig": h["url"], "full_text": page["text"],
                 "text": page["text"][:20000 if h["query"] == "admin" else PAGE_CHARS],
                 "links": [u for u in page["all_links"] if own_site(u) and host_of(u) != host_of(final)]}
            docs.append(d)
            by_url[url_key(final)] = d
            time.sleep(0.5)

    def ask_gemini(batch_docs: list[dict], label: str) -> None:
        for i in range(0, len(batch_docs), DOCS_PER_GEMINI_CALL):
            if time_left() < 60:
                print("time budget reached; posting what was found so far")
                break
            got = extract(client, models, batch_docs[i:i + DOCS_PER_GEMINI_CALL])
            print(f"gemini {label} {i // DOCS_PER_GEMINI_CALL + 1}: {len(got)} candidate businesses")
            raw.extend(got)
            time.sleep(7)

    # 1. Pages the admin added: always read first, so a slow search can never crowd them out.
    read_pages([{"url": u, "title": "Admin-added source", "snippet": "", "query": "admin"} for u in extra],
               10 * 60)
    n_admin = len(docs)
    print(f"fetched {n_admin} admin source pages")
    ask_gemini(docs[:n_admin], "admin batch")

    # 2. Web search, or Gemini's suggestions when the search is blocked.
    found = search()
    suggested = suggest(client, models) if len(found) < 40 else []
    hits = sorted((h for h in found + suggested if rank(h) >= 3), key=rank, reverse=True)
    print(f"candidates: {len(found)} from web search, {len(suggested)} suggested websites")
    read_pages(hits, 5 * 60)
    print(f"fetched {len(docs) - n_admin} more pages")
    ask_gemini(docs[n_admin:], "batch")

    out, seen, dropped = [], set(), []
    for r in raw:
        item, why = verify(r, by_url, known_urls)
        if not item:
            dropped.append(why)
            continue
        key = (item["name"].lower().strip(), item["city"].lower().strip())
        if key not in seen:
            seen.add(key)
            out.append(item)
            orig = by_url.get(url_key(item["source_url"]), {}).get("orig")
            if orig in source_results:
                source_results[orig]["found"] += 1
    print(f"{len(raw)} candidates -> {len(out)} businesses after verification/dedupe ({len(dropped)} dropped)")
    for d in dropped[:25]:
        print("  drop:", d)

    run_url = None
    if os.getenv("GITHUB_RUN_ID"):
        run_url = f"{os.getenv('GITHUB_SERVER_URL')}/{os.getenv('GITHUB_REPOSITORY')}/actions/runs/{os.getenv('GITHUB_RUN_ID')}"
    payload = {"businesses": out, "run": {"github_run_url": run_url, "model": models[0], "pages_sent_to_gemini": len(docs),
                                          "candidates": len(raw), "dropped_by_scraper": len(dropped),
                                          "dropped_samples": dropped[:10], "web_hits": len(found), "suggested": len(suggested),
        "source_results": list(source_results.values())}}
    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    req = urllib.request.Request(f"{site}/index.php?action=api_sync_businesses", data=json.dumps(payload).encode(),
                                 method="POST", headers={"Content-Type": "application/json", "X-Sync-Token": token,
                                                         "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            print(resp.status, resp.read().decode()[:4000])
    except urllib.error.HTTPError as exc:
        print(f"sync endpoint returned {exc.code}: {exc.read().decode()[:2000]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
