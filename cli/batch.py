"""Batch CLI: the weekly event-digest run (`python run.py`).

Scrapes the hardcoded SITE_URLS list through the
fetch/reduce/extract/score pipeline concurrently, dedupes each site's events
against an internal append-only master workbook (MASTER_PATH) so only events
not seen in a prior run survive, writes a standalone weekly digest .xlsx of
just those new events (DIGEST_DIR), records the new events into the master,
and emails the digest to the client with a per-site status line for each URL.

Every run is classified healthy or unhealthy before any of that is emailed
(see utility.run_health): a run with a failed site, a pipeline exception, or
failure text in its composed email body never reaches the client at all - the
owner gets a diagnostic alert instead, and the master is left untouched so
events that were never reported don't get recorded as already-seen.

This is a manual, once-a-week run. The master workbook is internal state (a
seen-events store) and is never sent to or edited by the client; the client
only ever receives the dated weekly digest file.
"""

import datetime
import os
import re
import sys
import time
import traceback
from concurrent.futures import as_completed
from concurrent.futures import ThreadPoolExecutor

import dateparser
from anthropic import Anthropic

from scrape.enrich import enrich_descriptions
from scrape.extract import EXTRACTION_FIELDS
from scrape.extract import extract_events
from scrape.fetch import fetch_page_markdown
from scrape.fetch import MAX_SCRAPES_PER_RUN
from scrape.fetch import scrapes_used
from scrape.reduce import collapse_repeated_blocks
from scrape.score import score_event
from utility.email_digest import OWNER_ALERT_EMAIL
from utility.email_digest import render_client_body
from utility.email_digest import send_health_alert
from utility.email_digest import send_weekly_digest
from utility.io_excel import append_rows
from utility.io_excel import read_seen_events
from utility.io_excel import SeenEvents
from utility.io_excel import write_weekly_digest
from utility.run_health import classify_run
from utility.run_health import report_for_crash
from utility.run_health import RunHealthReport
from utility.token_usage import check_and_record_usage
from utility.token_usage import tracker as token_usage_tracker

# Internal append-only seen-events store: every new event this run finds is
# recorded here, and each run dedupes against it so the client only ever gets
# events they haven't seen before. Never sent to or edited by the client.
MASTER_PATH = "events_master.xlsx"

# Where each run's dated digest (only the week's NEW events) is written. Kept
# on disk so a run whose email failed to send can be re-sent manually from the
# saved file - one file per run, named by date.
DIGEST_DIR = "weekly_digests"

# Log of every run's token usage (see utility.token_usage), so a run that
# uses much more than the last one of the same mode gets flagged instead of
# silently costing more than expected.
TOKEN_USAGE_HISTORY_PATH = "token_usage_history.json"

# THE production site list scraped every weekly run. Edit it directly when
# the client replies asking for sites to be added or removed. (Commented-out
# entries are intentionally toggled off by hand - leave them as-is.)
SITE_URLS = [
    "https://ai.gatech.edu/events",
    "https://members.tagonline.org/calendar/Search?term=&DateFilter=0&from=&to=&CategoryValues=&mode=2",
    "https://www.georgiamanufacturingalliance.com/events/",
    "https://www.aimanufacturingconference.com/",
    "https://www.meetup.com/find/?source=EVENTS&categoryId=546&location=us--georgia",
    "https://luma.com/genai-collective",
    "https://www.eventbrite.com/d/united-states--georgia/science-and-tech--events--this-month/?page=1",
    "https://www.eventbrite.com/o/86600387793",
    "https://atlanta.aitinkerers.org/",
    "https://www.meetup.com/atlbitlab/events/",
    "https://ai.georgia.gov/events",
    "https://technorthatlanta.org/events/list/",
    "https://aievents.now/atlanta",
    "https://www.atlantaaievents.com/events",
    "https://www.aicamp.ai/event/eventsquery?city=US-Atlanta",
    "https://atlantaaiweek.com/calendar",
    "https://joineta.org/discover/artificial-intelligence-in-georgia",
    "https://www.meetup.com/atl-ai/events/",
    "https://www.meetup.com/atlanta-deep-learning/events/",
    "https://www.meetup.com/atlanta-artificial-intelligence-meetup/events/",
    "https://www.meetup.com/atlanta-ai-builders/events/",
    # No events at all, past or upcoming, as of 2026-12-09 - enable if it becomes active.
    # "https://www.meetup.com/north-atlanta-ai-meetup-group/events/",
]

# Each site gets its own fetch (a Firecrawl scrape call, see scrape.fetch)
# and its own LLM calls, run concurrently. Firecrawl scrape concurrency is
# capped independently by scrape.fetch.MAX_CONCURRENT_SCRAPES to match the
# account's plan limit, so this can be raised without risking 429s from
# Firecrawl - it mainly bounds how many sites' extract/score LLM calls run
# at once.
MAX_WORKERS = 4

# Within a single site, events are scored concurrently too (one Haiku call
# per event). This is independent of MAX_WORKERS above.
MAX_SCORING_WORKERS = 8

# A Cloudflare-style "challenge" interstitial (e.g. "Just a moment... Please
# wait while we verify you are human") is what fetch_page_markdown can still
# occasionally return instead of real content on a site with especially
# strict bot protection, even with Firecrawl's own stealth/proxy handling.
# process_site checks for these markers right after reduce and short-circuits
# before extract_events - otherwise that garbage still gets sent through a
# full Sonnet extraction call that can't possibly produce events. The length
# guard exists so a legitimate long page that merely quotes one of these
# phrases somewhere in its own content is never misclassified: a real
# challenge page's markdown is only ever a few short lines, so anything past
# that length is assumed to be genuine content.
_BOT_CHALLENGE_MAX_CHARS = 600
_BOT_CHALLENGE_MARKERS = (
    "just a moment",
    "verifying you are human",
    "checking your browser",
    "enable javascript and cookies",
    "attention required",
)


_DATE_PARSER_SETTINGS = {"PREFER_DATES_FROM": "future"}

# Events whose location clearly names a US state other than this one are
# auto-rejected before scoring (see _extract_us_state / _split_by_state), so
# they never trigger a scoring AI call.
TARGET_STATE = "GA"

_STATE_ABBREVIATIONS = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
_STATE_NAME_TO_ABBR = {name.lower(): abbr for abbr, name in _STATE_ABBREVIATIONS.items()}

# Trailing location segments that carry no state info and should be skipped
# when scanning from the right (e.g. "Atlanta, GA, USA").
_NOISE_LOCATION_SEGMENTS = {"usa", "us", "u.s.", "u.s.a.", "united states"}

# Matches a standalone state abbreviation (uppercase only, to avoid matching
# common lowercase words like "in" or "or") within a segment, e.g. the "GA"
# in "GA (contact venue@example.com)".
_STATE_ABBR_PATTERN = re.compile(r"\b(" + "|".join(_STATE_ABBREVIATIONS) + r")\b")
# Matches a full state name within a segment, longest names first so "West
# Virginia" isn't cut short by a "Virginia" match starting at the same spot.
_STATE_NAME_PATTERN = re.compile(
    r"\b("
    + "|".join(re.escape(name) for name in sorted(_STATE_ABBREVIATIONS.values(), key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)


def _extract_us_state(location: str) -> str | None:
    """Returns the 2-letter US state code named in a location string, if any.

    Expects the common "<city>, <STATE>" convention: it splits on commas and
    looks at the last non-empty, non-country segment. If the location has no
    comma at all, that lone segment must exactly equal a state name/
    abbreviation (a bare "Georgia" counts, but "Georgia Institute of
    Technology" or "Texas Roadhouse" don't - free text incidentally
    containing a state's name isn't a reliable signal on its own). If the
    location does have commas, that final segment only needs to *contain* a
    state abbreviation/name (so trailing text like
    "GA (contact venue@example.com)" still matches), since a dedicated
    trailing segment is a much stronger signal that it's meant to carry
    state/region info.

    Returns None (rather than guessing) for locations with no confidently
    identifiable US state (e.g. "Virtual", "Zoom", a foreign city/country)
    so those events fall through to normal AI scoring instead of being
    silently discarded.
    """
    if not location:
        return None
    raw_segments = location.split(",")
    has_multiple_segments = len(raw_segments) > 1
    for part in reversed([segment.strip() for segment in raw_segments]):
        cleaned = re.sub(r"\d", "", part).strip()
        if not cleaned or cleaned.lower() in _NOISE_LOCATION_SEGMENTS:
            continue
        if not has_multiple_segments:
            if cleaned.upper() in _STATE_ABBREVIATIONS:
                return cleaned.upper()
            return _STATE_NAME_TO_ABBR.get(cleaned.lower())
        abbr_match = _STATE_ABBR_PATTERN.search(cleaned)
        if abbr_match:
            return abbr_match.group(1)
        name_match = _STATE_NAME_PATTERN.search(cleaned)
        if name_match:
            return _STATE_NAME_TO_ABBR[name_match.group(1).lower()]
        return None
    return None


# Country names that appear as the trailing location segment (e.g. "Mumbai,
# India") are auto-rejected the same way as a non-Georgia US state, since a
# clearly-international event costs a scoring AI call for nothing. Not
# exhaustive of all ~195 countries, just the ones worth covering. "Georgia"
# is deliberately excluded - it collides with the US state of the same name
# (see _extract_us_state), so an event genuinely in the country of Georgia
# just falls through to normal AI scoring instead of being misclassified.
_FOREIGN_COUNTRIES = {
    "afghanistan", "albania", "algeria", "argentina", "armenia", "australia",
    "austria", "azerbaijan", "bahrain", "bangladesh", "belarus", "belgium",
    "bolivia", "bosnia and herzegovina", "brazil", "bulgaria", "cambodia",
    "cameroon", "canada", "chile", "china", "colombia", "costa rica",
    "croatia", "cuba", "cyprus", "czechia", "czech republic", "denmark",
    "dominican republic", "ecuador", "egypt", "estonia", "ethiopia",
    "finland", "france", "germany", "ghana", "greece", "guatemala",
    "honduras", "hong kong", "hungary", "iceland", "india", "indonesia",
    "iran", "iraq", "ireland", "israel", "italy", "jamaica", "japan",
    "jordan", "kazakhstan", "kenya", "kuwait", "laos", "latvia", "lebanon",
    "lithuania", "luxembourg", "malaysia", "malta", "mexico", "moldova",
    "monaco", "mongolia", "morocco", "myanmar", "nepal", "netherlands",
    "new zealand", "nicaragua", "nigeria", "north macedonia", "norway",
    "oman", "pakistan", "panama", "paraguay", "peru", "philippines",
    "poland", "portugal", "qatar", "romania", "russia", "rwanda",
    "saudi arabia", "senegal", "serbia", "singapore", "slovakia",
    "slovenia", "south africa", "south korea", "spain", "sri lanka",
    "sweden", "switzerland", "taiwan", "tanzania", "thailand", "tunisia",
    "turkey", "uganda", "ukraine", "united arab emirates", "united kingdom",
    "uruguay", "uzbekistan", "venezuela", "vietnam", "zambia", "zimbabwe",
}
# Longest names first so e.g. "Czech Republic" isn't cut short by a
# "Czechia" match starting at the same spot (not actually a substring
# collision here, but kept consistent with _STATE_NAME_PATTERN's approach).
_FOREIGN_COUNTRY_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(name) for name in sorted(_FOREIGN_COUNTRIES, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


def _extract_foreign_country(location: str) -> str | None:
    """Returns the non-US country named in a location string, if any.

    Mirrors _extract_us_state's approach: the trailing comma-separated
    segment (or the whole string, if there's no comma) is checked against
    _FOREIGN_COUNTRIES. A bare, comma-less location must match exactly (so
    a venue/org name that happens to contain a country's name isn't
    misread - same reasoning as "Texas Roadhouse" not matching a state);
    a trailing segment after a comma only needs to *contain* a country
    name, so trailing text like "India (venue TBD)" still matches.

    Returns None (rather than guessing) for anything not confidently a
    named non-US country (e.g. "Virtual", a bare city, an ambiguous name)
    so those events fall through to normal AI scoring instead of being
    silently discarded.
    """
    if not location:
        return None
    raw_segments = location.split(",")
    has_multiple_segments = len(raw_segments) > 1
    for part in reversed([segment.strip() for segment in raw_segments]):
        cleaned = re.sub(r"\d", "", part).strip()
        if not cleaned or cleaned.lower() in _NOISE_LOCATION_SEGMENTS:
            continue
        if not has_multiple_segments:
            return cleaned if cleaned.lower() in _FOREIGN_COUNTRIES else None
        match = _FOREIGN_COUNTRY_PATTERN.search(cleaned)
        return match.group(1) if match else None
    return None


def _split_by_state(events: list[dict]) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Splits events into (needs_scoring, auto_rejected) by location.

    An event is auto-rejected, skipping the scoring AI call entirely, when
    its location confidently names either a US state other than
    TARGET_STATE (see _extract_us_state) or a non-US country (see
    _extract_foreign_country) - either way it can't be Georgia. Events with
    no location, an unparseable one, or one we can't confidently place
    (e.g. "Virtual", "Zoom", a bare city name) are left in needs_scoring so
    they still go through normal AI scoring rather than being silently
    discarded on a guess.

    Returns:
        (needs_scoring, auto_rejected), where auto_rejected holds
        (event, reason) pairs - `reason` is a ready-to-use sentence
        explaining why that event was rejected without scoring.
    """
    needs_scoring = []
    auto_rejected = []
    for event in events:
        location = event.get("location", "")
        state = _extract_us_state(location)
        if state and state != TARGET_STATE:
            reason = (
                f"Location is in {_STATE_ABBREVIATIONS[state]} ({state}), not "
                f"{_STATE_ABBREVIATIONS[TARGET_STATE]}; auto-rejected without scoring."
            )
            auto_rejected.append((event, reason))
            continue
        country = _extract_foreign_country(location)
        if country:
            reason = (
                f"Location is in {country}, not "
                f"{_STATE_ABBREVIATIONS[TARGET_STATE]}, USA; auto-rejected without scoring."
            )
            auto_rejected.append((event, reason))
            continue
        needs_scoring.append(event)
    return needs_scoring, auto_rejected


def _parse_event_date(date_str: str) -> datetime.datetime | None:
    """Parses a free-text event date string, preferring future occurrences.

    Uses PREFER_DATES_FROM="future" so a yearless date like "January 10"
    scraped in June resolves to next January rather than the one already
    passed. Returns None (rather than raising) for blank/unparseable input,
    so callers can decide how to handle that case themselves.
    """
    date_str = (date_str or "").strip()
    if not date_str:
        return None
    return dateparser.parse(date_str, settings=_DATE_PARSER_SETTINGS)


def _filter_past_events(events: list[dict]) -> list[dict]:
    """Drops events dated before today; keeps events with unparseable dates.

    Events whose date can't be parsed at all are kept (rather than dropped)
    so an unusual format doesn't silently lose a real event, but a warning
    is logged so bad formats are visible instead of silent.

    A successfully parsed event's "date" is replaced with a real
    datetime.datetime (not a formatted string), so it's written to the
    spreadsheet as an actual date value that Excel can sort/filter on
    correctly - see utility.io_excel.append_rows. It's specifically a
    datetime rather than a plain date because openpyxl always reads date
    cells back as datetime.datetime, and dedupe (_event_key) needs a run's
    freshly computed value to compare equal to that same event re-read from
    a previous run's output.
    """
    today = datetime.date.today()
    filtered = []
    for event in events:
        date_str = event.get("date", "").strip()
        if not date_str:
            filtered.append(event)
            continue
        parsed = _parse_event_date(date_str)
        if parsed is None:
            print(f"  [warn] could not parse event date {date_str!r} "
                  f"for {event.get('title', 'Untitled')!r}; keeping it")
            filtered.append(event)
            continue
        event_date = parsed.date()
        event["date"] = datetime.datetime.combine(event_date, datetime.time())
        if event_date >= today:
            filtered.append(event)
    return filtered


def _timestamp() -> str:
    """Returns today's local date as "<Month> <Day>, <Year>", e.g. "June 21, 2026"."""
    today = datetime.date.today()
    return f"{today:%B} {today.day}, {today:%Y}"


def _build_event_row(base_row: dict, event: dict, url: str) -> dict:
    """Builds the shared fields of an output row for one extracted event -
    everything except fit_score/confidence/fit_reason, which differ between
    the auto-rejected and scored paths in process_site.

    Falls back signup_link to the site's own base URL with a trailing " *"
    when extraction didn't find a real one, so the row still points
    somewhere useful instead of being blank - the asterisk signals to the
    human reader that the exact signup link wasn't found and must be
    located from that base calendar page themselves. Events that DO have a
    real signup_link are left unchanged.
    """
    row = {**base_row, "status": "ok"}
    row.update({field: event.get(field, "") for field in EXTRACTION_FIELDS})
    if not str(row.get("signup_link", "")).strip():
        row["signup_link"] = f"{url} *"
    return row


def process_site(
    client: Anthropic, url: str, seen_events: SeenEvents | None = None
) -> list[dict]:
    """Runs _process_site_once, retrying once on an unexpected failure.

    Args:
        client: An initialized Anthropic client.
        url: The site URL to scrape.
        seen_events: See _process_site_once.

    Returns:
        See _process_site_once.
    """
    try:
        return _process_site_once(client, url, seen_events)
    except Exception:
        time.sleep(_TRANSIENT_RETRY_WAIT_SECONDS)
        return _process_site_once(client, url, seen_events)


# A per-site pipeline run can fail transiently for reasons that have nothing
# to do with the site itself - e.g. a runner-side networking blip reaching
# Anthropic or Firecrawl (seen in production: both sites failing identically
# with "Connection error." on one scheduled run, then succeeding on the next
# with no code or credential change at all). fetch and extract already
# handle their own well-understood failure modes (RuntimeError, ValueError)
# and return a normal status row for those - anything that still escapes
# _process_site_once is by definition unexpected, most notably an
# uncaught exception from score_event's Anthropic call, which currently has
# no handling of its own. One retry after a short pause clears most
# transient cases without masking a genuinely persistent failure; if the
# retry fails too, its exception propagates to main()'s own handling around
# future.result(), producing the same "failed: unexpected error: ..." row
# as before this retry existed.
_TRANSIENT_RETRY_WAIT_SECONDS = 10


def _process_site_once(
    client: Anthropic, url: str, seen_events: SeenEvents | None = None
) -> list[dict]:
    """Runs fetch, reduce, and extract for one site.

    Args:
        client: An initialized Anthropic client.
        url: The site URL to scrape.
        seen_events: Events already present in the master workbook from a
            previous run (see utility.io_excel.SeenEvents). After
            date-filtering, any event it contains is dropped before scoring -
            no scoring call, no output row - since write-time dedupe in
            append_rows would silently drop its row anyway, so scoring it
            first would only have been wasted API cost. None (the default)
            means nothing is known yet.

    Returns:
        A list of output row dicts: one per extracted event on success, or
        a single row describing the failure/empty-result status otherwise.
        Can also be an empty list if every extracted event turned out to
        already be known (see seen_events).
    """
    # "title" defaults to the site URL so failure/no_events rows - which
    # have no event of their own - stay identifiable now that there's no
    # separate URL column (see utility.io_excel.OUTPUT_COLUMNS). Every "ok"
    # row overwrites this with the real event's title via
    # _build_event_row's EXTRACTION_FIELDS update below. source_url itself
    # is kept in base_row (just not written as its own column anymore) -
    # _build_event_row needs it for the signup_link fallback.
    base_row = {"scraped_at": _timestamp(), "source_url": url, "title": url}

    try:
        markdown = fetch_page_markdown(url)
    except RuntimeError as error:
        return [{**base_row, "status": f"failed: {error}"}]

    page_text = collapse_repeated_blocks(markdown)
    if not page_text:
        return [{**base_row, "status": "failed: empty page text after reduction"}]

    if len(page_text) < _BOT_CHALLENGE_MAX_CHARS and any(
        marker in page_text.lower() for marker in _BOT_CHALLENGE_MARKERS
    ):
        return [{**base_row, "status": "failed: blocked by bot protection (challenge page)"}]

    try:
        events = extract_events(client, page_text)
    except ValueError as error:
        return [{**base_row, "status": f"failed: {error}"}]
    events = _filter_past_events(events)
    if not events:
        return [{**base_row, "status": "no_events"}]

    if seen_events:
        remaining = []
        skipped_count = 0
        for event in events:
            if seen_events.contains(event):
                skipped_count += 1
            else:
                remaining.append(event)
        events = remaining
        if skipped_count:
            print(f"    [skip] {skipped_count} event(s) already in workbook")

    events_to_score, auto_rejected = _split_by_state(events)

    rows = []
    for event, reason in auto_rejected:
        row = _build_event_row(base_row, event, url)
        row["fit_score"] = 1
        row["confidence"] = "high"
        row["fit_reason"] = reason
        rows.append(row)

    if events_to_score:
        with ThreadPoolExecutor(max_workers=MAX_SCORING_WORKERS) as executor:
            scorings = list(
                executor.map(lambda event: score_event(client, event), events_to_score)
            )
        for event, scoring in zip(events_to_score, scorings):
            row = _build_event_row(base_row, event, url)
            row["fit_score"] = scoring["score"]
            row["confidence"] = scoring["confidence"]
            row["fit_reason"] = scoring["reason"]
            rows.append(row)

    return rows


def _drop_cross_site_duplicates(rows_by_url: dict[str, list[dict]]) -> None:
    """Removes "ok" rows that duplicate an event another site produced this
    run, mutating rows_by_url in place.

    The master-workbook dedupe in process_site only knows about *previous*
    runs, and the digest is written straight from this run's rows - so
    before this existed, an event listed on two sites in the same week went
    to the client twice, even when both listings had the identical title.
    What counts as "the same event" is utility.io_excel.SeenEvents, the same
    rule the master uses.

    Of each group of duplicates, the copy with the highest fit_score is kept
    (ties go to the site listed first in SITE_URLS). A copy that scored low
    for lack of a description must never be the one that survives, since
    that could move a good event onto the Rejected sheet - the worst outcome
    when the goal is to never miss one.

    A site left with no rows reads "no new events" in the email, the same
    as a site whose events were all already in the master.
    """
    candidates = [
        (row, url)
        for url in SITE_URLS
        for row in rows_by_url[url]
        if row.get("status") == "ok"
    ]
    # sorted() is stable, so equal scores stay in SITE_URLS order.
    candidates = sorted(candidates, key=lambda pair: -(pair[0].get("fit_score") or 0))

    kept = SeenEvents()
    dropped_ids = set()
    for row, url in candidates:
        if kept.contains(row):
            dropped_ids.add(id(row))
            print(f"    [dup across sites] {row.get('title')} (from {url})")
        else:
            kept.add(row)

    if dropped_ids:
        print(f"Dropped {len(dropped_ids)} event(s) already found on another site this run")
        for url in SITE_URLS:
            rows_by_url[url] = [row for row in rows_by_url[url] if id(row) not in dropped_ids]


def _site_status_line(rows: list[dict]) -> str:
    """Derives one human-readable status line for a site from its rows.

    Mirrors what process_site can return for a single site:
      - one or more "ok" rows        -> "N new event(s)"
      - [] (all events already known/filtered) or a lone "no_events" row
                                      -> "no new events"
      - a lone "failed: ..." row     -> "FAILED: <reason after 'failed: '>"
    A site that produced "ok" rows can never also carry a failed row, so the
    new-event count takes precedence and the branches don't overlap.
    """
    new_count = sum(1 for row in rows if row.get("status") == "ok")
    if new_count:
        return f"{new_count} new event(s)"
    if len(rows) == 1 and str(rows[0].get("status", "")).startswith("failed"):
        reason = str(rows[0]["status"]).split("failed:", 1)[-1].strip()
        return f"FAILED: {reason}"
    return "no new events"


def _digest_path_for_today() -> str:
    """Returns the path this run's digest workbook is written to.

    A pure function of today's date rather than a value threaded through the
    call chain, so main() can still find (and attach to the owner alert) a
    digest that was written moments before an unexpected exception took the
    run down before it could return that path.
    """
    return os.path.join(
        DIGEST_DIR, f"new_events_{datetime.date.today():%Y-%m-%d}.xlsx"
    )


def _run_pipeline(
    client: Anthropic,
) -> tuple[list[dict], list[tuple[str, str]], str | None]:
    """Scrapes every site, enriches the rows, and writes this run's digest.

    Everything from loading dedupe state through writing the digest workbook
    lives here, and it deliberately stops *before* the master-workbook update
    and the email - those two steps' behaviour depends on whether the run
    turned out healthy, so they belong to main(). Having all the rest in one
    function is what lets main() wrap the whole pipeline in a single
    try/except and turn any unexpected exception into an owner alert, instead
    of a stack trace nobody sees until they think to open the Action log.

    Returns:
        (all_rows, site_statuses, digest_path), where all_rows is every
        output row across all sites in SITE_URLS order, site_statuses is the
        ordered (url, status_line) pairs for the email body, and digest_path
        is the digest workbook this run wrote - or None when there were no
        new events to write one for.
    """
    # Pre-scoring dedupe: load which events are already in the master workbook
    # (empty if the file doesn't exist yet - a first run is naturally all-new)
    # so process_site can skip a Haiku scoring call for any event already
    # recorded, instead of scoring it only to have it deduped away. Only read
    # from here on, so sharing it across the worker threads is safe.
    seen_events = read_seen_events(MASTER_PATH)

    print(f"Processing {len(SITE_URLS)} site(s) (up to {MAX_WORKERS} at a time)...")

    rows_by_url: dict[str, list[dict]] = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_url = {
            executor.submit(process_site, client, url, seen_events): url for url in SITE_URLS
        }
        for future in as_completed(future_to_url):
            url = future_to_url[future]
            try:
                rows = future.result()
            except Exception as error:  # pylint: disable=broad-except
                rows = [{
                    "scraped_at": _timestamp(),
                    "source_url": url,
                    "title": url,
                    "status": f"failed: unexpected error: {error}",
                }]
            print(f"[done] {url}")
            for row in rows:
                suffix = f": {row.get('title')}" if row["status"] == "ok" else ""
                print(f"    -> {row['status']}{suffix}")
            rows_by_url[url] = rows

    # Before anything is counted, enriched, or written: the dedupe above only
    # knows about previous runs, so the same event found on two sites this
    # week would otherwise reach the client twice.
    _drop_cross_site_duplicates(rows_by_url)

    # Flatten in SITE_URLS order so the master write and the email body are
    # both deterministic regardless of which site finished first.
    all_rows = [row for url in SITE_URLS for row in rows_by_url[url]]
    site_statuses = [(url, _site_status_line(rows_by_url[url])) for url in SITE_URLS]

    # Fill in blank descriptions from each event's own page, then re-score
    # those events now that there's more to judge them on. Runs here, after
    # every site is done and before anything is written, for two reasons: the
    # Firecrawl credit budget can be spent on the best events across all
    # sites rather than first-come-first-served, and a re-score can move an
    # event between the digest's New/Rejected sheets, so the write below has
    # to see the final scores. Mutates the row dicts in place - all_rows and
    # rows_by_url hold the same objects, so site_statuses (already computed,
    # and counting only "ok" rows, which enrichment never changes) stays
    # correct either way.
    enrich_descriptions(client, all_rows)

    digest_rows = [row for row in all_rows if row.get("status") == "ok"]
    if digest_rows:
        os.makedirs(DIGEST_DIR, exist_ok=True)
        digest_path = _digest_path_for_today()
        write_weekly_digest(digest_path, all_rows)
        print(f"\nWrote {len(digest_rows)} new event(s) to {digest_path}")
    else:
        digest_path = None
        print("\nNo new events this week.")

    return all_rows, site_statuses, digest_path


def _report_gated_run(report: RunHealthReport, dry_run: bool) -> None:
    """Explains a gated run on stderr, then alerts the owner about it.

    The client is sent nothing at all on this path - not the digest, not a
    copy to DIGEST_CC_EMAIL, not a "something went wrong" note. That is the
    whole point of the gate: the failure that prompted it (a run that emailed
    the client raw Firecrawl rate-limit error text inside its "Websites
    scraped:" list) has to be impossible by construction, not merely
    unlikely.

    A failure to send the *alert itself* is reported loudly but never
    re-raised. By that point the gate has already done the job that matters -
    the client received nothing - and turning "the run had errors" into an
    unhandled exception on top of that would only bury the explanation.
    """
    print("", file=sys.stderr)
    print(
        "RUN GATED: this run had errors, so the client digest email was NOT sent.",
        file=sys.stderr,
    )
    for reason in report.gate_reasons:
        print(f"  - {reason}", file=sys.stderr)
    print(f"Alerting {OWNER_ALERT_EMAIL} instead.", file=sys.stderr)
    print(
        f"{MASTER_PATH} was deliberately left untouched, so the next run will "
        "rediscover this run's events and report them normally.",
        file=sys.stderr,
    )

    try:
        send_health_alert(report, dry_run=dry_run)
    except Exception as error:  # pylint: disable=broad-except
        print(
            f"ERROR: the run-health alert to {OWNER_ALERT_EMAIL} could not be "
            f"sent either: {error}\n"
            "The gate still held - the client received nothing. This run's "
            "digest, if one was written, is at "
            f"{report.digest_path or 'n/a - none written'}.",
            file=sys.stderr,
        )


def _print_run_accounting() -> None:
    """Prints and records this run's Firecrawl credit and token usage.

    Called on every exit path, gated or not: the credits and tokens were
    genuinely spent either way, and a gated run whose spend went unrecorded
    would leave the usage log quietly under-reporting what the month cost.
    """
    print(f"Firecrawl scrapes used: {scrapes_used()} (cap {MAX_SCRAPES_PER_RUN}/run)")
    print(f"Token usage: {token_usage_tracker.summary()}")
    check_and_record_usage(token_usage_tracker, TOKEN_USAGE_HISTORY_PATH, "normal")


def main() -> None:
    """Runs the weekly digest pipeline over every URL in SITE_URLS.

    Scrapes each site, dedupes against the internal master workbook, writes a
    dated digest of only the new events, and then - before anything is
    emailed and before the master is touched - decides whether the run is
    healthy enough to go to the client (see utility.run_health).

    A healthy run behaves exactly as it always has: the master is updated
    first (so a send failure can't corrupt dedupe state), then the digest is
    emailed to the client. An unhealthy run sends the client nothing, leaves
    the master untouched, emails the owner a diagnostic alert instead, and
    exits 1. `--no-email` prints whichever of those two emails would have
    gone out instead of sending it.
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("ERROR: ANTHROPIC_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)
    if not os.environ.get("FIRECRAWL_API_KEY"):
        print("ERROR: FIRECRAWL_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)
    client = Anthropic(api_key=api_key)

    no_email = "--no-email" in sys.argv

    all_rows: list[dict] = []
    site_statuses: list[tuple[str, str]] = []
    digest_path: str | None = None
    try:
        all_rows, site_statuses, digest_path = _run_pipeline(client)
    except Exception as error:  # pylint: disable=broad-except
        # A crash out of the pipeline itself leaves no rows and no status
        # lines, so the traceback is the entire diagnostic - which is exactly
        # why the alert carries it verbatim. The digest workbook may still
        # have been written moments before the crash, so look for it by name
        # (see _digest_path_for_today) and attach it if it's there.
        written = _digest_path_for_today()
        report = report_for_crash(
            error,
            traceback.format_exc(),
            digest_path=written if os.path.exists(written) else None,
        )
    else:
        report = classify_run(
            all_rows,
            site_statuses,
            digest_path=digest_path,
            # The keyword backstop scans the *real* composed body rather than
            # a re-derivation of it, so the two can't drift apart - see
            # utility.run_health.scan_for_failure_text.
            client_body=render_client_body(site_statuses, digest_path),
        )

    if report.healthy:
        # Update the master BEFORE emailing so a send failure can never
        # corrupt dedupe state - the dated digest file on disk is the resend
        # artifact. Reached only on a healthy run, and deliberately so: a
        # gated run reported its events to nobody, so recording them as
        # already-seen would make every later run skip them and the client
        # would never hear about them at all.
        try:
            append_rows(MASTER_PATH, all_rows)
        except Exception as error:  # pylint: disable=broad-except
            # A master write that blows up (e.g. _validate_header rejecting a
            # stale header) is every bit as client-unsafe as a failed site:
            # the digest would go out while the events behind it went
            # unrecorded, and next week would report all of them a second
            # time. Gate the run and tell the owner instead.
            report = report_for_crash(
                error,
                traceback.format_exc(),
                rows=all_rows,
                site_statuses=site_statuses,
                digest_path=digest_path,
            )

    if not report.healthy:
        _report_gated_run(report, dry_run=no_email)
        _print_run_accounting()
        # Exit non-zero so the scheduled Action goes red and GitHub's own
        # workflow-failure notification backs up the alert email. Every
        # `if: always()` step in the workflow still runs, so the digest is
        # still uploaded as a build artifact; the state-persist step re-pushes
        # an events_master.xlsx this run never modified, which that step's own
        # `git diff --cached --quiet` check turns into a no-op.
        sys.exit(1)

    try:
        send_weekly_digest(site_statuses, digest_path, dry_run=no_email)
    except Exception as error:  # pylint: disable=broad-except
        # Only reachable on a real send (dry_run prints and can't fail here).
        print(
            f"ERROR: sending the weekly digest email failed: {error}\n"
            f"The digest is saved at {digest_path or 'n/a - no new events'}. "
            "Fix the issue (e.g. set GMAIL_APP_PASSWORD) and re-send it manually.",
            file=sys.stderr,
        )
        sys.exit(1)

    _print_run_accounting()


if __name__ == "__main__":
    main()
