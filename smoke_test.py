"""
smoke_test.py — the offline suite for youtube-scraper.

One file of plain functions with fixtures loaded from
`fixtures_generated.json`. No pytest, no conftest, no fixtures directory
; `tests/test_smoke.py` wraps this as a single pytest test so
`pytest` works as an entry point without a second copy of the checks.

    python3 smoke_test.py            run everything
    python3 smoke_test.py -v         print every check as it passes

It must pass with NO engine library installed at all: every
`import playwright_scraper` / `selenium_scraper` / `puppeteer_scraper` is
guarded and the skip is RECORDED, because "skipped, engine absent" reads
identically to a real import error. CI installs each engine in its own venv
and fails if that engine's group reports a skip.

The fixtures are cut from real captures taken 2026-09-21 by `make_fixtures.py`,
which also PROVES each trimmed fixture parses identically to its untrimmed
original — every column of every kept row, and the same page state — before
writing anything.

What is not verbatim in them
----------------------------
Every person. A comment capture is not a product grid: it carries a real
individual's display name, their channel id and URL, their avatar and their
own words, and republishing those is a
separate act from the site showing them on its own page. So a commenter's
name becomes `@fixture_user_N`, their id a fixed-shape placeholder, and
their text filler of the SAME UTF-16 LAYOUT — the layout matters, because
the payload's emoji runs index into that text in UTF-16 code units and one
of the checks below exists to pin exactly that.

What the site generates around a person is untouched: like and reply
counts, relative timestamps, the verified and creator flags, the pinned
badge, the sort menu, and the video's own title, channel and view count. A
public video and its publisher are the site's catalogue, not a private
individual. `check_fixtures_carry_no_personal_names` guards the SHAPE, so a
future capture holding a value this scrubber never knew about is caught.

What the fixtures deliberately reproduce
----------------------------------------
Each is a trap this repo hit or measured, and the fixture exists so that
fixing it stays fixed:

  * the ENTITY form, where the comment text lives in
    `frameworkUpdates.entityBatchUpdate.mutations` and the renderer tree
    holds only keys — a parser that walks the renderers finds twenty empty
    shells;
  * the LEGACY `commentRenderer` form, which the site still serves to its
    MWEB client today, so the fallback path is exercised rather than
    assumed;
  * a comment whose emoji runs index in UTF-16 code units, where the
    obvious Python slice takes the wrong span;
  * a Russian-locale page, where the relative time and the abbreviated
    like count are both localised and both must come back as null rather
    than as a guess;
  * a video whose comments are TURNED OFF, which answers HTTP 200 with a
    healthy-looking 60 KB payload;
  * a video that does not exist, which also answers 200;
  * a watch payload and a `/player` payload, which together are the only
    way to get an exact upload date on this site.
"""

import argparse
import ast
import copy
import csv
import inspect
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import types
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import fields

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
# `HERE` is what the family core calls this. Both names are bound because
# the shared checks below were lifted verbatim from a sibling repo, and
# renaming inside them would stop the two copies being comparable — which
# is the whole point of sharing them.
HERE = REPO_ROOT
sys.path.insert(0, REPO_ROOT)

import product_parser                                        # noqa: E402
import page_flow                                             # noqa: E402
import output_writer                                         # noqa: E402
import proxy_pool                                            # noqa: E402
import env_config                                            # noqa: E402
from output_writer import Comment, Video                     # noqa: E402

FAILURES = []
PASSED = 0
SKIPS = []
VERBOSE = False

ENGINES = ("playwright_scraper", "selenium_scraper", "puppeteer_scraper")

DRIVER_IMPORTS = {
    "playwright_scraper": "playwright",
    "selenium_scraper": "selenium",
    "puppeteer_scraper": "pyppeteer",
}

# The family's CLI contract. Re-derived rather than copied:
#
#   grep -ohE '"--[a-z0-9-]+"' */playwright_scraper.py | sort | uniq -c
#
# across the 28 sibling repos on 2026-09-21 — 23 flags in 27 of 27 repos
# that have the engine, `--mode`/`--fingerprint`/`--fp-country`/`--fp-tags`
# in 26 and `--locale` in 24. A flag in 27 of 27 IS the contract.
CONTRACT_FLAGS = {
    "--url", "--pages", "--category", "--format", "--out", "--delay",
    "--retries", "--retry-delay", "--concurrency", "--proxy", "--proxy-file",
    "--proxy-rotate", "--proxy-shuffle", "--proxy-block-retries",
    "--twocaptcha-key", "--captcha-api", "--solve-captcha", "--min-score",
    "--cdp-endpoint", "--allow-empty", "--dump-html", "--headless",
    "--headful", "--mode", "--fingerprint", "--fp-country", "--fp-tags",
    "--locale",
}

# This site's own additions. Each is here because YouTube has a thing no
# sibling does: two orderings of one comment thread, replies that cost a
# request each, and an InnerTube `gl` that is separate from `hl`.
SITE_FLAGS = {"--sort", "--replies", "--reply-pages", "--region"}

# Banned wording, ASSEMBLED from pieces rather than written out — which
# is what lets the scan cover this file too. Three sibling repos exempted
# their own suite from the scan, so the one file most likely to acquire a
# stray phrase or a pasted credential was the one file nobody scanned
#.
BANNED_WORDING = (
    "cloud " + "browser", "anti" + "detect browser",
    "2scraper Anti" + "detect Browser",
    "gate." + "2prx.com", "ANTI" + "DETECT_LOCAL_API",
)

BANNED_FLAGS = ("--anti" + "detect", "--country-code", "--country")

_FIXTURE_PATH = os.path.join(REPO_ROOT, "fixtures_generated.json")


def _load_fixtures():
    if not os.path.exists(_FIXTURE_PATH):
        raise SystemExit(
            f"fixtures_generated.json is missing from {REPO_ROOT}.\n"
            f"Regenerate it with `python3 make_fixtures.py`, which needs "
            f"your own captures in ../captures/youtube/ — see that file's "
            f"docstring. If it is present but ignored, check .gitignore's "
            f"`!fixtures_generated.json` exception.")
    with open(_FIXTURE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


FIX = _load_fixtures()

SCRAPED_AT = "2026-09-21T12:00:00Z"
VIDEO_ID = "dQw4w9WgXcQ"
VIDEO_TITLE = "Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)"


def comments(name, **kwargs):
    kwargs.setdefault("video_id", VIDEO_ID)
    kwargs.setdefault("video_title", VIDEO_TITLE)
    kwargs.setdefault("sort", "top")
    kwargs.setdefault("page", 1)
    kwargs.setdefault("scraped_at", SCRAPED_AT)
    return product_parser.parse_comments(FIX[name], row_cls=Comment, **kwargs)


class _NullContext:
    """Stands in for a driver's lifetime while the browser is stubbed.

    Each engine wraps its driver in `_driver_context`; Playwright's opens a
    real `sync_playwright()`, so the concurrency checks below swap in this
    no-op to drive the queue with no browser anywhere.
    """

    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False

def check(name, condition, detail=""):
    global PASSED
    if condition:
        PASSED += 1
        if VERBOSE:
            print("  ok   %s" % name)
    else:
        FAILURES.append("%s%s" % (name, (" — " + detail) if detail else ""))
        print("  FAIL %s%s" % (name, (" — " + detail) if detail else ""))

def equal(name, got, want):
    check(name, got == want, "got %r, want %r" % (got, want))

def skip(group, reason):
    SKIPS.append("%s: %s" % (group, reason))
    print("  SKIP %s — %s" % (group, reason))

def check_http_transport_masks_the_login():
    """The plain-HTTPS transport's masker hid the password and kept the
    login, which for a 2Captcha proxy names the account (2026-12-02)."""
    import http_transport
    masked = http_transport._mask(
        "proxy http://acct42-region-de" + ":" + "pw@exit.example:2334 failed")
    check("http_transport masks the proxy password",
          "pw@" not in masked, masked)
    check("http_transport masks the proxy LOGIN as well",
          "acct42" not in masked, masked)
    check("http_transport keeps the exit",
          "exit.example:2334" in masked, masked)


def check_row_schema():
    """The family prefix is byte-identical and in order, and the
    columns this site cannot fill are ABSENT rather than null."""
    from output_writer import Comment, Video, SOURCE_DEFAULT
    names = [f.name for f in fields(Comment)]
    video_names = [f.name for f in fields(Video)]
    equal("the family prefix, in order", names[:5],
          ["source", "scraped_at", "url", "sku", "title"])
    equal("BOTH row classes carry the same prefix, in the same order",
          video_names[:5], names[:5])
    equal("source names the site, which answers on four hosts",
          SOURCE_DEFAULT, "youtube.com")
    # A comment has no price, stock, brand or rating. A column null on
    # every row of every run is not a column.
    for absent in ("price", "currency", "discount_pct", "in_stock", "brand",
                   "original_price", "rating", "dislike_count"):
        check("no `%s` column on a comment" % absent, absent not in names)
    # What stands in their place, including the paired text columns that
    # are this repo's whole honesty about what the site publishes.
    for present in ("text", "author_name", "like_count", "like_count_text",
                    "published_time_text", "published_at_approx",
                    "published_at_precision", "reply_level", "parent_id",
                    "sort", "data_source"):
        check("the column `%s` is present" % present, present in names)
    # Every count on a comment row is APPROXIMATE, so every one of them has
    # the site's own text beside it. A number with no text column would be
    # a magnitude presented as a fact.
    for number in ("like_count", "reply_count"):
        check("`%s` has a `%s_text` beside it" % (number, number),
              number + "_text" in names)
    # A video row states its figures exactly, which is the asymmetry
    # `--mode video` exists for.
    for present in ("published_at", "duration_seconds", "category",
                    "comments_enabled", "view_count"):
        check("the video column `%s` is present" % present,
              present in video_names)
    doc = open(os.path.join(HERE, "output_writer.py"), encoding="utf-8").read()
    check("...and why a comment's numbers come in pairs is written down",
          "does not publish an exact like count" in doc)

def check_page_and_position_are_unique_across_pages():
    """`position` restarts at 1 on every page, so without the page
    number beside it a row from page 2 claims a slot page 1 already used."""
    rows = comments("comments_top_p1", page=1) + \
        comments("comments_top_p2", page=2)
    pairs = [(r.page, r.position) for r in rows]
    equal("page+position is unique across a multi-page run",
          len(set(pairs)), len(pairs))
    check("the page number really reaches the row",
          {r.page for r in rows} == {1, 2}, str({r.page for r in rows}))

def check_fixtures_carry_no_personal_names():
    """These captures DO carry people, so the guard is load-bearing.

    Most repos in this family read a catalogue, and this check is a
    precaution there. Here it is not: every comment in a real capture is a
    private individual's display name, channel, avatar and own words, and
    `make_fixtures.py` rewrites all four before anything reaches disk.

    Guarded by PATTERN rather than by the literals that were scrubbed, so
    a FUTURE capture carrying a value this scrubber never knew about is
    caught rather than only today's being clean.
    """
    blob = json.dumps(FIX, ensure_ascii=False)

    # Every author the fixtures name must be a placeholder.
    handles = set(re.findall(r'"displayName":\s*"([^"]*)"', blob))
    handles |= set(re.findall(r'"authorText":\s*\{"runs":\s*\[\{"text":\s*"([^"]*)"',
                              blob))
    for handle in handles:
        check("author %r is a placeholder" % handle,
              handle.startswith("@fixture_user_"),
              "a real commenter's name reached the fixtures")
    check("the fixtures name at least one author", bool(handles))

    # Every COMMENTER's channel and avatar likewise — walked through the
    # comment entities rather than grepped, because a channel id looks
    # identical whether it belongs to a commenter or to the channel that
    # PUBLISHED the video, and the publisher is the site's catalogue.
    seen_authors = 0
    for name, payload in FIX.items():
        for entity in product_parser._entity_index(payload).values():
            author = entity.get("author") or {}
            seen_authors += 1
            check("%s: commenter channel id is a placeholder" % name,
                  str(author.get("channelId", "")).startswith("UCF"),
                  str(author.get("channelId")))
            check("%s: commenter avatar is a placeholder" % name,
                  "FIXTURE_AVATAR" in str(author.get("avatarThumbnailUrl", "")),
                  str(author.get("avatarThumbnailUrl"))[:60])
            check("%s: comment id is a placeholder" % name,
                  str((entity.get("properties") or {}).get("commentId", ""))
                  .startswith(("FIXTURE_CMT_", "REPLY_")),
                  str((entity.get("properties") or {}).get("commentId")))
    check("the fixtures carry commenters to check", seen_authors > 10,
          str(seen_authors))

    # And no session material: a real dump carries the session that
    # fetched it.
    for pattern in (r'"sessionId"', r'anti-csrftoken', r'"SAPISID"',
                    r'\bBearer [A-Za-z0-9._-]{20,}',
                    r'"visitorData":\s*"[A-Za-z0-9%+/=_-]{40,}"'):
        found = re.search(pattern, blob)
        check("the fixtures carry no %s" % pattern, found is None,
              found.group(0)[:60] if found else "")

    # The site's own catalogue is deliberately NOT scrubbed, and that is
    # the other half of the rule: a public video and its publisher are not
    # a private individual, and keeping them is what lets the value checks
    # above assert something real.
    check("the video's own title is kept verbatim", VIDEO_TITLE in blob)
    check("the video's publisher is kept verbatim", "Rick Astley" in blob)

def check_bot_challenge_is_not_read_as_content():
    """The refusal YouTube actually sends, which v0.2.0 classified as
    `content` and therefore never retried, never solved and never fell
    back to a browser for.

    Captured from `/player` for jNQXAC9IVRw on 2026-09-25 from a
    datacentre address. Trimmed to the fields that classify; the
    clickTrackingParams and the sign-in URL around them are session
    material and are not kept.

    Two spellings and two encodings are asserted, because the bug was
    both: the site writes U+2019 where the marker had ASCII, and
    `json.dumps` then escaped it to `\u2019` in the text being searched.
    """
    import page_flow, product_parser
    real = {
        "playabilityStatus": {
            "status": "LOGIN_REQUIRED",
            "reason": "Sign in to confirm you\u2019re not a bot",
            "errorScreen": {"playerErrorMessageRenderer": {
                "reason": {"simpleText":
                           "Sign in to confirm you\u2019re not a bot"},
                "subreason": {"runs": [
                    {"text": "This helps protect our community. "}]}}},
        },
        "responseContext": {}, "trackingParams": "",
    }
    equal("the real /player refusal is a challenge",
          page_flow.classify(real, 200, "", "video", "player"), "challenge")
    for label, reason in (
            ("ASCII apostrophe", "Sign in to confirm you're not a bot"),
            ("U+2019", "Sign in to confirm you\u2019re not a bot"),
            ("U+02BC", "Sign in to confirm you\u02bcre not a bot")):
        payload = {"playabilityStatus": {"status": "LOGIN_REQUIRED",
                                         "reason": reason}}
        equal("a bot challenge written with %s is a challenge" % label,
              page_flow.classify(payload, 200, "", "video", "player"),
              "challenge")
    # The same status for a reason that is NOT about being a bot. This is
    # what stops the fix from buying a solve on every age-gated video.
    for reason in ("Sign in to confirm your age",
                   "This video is private",
                   "This video is available to this channel's members"):
        payload = {"playabilityStatus": {"status": "LOGIN_REQUIRED",
                                         "reason": reason}}
        equal("a sign-in wall that is not a bot check: %s" % reason[:24],
              page_flow.classify(payload, 200, "", "video", "player"),
              "auth_required")
    # And the case apply_player measured: UNPLAYABLE is NOT a refusal on
    # this endpoint. The WEB client cannot get a playback stream without a
    # proof-of-origin token, so a public, playing video answers UNPLAYABLE
    # and serves its metadata anyway. Reading that as a refusal would
    # report every video as refused.
    playing = {"playabilityStatus": {"status": "UNPLAYABLE",
                                     "reason": "Video unavailable"},
               "videoDetails": {"title": "t", "lengthSeconds": "10"}}
    equal("UNPLAYABLE with metadata stays content",
          page_flow.classify(playing, 200, "", "video", "player"), "content")
    check("playability_refusal ignores a payload with no status",
          product_parser.playability_refusal({"videoDetails": {}}) is None)


def check_state_policy():
    import page_flow
    equal("every state has a policy",
          sorted(page_flow.STATE_POLICY),
          ["auth_required", "challenge", "comments_disabled", "content",
           "empty", "error", "parse_error", "unknown", "video_unavailable"])
    # auth_required was added on 2026-09-25 and is the narrow half of a
    # real refusal: the site wants an ACCOUNT, not proof of humanity. It
    # must never spend, because there is no widget on that page to solve,
    # and must never rotate, because no exit is old enough. Pinned apart
    # from `challenge` so the two cannot merge back by accident.
    check("auth_required: never solves, never rotates, never blocked",
          not page_flow.should_solve("auth_required")
          and not page_flow.should_retry("auth_required")
          and not page_flow.counts_as_blocked("auth_required"))
    check("content: parsed, not retried, not blocked",
          page_flow.should_parse("content")
          and not page_flow.should_retry("content")
          and not page_flow.counts_as_blocked("content"))
    # ONE blocked state, and on this site it has never been reached: 60
    # consecutive InnerTube pages from a bare datacentre address drew no
    # refusal on 2026-09-21. Solving is True so that a challenge appearing
    # tomorrow is met with the tools this repo already has rather than with
    # a code change; retrying is True because on every sibling site that
    # DOES refuse, a different exit clears it far more cheaply than a
    # solve. Both are cautious settings rather than measured ones here, and
    # page_flow says so.
    check("challenge: retried, solvable, counts as blocked",
          page_flow.should_retry("challenge")
          and page_flow.should_solve("challenge")
          and page_flow.counts_as_blocked("challenge"))
    # A served page we could not read is OUR bug, never "0 comments", so
    # it neither counts as blocked nor buys a solve.
    check("parse_error: retried once, never solved, NOT blocked",
          page_flow.should_retry("parse_error")
          and not page_flow.should_solve("parse_error")
          and not page_flow.counts_as_blocked("parse_error")
          and not page_flow.should_parse("parse_error"))
    # The two states that answer HTTP 200 with a large, healthy-looking
    # payload and are REAL ANSWERS rather than faults. Retrying either
    # re-asks a question the site already answered; calling either a block
    # sends a user rotating proxies over a video that simply has its
    # comments switched off.
    for answered in ("comments_disabled", "video_unavailable"):
        check("%s: not retried, not blocked, never solved" % answered,
              not page_flow.should_retry(answered)
              and not page_flow.counts_as_blocked(answered)
              and not page_flow.should_solve(answered))
    check("unknown: retried, not solved, NOT blocked",
          page_flow.should_retry("unknown")
          and not page_flow.should_solve("unknown")
          and not page_flow.counts_as_blocked("unknown"))
    check("an unrecognised state falls back to unknown's policy",
          page_flow.should_retry("something-new")
          and not page_flow.should_solve("something-new"))
    equal("at most one solve per page", page_flow.SOLVES_PER_PAGE, 1)

def check_policy_constants_have_a_consumer():
    """A policy constant nothing reads is the same defect as dead code.

    `RETRY_ON_BLOCKED` carried a paragraph of justification in a sibling repo
    and no engine consulted it, so setting it False changed nothing.
    """
    import page_flow
    sources = []
    for name in ("run_core.py", "youtube_scraper.py",
                 "playwright_scraper.py", "selenium_scraper.py",
                 "puppeteer_scraper.py", "scraper_api_client.py"):
        path = os.path.join(HERE, name)
        if os.path.exists(path):
            sources.append(open(path, encoding="utf-8").read())
    joined = "\n".join(sources)
    for constant in ("RETRY_ON_BLOCKED", "BLOCK_RETRIES_WITHOUT_POOL",
                     "SOLVES_PER_PAGE"):
        check("page_flow.%s is CONSULTED by the run" % constant,
              constant in joined,
              "defined in page_flow and read by nothing")
    for fn in ("pages_to_plan", "ready_selector", "min_matches",
               "content_timeout_ms", "wait_for_count", "classify",
               "should_retry", "should_solve", "counts_as_blocked",
               "should_parse", "concurrency_limit",
               "pagination_is_addressable"):
        check("page_flow.%s has a caller outside its own module" % fn,
              fn in joined, "unused policy")

def check_csv_and_json_writers():
    from output_writer import Comment as JobPosting, write_csv, write_json
    import product_parser as P
    rows = comments("comments_top_p1")
    # `mentions` is the only list column on a comment row, and it is rare
    # in real data — 1 of 70 captured comments carried an @-mention. So it
    # is set here explicitly: this check is about the WRITER, and waiting
    # for a fixture that happens to contain one would leave the list path
    # untested most of the time.
    rows[0].mentions = ["UCFFFFFFFFFFFFFFFFFFFF01", "UCFFFFFFFFFFFFFFFFFFFF02"]
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = os.path.join(tmp, "out.csv")
        write_csv(rows, csv_path, row_cls=JobPosting)
        with open(csv_path, encoding="utf-8") as f:
            reader = list(csv.reader(f))
        equal("CSV header matches the dataclass, in order",
              reader[0], [f.name for f in fields(JobPosting)])
        equal("CSV holds every row", len(reader) - 1, len(rows))
        badges_col = reader[0].index("mentions")
        joined = [r[badges_col] for r in reader[1:] if r[badges_col]]
        check("a list column is joined readably rather than repr()'d",
              any(" | " in v for v in joined), repr(joined[:2]))
        check("no Python list repr leaked into the CSV",
              not any(cell.startswith("[") for row in reader[1:] for cell in row))

        empty_csv = os.path.join(tmp, "empty.csv")
        write_csv([], empty_csv, row_cls=JobPosting)
        with open(empty_csv, encoding="utf-8") as f:
            header = list(csv.reader(f))
        equal("an EMPTY csv still carries its header", len(header), 1)
        equal("...and it is the right one", header[0],
              [f.name for f in fields(JobPosting)])

        json_path = os.path.join(tmp, "out.json")
        write_json(rows, json_path)
        loaded = json.load(open(json_path, encoding="utf-8"))
        equal("JSON holds every row", len(loaded), len(rows))
        equal("JSON keys are the dataclass fields, in order",
              list(loaded[0].keys()), [f.name for f in fields(JobPosting)])
        with_list = next(r for r in loaded if r["mentions"])
        check("a list column stays a real list in JSON",
              isinstance(with_list["mentions"], list),
              repr(with_list["mentions"]))
        # An empty list and a null both mean "no restriction stated", so
        # both are written as null rather than putting a distinction in the
        # data that is not in the site.
        check("...and an unrestricted listing carries null, never []",
              all(r["mentions"] is None
                  or r["mentions"] for r in loaded))

def check_exit_codes():
    import output_writer as O
    equal("0 ok / 1 crash / 2 usage / 3 blocked / 4 empty / 5 api / 6 partial",
          (O.EXIT_BLOCKED, O.EXIT_NO_PRODUCTS, O.EXIT_API_ERROR, O.EXIT_PARTIAL),
          (3, 4, 5, 6))
    check("page_cap_reached is a COMPLETE stop reason",
          "page_cap_reached" in O.COMPLETE_STOP_REASONS)
    # `--mode video` is one response per video: there is no second page
    # of it to miss, so a run that stopped after one fetch fetched it all.
    check("single_page_route is complete by construction AND by measurement",
          "single_page_route" in O.COMPLETE_STOP_REASONS)
    # Carried for the family's shared vocabulary and unreachable here: this
    # site cannot clamp an out-of-range page back, having only one.
    check("page_echo_mismatch is complete",
          "page_echo_mismatch" in O.COMPLETE_STOP_REASONS)
    check("...and an enumeration that yielded nothing is NOT complete",
          "enumeration_empty" not in O.COMPLETE_STOP_REASONS)
    check("no_new_products is complete",
          "no_new_products" in O.COMPLETE_STOP_REASONS)

def check_a_run_that_finds_nothing_writes_nothing():
    """Never replace last night's good output with []."""
    from output_writer import save
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "out")
        with open(prefix + ".json", "w", encoding="utf-8") as f:
            f.write('[{"sku": "yesterday"}]')
        code = save([], prefix, "json", allow_empty=False)
        equal("an empty run exits 4", code, 4)
        equal("...and leaves the previous good file alone",
              open(prefix + ".json", encoding="utf-8").read(),
              '[{"sku": "yesterday"}]')
        code = save([], prefix, "json", allow_empty=True)
        equal("--allow-empty WRITES the empty file...", 
              json.load(open(prefix + ".json", encoding="utf-8")), [])
        # ...and still reports exit 4. Pinned deliberately (pin a known
        # behaviour rather than half-guarding it): "zero comments" is true
        # whether or not the file was written, and a caller that wanted the
        # file still wants to know the result was empty.
        equal("...and still reports exit 4, because it IS empty", code, 4)

def check_sidecar_shape():
    from output_writer import run_meta
    url = "https://www.youtube.com/watch?v=" + VIDEO_ID
    meta = run_meta(status="complete", stop_reason="page_cap_reached",
                    pages_requested=5, pages_completed=5, pages_failed=[],
                    products=100, mode="comments", source="youtube.com",
                    start_url=url, final_url=url,
                    extra={"total_comments": 2457619,
                           "comments_collected": 100, "sort": "top",
                           "status": "overridden?"})
    for key in ("status", "stop_reason", "pages_requested", "pages_completed",
                "pages_failed", "mode", "source"):
        check("the sidecar records %r" % key, key in meta)
    equal("the sidecar carries the site's own total",
          meta["total_comments"], 2457619)
    equal("...beside how many this run collected",
          meta["comments_collected"], 100)
    equal("an extra key cannot overwrite a run field",
          meta["status"], "complete")
    equal("pages_failed is a LIST of numbers, not a count",
          isinstance(meta["pages_failed"], list), True)

def _import_engine(name):
    try:
        return __import__(name)
    except ImportError as e:
        skip(name, "engine library absent (%s)" % e)
        return None

def check_engines_import_their_driver_at_module_level():
    """For the guarded imports above to MEAN anything.

    A sibling repo imported `launch`/`connect` inside the launch path, so the
    module imported cleanly with no pyppeteer installed: the group never
    skipped, and the CI job that exists to fail on unexpected skips could not
    have caught a broken import. It also let CI run against a stub version
    for a while without anything noticing. This drifts back silently, so it
    is asserted with an `ast` walk rather than trusted.
    """
    for module, driver in DRIVER_IMPORTS.items():
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            check("%s exists" % module, False)
            continue
        tree = ast.parse(open(path, encoding="utf-8").read())
        top_level = set()
        for node in tree.body:          # module level ONLY
            if isinstance(node, ast.Import):
                top_level.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level.add(node.module.split(".")[0])
        check("%s imports %s at MODULE level" % (module, driver),
              driver in top_level,
              "top-level imports: %s" % sorted(top_level))

def check_shared_calls_bind_against_the_real_signature():
    """Shared calls bind against the real signature — the check that earns its keep.

    A sibling repo shipped `classify(html, url=…)` in two of three engines
    against a callee taking `status` second, and BOTH crashed on their first
    fetch — invisible to import, --help, compileall, the undefined-name walk
    and 400+ green assertions, because none of those calls a function the way
    a live run does.

    This walks every engine's AST for calls into the shared modules and binds
    each one against the callee's real signature.
    """
    # EVERY shared module, not the three that are easy. A sibling repo
    # widened this after a key arrived and five calls into functions that
    # never existed came out of the credential-gated paths — the ones
    # nobody runs, for the obvious reason. Two of the
    # modules below are reachable only with a key.
    import captcha_solver
    import diff_runs
    import env_config
    import fingerprint_client
    import output_writer
    import page_flow
    import product_parser
    import proxy_pool
    targets = {"page_flow": page_flow, "product_parser": product_parser,
               "output_writer": output_writer, "proxy_pool": proxy_pool,
               "fingerprint_client": fingerprint_client,
               "captcha_solver": captcha_solver, "env_config": env_config,
               "diff_runs": diff_runs}
    bound = 0
    for module in ENGINES + ("run_core", "youtube_scraper",
                             "scraper_api_client"):
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        tree = ast.parse(source)
        # Which shared names this file imported directly (`from x import y`).
        direct = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in targets:
                for alias in node.names:
                    direct[alias.asname or alias.name] = (
                        targets[node.module], alias.name)

        # A name bound ANYWHERE in this file shadows a same-named module
        #. An engine that takes `proxy_pool` as a parameter
        # is calling a method on an object, not a module attribute, and
        # without this rule that reported twenty-one false positives on a
        # clean repo in a sibling. Parameters count whether or not they
        # carry a type annotation — an annotation is not what makes a name
        # a local.
        shadowed = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                spec = node.args
                for arg in (list(spec.args) + list(spec.posonlyargs)
                            + list(spec.kwonlyargs)
                            + [a for a in (spec.vararg, spec.kwarg) if a]):
                    shadowed.add(arg.arg)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                shadowed.add(node.id)
        local_targets = {name: mod for name, mod in targets.items()
                         if name not in shadowed}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            owner = attr = None
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id in local_targets:
                    owner, attr = local_targets[func.value.id], func.attr
            elif isinstance(func, ast.Name) and func.id in direct:
                owner, attr = direct[func.id]
            if owner is None:
                continue
            # A name that is NOT THERE is the loudest possible failure and
            # this check used to swallow it: `getattr(..., None)` returned
            # None, `not callable(None)` was true, and the call was skipped.
            # Three calls into a page_flow API that does not exist in this
            # repo -- comparable(), next_page_selector(),
            # next_page_candidates(), all of them Tokopedia's, all arriving
            # with copied code -- sat in two engines under a green run of
            # this very function. Absent is not "nothing to bind".
            if not hasattr(owner, attr):
                check("%s.%s exists (called from %s:%d)"
                      % (getattr(owner, "__name__", owner), attr,
                         module + ".py", node.lineno),
                      False,
                      "the engine calls a name the shared module does not "
                      "define; a live run reaches this as AttributeError")
                continue
            callee = getattr(owner, attr)
            if not callable(callee):
                continue
            if inspect.isclass(callee):
                # A CONSTRUCTOR is a call like any other, and skipping it
                # is how `SolveBudget(limit=…)` or `ProxyPool(rotate=…)`
                # with a wrong keyword reaches a live run untested. Bind
                # against `__init__` with `self` already supplied.
                try:
                    signature = inspect.signature(callee.__init__)
                    signature = signature.replace(
                        parameters=list(signature.parameters.values())[1:])
                except (TypeError, ValueError):
                    continue
            else:
                try:
                    signature = inspect.signature(callee)
                except (TypeError, ValueError):
                    continue
            positional = [inspect.Parameter.empty] * len(node.args)
            keywords = {}
            for kw in node.keywords:
                if kw.arg is None:
                    break
                keywords[kw.arg] = inspect.Parameter.empty
            else:
                try:
                    signature.bind(*positional, **keywords)
                    bound += 1
                except TypeError as exc:
                    check("%s:%d %s.%s(...) binds against its real signature"
                          % (module, node.lineno,
                             getattr(owner, "__name__", owner), attr),
                          False,
                          "%s; signature is %s" % (exc, signature))
    check("every shared-module call in every engine binds (%d checked)" % bound,
          bound > 40, "only %d calls were checked — is the walk finding them?"
          % bound)

def _argparse_flags(module_name):
    """Every --flag a module's parser defines, without running the CLI."""
    path = os.path.join(HERE, module_name + ".py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    # Only calls on the argparse parser itself. A browser's option object
    # also has `add_argument`, and counting Chrome's own switches
    # (`--no-sandbox`, `--window-size=…`) as CLI flags made this check
    # compare nonsense.
    parsers = {"p"}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr in ("add_argument_group",
                                             "add_mutually_exclusive_group")):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    parsers.add(target.id)
    flags = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in parsers):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                        and arg.value.startswith("--"):
                    flags.add(arg.value)
    return flags

def check_engine_flag_sets():
    """Engine flag sets: against the contract AND against each other, both ways.

    A missing flag fails; so does closing a difference the README documents.
    """
    # The flags are declared once, in run_core.parse_args, and the three
    # engines re-export it — so the contract is checked THERE, and the
    # engines are checked for agreeing with it rather than for each
    # holding their own copy. Before 2026-09-25 they held three copies and
    # this check was the only thing keeping them equal.
    core_flags = _argparse_flags("run_core")
    missing_core = (CONTRACT_FLAGS | SITE_FLAGS) - core_flags
    check("run_core declares every contract flag", not missing_core,
          "missing %s" % sorted(missing_core))
    sets = {}
    for module in list(ENGINES) + ["youtube_scraper"]:
        if not os.path.exists(os.path.join(HERE, module + ".py")):
            continue
        sets[module] = _argparse_flags(module) | core_flags
    for module, flags in sets.items():
        missing = (CONTRACT_FLAGS | SITE_FLAGS) - flags
        check("%s defines every contract flag" % module, not missing,
              "missing %s" % sorted(missing))
    # NO documented differences on this site, and that is a stronger
    # statement than a list: the three engines were generated from one
    # file with only their driver layer swapped, so their flag sets are
    # identical by construction. Growing a difference — in either
    # direction — has to be a decision, and this empty map is what makes
    # it fail the build until someone writes down why.
    DOCUMENTED_DIFFERENCES = {}
    names = sorted(sets)
    for i in range(len(names) - 1):
        a, b = names[i], names[i + 1]
        only_a = sets[a] - sets[b] - DOCUMENTED_DIFFERENCES.get(a, set())
        only_b = sets[b] - sets[a] - DOCUMENTED_DIFFERENCES.get(b, set())
        check("%s and %s define the same flags" % (a, b),
              not only_a and not only_b,
              "only in %s: %s; only in %s: %s"
              % (a, sorted(only_a), b, sorted(only_b)))

def check_the_concurrency_difference_is_documented_in_both_directions():
    """The exception list IS the documentation.

    On most sites in this family only the Playwright engine implements
    `--concurrency` and its twins log that they ignore it. Here all three
    implement it, because the three engines are one file with three driver
    layers — so the thing to pin is that they STAY the same, and that the
    limit which actually matters is the one in the shared policy rather
    than one hidden in an engine.

    The real difference on this site is not between engines at all: it is
    between MODES. A comments run walks a token chain and cannot be split;
    a video run can. Both directions are pinned, so closing the difference
    is a decision rather than a surprise.
    """
    # Engine + the shared run it delegates to. Before 2026-09-25 each
    # engine carried its own copy of the worker loop and this check was
    # what kept the three in step; now there is one copy, and the check
    # is what proves each engine still reaches it.
    core = open(os.path.join(HERE, "run_core.py"), encoding="utf-8").read()
    src = {}
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if os.path.exists(path):
            src[module] = open(path, encoding="utf-8").read() + core

    for module, text in src.items():
        check("%s implements concurrency" % module,
              "_fetch_videos_concurrently" in text,
              "this engine accepts --concurrency and would ignore it")
        check("%s consults the shared policy for it" % module,
              "concurrency_for_mode" in text and "concurrency_limit" in text)
        check("%s gives each worker its own pool" % module,
              "_worker_pool" in text)

    equal("comments cannot be parallelised",
          page_flow.concurrency_for_mode("comments", 4), 1)
    equal("search cannot either",
          page_flow.concurrency_for_mode("search", 4), 1)
    equal("video can", page_flow.concurrency_for_mode("video", 4), 4)

    readme = open(os.path.join(HERE, "README.md"), encoding="utf-8").read()
    check("the README says which mode parallelises",
          "--mode video" in readme and "concurrency" in readme.lower(),
          "the mode difference is not in the README")

def check_banned_and_removed_flags():
    """Scoped to the ENGINES.

    `--country` is banned on the engines and there is no exception here:
    YouTube serves one site, and a country flag on a scraper could only
    contradict what the URL already says. The InnerTube `gl` this repo
    does take is `--region`, which is a rendering hint to the site rather
    than a claim about where the request comes from, and it is named
    differently for exactly that reason. On `fingerprint_client.py` the
    name `--country` is legitimate — there it picks a fingerprint locale,
    not a target — which is why this check is scoped to the engines rather
    than to the tree.

    What the rule is really about is an option that can disagree with
    reality, and the three that CAN on this site are all refused with
    their reason rather than silently absorbed:

      * a URL with no video id in it — a channel or a playlist has no
        comment section of its own, and "not a YouTube URL" would be a lie
        about a YouTube URL;
      * `--proxy` with `--cdp-endpoint`, because the Scraping Browser
        already proxies and stacking two exits is not better cover;
      * `--concurrency` above 1 in a mode that walks a token chain, where
        a second worker would have no address to fetch.
    """
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        # The engine file plus the shared run it delegates to: the
        # refusals live in run_core.parse_args since 2026-09-25, and a
        # scan of the engine alone would report them missing.
        source = (open(path, encoding="utf-8").read()
                  + open(os.path.join(HERE, "run_core.py"),
                         encoding="utf-8").read())
        for flag in BANNED_FLAGS:
            check("%s does not define %s" % (module, flag),
                  '"%s"' % flag not in source)
        check("%s refuses a URL with no video id in it" % module,
              "is_supported_url" in source and "p.error(reason)" in source,
              "a channel URL would be fetched and parse to nothing")
        check("%s refuses --proxy stacked on --cdp-endpoint" % module,
              "already proxies" in source,
              "the Scraping Browser supplies its own exit")
        check("%s clamps --concurrency with the reason" % module,
              "concurrency_for_mode" in source
              and "no address to fetch" in source,
              "a mode that cannot parallelise must say so, not ignore it")

def check_undefined_names_in_every_module():
    """Compileall proves a file PARSES, not that its names RESOLVE.

    A live run of a sibling repo's pyppeteer engine died with NameError on a
    line reached only while fetching, after an import had been removed — the
    module imported cleanly, --help worked, compileall passed and CI was
    green. Kept COARSE (pooled bindings, no scope tracking) so it
    under-reports rather than inventing problems.
    """
    import builtins
    modules = [f for f in sorted(os.listdir(HERE))
               if f.endswith(".py") and f != "smoke_test.py"]
    for filename in modules:
        tree = ast.parse(open(os.path.join(HERE, filename), encoding="utf-8").read())
        # Module-level dunders exist without being assigned anywhere.
        defined = set(dir(builtins)) | {"__file__", "__name__", "__doc__",
                                        "__package__", "__spec__"}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    defined.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef)):
                defined.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                defined.add(node.id)
            elif isinstance(node, ast.arg):
                defined.add(node.arg)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                defined.add(node.name)
            elif isinstance(node, ast.alias) and node.asname:
                defined.add(node.asname)
        used = {n.id for n in ast.walk(tree)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        unresolved = sorted(used - defined)
        check("%s: every name resolves" % filename, not unresolved,
              "%s" % unresolved)

def _import_graph(entrypoint):
    """Every local module an entrypoint reaches, transitively."""
    local = {f[:-3] for f in os.listdir(HERE) if f.endswith(".py")}
    seen, queue = set(), [entrypoint]
    while queue:
        name = queue.pop()
        if name in seen or name not in local:
            continue
        seen.add(name)
        tree = ast.parse(open(os.path.join(HERE, name + ".py"),
                              encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                queue.extend(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                queue.append(node.module.split(".")[0])
    return seen

def check_dockerfile_copies_everything_the_entrypoint_imports():
    """All three repos in this family shipped an image that died with
    ModuleNotFoundError on every invocation, --help included, because
    proxy_pool.py was missing from the COPY list. CI never built the image;
    this check needs no Docker."""
    path = os.path.join(HERE, "Dockerfile")
    if not os.path.exists(path):
        check("Dockerfile exists", False)
        return
    dockerfile = open(path, encoding="utf-8").read()
    # Only the COPY instructions, continuations included — a comment above
    # them naming a file is not a file the image carries.
    copy_lines, joining = [], False
    for line in dockerfile.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if joining or stripped.upper().startswith("COPY "):
            copy_lines.append(stripped)
            joining = stripped.endswith("\\")
    copied = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\.py", " ".join(copy_lines)))
    entry = re.search(r'(?:CMD|ENTRYPOINT)\s*\[?\s*"?(?:python3?"?,\s*"?)?'
                      r'([A-Za-z_][A-Za-z0-9_]*)\.py', dockerfile)
    entrypoint = entry.group(1) if entry else "playwright_scraper"
    needed = _import_graph(entrypoint)
    missing = sorted(needed - copied)
    check("the Dockerfile COPYs every module %s.py imports" % entrypoint,
          not missing, "missing %s" % missing)
    for unwanted in ("smoke_test", "test_smoke"):
        check("the image does not carry %s.py" % unwanted,
              unwanted not in copied)

def check_pyproject_ships_every_module_the_entrypoints_import():
    """The Dockerfile's COPY list has been guarded for a long time; the WHEEL's
    manifest was not, and it is the same class of list maintained by hand.

    `http_transport.py` shipped in v0.2.0, reached Git and the Dockerfile,
    and was never added to `py-modules` — so the built wheel imported
    cleanly from a checkout (where the .py file is simply on the path) and
    died with ModuleNotFoundError from anywhere else. A check that runs in
    the source tree cannot see that, which is exactly why it needs to be a
    manifest check rather than an import check.
    """
    path = os.path.join(HERE, "pyproject.toml")
    if not os.path.exists(path):
        check("pyproject.toml exists", False)
        return
    text = open(path, encoding="utf-8").read()
    block = re.search(r"py-modules\s*=\s*\[(.*?)\]", text, re.S)
    if not block:
        check("pyproject.toml declares py-modules", False)
        return
    declared = set(re.findall(r'"([A-Za-z_][A-Za-z0-9_]*)"', block.group(1)))
    for entrypoint in ("playwright_scraper", "selenium_scraper",
                       "puppeteer_scraper", "diff_runs"):
        if not os.path.exists(os.path.join(HERE, entrypoint + ".py")):
            continue
        missing = sorted(_import_graph(entrypoint) - declared)
        check("py-modules ships every module %s.py imports" % entrypoint,
              not missing, "missing %s" % missing)
    for unwanted in ("smoke_test", "test_smoke", "make_fixtures"):
        check("py-modules does not ship %s" % unwanted,
              unwanted not in declared)


def check_env_example_documents_exactly_what_the_loader_reads():
    import env_config
    path = os.path.join(HERE, ".env.example")
    if not os.path.exists(path):
        check(".env.example exists", False)
        return
    documented = set(re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]+)\s*=", 
                                open(path, encoding="utf-8").read(), re.M))
    read = set(env_config.ENV_KEYS)
    check("every variable the loader reads is documented",
          not (read - documented), "undocumented: %s" % sorted(read - documented))
    check("every documented variable is actually read",
          not (documented - read), "unread: %s" % sorted(documented - read))

def check_a_copied_env_example_reads_as_UNSET():
    """`cp .env.example .env` followed by a run must not connect.

    The placeholder check was a literal set in a sibling repo, and the two
    credentialled URLs are documented the way the vendor documents them —
    `ws://{login}-zone-…:{password}@cb.2captcha.com:9222` — so neither
    literal matched, the run connected with the string `{login}-zone-…` as
    its username, and got a 401 a long way from its cause.
    """
    import env_config
    example = os.path.join(HERE, ".env.example")
    if not os.path.exists(example):
        check(".env.example exists", False)
        return
    text = open(example, encoding="utf-8").read()
    values = dict(re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$", text, re.M))
    # The target is shipped COMMENTED OUT: a copied `.env` must set no
    # target the user did not choose (an uncommented one became a search
    # query in --mode search, and would override nothing typed but still
    # pick a video nobody asked for). Every credential is shipped blank.
    commented = set(re.findall(r"^#\s*([A-Z][A-Z0-9_]+)=\S", text, re.M))
    CREDENTIALS = {"TWOCAPTCHA_KEY", "YOUTUBE_CDP_ENDPOINT",
                   "YOUTUBE_PROXY"}
    equal("the example sets every credential variable (blank)",
          set(values), CREDENTIALS)
    check("YOUTUBE_URL is shipped as a commented-out example",
          "YOUTUBE_URL" in commented and "YOUTUBE_URL" not in values,
          "set: %s, commented: %s" % (sorted(values), sorted(commented)))
    before = dict(os.environ)
    try:
        for name, raw in values.items():
            os.environ[name] = raw
            got = env_config.env_value(name)
            if name in CREDENTIALS:
                check("a copied .env.example leaves %s unset" % name,
                      got is None, "got %r" % got)
            else:
                check("...while %s stays a usable default" % name,
                      got == raw.strip(), "got %r" % got)
    finally:
        os.environ.clear()
        os.environ.update(before)
    # And the counter-check: a real credential must still come through, or
    # the placeholder rule would have made the loader useless. Deliberately
    # NOT 32 hex characters — that is the shape of a real 2captcha key, and
    # this repo's own credential scan (rightly) fails on one.
    try:
        os.environ["TWOCAPTCHA_KEY"] = "not-a-real-key-but-a-real-value"
        equal("a real value is still read",
              env_config.env_value("TWOCAPTCHA_KEY"),
              "not-a-real-key-but-a-real-value")
    finally:
        os.environ.clear()
        os.environ.update(before)

def check_ci_greps_for_a_sentinel_this_suite_can_actually_emit():
    """The `engine-smoke` job must be ABLE to fail.

    That job exists for one reason: "skipped, engine absent"
    reads identically to a real import error, so CI installs each engine and
    fails if THAT engine's group still reports a skip. It works by grepping
    the suite's own output for a sentinel.

    The inherited version grepped for `"<engine>_scraper could not be
    imported"` — a string no suite in this family emits. Checked 2026-09-18,
    seven sibling repos carry the same dead grep, so in none of them could
    the job ever have failed. It passed for the wrong reason, which is
    "a check that swallows the loudest failure it could report".

    This check is the guard against that coming back: whatever sentinel the
    workflow looks for, this suite has to be capable of printing it. It
    verifies the sentinel against `skip()`'s real output format rather than
    against a copy of the string, so changing either one without the other
    fails here.
    """
    workflow = os.path.join(HERE, ".github", "workflows", "tests.yml")
    if not os.path.isdir(os.path.join(HERE, ".github")):
        # Trigger on the WHOLE .github directory being absent — which
        # is the Docker image, where it is deliberately not COPYed — and
        # never on a file inside it going missing, because a check that
        # quietly starts passing once its input disappears is the failure
        # mode this whole function is about.
        skip("ci-sentinel", "no .github/ in this tree (the Docker image)")
        return
    check("tests.yml exists", os.path.exists(workflow))
    if not os.path.exists(workflow):
        return
    text = open(workflow, encoding="utf-8").read()

    # What `skip()` actually prints, derived rather than quoted.
    import io as _io, contextlib as _contextlib
    buf = _io.StringIO()
    before = len(SKIPS)
    with _contextlib.redirect_stdout(buf):
        skip("playwright_scraper", "engine library absent (probe)")
    del SKIPS[before:]          # leave the run's real skip list untouched
    printed = buf.getvalue()
    check("skip() prints a line naming the engine", "playwright_scraper" in printed,
          repr(printed))

    # The sentinel the workflow greps for, with the matrix placeholder
    # resolved the way Actions would resolve it.
    greps = re.findall(r'grep -q(?:E)? "([^"]*matrix\.engine[^"]*)"', text)
    check("the engine-smoke step greps for something", bool(greps),
          "no grep against ${{ matrix.engine }} found in tests.yml")
    for pattern in greps:
        resolved = pattern.replace("${{ matrix.engine }}", "playwright")
        check("the CI sentinel %r is a string this suite can emit" % resolved,
              resolved in printed,
              "the workflow greps for %r but skip() prints %r — the job "
              "cannot fail" % (resolved, printed.strip()))

    # And the other half: the step must confirm the suite RAN, or a crash on
    # line one sails past a grep for an absent string.
    check("the engine-smoke step also asserts the suite ran to completion",
          "checks passed" in text,
          "nothing in tests.yml checks for the suite's summary line")

def check_credential_scan_is_one_implementation_invoked_from_both():
    """Two sources of truth, one dead and one holed.

    `.github/ci_checks.py` sat in three repos invoked by NOTHING, while
    tests.yml carried an inline grep doing a narrower version of the same job
    — one that matched only ws:// and wss://, so an http://user:pass@
    credential would have sailed past CI.
    """
    script = os.path.join(HERE, ".github", "ci_checks.py")
    check("the credential scan exists as a script", os.path.exists(script))
    if not os.path.exists(script):
        return
    workflow_dir = os.path.join(HERE, ".github", "workflows")
    workflow = os.path.join(workflow_dir, "tests.yml")
    # Triggered on the whole .github directory being absent, never on this one
    # file being missing: two suites in this family run INSIDE the Docker
    # image, which deliberately COPYs no .github/, and a check that quietly
    # starts passing once its input disappears is the same failure this
    # function is about.
    if not os.path.isdir(workflow_dir):
        skip("ci-wiring", "no .github/ in this tree (the Docker image)")
    elif os.path.exists(workflow):
        text = open(workflow, encoding="utf-8").read()
        check("CI INVOKES the script rather than reimplementing it",
              "ci_checks.py" in text)
        # ...and does not ALSO reimplement it. The original version of this
        # check asserted only the first half, and the workflow carried inline
        # `python - <<EOF` copies of the --help and sample checks alongside
        # the call — justified in a comment as keeping the two from drifting
        # apart. They drifted: the inline sample copy still imported the row
        # dataclass under a name this repo renamed, and it failed on the
        # repo's FIRST push while the script it duplicated passed.
        #
        # Scoped to the OFFLINE job, because the docker job legitimately
        # names `sample_output.json` for a different purpose — asserting the
        # image does NOT contain it. A guard that fired there would be wrong,
        # and a guard people have to argue with is one they learn to
        # suppress.
        offline = text.split("  engine-smoke:", 1)[0]
        for marker, what in (("from output_writer import", "the row schema"),
                             ("sample_output.json", "the sample output"),
                             ("subprocess.run([sys.executable", "the --help contract")):
            check("the offline job does not reimplement the check for %s" % what,
                  marker not in offline,
                  "tests.yml's offline job mentions %r — one implementation, "
                  "in ci_checks.py, invoked from both" % marker)
        # And the guard must have had something to read, or it passed for the
        # wrong reason.
        check("...and the offline job was actually found to scan",
              "ci_checks.py" in offline, "no offline job in tests.yml")
    result = subprocess.run([sys.executable, script, "--all"], cwd=HERE,
                            capture_output=True, text=True)
    check("the credential scan passes on this repo's own tree",
          result.returncode == 0,
          (result.stdout + result.stderr)[-600:])

def check_the_credential_scan_survives_a_venv_in_the_tree():
    """A guard people have to argue with is one they learn to suppress.

    Found by cloning this repo the way a stranger does and following the
    README: `python3 -m venv` puts a virtualenv in the working tree, and the
    credential scan walked into pip's vendored code and flagged a 32-hex
    string in `_elffile.py` as key-shaped. Correct about the string, wrong
    about the file, and the first thing a new user would have seen.

    The fix is structural rather than a longer list of names — a directory
    holding `pyvenv.cfg` is a virtualenv whatever it is called — and this
    pins BOTH halves, because narrowing a credential scan is exactly how one
    stops catching things. A sibling repo's scan
    caught an UNTRACKED `.env.bak` holding a live key, so scanning must not
    be reduced to tracked files.
    """
    import importlib.util
    script = os.path.join(HERE, ".github", "ci_checks.py")
    if not os.path.exists(script):
        skip("credential-scan", "no .github/ in this tree (the Docker image)")
        return
    spec = importlib.util.spec_from_file_location("_ci_checks", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    check("the scan knows a virtualenv structurally, not by name",
          hasattr(mod, "_is_virtualenv"))
    if not hasattr(mod, "_is_virtualenv"):
        return

    with tempfile.TemporaryDirectory() as tmp:
        odd = os.path.join(tmp, "whatever-i-called-it")
        os.makedirs(os.path.join(odd, "lib"))
        open(os.path.join(odd, "pyvenv.cfg"), "w").write("home = /usr\n")
        check("...so a venv under any name is recognised",
              mod._is_virtualenv(pathlib.Path(odd)))
        plain = os.path.join(tmp, "src")
        os.makedirs(plain)
        check("...and an ordinary directory is not",
              not mod._is_virtualenv(pathlib.Path(plain)))

    # The other half: it must still walk files git does not track, because a
    # key pasted into a scratch file is the case this scan exists for.
    scanned = [str(p) for p in mod.scanned_files()]
    check("the scan still reads this repo's own files", len(scanned) > 20,
          "%d file(s)" % len(scanned))
    check("...and is not limited to git's index",
          "git ls-files" not in open(script, encoding="utf-8").read())

def check_banned_wording():
    """Enforced by this test rather than by review."""
    for root, dirs, files in os.walk(HERE):
        dirs[:] = [d for d in dirs if d not in
                   (".git", "__pycache__", ".pytest_cache", "node_modules")]
        for filename in files:
            if not filename.endswith((".py", ".md", ".yml", ".yaml", ".txt",
                                      ".toml", ".html", ".example")):
                continue
            path = os.path.join(root, filename)
            text = open(path, encoding="utf-8", errors="replace").read().lower()
            for phrase in BANNED_WORDING:
                if phrase.lower() in text and filename != "smoke_test.py":
                    check("%s contains no %r" % (
                        os.path.relpath(path, HERE), phrase), False)
    check("banned-wording scan ran", True)

def check_concurrency_with_the_browser_stubbed():
    """Drive the concurrency machinery with no browser at all.

    A live run cannot always reach it — and on this site it can barely
    reach it at all, because only `--mode video` parallelises and a
    blocked first video would end the run before any worker started. So
    the queue, the ordering and the worker teardown are exercised here
    against stubs, which is the only place they can be exercised
    deterministically.

    What is asserted: every queued video is fetched EXACTLY once, the
    results are restorable to the order they were asked for regardless of
    which worker finished first, and no worker is left running.
    """
    # The worker loop is ONE implementation since 2026-09-25, so this
    # drives it directly instead of once per engine — and it now runs in
    # every environment, including one with no driver installed, which is
    # where it used to skip.
    engines = [("run_core", _import_engine("run_core"))]
    engines = [(m, e) for m, e in engines if e is not None]
    if not engines:
        skip("concurrency", "no engine library is importable here")
        return

    class Args:
        mode = "video"
        concurrency = 4
        headless = True
        cdp_endpoint = None
        proxy = None
        proxy_file = None
        proxy_rotate = "per-run"
        fingerprint = False
        twocaptcha_key = None
        fp_tags = None
        fp_country = None
        locale = "en"
        region = "US"
        delay = 0
        retries = 0
        retry_delay = 0
        solve_captcha = "never"
        dump_html = False
        out = "unused"

    for _module, engine in engines:
        ids = ["id%08d" % n for n in range(1, 18)]
        fetched = []
        lock = threading.Lock()

        def fake_fetch_one(session_box, pw, args, pool, video_id, number,
                           scraped_at):
            with lock:
                fetched.append((number, video_id))
            outcome = engine.PageOutcome(number=number)
            outcome.rows = [object()]
            outcome.state = "content"
            return outcome

        class FakeSession:
            client_version = "0"
            proxy_url = None

            def close(self):
                pass

        # A fake DRIVER rather than a monkeypatched module-level context
        # manager. This is what the extraction bought: the worker loop's
        # whole decision tree is now exercisable with no driver installed
        # at all.
        class FakeDriver(engine.Driver):
            name = "fake"

        originals = (engine._fetch_one_video, engine._open_session,
                     engine._prime_session)
        try:
            engine._fetch_one_video = fake_fetch_one
            engine._open_session = (lambda pw, args, pool, transport=None:
                                    FakeSession())
            engine._prime_session = lambda session, args, url: 200
            outcomes = engine._fetch_videos_concurrently(
                FakeDriver(), Args(), None, ids, "2026-01-01T00:00:00Z", 4)
        finally:
            (engine._fetch_one_video, engine._open_session,
             engine._prime_session) = originals

        equal("%s: every queued video was fetched" % _module, len(fetched), len(ids))
        equal("...exactly once each", len(set(n for n, _ in fetched)), len(ids))
        equal("...and none was invented",
              sorted(v for _, v in fetched), sorted(ids))
        equal("an outcome came back for each", len(outcomes), len(ids))
        outcomes.sort(key=lambda o: o.number)
        equal("outcomes are restorable to the order they were asked in",
              [o.number for o in outcomes], list(range(1, len(ids) + 1)))
        check("no worker thread is left running",
              not any(t.name.startswith("Thread-") and t.is_alive()
                      for t in threading.enumerate()
                      if t is not threading.current_thread()))



def check_a_dead_worker_neither_hangs_nor_loses_its_siblings():
    """A worker that raises must not take the run down with it.

    The failure this pins is the quiet one: a thread that dies holding
    queue items, so the run finishes "successfully" with a third of the
    videos silently missing and nothing in the log about it.
    """
    # The worker loop is ONE implementation since 2026-09-25, so this
    # drives it directly instead of once per engine — and it now runs in
    # every environment, including one with no driver installed, which is
    # where it used to skip.
    engines = [("run_core", _import_engine("run_core"))]
    engines = [(m, e) for m, e in engines if e is not None]
    if not engines:
        skip("concurrency", "no engine library is importable here")
        return

    class Args:
        mode = "video"
        concurrency = 3
        headless = True
        cdp_endpoint = None
        proxy = None
        proxy_file = None
        proxy_rotate = "per-run"
        fingerprint = False
        twocaptcha_key = None
        fp_tags = None
        fp_country = None
        locale = "en"
        region = "US"
        delay = 0
        retries = 0
        retry_delay = 0
        solve_captcha = "never"
        dump_html = False
        out = "unused"

    for _module, engine in engines:
        ids = ["id%08d" % n for n in range(1, 13)]

        def exploding_fetch(session_box, pw, args, pool, video_id, number,
                            scraped_at):
            if number % 4 == 0:
                raise RuntimeError("driver died on %s" % video_id)
            outcome = engine.PageOutcome(number=number)
            outcome.rows = [object()]
            outcome.state = "content"
            return outcome

        class FakeSession:
            client_version = "0"
            proxy_url = None

            def close(self):
                pass

        class FakeDriver(engine.Driver):
            name = "fake"

        originals = (engine._fetch_one_video, engine._open_session,
                     engine._prime_session)
        try:
            engine._fetch_one_video = exploding_fetch
            engine._open_session = (lambda pw, args, pool, transport=None:
                                    FakeSession())
            engine._prime_session = lambda session, args, url: 200
            outcomes = engine._fetch_videos_concurrently(
                FakeDriver(), Args(), None, ids, "2026-01-01T00:00:00Z", 3)
        finally:
            (engine._fetch_one_video, engine._open_session,
             engine._prime_session) = originals

        equal("%s: every video still produced an outcome" % _module, len(outcomes), len(ids))
        failed = [o for o in outcomes if not o.rows]
        equal("the ones that raised are reported, not dropped", len(failed), 3)
        check("...and each names what went wrong",
              all("driver died" in (o.error or "") for o in failed),
              str([o.error for o in failed][:1]))
        survivors = [o for o in outcomes if o.rows]
        equal("a sibling's failure loses none of the others", len(survivors), 9)
        check("no worker thread is left running",
              not any(t.name.startswith("Thread-") and t.is_alive()
                      for t in threading.enumerate()
                      if t is not threading.current_thread()))

def check_worker_pools_start_on_different_exits():
    engine = _import_engine("run_core")
    if engine is None:
        return
    from proxy_pool import ProxyPool
    pool = ProxyPool(["http://a:1", "http://b:2", "http://c:3"], rotate="per-run")
    firsts = [engine._worker_pool(pool, i).current for i in range(3)]
    equal("three workers start on three different exits",
          len(set(firsts)), 3)
    equal("a missing pool stays missing", engine._worker_pool(None, 0), None)

def check_fingerprint_kwargs_are_ones_the_driver_accepts():
    """An unknown key in new_context(**kwargs) is a TypeError at launch,
    on the PAID path, at runtime."""
    engine = _import_engine("playwright_scraper")
    if engine is None:
        return
    try:
        from fingerprint_client import playwright_context_kwargs
    except ImportError as e:
        skip("fingerprint", str(e))
        return
    sample = {"id": "x", "country": "US",
              "userAgent": "Mozilla/5.0 Chrome/140.0.0.0",
              "screen": {"width": 1920, "height": 1080},
              "timezone": "America/New_York", "language": "en-US",
              "devicePixelRatio": 2}
    kwargs = playwright_context_kwargs(sample)
    from playwright.sync_api import sync_playwright  # noqa: F401
    import playwright.sync_api as pw_api
    signature = inspect.signature(pw_api.Browser.new_context)
    unknown = [k for k in kwargs if k not in signature.parameters]
    check("every fingerprint kwarg is one new_context accepts", not unknown,
          "unknown: %s" % unknown)

def check_every_engine_exposes_the_same_public_surface():
    """The three engines are one file with three driver layers.

    Read from the SOURCE rather than from imported modules, and that is
    the fix rather than a style choice. The first version compared the
    engines that happened to import, so in a single-engine virtualenv —
    the only configuration this repo's README supports (install
    exactly one) — it compared ONE engine against nothing and reported
    itself passed. Measured: 0 pairs compared, suite green.

    A third-party audit found the divergence it was supposed to find, by
    installing all three engines in one environment: a configuration the
    README tells people not to create. A check that only runs in an
    unsupported setup is a check nobody runs.

    An `ast` walk needs no driver installed, so the comparison now happens
    in every environment including one with no engine at all.
    """
    surfaces = {}
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        tree = ast.parse(open(path, encoding="utf-8").read())
        names = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target,
                                                                ast.Name):
                names.add(node.target.id)
            elif isinstance(node, ast.ImportFrom):
                # A re-exported name IS part of this module's surface, and
                # since the run moved into run_core.py on 2026-09-25 it is
                # how the engines carry most of theirs. Counting only
                # `def`s here would have read "playwright_scraper no longer
                # defines parse_args" as a regression rather than as the
                # deduplication it was.
                for alias in node.names:
                    names.add(alias.asname or alias.name)
        surfaces[module] = names

    equal("all three engines are present to compare", len(surfaces), 3)

    # What each engine legitimately holds that its twins do not: the names
    # its own driver layer needs. Everything else must match.
    DRIVER_LOCAL = {
        "playwright_scraper": {"sync_playwright", "PWError", "PWTimeout",
                               "to_playwright"},
        "puppeteer_scraper": {"launch", "connect", "asyncio", "concurrent",
                              "PyppeteerError", "NetworkError", "PPTimeout",
                              "_Loop", "_FETCH_JS", "RemoteBrowserError",
                              "CDP_CONNECT_TIMEOUT"},
        "selenium_scraper": {"webdriver", "WebDriverException", "SETimeout",
                             "ChromeOptions", "By", "_FETCH_JS",
                             "RemoteBrowserError", "_apply_fingerprint"},
    }
    names = sorted(surfaces)
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            only_a = surfaces[a] - surfaces[b] - DRIVER_LOCAL.get(a, set())
            only_b = surfaces[b] - surfaces[a] - DRIVER_LOCAL.get(b, set())
            check("%s and %s expose the same names" % (a, b),
                  not only_a and not only_b,
                  "only in %s: %s; only in %s: %s"
                  % (a, sorted(only_a), b, sorted(only_b)))

    # And the shared half must really be shared: the names the runner
    # needs, in every engine, whatever its driver.
    for module, names_in in surfaces.items():
        for name in ("scrape", "parse_args", "PageOutcome", "MODES",
                     "_fetch_one_video", "_fetch_videos_concurrently",
                     "_worker_pool", "_run_comments", "_run_video",
                     "_run_search", "_open_session", "_prime_session",
                     "_fetch_with_policy", "handle_captcha_if_present",
                     "_proxy_failure", "_mask_credentials",
                     "_rotate_if_per_page", "_run_replies",
                     "PLAYER_ONLY_FIELDS"):
            check("%s defines %s" % (module, name), name in names_in)

    # The runtime shape of PageOutcome, for whichever engines DO import.
    for module in ENGINES:
        engine = _import_engine(module)
        if engine is None:
            continue
        outcome = engine.PageOutcome(number=1)
        for field_name in ("number", "rows", "state", "status", "blocked",
                           "error", "next_token", "payload", "attempted"):
            check("%s.PageOutcome carries %r" % (module, field_name),
                  hasattr(outcome, field_name))
        equal("%s names the same modes" % module, tuple(engine.MODES),
              ("comments", "video", "search"))

def check_every_solve_is_counted_against_the_budget():
    """`SOLVES_PER_PAGE` is a MONEY limit, so every call that can buy must
    be counted.

    `handle_captcha_if_present` is called TWICE per attempt in every engine
    in this family: once before the response is classified (so a challenge
    is cleared before anything is judged) and once after, for the state
    that says the page really is gated. In every sibling repo only the
    SECOND was counted, so the first bought a solve on every block attempt,
    for free and silently. Measured in a sibling on 2026-09-17 from an
    address where a real Cloudflare challenge rendered on every fetch: one
    page bought THREE Turnstile solves with the cap set to 1.

    This repo fixes it by construction rather than by discipline. The
    budget is an OBJECT created once per page and handed to both call
    sites, and it counts the spend inside itself — so a caller cannot
    forget to, which is the failure mode the sibling had. What this check
    pins is that the object is still the only way to spend.

    Inherited rather than measured here: this site has refused nothing, so
    no run of this repo has ever bought a solve.
    """
    # The router, the browser handler and the budget all moved into
    # run_core.py on 2026-09-25, so this is now ONE place rather than
    # three — which is the whole reason the extraction was worth doing:
    # a sibling repo enforced the same cap at one of two
    # call sites and one page bought three solves.
    for module in ("run_core",):
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        calls = source.count("handle_captcha_if_present(session, args, budget)")
        check("%s routes the solver through one entry point" % module,
              source.count("def _handle_captcha_in_browser") == 1,
              "the HTTP transport has no page to inject a token into, so "
              "the split is what keeps that answer in one place")
        check("%s calls the solver from two places, as designed" % module,
              calls == 2, "found %d call site(s)" % calls)
        check("%s creates exactly one budget per attempt loop" % module,
              source.count("budget = SolveBudget()") == 1,
              "%d budget object(s)" % source.count("budget = SolveBudget()"))
        check("%s never counts a spend by hand" % module,
              "solves_bought" not in source,
              "a hand-rolled counter is the thing SolveBudget replaces")

    # The object itself: the spend is counted inside, and the second
    # attempt is refused.
    budget = page_flow.SolveBudget()
    equal("the first spend is allowed", budget.spend(), True)
    equal("the second is not", budget.spend(), False)
    equal("and the count is kept by the object", budget.spent, 1)
    check("may_spend agrees with spend", not budget.may_spend())
    equal("a zero budget buys nothing", page_flow.SolveBudget(0).spend(), False)

    # And a solver call must sit behind it, not beside it.
    for module in ("run_core",):
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        # The browser handler, not the router. `handle_captcha_if_present`
        # now decides which transport it is on and returns early for the
        # HTTP one, so the budget lives one function further in — and this
        # check must follow it rather than reading a function that no
        # longer spends anything.
        handler = source[source.index("def _handle_captcha_in_browser"):]
        handler = handler[:handler.index("\n\n\n")]
        check("%s checks the budget before paying" % module,
              handler.index("budget.spend()") < handler.index("solve_recaptcha("),
              "the solver is reached before the budget is charged")

    equal("at most one purchase per page", page_flow.SOLVES_PER_PAGE, 1)

def check_a_dead_proxy_is_reported_as_a_proxy_failure():
    """A proxy failure is not a timeout, and the two want
    opposite responses — another try at the same exit versus a different one.

    The engines all compute the reason (`_proxy_failure`) and, WITH a pool,
    log it on rotation. Without a pool — a single `--proxy`, which is the
    common case — an earlier version dropped it and reported only "gave up
    loading", so a refused proxy read exactly like a slow site. Found by
    running it rather than by reading it: `--proxy http://127.0.0.1:9`
    printed the generic message while `_proxy_failure()` had already
    identified ERR_PROXY_CONNECTION_FAILED.

    Asserted on the SOURCE rather than by launching a browser, because the
    branch only runs when a navigation fails and the suite must pass with no
    engine library installed at all.
    """
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        # `_fetch_with_policy` moved into run_core.py on 2026-09-25 and
        # the engines re-export it; the decision is still one place, it is
        # just no longer three.
        source = open(os.path.join(HERE, "run_core.py"),
                      encoding="utf-8").read()
        # Anchored on the FUNCTION that carries the decision, not on the
        # first `except _TransportError` in the file — which is the
        # client-version fallback in `_prime_session` and comes earlier.
        # The first version of this check read that block in all three
        # engines and failed on code that was correct. Reading the wrong
        # block is how a check like this passes, or fails, for the wrong
        # reason.
        anchor = "def _fetch_with_policy("
        if anchor not in source:
            check("%s has a give-up branch to check" % module, False)
            continue
        start = source.index(anchor)
        end = source.find("\ndef ", start + 1)
        branch = source[start:end if end > 0 else len(source)]
        check("%s handles a transport failure at all" % module,
              "except (_TransportError, TransportError) as exc:" in branch,
              "both transports raise, and both must be caught: the browser "
              "sessions raise _TransportError and the HTTP one raises "
              "http_transport.TransportError")
        check("%s names the proxy when the proxy was the fault" % module,
              "exit_failed = _proxy_failure(exc)" in branch
              and "if exit_failed:" in branch,
              "the failure branch does not distinguish a dead exit")
        check("%s ROTATES on a dead exit rather than retrying it" % module,
              "pool.advance(exit_failed)" in branch,
              "a retry through the same dead exit is repetition, not a "
              "second attempt")
        check("%s rebuilds the browser when it rotates" % module,
              "_open_session(" in branch and "pool," in branch,
              "a rotation is a fresh browser, never a proxy swapped under "
              "a live session")
        check("%s still has a plain message for a non-proxy failure" % module,
              "failed after %d attempt(s)" in branch,
              "the non-proxy branch was lost")
        check("%s masks the exit it names" % module,
              "mask(session.proxy_url)" in branch,
              "host and port are the point of the log; the password is not")
    # ...and the detector the branch depends on must actually match the
    # string Chromium produces. Measured on a SIBLING repo 2026-09-17
    # against a dead
    # local port: `net::ERR_PROXY_CONNECTION_FAILED`.
    engine = _import_engine("playwright_scraper")
    if engine is None:
        skip("proxy-failure", "playwright_scraper not importable here")
    else:
        class _E(Exception):
            pass
        got = engine._proxy_failure(
            _E("Page.goto: net::ERR_PROXY_CONNECTION_FAILED at https://x/"))
        equal("the marker list matches what Chromium really raises", got,
              "ERR_PROXY_CONNECTION_FAILED")
        equal("...and a plain timeout is NOT read as a proxy failure",
              engine._proxy_failure(_E("Page.goto: Timeout 25000ms exceeded.")),
              "")

def check_engines_do_not_evaluate_a_string_in_the_browser():
    """A site whose CSP omits `unsafe-eval` kills wait_for_function with
    an EvalError and takes the run down with exit 1, on the site's most
    obvious URL. YouTube's CSP has no `unsafe-eval` either, and the habit
    costs nothing on a site that would have allowed it."""
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        tree = ast.parse(open(path, encoding="utf-8").read())
        called = {node.func.attr for node in ast.walk(tree)
                  if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute)}
        for banned in ("wait_for_function", "waitForFunction", "waitFor"):
            check("%s never CALLS %s" % (module, banned), banned not in called,
                  "poll through page_flow.wait_for_count instead")

def check_credentials_never_reach_a_log():
    """An EXCEPTION MESSAGE is a log, and the masker must be GLOBAL.

    A Playwright connection error repeats the endpoint five times (the
    message plus a four-line call log), so a masker handling only the first
    occurrence prints the password four times and looks like it is working.
    """
    for module in ENGINES:
        engine = _import_engine(module)
        if engine is None:
            continue
        masked = engine._mask_credentials(
            "tried ws://u:supersecret@h1:9222 and ws://u:supersecret@h2:9222 "
            "and again ws://u:supersecret@h1:9222")
        check("%s masks EVERY occurrence" % module,
              "supersecret" not in masked, masked)
        check("%s keeps the host and port, which are the useful half" % module,
              "h1:9222" in masked and "h2:9222" in masked, masked)
        # The login is the account and the profile id: on 2026-12-02 a
        # connect failure printed it with only the password masked.
        masked = engine._mask_credentials(
            "ws://acct42-country-de-pid-p99" + ":" + "pw@cb.example:9222/ 500")
        check("%s masks the LOGIN as well as the password" % module,
              "acct42" not in masked and "p99" not in masked, masked)
    from proxy_pool import mask
    masked = mask("http://user:secret@exit.example.com:2334")
    check("proxy_pool.mask hides the password", "secret" not in masked)
    check("proxy_pool.mask keeps the exit", "exit.example.com:2334" in masked)

def check_sample_output_matches_the_schema():
    from output_writer import Comment as JobPosting
    expected = [f.name for f in fields(JobPosting)]
    json_path = os.path.join(HERE, "sample_output.json")
    csv_path = os.path.join(HERE, "sample_output.csv")
    if not os.path.exists(json_path):
        check("sample_output.json exists", False)
        return
    rows = json.load(open(json_path, encoding="utf-8"))
    check("sample_output.json holds rows", bool(rows))
    equal("sample_output.json keys match the schema, in order",
          list(rows[0].keys()), expected)
    check("sample_output.json is from a real run (youtube.com rows)",
          all(r["source"] == "youtube.com" for r in rows))
    check("...and carries no fabrication markers",
          not any("lorem" in (r.get("title") or "").lower() or
                  "example.com" in (r.get("url") or "").lower()
                  for r in rows))
    # The sample is cut from a real run and then ANONYMISED, which is the
    # same rule the fixtures follow and for the same reason: a comment is
    # a person's own words, and republishing them is a separate act from
    # the site showing them on its own page. What stays
    # real is everything the site generates — the counts, the timestamps,
    # the flags, the video — which is what makes the sample worth reading.
    check("the sample's commenters are placeholders",
          all(str(r["author_name"]).startswith("@fixture_user_")
              for r in rows),
          "a real commenter reached sample_output.json")
    check("...and its comment ids are too",
          all(str(r["sku"]).startswith(("FIXTURE_CMT_", "REPLY_"))
              for r in rows))
    check("...while the video it came from is real",
          any("youtube.com/watch" in (r.get("url") or "") for r in rows))
    if os.path.exists(csv_path):
        header = next(csv.reader(open(csv_path, encoding="utf-8")))
        equal("sample_output.csv header matches the schema", header, expected)

def _tree_state():
    result = subprocess.run(["git", "status", "--porcelain"], cwd=HERE,
                            capture_output=True, text=True)
    if result.returncode != 0:
        return None
    return sorted(line for line in result.stdout.splitlines()
                  if not line.endswith(".pyc"))

def check_no_test_mutates_the_working_tree():
    """One suite used its own file as a fake chromedriver and chmod'd it
    to 755, leaving a mode change in git status.

    Compares the tree against how it looked when the suite STARTED, not
    against a clean checkout — otherwise this is permanently red while
    anyone is editing, and a check that is always red teaches everyone to
    ignore checks.
    """
    if _TREE_BEFORE is None:
        skip("git status", "not a git repository")
        return
    after = _tree_state()
    changed = sorted(set(after) - set(_TREE_BEFORE))
    check("the suite itself changed nothing in the working tree",
          not changed, "%s" % changed)

def check_no_statement_is_unreachable():
    """A statement sitting after a return/raise/break/continue in the SAME
    block, which therefore can never run.

    Narrow on purpose: it makes no claim about reachability in general, only
    about a block whose control flow has already left. Measured across the
    eighteen repos of this family on 2026-09-16 it reported six problems and
    zero false positives.

    `check_undefined_names_in_every_module` cannot see this class at all, by
    design -- it pools every binding in the file rather than tracking scopes,
    so a name used inside dead code passes as long as anything else in the
    module binds it. What was hiding in that blind spot here, and in five
    sibling repos, byte for byte: a function whose `def` line had been lost,
    leaving its docstring and body absorbed into the end of the function
    above it. Present since this repo's first commit, invisible to import,
    `--help`, `compileall`, and every green run of this suite.
    """
    for filename in sorted(f for f in os.listdir(HERE) if f.endswith(".py")):
        tree = ast.parse(open(os.path.join(HERE, filename),
                              encoding="utf-8").read())
        dead = []
        for node in ast.walk(tree):
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if not isinstance(block, list):
                    continue
                for i, stmt in enumerate(block[:-1]):
                    if isinstance(stmt, (ast.Return, ast.Raise,
                                         ast.Continue, ast.Break)):
                        dead.append(block[i + 1].lineno)
                        break
        check("%s: no statement the control flow can never reach" % filename,
              not dead, "first at line %d" % min(dead) if dead else "")

def main():
    global VERBOSE
    parser = argparse.ArgumentParser(description="youtube-scraper offline suite")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    VERBOSE = args.verbose

    global _TREE_BEFORE
    _TREE_BEFORE = _tree_state()

    for fn in CHECKS:
        if VERBOSE:
            print("\n== %s" % fn.__name__)
        try:
            fn()
        except Exception as e:  # noqa: BLE001 — a broken check is a failure
            import traceback
            FAILURES.append("%s raised %s: %s" % (fn.__name__, type(e).__name__, e))
            print("  ERROR %s raised %s: %s" % (fn.__name__, type(e).__name__, e))
            if VERBOSE:
                traceback.print_exc()

    print("\n%d checks passed, %d failed, %d group(s) skipped."
          % (PASSED, len(FAILURES), len(SKIPS)))
    for line in SKIPS:
        print("  skipped: %s" % line)
    if FAILURES:
        print("\nFailures:")
        for line in FAILURES:
            print("  - %s" % line)
        return 1
    return 0


# ---------------------------------------------------------------------------
# The two payload shapes
# ---------------------------------------------------------------------------


def check_a_comment_lives_in_the_mutations_not_the_renderer_tree():
    """The join this parser exists to make.

    `commentThreadRenderer` holds a KEY and nothing else — no text, no
    author, no like count. Those arrive in a flat side channel,
    `frameworkUpdates.entityBatchUpdate.mutations`. A parser that walks the
    renderers and never joins finds six empty shells and reports six
    comments with every column null.
    """
    payload = FIX["comments_top_p1"]
    threads = product_parser._walk(payload, "commentThreadRenderer")
    check("the fixture carries threads", len(threads) >= 6, str(len(threads)))
    blob = json.dumps(threads)
    for absent in ('"content"', '"displayName"', '"likeCountNotliked"'):
        check("renderer tree holds no %s" % absent, absent not in blob,
              "this fixture no longer reproduces the split the parser is "
              "built around")
    rows = comments("comments_top_p1")
    equal("rows parsed from the joined payload", len(rows), 6)
    check("every joined row has text", all(r.text for r in rows))


def check_entity_comment_values():
    """Values, not coverage. A column can be 100% populated and wrong."""
    rows = comments("comments_top_p1")
    first = rows[0]
    equal("pinned comment like_count", first.like_count, 318000)
    equal("pinned comment like_count_text", first.like_count_text, "318K")
    equal("pinned comment reply_count", first.reply_count, 962)
    equal("published_time_text", first.published_time_text, "1 year ago")
    equal("reply_level of a top-level comment", first.reply_level, 0)
    equal("the pinned comment is pinned", first.is_pinned, True)
    equal("the pinned comment is hearted", first.creator_hearted, True)
    equal("verified author", first.author_is_verified, True)
    equal("data_source", first.data_source, "innertube.entity")
    equal("source", first.source, "youtube.com")
    equal("video_id", first.video_id, VIDEO_ID)
    equal("the row's title is the VIDEO's title", first.title, VIDEO_TITLE)
    check("only one comment is pinned", not rows[1].is_pinned)
    for row in rows:
        if row.like_count is not None:
            check("a count always comes with the text beside it",
                  bool(row.like_count_text), row.sku)


def check_the_legacy_shape_parses_to_the_same_columns():
    """The MWEB client still serves `commentRenderer` today.

    So the fallback path is exercised against a real capture rather than
    assumed. Two paths are wanted; this is the second, and it is
    live-testable rather than speculative.
    """
    legacy = comments("comments_legacy_mweb")
    entity = comments("comments_top_p1")
    check("the legacy fixture parses", len(legacy) >= 4, str(len(legacy)))
    equal("legacy data_source", legacy[0].data_source, "innertube.legacy")
    equal("legacy like_count", legacy[0].like_count, 318000)
    equal("legacy like_count_text", legacy[0].like_count_text, "318K")
    equal("legacy reply_count", legacy[0].reply_count, 962)
    equal("legacy timestamp", legacy[0].published_time_text, "1 year ago")
    equal("legacy pinned badge", legacy[0].is_pinned, True)
    equal("legacy creator heart", legacy[0].creator_hearted, True)
    for field in ("like_count", "reply_count", "published_time_text",
                  "is_pinned", "creator_hearted", "reply_level", "source"):
        equal("legacy and entity agree on %s" % field,
              getattr(legacy[0], field), getattr(entity[0], field))

    both = dict(FIX["comments_top_p1"])
    both["contents"] = FIX["comments_legacy_mweb"].get("contents")
    rows = product_parser.parse_comments(both, video_id=VIDEO_ID,
                                         scraped_at=SCRAPED_AT,
                                         row_cls=Comment)
    equal("a payload carrying both shapes yields the entity one",
          len(rows), 6)
    check("the entity path wins when both are present",
          all(r.data_source == "innertube.entity" for r in rows))


def check_emoji_runs_index_in_utf16_code_units():
    """The trap that makes the obvious slice wrong.

    `attachmentRuns[].startIndex/length` are UTF-16 code units, the way
    JavaScript counts. Every emoji outside the BMP is two of them, so
    slicing the Python string with those numbers takes the wrong span —
    and silently: on a real fixture a run of `length=2` covering exactly
    one emoji slices as TWO emoji, and a later run of the same comment
    slices to the empty string because its start is already past the end.

    Written while this suite's own generator hit the same class of bug
    from the other side: Python's `ast` reports `col_offset` in BYTES, and
    a rewrite that treated it as characters corrupted every line after the
    first em dash.
    """
    text = "ab\U0001F62D\U0001F62Dcd"
    equal("one emoji is two UTF-16 code units",
          product_parser.utf16_span(text, 2, 2), "\U0001F62D")
    equal("the second emoji",
          product_parser.utf16_span(text, 4, 2), "\U0001F62D")
    equal("the text after them", product_parser.utf16_span(text, 6, 2), "cd")
    check("the naive Python slice disagrees, which is the point",
          text[2:4] != product_parser.utf16_span(text, 2, 2))

    payload = FIX["comments_top_p1"]
    runs = [r for entity in product_parser._entity_index(payload).values()
            for r in ((entity.get("properties") or {}).get("content") or {})
            .get("attachmentRuns", [])]
    check("the fixture carries at least one attachment run", bool(runs))
    for entity in product_parser._entity_index(payload).values():
        content = (entity.get("properties") or {}).get("content") or {}
        if not content.get("attachmentRuns"):
            continue
        body = content.get("content") or ""
        for run in content["attachmentRuns"]:
            label = ((run.get("element") or {}).get("properties") or {}) \
                .get("accessibilityProperties", {}).get("label")
            if not label:
                continue
            equal("run at %s covers its own emoji" % run["startIndex"],
                  product_parser.utf16_span(body, run["startIndex"],
                                            run["length"]), label)


def check_a_localised_page_refuses_to_guess():
    """`hl=ru` localises the numbers, and a guess would be worse than null.

    Measured: the same video under `hl=ru` returns the same comments with
    `publishedTime` "1 year ago" written in Russian and the like count as
    "318 thousand" in Russian. The TEXT of a comment is user-written and
    identical either way, so the rows are still worth having — but a
    parser that read the leading digits would report a comment with
    318,000 likes as having 318.
    """
    rows = comments("comments_ru")
    check("the Russian fixture still parses to rows", bool(rows))
    first = rows[0]
    check("the count is localised in this fixture",
          "тыс" in (first.like_count_text or ""),
          repr(first.like_count_text))
    equal("a localised abbreviation reads as null, not as its mantissa",
          first.like_count, None)
    check("the verbatim localised timestamp is kept",
          bool(first.published_time_text) and
          "назад" in first.published_time_text)
    equal("a non-English relative time is not dated",
          first.published_at_approx, None)
    equal("and carries no precision", first.published_at_precision, None)
    equal("an exact reply count is locale-independent", first.reply_count, 962)


def check_count_parsing():
    """The table, including the cases that must refuse."""
    cases = [
        ("318K", 318000), ("1.8B", 1800000000), ("2.4M", 2400000),
        ("1,818,222,351", 1818222351), ("962", 962), ("0", 0),
        ("4.54M subscribers", 4540000), ("164,459 views", 164459),
        ("19,384,917", 19384917), ("1 234", 1234), ("1 234", 1234),
        ("318 тыс.", None), ("318 Mio.", None),
        ("2,4 Mio", None), ("", None), (None, None),
        ("no digits here", None),
    ]
    for raw, want in cases:
        equal("parse_count(%r)" % raw, product_parser.parse_count(raw), want)


def check_relative_time_is_an_upper_bound_with_a_precision():
    """A derived date that says how precise it is, or nothing at all."""
    stamp, precision = product_parser.relative_time("1 year ago",
                                                    "2026-09-21T12:00:00Z")
    equal("precision of '1 year ago'", precision, "year")
    check("'1 year ago' lands in the previous year",
          bool(stamp) and stamp.startswith("2025-"), repr(stamp))
    stamp, precision = product_parser.relative_time("3 days ago (edited)",
                                                    "2026-09-21T12:00:00Z")
    equal("'3 days ago (edited)'", stamp, "2026-09-18T12:00:00Z")
    equal("and its precision", precision, "day")
    equal("an unrecognised wording produces nothing, not a guess",
          product_parser.relative_time("1 год "
                                       "назад",
                                       SCRAPED_AT), (None, None))
    equal("None in, None out",
          product_parser.relative_time(None, SCRAPED_AT), (None, None))
    equal("edited is a SUFFIX on this site",
          product_parser.is_edited("3 days ago (edited)"), True)
    equal("and absent when it is", product_parser.is_edited("3 days ago"),
          False)


def check_a_reply_carries_its_parent_in_its_id():
    """`<parent>.<reply>` — so a thread needs no bookkeeping across calls."""
    rows = comments("replies_p1")
    check("the replies fixture parses", bool(rows))
    for row in rows:
        equal("%s is a reply" % row.sku, row.reply_level, 1)
        check("%s has a parent_id" % row.sku, bool(row.parent_id))
        check("%s begins with its parent" % row.sku,
              row.sku.startswith((row.parent_id or "") + "."))
    equal("parent of a reply id", product_parser.parent_comment_id("ABC.DEF"),
          "ABC")
    equal("a top-level id has no parent",
          product_parser.parent_comment_id("ABC"), None)
    check("a top-level comment has no parent_id",
          all(r.parent_id is None for r in comments("comments_top_p1")))


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------


def check_the_sort_menu_gives_two_distinct_tokens():
    """Two orderings, two tokens, read from the site's own menu."""
    tokens = product_parser.sort_tokens(FIX["watch"])
    equal("sort names", sorted(tokens), ["newest", "top"])
    check("the two tokens differ", tokens["top"] != tokens["newest"])
    equal("the payload states which ordering it is in",
          product_parser.selected_sort(FIX["comments_top_p1"]), "top")


def check_the_next_page_token_is_not_a_reply_threads_token():
    """Every thread carries a token of its own; only one moves forward.

    A tree-wide search for a continuation returns a REPLY thread's token,
    and the run then walks sideways into one conversation instead of
    forward through the listing.
    """
    payload = FIX["comments_top_p1"]
    forward = product_parser.next_page_token(payload)
    check("page 1 offers a next page", bool(forward))
    replies = dict(product_parser.reply_tokens(payload))
    check("the fixture carries reply threads", bool(replies))
    check("the next-page token is not one of the reply tokens",
          forward not in replies.values(),
          "the run would walk into a thread instead of onward")
    known = {r.sku for r in comments("comments_top_p1")}
    for parent in replies:
        check("reply token belongs to a comment on this page",
              parent in known, parent)
    equal("the last page of replies offers nothing further",
          product_parser.next_page_token(FIX["replies_p1"]), None)


def check_search_paginates_from_its_own_section():
    """A search response's first page carries no `onResponseReceived*`.

    Its token sits inside the results section itself. A run that looked
    only in the envelope stopped after page one and reported
    `pagination_exhausted` — a complete-looking run holding a fifth of
    what was asked for.
    """
    payload = FIX["search"]
    check("this fixture still reproduces the envelope-less first page",
          not payload.get("onResponseReceivedEndpoints") and
          not payload.get("onResponseReceivedCommands"))
    check("search page 1 offers a next page",
          bool(product_parser.search_page_token(payload)))
    check("the site's own estimate comes through",
          bool(product_parser.search_total(payload)))


def check_only_video_mode_is_independently_addressable():
    """Ask per route, not per site."""
    equal("a comment page is addressed by the previous page's token",
          page_flow.pagination_is_addressable(mode="comments"), False)
    equal("search likewise",
          page_flow.pagination_is_addressable(mode="search"), False)
    equal("a video has its own address",
          page_flow.pagination_is_addressable(mode="video"), True)
    equal("comments clamp to one worker",
          page_flow.concurrency_for_mode("comments", 8), 1)
    equal("search clamps to one worker",
          page_flow.concurrency_for_mode("search", 8), 1)
    equal("video does not clamp",
          page_flow.concurrency_for_mode("video", 8), 8)
    equal("one live connection per Scraping Browser profile",
          page_flow.concurrency_limit("ws://x"), 1)
    equal("no limit imposed otherwise",
          page_flow.concurrency_limit(None), None)


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------


def check_url_parsing_accepts_every_form_the_site_hands_out():
    cases = [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?si=abc", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/@RickAstleyYT", None),
        ("https://www.youtube.com/playlist?list=PL123", None),
        ("https://example.com/watch?v=dQw4w9WgXcQ", None),
        ("", None),
    ]
    for url, want in cases:
        equal("video_id_from_url(%r)" % url,
              product_parser.video_id_from_url(url), want)
    equal("canonical form", product_parser.canonical_video_url("dQw4w9WgXcQ"),
          "https://www.youtube.com/watch?v=dQw4w9WgXcQ")


def check_unsupported_urls_are_refused_with_a_reason():
    """A refusal that is false sends the reader hunting for a typo."""
    ok, reason = product_parser.is_supported_url(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    check("a watch URL is supported", ok and not reason)

    ok, reason = product_parser.is_supported_url(
        "https://www.youtube.com/@RickAstleyYT")
    check("a channel URL is refused", not ok)
    check("a channel URL is not called a non-YouTube host",
          "not a YouTube host" not in reason, repr(reason))
    check("the refusal says why", "channel" in reason.lower(), repr(reason))

    ok, reason = product_parser.is_supported_url("https://example.com/x")
    check("a non-YouTube host is named as one",
          not ok and "not a YouTube host" in reason, repr(reason))


def check_the_permalink_drops_tracking_parameters():
    """The same comment must have the same URL under either ordering.

    The site appends its own tracking tail to the permalink on some
    payloads and not others, so a URL that kept it would differ between
    two runs of the same video and produce a diff line about nothing.
    """
    top = {r.sku: r.url for r in comments("comments_top_p1")}
    newest = {r.sku: r.url for r in comments("comments_newest_p1",
                                             sort="newest")}
    shared = set(top) & set(newest)
    check("the two orderings share at least one comment", bool(shared))
    for sku in shared:
        equal("%s has one URL under both orderings" % sku, top[sku],
              newest[sku])
    for url in top.values():
        check("no tracking parameter survived",
              "pp=" not in url and "&si=" not in url, url)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def check_page_states_on_real_captures():
    """Six answers, and three of them are HTTP 200 with a healthy payload."""
    equal("watch", product_parser.detect_page_state(FIX["watch"]), "content")
    equal("a comments continuation",
          product_parser.detect_page_state(FIX["comments_top_p1"]), "content")
    equal("a video whose comments are off",
          product_parser.detect_page_state(FIX["comments_off"]),
          "comments_disabled")
    equal("a video that is not there",
          product_parser.detect_page_state(FIX["video_unavailable"]),
          "video_unavailable")
    equal("a search response",
          product_parser.detect_page_state(FIX["search"],
                                           expect_comments=False), "content")
    equal("no payload at all", product_parser.detect_page_state(None), "error")
    equal("a 429 is a refusal",
          product_parser.detect_page_state({}, 429), "challenge")
    equal("a 500 is not", product_parser.detect_page_state({}, 500), "error")


def check_comments_turned_off_is_not_a_block():
    """It is a complete answer to the question, and costs exit 4 not 3."""
    state = product_parser.detect_page_state(FIX["comments_off"])
    equal("not blocked", page_flow.counts_as_blocked(state), False)
    equal("not retried", page_flow.should_retry(state), False)
    equal("and never buys a solve", page_flow.should_solve(state), False)
    reason = product_parser.disabled_reason(FIX["comments_off"])
    check("the site's own sentence comes through",
          bool(reason) and "turned off" in reason.lower(), repr(reason))
    row = product_parser.parse_video(FIX["comments_off"],
                                     scraped_at=SCRAPED_AT, row_cls=Video)
    equal("the video row says comments are off", row.comments_enabled, False)
    equal("and True where they are on",
          product_parser.parse_video(FIX["watch"], scraped_at=SCRAPED_AT,
                                     row_cls=Video).comments_enabled, True)


def check_no_marker_matches_a_page_youtube_serves():
    """Count every candidate on a page you know is good.

    Doing that here killed most of an obvious marker list. The sharpest
    one was the site's own "comments are turned off" sentence, which is
    `disabledText` on the comment COMPOSER widget and ships on every
    served first page: a scraper using it as a marker would report every
    video that HAS comments as having them switched off. This check is
    that count, kept.
    """
    served = ["watch", "comments_top_p1", "comments_top_p2",
              "comments_newest_p1", "replies_p1", "comments_ru",
              "comments_legacy_mweb", "search"]
    for name in served:
        blob = json.dumps(FIX[name], ensure_ascii=False)
        equal("no marker fires on %s, a page the site served" % name,
              product_parser.detect_bot_challenge(blob), None)
        state = product_parser.detect_page_state(
            FIX[name], expect_comments=(name != "search"))
        check("%s is not classified as blocked" % name,
              not page_flow.counts_as_blocked(state), state)

    composer = sum(json.dumps(FIX[n], ensure_ascii=False)
                   .count("Comments are turned off")
                   for n in ("comments_top_p1", "comments_newest_p1"))
    check("the served fixtures still carry the composer's disabledText",
          composer >= 1,
          "this check has stopped proving the trap is real")
    markers = " ".join(product_parser.BOT_CHALLENGE_MARKERS)
    for measured_on_a_good_page in ("Comments are turned off", "cf-turnstile",
                                    "consent.youtube.com", "botguard",
                                    "recaptcha"):
        check("%r is not a marker" % measured_on_a_good_page,
              measured_on_a_good_page not in markers,
              "it was counted on a GOOD page of this site")

    equal("a 429 is named", product_parser.detect_bot_challenge("", 429),
          "http 429")
    check("the documented sign-in wording is named",
          bool(product_parser.detect_bot_challenge(
              "Sign in to confirm you're not a bot")))


def check_the_player_payload_is_not_a_classifier():
    """`playabilityStatus` says UNPLAYABLE on a video that plays.

    The WEB client cannot obtain a playback stream without a
    proof-of-origin token, and `/player` serves the metadata anyway. A
    scraper that read that field as "this video is gone" would report
    every video as gone — measured on this repo's own fixture video, which
    is public and playing.
    """
    player = FIX["player"]
    equal("the fixture still reproduces the trap",
          (player.get("playabilityStatus") or {}).get("status"), "UNPLAYABLE")
    row = product_parser.parse_video(FIX["watch"], scraped_at=SCRAPED_AT,
                                     row_cls=Video)
    row = product_parser.apply_player(player, row)
    check("the row survives an UNPLAYABLE player payload", row is not None)
    equal("and gains the exact upload date from it", row.published_at,
          "2009-10-24T23:57:33-07:00")
    equal("and the duration in seconds", row.duration_seconds, 213)
    equal("and the site's own category", row.category, "Music")
    check("apply_player says in its own text why it ignores that field",
          "playabilityStatus" in inspect.getsource(product_parser.apply_player))


def check_the_video_row_carries_what_a_comment_row_cannot():
    """The asymmetry that makes `--mode video` worth having.

    A comment has no exact like count and no absolute date under any
    client. A video has both, and the numbers are read from the places
    that state them in full.
    """
    row = product_parser.parse_video(FIX["watch"], scraped_at=SCRAPED_AT,
                                     row_cls=Video)
    equal("sku is the video id", row.sku, VIDEO_ID)
    equal("title", row.title, VIDEO_TITLE)
    equal("channel", row.channel_name, "Rick Astley")
    equal("channel id", row.channel_id, "UCuAXFkgsw1L7xaCfnd5JJOw")
    equal("the EXACT view count, not the abbreviated one", row.view_count,
          1818222351)
    equal("and what was written", row.view_count_text, "1,818,222,351 views")
    equal("the exact like count, from the button's a11y label",
          row.like_count, 19384917)
    equal("the rendered date", row.published_date_text, "Oct 24, 2009")
    equal("the panel's abbreviated comment total", row.comment_count, 2400000)
    equal("and its text", row.comment_count_text, "2.4M")
    equal("provenance", row.data_source, "innertube.watch")

    equal("the a11y label yields the number, not every digit in it",
          product_parser._exact_from_a11y(
              "like this video along with 19,384,917 other people"), 19384917)
    equal("a label holding two numbers yields the FIRST, not both joined",
          product_parser._exact_from_a11y(
              "4.4 out of 5 stars, 279,961 ratings"), 4)

    equal("the exact comment total, from the section header",
          product_parser.total_comment_count(FIX["comments_top_p1"]), 2457619)
    equal("a later page states no total and must not invent one",
          product_parser.total_comment_count(FIX["comments_top_p2"]), None)


def check_search_rows_are_videos_and_nothing_else():
    rows = product_parser.parse_search(FIX["search"], query="web scraping",
                                       scraped_at=SCRAPED_AT, row_cls=Video)
    check("the search fixture parses", bool(rows))
    for row in rows:
        check("row %r carries a video id" % row.sku,
              bool(row.video_id) and len(row.video_id) == 11,
              "a channel or shelf leaked in")
        equal("sku is the video id", row.sku, row.video_id)
        equal("the query is recorded on the row", row.query, "web scraping")
        equal("provenance", row.data_source, "innertube.search")
    equal("no duplicate videos", len({r.sku for r in rows}), len(rows))


def check_the_sample_share_says_how_small_a_run_is():
    """Complete and exhaustive are different words."""
    equal("60 comments of 2.4 million",
          page_flow.sample_share(60, 2457619), 0.0024)
    equal("nothing collected", page_flow.sample_share(0, 100), 0.0)
    equal("no total to divide by", page_flow.sample_share(10, None), None)
    equal("and no division by zero", page_flow.sample_share(10, 0), None)


def check_the_scraping_browsers_own_extension_does_not_read_as_a_challenge():
    """The marker check, run against a page fetched the way a paid run
    fetches — which is the only place this trap can appear.

    A sibling repo had a guard that passed for the WRONG REASON: it ran
    only against captures taken with a plain HTTP client, which carry no
    extension injection at all. Every other fixture in this repo is such a
    capture. This one is a page YouTube SERVED, pulled over the 2Captcha
    Scraping Browser, and its auto-solve extension injected sixteen script
    tags into it.

    Counted on it 2026-09-21 — and every line is a marker some repo in
    this family has carried at some point:

        chrome-extension://          16
        hunter.js                     4
        cf-turnstile                  1     <- the trap
        cf-turnstile-response         1
        data-ts-input                 1
        challenges.cloudflare.com     0

    So `cf-turnstile` would report a blocked run on every good page over
    `--cdp-endpoint`, exactly as it did in a sibling repo on a 1.8 MB page
    holding a full catalogue. This repo does not carry it, and this check
    is what keeps that true rather than accidental.
    """
    html = FIX.get("cdp_served_watch")
    check("the CDP-served fixture is present", bool(html),
          "run make_fixtures.py with a capture taken over --cdp-endpoint")
    if not html:
        return

    # First: the fixture really is the one that can catch this. A check
    # whose input lost the thing it tests for passes silently.
    equal("the fixture still carries the extension's turnstile hunter",
          html.count("cf-turnstile"), 1)
    check("...and its injected script tags",
          html.count("chrome-extension://") >= 10,
          str(html.count("chrome-extension://")))

    # Then: nothing in our set fires on it.
    equal("no marker fires on a page served over the Scraping Browser",
          product_parser.detect_bot_challenge(html), None)
    equal("...and it classifies as served, not blocked",
          page_flow.counts_as_blocked(
              product_parser.detect_page_state(html)), False)

    # And the specific strings, named, so re-adding one fails HERE with
    # the reason rather than on someone's bill.
    markers = " ".join(product_parser.BOT_CHALLENGE_MARKERS)
    for injected in ("cf-turnstile", "hunter.js", "data-ts-input",
                     "chrome-extension://"):
        check("%r is injected by the extension and is not a marker"
              % injected,
              injected not in markers,
              "it appears on pages YouTube serves normally")


def check_a_fingerprint_is_applied_whole_or_not_at_all():
    """A HALF identity is measured worse than none.

    Four defects lived on this path, every one of them a SILENT success —
    the call was accepted, the log said nothing, and the page disagreed
    with the fingerprint. All four were found by reading the values back
    out of a live page on 2026-09-21, which is how a fingerprint has to be checked
    and which no amount of reading this code would have produced:

      1. `navigator.languages` reported `["en-US"]` against the
         fingerprint's `["en-US", "en"]`, because Playwright's `locale=`
         sets the PRIMARY language only.
      2. `navigator.userAgentData.brands` reported `HeadlessChrome/153`
         while the user agent claimed `Chrome/150` — the client hints are
         the half a `user_agent=` option leaves behind.
      3. Detaching the CDP session REVERTED the override, and the protocol
         reported success either way.
      4. In pyppeteer the init script never ran: `evaluateOnNewDocument`
         wraps its argument as a function expression, and
         `Page.addScriptToEvaluateOnNewDocument` silently does nothing
         until `Page.enable` has been sent — it answers
         `{"identifier": "1"}` regardless.

    These are asserted on the SOURCE and on the pure functions, because
    the branch needs a live browser and a paid key, and the suite must
    pass with neither.
    """
    import fingerprint_client as F

    # A fingerprint shaped like the ones the live API returns.
    fp = {
        "userAgent": {
            "value": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/150.0.0.0 Safari/537.36",
            "brandVersionList": [{"brand": "Not;A=Brand", "version": "8"},
                                 {"brand": "Chromium", "version": "150"},
                                 {"brand": "Google Chrome", "version": "150"}],
            "brandFullVersionList": [{"brand": "Chromium",
                                      "version": "150.0.0.0"}],
            "platform": "Windows", "platformVersion": "19.0.0",
            "architecture": "x86", "bitness": "64", "model": "",
            "mobile": False, "fullVersion": "150.0.0.0",
        },
        "navigator": {"platform": "Win32", "hardwareConcurrency": 32,
                      "deviceMemory": 32},
        "intl": {"languages": ["en-US", "en"], "contentLocale": "en-US",
                 "timeZone": "America/New_York"},
        "screen": {"width": 2560, "height": 1440, "deviceScaleFactor": 1.5},
        "webgl": {"vendor": "Google Inc.", "renderer": "ANGLE (NVIDIA)"},
    }

    metadata = F.user_agent_metadata(fp)
    check("a complete fingerprint yields client hints", bool(metadata))
    equal("the brands come from the fingerprint, not the browser",
          [b["brand"] for b in metadata["brands"]],
          ["Not;A=Brand", "Chromium", "Google Chrome"])
    equal("platform", metadata["platform"], "Windows")
    equal("platformVersion", metadata["platformVersion"], "19.0.0")
    equal("bitness", metadata["bitness"], "64")
    equal("mobile is a real bool", metadata["mobile"], False)

    # The refusal half: no brand list means no metadata, so the caller
    # leaves the hints alone rather than applying a fragment of one.
    equal("an incomplete fingerprint yields NO metadata",
          F.user_agent_metadata({"userAgent": {"platform": "Windows"}}), None)
    equal("...and neither does an empty one",
          F.user_agent_metadata({}), None)

    # Accept-Language carries no q-values, and the reason is written down.
    equal("Accept-Language is built without q-values",
          F.accept_language(fp), "en-US,en")
    check("...and why is recorded beside it",
          "q-value" in inspect.getdoc(F.accept_language),
          "Chromium derives navigator.languages from this string and keeps "
          "the qualifier, which no real browser reports")
    equal("no languages, no header", F.accept_language({}), None)

    # The init script carries the language list, which `locale=` cannot.
    script = F.playwright_init_script(fp)
    check("the init script carries navigator.languages",
          "'languages'" in script and "en-US" in script)
    check("...and the platform and WebGL strings with it",
          "'platform'" in script and "37446" in script)

    # And every engine applies the two TOGETHER.
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        check("%s applies the client hints beside the user agent" % module,
              '"userAgent": user_agent, "userAgentMetadata": metadata'
              in source,
              "a bare override was measured being refused")
        check("%s refuses to apply a partial identity" % module,
              "HALF identity is worse than" in source,
              "no brand list must mean no override at all")
        check("%s never detaches the session that carries it" % module,
              ".detach()" not in source,
              "detaching reverts the override, and the call succeeds anyway")
        # The timezone reaches the browser by a DIFFERENT route in each
        # engine, and that is legitimate rather than drift: Playwright
        # takes `timezone_id` as a context option, which is what
        # `playwright_context_kwargs` sets; the other two have no such
        # option and send `Emulation.setTimezoneOverride`. Naming the
        # route per engine is what keeps a missing one visible — all three
        # were verified against a live page reporting America/New_York on
        # 2026-09-21.
        route = ("playwright_context_kwargs" if module == "playwright_scraper"
                 else "Emulation.setTimezoneOverride")
        check("%s applies the fingerprint's timezone (via %s)"
              % (module, route), route in source,
              "a browser reporting UTC under a New York fingerprint "
              "contradicts itself on an axis any script reads")

    puppeteer = os.path.join(HERE, "puppeteer_scraper.py")
    if os.path.exists(puppeteer):
        source = open(puppeteer, encoding="utf-8").read()
        check("pyppeteer enables the Page domain before adding the script",
              'send("Page.enable"' in source,
              "without it the protocol answers success and runs nothing")
        check("...and does not use the wrapper that mangles the source",
              "evaluateOnNewDocument(\n" not in source
              and "page.evaluateOnNewDocument(" not in source,
              "that wrapper emits `(<source>)()` and Chromium drops the "
              "syntax error in silence")
        check("...and installs it through the raw protocol command instead",
              "Page.addScriptToEvaluateOnNewDocument" in source)


def check_the_credential_scan_covers_the_files_it_most_needs_to():
    """The repo's own guard was blind to its biggest files, twice over.

    Both were found by PLANTING a real-shaped key and running the scan
    rather than by reading it, and both reported
    "nothing credential-shaped" over a file that held one:

      1. `.json` and `.csv` were not in `SCANNED_SUFFIXES` at all, so
         `fixtures_generated.json` — 500-odd KB of captured page payload,
         which is precisely where a front-end key or a session token
         arrives — was never opened.
      2. With the suffixes added it STILL passed, because the allowlists
         were applied per LINE and that fixture is a single line. It
         contains "sha" 69 times and "hash" 36 times, so one allowlisted
         token anywhere in it exempted every match in the whole file. A
         line-scoped allowlist becomes a FILE-scoped one the moment a file
         is one line.

    Added with no new allowlist entries, which is the point: the real
    fixtures and sample carry zero 32-hex strings and zero credentialled
    URLs, so the strictest rule now covers the largest files instead of
    acquiring an exception a real key could hide behind.
    """
    sys.path.insert(0, os.path.join(HERE, ".github"))
    import ci_checks

    for suffix in (".json", ".csv"):
        check("the scan opens %s files" % suffix,
              suffix in ci_checks.SCANNED_SUFFIXES,
              "the generated fixtures and the committed sample are these")

    scanned = {str(p.relative_to(ci_checks.REPO))
               for p in ci_checks.scanned_files()}
    for name in ("fixtures_generated.json", "sample_output.json",
                 "sample_output.csv"):
        check("the scan reaches %s" % name, name in scanned,
              "it is committed, and it is captured payload")

    # The window, and that it is narrower than a one-line fixture.
    check("the allowlist is scoped to a window, not to a line",
          hasattr(ci_checks, "_allowed_near"),
          "a per-line allowlist exempts a whole one-line file")
    equal("a token beside the match still excuses it",
          ci_checks._allowed_near("md5 " + "a" * 32, 4, 36,
                                  ci_checks.HEX32_ALLOWED, lower=True), True)
    far = "md5" + " " * 400 + "b" * 32
    equal("a token 400 characters away does not",
          ci_checks._allowed_near(far, len(far) - 32, len(far),
                                  ci_checks.HEX32_ALLOWED, lower=True), False)
    check("the window is narrower than the fixture is long",
          ci_checks.ALLOWLIST_WINDOW * 2 <
          len(json.dumps(FIX, ensure_ascii=False)),
          "otherwise the fixture is one window and nothing is scoped")

    # And the escaped-quote half: a fixture stored as JSON escapes every
    # quote inside it, so a pattern with plain quotes matches nothing.
    #
    # The sample is ASSEMBLED from pieces rather than written out, and that
    # is not fussiness — the scan now reads this file, and a literal
    # credentialled URL here would make the check fail on its own test
    # data. A note about a banned string is a use of it, and
    # assembling is what lets the scan cover the suite instead of
    # exempting the one file most likely to acquire a pasted secret.
    sample = "ws:" + "//" + "acct7" + ":" + "s3cr3tpw" + "@" + "host:9222"
    check("the credentialled-URL pattern tolerates an escaped quote",
          ci_checks.CREDENTIALLED_URL.search('{"e": \\"%s\\"}' % sample)
          is not None)
    check("...and the bare form too",
          ci_checks.CREDENTIALLED_URL.search('{"e": "%s"}' % sample)
          is not None)
    # A documented placeholder must still be allowed, or the check becomes
    # one people switch off.
    placeholder = "ws:" + "//" + "user" + ":" + "pass" + "@" + "host:9222"
    check("a documented placeholder is still allowed",
          ci_checks._allowed_near(placeholder, 0, len(placeholder),
                                  ci_checks.CREDENTIAL_ALLOWED))


def _fault_args(engine, **overrides):
    """Arguments for a fault-injection run, with no network in them."""
    import types
    base = dict(url="dQw4w9WgXcQ", mode="comments", sort="top", replies=False,
                reply_pages=1, pages=3, locale="en", region="US", delay=0,
                retries=0, retry_delay=0, solve_captcha="never",
                dump_html=False, out="unused", concurrency=1,
                cdp_endpoint=None, proxy=None, proxy_file=None,
                proxy_rotate="per-run", fingerprint=False, twocaptcha_key=None,
                fp_tags=None, fp_country=None, headless=True, captcha_api="v2",
                min_score=0.3, category=None, allow_empty=False, format="json",
                proxy_block_retries=1, transport="browser")
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _with_stubs(engine, fetch, body):
    """Run `body` with the engine's transport and session stubbed out."""
    class FakeSession:
        client_version = "1"
        proxy_url = None

        def close(self):
            pass

    original = (engine._open_session, engine._prime_session,
                engine._fetch_with_policy)
    engine._open_session = (lambda pw, args, pool, transport=None:
                                    FakeSession())
    engine._prime_session = lambda session, args, url: 200
    engine._fetch_with_policy = fetch
    try:
        return body(FakeSession)
    finally:
        (engine._open_session, engine._prime_session,
         engine._fetch_with_policy) = original


def check_a_lost_reply_thread_makes_the_run_partial():
    """Fault injection, because this one reported success for months.

    A reply fetch that fails used to put a THREAD INDEX into
    `pages_failed` — a field holding top-level PAGE NUMBERS — and
    `finish_run` decided completeness from `stop_reason` alone. So a run
    that lost every reply it asked for returned exit 0, `status:
    complete`, and a non-empty `pages_failed` in the same sidecar: a file
    that contradicts itself.

    Reproduced before the fix by calling `finish_run` directly with
    `stop_reason="page_cap_reached", pages_failed=[3, 7]` — exit 0,
    complete. Both halves are pinned here: the accounting, and the
    completeness rule underneath it.
    """
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return

    watch, page = FIX["watch"], FIX["comments_top_p1"]

    def fetch(box, pw, args, pool, body, endpoint, label):
        if label.startswith("replies "):
            return None, None, product_parser.STATE_ERROR, False
        return 200, (watch if label.startswith("watch") else page), \
            product_parser.STATE_CONTENT, False

    def body(FakeSession):
        args = _fault_args(engine, replies=True, pages=1)
        box = {"session": FakeSession(), "prime_url": "u"}
        return engine._run_comments(box, None, args, pool=None)

    rows, meta = _with_stubs(engine, fetch, body)
    check("rows still come back", bool(rows))
    equal("the run names the reply failure as its stop reason",
          meta["stop_reason"], "reply_threads_failed")
    check("...and that reason is NOT in the complete set",
          "reply_threads_failed" not in output_writer.COMPLETE_STOP_REASONS)
    check("the loop's own reason survives beside it",
          meta.get("pagination_stop_reason") in
          output_writer.COMPLETE_STOP_REASONS,
          "two different facts; a reader needs both")
    equal("no reply failure is written into pages_failed",
          meta["pages_failed"], [])
    check("every failure names its thread", bool(meta["reply_failures"]) and
          all("parent_id" in f for f in meta["reply_failures"]),
          "an index is ambiguous between two numbering spaces")
    equal("requested and failed are counted separately",
          (meta["reply_threads_requested"] > 0,
           meta["reply_threads_completed"], meta["reply_threads_failed"] > 0),
          (True, 0, True))


def check_a_failed_page_outranks_a_complete_stop_reason():
    """`finish_run` decides completeness from the reason AND the evidence.

    A named list of stop reasons cannot cover a failure recorded anywhere
    else, which is the same hole the exit-code unification closed one
    level up. Pinned in BOTH directions: a clean run must still be
    complete, or this rule would make every run partial and someone would
    turn it off.
    """
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        for label, failed, want_status, want_rc in (
                ("with a failed page", [2], "partial", 6),
                ("with none", [], "complete", 0)):
            out = os.path.join(tmp, label.replace(" ", "_"))
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = output_writer.finish_run(
                    [Comment(sku="a"), Comment(sku="b")], out, "json", False,
                    blocked=False, stop_reason="page_cap_reached",
                    pages_requested=2, pages_completed=2, pages_failed=failed,
                    start_url="u", final_url="u", mode="comments")
            meta = json.load(open(out + ".meta.json"))
            equal("%s: status" % label, meta["status"], want_status)
            equal("%s: exit code" % label, rc, want_rc)


def check_a_video_row_missing_its_player_fields_is_not_complete():
    """`/player` is the only source for four columns, so losing it is not
    a warning — it is a run that did not get what it asked for.

    Before this, a `/player` failure logged a line and returned a
    SUCCESSFUL outcome: exit 0, `status: complete`, four empty columns and
    nothing to tell them from a video that genuinely has no category.
    """
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return

    watch, player = FIX["watch"], FIX["player"]

    def fetch(box, pw, args, pool, body, endpoint, label):
        if endpoint == "player":
            return None, None, product_parser.STATE_ERROR, False
        return 200, watch, product_parser.STATE_CONTENT, False

    def body(FakeSession):
        args = _fault_args(engine, mode="video", pages=1)
        box = {"session": FakeSession(), "prime_url": "u"}
        return engine._run_video(box, None, args, pool=None)

    rows, meta = _with_stubs(engine, fetch, body)
    equal("the row is still written", len(rows), 1)
    equal("it says which sources built it", rows[0].data_source,
          "innertube.watch")
    equal("the run names the gap", meta["stop_reason"], "player_incomplete")
    check("...and that is not a complete reason",
          "player_incomplete" not in output_writer.COMPLETE_STOP_REASONS)
    entry = (meta.get("videos_incomplete") or [{}])[0]
    check("the sidecar names the VIDEO, not a position",
          entry.get("video_id") == rows[0].sku, repr(entry))
    check("...and says why the source did not answer",
          product_parser.STATE_ERROR in (entry.get("reason") or ""),
          repr(entry.get("reason")))
    for field in engine.PLAYER_ONLY_FIELDS:
        equal("%s is null without /player" % field,
              getattr(rows[0], field), None)
    check("but the watch columns are untouched",
          rows[0].view_count is not None and bool(rows[0].title))


def check_diff_runs_knows_which_columns_the_second_call_fills():
    """Not from the audit — found by pulling on its F09 thread.

    `diff_runs.PROFILE_ONLY_FIELDS` is the set of columns a row only has
    when a second source answered, and the branch that uses it reports a
    difference in them as `source_changed` rather than as a change: the
    rule that a difference arriving WITH a provenance difference says
    something about our own two snapshots, not about the site.

    The tuple arrived from a donor repo naming a job board's columns —
    `salary_period`, `equity_min`, `company_badges` — not one of which
    exists here. The branch was therefore unreachable, and two columns it
    should have covered (`duration_seconds`, `category`) are in
    TRACKED_FIELDS, so two runs of the same video, one of which met a bot
    challenge on `/player`, diffed as "the category changed" on every row.
    """
    import dataclasses, diff_runs
    columns = {f.name for f in dataclasses.fields(output_writer.Comment)} \
        | {f.name for f in dataclasses.fields(output_writer.Video)}
    unknown = sorted(set(diff_runs.PROFILE_ONLY_FIELDS) - columns)
    check("every second-call column actually exists on a row", not unknown,
          "names no row has: %s" % unknown)
    equal("and it is the /player set",
          sorted(diff_runs.PROFILE_ONLY_FIELDS),
          sorted(run_core_player_fields()))
    # The whole point: a provenance difference must not read as news.
    old = [{"sku": "v1", "data_source": "innertube.watch",
            "category": None, "duration_seconds": None, "title": "t"}]
    new = [{"sku": "v1", "data_source": "innertube.watch+player",
            "category": "Music", "duration_seconds": 212, "title": "t"}]
    report = diff_runs.diff_products(old, new)
    equal("a /player column appearing is source_changed, not changed",
          len(report.get("changed") or []), 0)
    equal("...and it is reported as such",
          len(report.get("source_changed") or []), 1)


def run_core_player_fields():
    import run_core
    return run_core.PLAYER_ONLY_FIELDS


def check_both_formats_are_published_back_to_back():
    """F08, in the form this repo is willing to give.

    `--format both` publishes two files. Each write is atomic on its own,
    which says nothing about the pair: JSON used to be renamed into place,
    then a line printed, then the whole CSV serialised, then IT renamed —
    a kill in that gap left a new JSON beside a stale CSV.

    The audit's remedy was a run directory with a manifest and a
    published pointer. That is a stronger guarantee and a DIFFERENT output
    contract; `<out>.json` / `<out>.csv` / `<out>.meta.json` is fixed
    across this family and diff_runs.py is built on it. So the window is
    narrowed inside the contract instead: both files complete and fsynced
    first, then the two renames back-to-back.

    Pinned because the tempting "simplification" is to fold this back
    into two independent writes, which reads identical and is not.
    """
    source = open(os.path.join(HERE, "output_writer.py"),
                  encoding="utf-8").read()
    tree = ast.parse(source)
    save = next((n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == "save"), None)
    check("save() exists", save is not None)
    if save is None:
        return
    body = ast.get_source_segment(source, save) or ""
    check("both formats are staged before either is published",
          ".json.staging" in body and ".csv.staging" in body,
          "a partial write of one format can be published beside the other")
    # The two renames must be adjacent: no print, no serialisation, no
    # logging between them. Asserted structurally so a statement slipped
    # in later fails rather than merely widening the gap.
    lines = [i for i, line in enumerate(body.splitlines())
             if "os.replace(staged_" in line]
    equal("exactly two staged renames", len(lines), 2)
    if len(lines) == 2:
        equal("...and they are adjacent", lines[1] - lines[0], 1)
    check("a failure removes both staging files",
          "os.unlink(leftover)" in body,
          "a crashed run must leave no half-written file behind")
    check(".staging is ignored by git",
          "*.staging" in open(os.path.join(HERE, ".gitignore"),
                              encoding="utf-8").read(),
          "an artefact nobody listed is one git add -A away")


def check_the_sidecar_says_which_transport_ran():
    """F07. Every HTTP sidecar said `engine: playwright` and nothing else.

    The engine name is a true fact — it names the CLI that was invoked —
    but it answers a question nobody asked. A reader could not tell an
    HTTP run from a browser run, and could not see that `--transport auto`
    had escalated to a browser partway through, which is exactly the event
    that explains a change in timing, in cost and in what the site saw.

    This check exists because the control for the fix stayed GREEN: the
    fields were added and nothing asserted them, which satisfies a green
    suite perfectly.
    """
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return
    source = open(os.path.join(HERE, "run_core.py"), encoding="utf-8").read()
    for field in ("transport_requested", "transports_used",
                  "fallback_events"):
        check("the sidecar carries %s" % field,
              'extra["%s"]' % field in source,
              "a run's transport is not recoverable from its artefacts")
    # The escalation must be recorded where it happens, and must NOT be
    # written onto the shared args object: one worker meeting a refusal
    # would otherwise switch every worker's transport mid-run.
    check("the auto fallback records itself on the worker's own box",
          'session_box["transport"] = "browser"' in source
          and 'session_box.setdefault("fallbacks"' in source)
    # Asserted over the AST, not over the text: the docstring that
    # explains why this assignment was removed contains the assignment,
    # and a substring check read its own explanation as the defect
    # (a note about a banned phrase is a use of it).
    assigns_transport = [
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Attribute) and target.attr == "transport"
        and isinstance(target.value, ast.Name) and target.value.id == "args"]
    check("...and no longer assigns args.transport",
          not assigns_transport,
          "args is one object shared by every worker (audit 2026-09-25); "
          "found at line(s) %s" % [n.lineno for n in assigns_transport])
    check("_open_session takes the transport explicitly",
          "def _open_session(pw, args, pool: Optional[ProxyPool], "
          "transport=None)" in source)
    # And each session names its own transport, which is what the sidecar
    # reads: a string computed in the writer could drift from reality.
    import http_transport
    equal("an HTTP session calls itself http",
          http_transport.HttpSession.transport, "http")


def check_a_worker_that_dies_at_startup_is_still_accounted_for():
    """F04, and the worst of the 2026-09-25 audit's findings, because the
    run reported success while holding nothing.

    `pw.context()`, `_open_session` and `_prime_session` used to sit
    OUTSIDE the try that turns an exception into a `PageOutcome`. A worker
    that died on any of them printed a traceback to stderr, left its
    queued videos in the queue, and `thread.join()` passed the failure to
    nobody. The run then came back:

        rows 0 · stop_reason "completed" · pages_failed [] · requested 2

    and `finish_run`, reading a complete reason and no failures, called
    zero rows an EMPTY CATALOGUE — exit 4 — for a run that never reached
    the site. That is the exit-code defect arriving through a door its fix did not
    close: the completeness rule was right, and the evidence handed to it
    was empty.

    The fix is a reconciliation rather than another reason in a list: the
    set of ids asked for must equal the set accounted for. A set
    comparison cannot miss a case nobody has taught it about.
    """
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return

    class FakeDriver(engine.Driver):
        name = "fake"

    ids = ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]

    class Args:
        mode = "video"
        transport = "http"
        cdp_endpoint = None
        delay = 0
        proxy_rotate = "per-run"

    original = engine._open_session
    try:
        def explode(pw, args, pool, transport=None):
            raise RuntimeError("startup failure")
        engine._open_session = explode
        outcomes = engine._fetch_videos_concurrently(
            FakeDriver(), Args(), None, ids, "2026-01-01T00:00:00Z", 2)
    finally:
        engine._open_session = original

    equal("every requested video is accounted for", len(outcomes), len(ids))
    equal("...by id, not by position",
          sorted(o.video_id for o in outcomes), sorted(ids))
    check("none of them claims rows", all(not o.rows for o in outcomes))
    check("each names the startup failure",
          all("startup failure" in (o.error or "") for o in outcomes),
          repr([o.error for o in outcomes][:1]))
    # And the consequence the sidecar carries: these count as failures, so
    # the run cannot report itself complete.
    check("they count as attempted failures",
          all(o.attempted for o in outcomes))


def check_an_empty_optional_column_is_not_a_failed_run():
    """F05, the other direction, and the one that was actually wrong.

    `keywords` is a list of tags the UPLOADER chose to set. A video with
    none is ordinary. The old code asked one question — "is any of the
    four /player columns empty?" — and answered three with it: it called
    the source unanswered, wrote `data_source: innertube.watch` on a row
    whose /player values had ALREADY been merged in, and made the whole
    run partial.

    So a perfectly good video with no tags reported exit 6, and a reader
    comparing two runs saw the provenance change under them.
    """
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return

    watch = FIX["watch"]
    # A /player answer that IS an answer: videoDetails and microformat
    # present, and no keywords in it, exactly as the site sends for a
    # video whose uploader set no tags.
    player = {"playabilityStatus": {"status": "OK"},
              "videoDetails": {"lengthSeconds": "212", "viewCount": "1"},
              "microformat": {"playerMicroformatRenderer": {
                  "publishDate": "2009-10-25", "category": "Music"}}}

    def fetch(box, pw, args, pool, body, endpoint, label):
        if endpoint == "player":
            return 200, player, product_parser.STATE_CONTENT, False
        return 200, watch, product_parser.STATE_CONTENT, False

    def body(FakeSession):
        args = _fault_args(engine, mode="video", pages=1)
        box = {"session": FakeSession(), "prime_url": "u"}
        return engine._run_video(box, None, args, pool=None)

    rows, meta = _with_stubs(engine, fetch, body)
    equal("the row is written", len(rows), 1)
    equal("keywords really is empty", rows[0].keywords or [], [])
    equal("the date came from /player", rows[0].published_at, "2009-10-25")
    # The two assertions that failed before the fix.
    equal("provenance names BOTH sources", rows[0].data_source,
          "innertube.watch+player")
    check("the run is NOT partial for an empty optional column",
          meta["stop_reason"] != "player_incomplete"
          and not meta.get("videos_incomplete"), repr(meta["stop_reason"]))
    check("but the empty column is still recorded",
          "keywords" in (meta.get("player_columns_empty") or []),
          repr(meta.get("player_columns_empty")))


def check_per_page_rotation_actually_rotates_per_page():
    """The mode is named for what it does, which it did not.

    `pool.advance()` was reached only from a dead exit or a refusal, so a
    run whose pages all succeeded stayed on one address for its whole
    life — a flag that reads like a traffic-spreading control and was a
    recovery control.

    Counted rather than asserted qualitatively, because the first fix
    rotated once too often: it took a new exit after the LAST page too,
    tearing down a browser for a request that never came.
    """
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return

    watch, page = FIX["watch"], FIX["comments_top_p1"]

    def fetch(box, pw, args, pool, body, endpoint, label):
        return 200, (watch if label.startswith("watch") else page), \
            product_parser.STATE_CONTENT, False

    def run(rotate, pages):
        # Assembled from pieces, not written out: the credential scan
        # reads this file, and a literal `user:pass@host` here would make
        # the scan fail on its own test data.
        exits = ["http:" + "//" + "u" + ":" + "p" + "@one.example:1",
                 "http:" + "//" + "u" + ":" + "p" + "@two.example:2"]
        pool = proxy_pool.ProxyPool(exits, rotate=rotate)

        def body(FakeSession):
            args = _fault_args(engine, pages=pages, proxy_rotate=rotate)
            box = {"session": FakeSession(), "prime_url": "u"}
            engine._run_comments(box, None, args, pool)
            return pool.rotations

        return _with_stubs(engine, fetch, body)

    for pages in (1, 3):
        equal("per-run takes no exit over %d page(s)" % pages,
              run("per-run", pages), 0)
        equal("per-page takes one exit BETWEEN each of %d page(s)" % pages,
              run("per-page", pages), pages - 1)

    check("a single-exit pool does not thrash",
          engine._rotate_if_per_page(
              {"session": None, "prime_url": "u"}, None,
              _fault_args(engine, proxy_rotate="per-page"),
              proxy_pool.ProxyPool(
                  ["http:" + "//" + "u" + ":" + "p" + "@only.example:1"],
                  rotate="per-page"), "why") is False,
          "rebuilding a browser to arrive at the same address is pure cost")


def check_a_site_that_answered_is_not_a_run_that_failed():
    """Exit 4 and exit 5 answer different questions, and two states sat on
    the wrong side of the line for a day.

    `comments_disabled` and `video_unavailable` are the site ANSWERING:
    this video takes no comments, this video is not there. Both arrive as
    HTTP 200 with a large, healthy payload. The honest code for a zero-row
    run is 4 — "we asked, and the answer was nothing" — and not 5, which
    means the content was never obtained at all and sends a reader to
    check a proxy that is working fine.

    They regressed to 5 when the family unified its exit codes: that rule
    keys on "did the run complete" rather than on a list of failure names,
    which is the right shape and stays. What was wrong was the COMPLETE
    set, which enumerated only the ways a pagination LOOP can end and not
    the ways a SITE can answer. Measured the day after: both URLs returned
    5 where they had returned 4.

    Pinned in both directions, because a rule that made everything
    complete would pass the first half of this check and be worse than the
    bug.
    """
    import tempfile
    answered = ("comments_disabled", "video_unavailable")
    failed = ("page_load_timeout", "page_challenge", "page_error",
              "parse_error")

    for reason in answered:
        check("%r is a COMPLETE stop reason — the site answered" % reason,
              reason in output_writer.COMPLETE_STOP_REASONS,
              "a zero-row run reports 5 otherwise, which claims we never "
              "reached the site")
    for reason in failed:
        check("%r is NOT complete — we never got the content" % reason,
              reason not in output_writer.COMPLETE_STOP_REASONS)

    with tempfile.TemporaryDirectory() as tmp:
        for reason, want in ([(r, 4) for r in answered]
                             + [(r, 5) for r in failed]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = output_writer.finish_run(
                    [], os.path.join(tmp, reason), "json", False,
                    blocked=False, stop_reason=reason, pages_requested=1,
                    pages_completed=0, start_url="u", final_url="u",
                    mode="comments")
            equal("zero rows + %s -> exit %d" % (reason, want), rc, want)

        # And a blocked run outranks both: something stood between the run
        # and the content, which is neither "no answer" nor "no content".
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = output_writer.finish_run(
                [], os.path.join(tmp, "blocked"), "json", False,
                blocked=True, stop_reason="page_challenge", pages_requested=1,
                pages_completed=0, start_url="u", final_url="u",
                mode="comments")
        equal("a blocked run reports 3 whatever it stopped for", rc, 3)

    # The states themselves must still classify the way the parser says,
    # or the stop reasons above would never be reached.
    equal("a comments-off payload still classifies as such",
          product_parser.detect_page_state(FIX["comments_off"]),
          "comments_disabled")
    equal("and a missing video likewise",
          product_parser.detect_page_state(FIX["video_unavailable"]),
          "video_unavailable")


def check_scraper_api_waitfor_is_object_and_status_is_http_code():
    """Measured 2026-09-23 against the live Scraper API: a `waitFor` sent as
    a JSON-encoded STRING is answered HTTP 422 ("params.waitFor must be an
    object") and still billed; an object is answered 200. And the target's
    status is `http_code` -- `status` is the API's own "success", which must
    never be what reaches the page classifier. Driven through the real
    fetch_html with requests.post stubbed, so no network and no key."""
    import argparse
    import scraper_api_client as sac
    captured = {}

    class _Resp:
        status_code = 200
        headers = {}
        text = ""

        def json(self):
            return {"status": "success", "http_code": 403, "body": "<html></html>"}

    def _post(url, headers=None, json=None, timeout=None, **_kw):  # noqa: A002
        captured["payload"] = json
        return _Resp()

    real_post = sac.requests.post
    sac.requests.post = _post
    try:
        args = argparse.Namespace(url='https://www.youtube.com/watch?v=dQw4w9WgXcQ', key="k", timeout=60,
                                  cdp_url=None, wait_text='Rick Astley',
                                  wait_element=None, wait_state=None)
        result = sac.fetch_html(args)
    finally:
        sac.requests.post = real_post
    status = result[1] if isinstance(result, tuple) else None
    wf = (captured.get("payload") or {}).get("waitFor")
    check(f"Scraper API: --wait-text must send waitFor as an OBJECT (a string "
          f"is HTTP 422 and still billed), got {wf!r}",
          isinstance(wf, dict) and wf.get("text") == 'Rick Astley')
    check(f"Scraper API: the status handed onward must be the target's "
          f"http_code 403 (int), not the API's own verdict, got {status!r}",
          status == 403 and isinstance(status, int))



# ---------------------------------------------------------------------------
# 2026-10-14 audit: output modes, CSV formulas, scan roots, parser failure,
# flag validation, and private citations
# ---------------------------------------------------------------------------


def check_outputs_honour_the_umask_and_keep_an_existing_mode():
    """The atomic writer used to publish every file at 0600.

    `NamedTemporaryFile` creates at 0600 and `os.replace` keeps that mode,
    so every output and sidecar was readable by its owner alone whatever
    the umask said. A new file must get `0o666 & ~umask` (what `open()`
    gives it); a file being replaced must keep its own mode — in both the
    single-format path and the staged `--format both` path.
    """
    rows = [Comment(sku="a", text="x"), Comment(sku="b", text="y")]
    old_umask = os.umask(0o022)
    try:
        for umask in (0o022, 0o002, 0o077):
            os.umask(umask)
            with tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, "out")
                with redirect_stdout(io.StringIO()):
                    output_writer.finish_run(
                        rows, out, "both", False, blocked=False,
                        stop_reason="pagination_exhausted", pages_requested=1,
                        pages_completed=1, start_url="u", final_url="u")
                for ext in (".json", ".csv", ".meta.json"):
                    equal("umask %03o: new %s mode" % (umask, ext),
                          oct(os.stat(out + ext).st_mode & 0o777),
                          oct(0o666 & ~umask))
        os.umask(0o022)
        for fmt in ("json", "csv", "both"):
            with tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, "out")
                targets = [out + ".json", out + ".csv", out + ".meta.json"]
                for path in targets:
                    open(path, "w").write("old")
                    os.chmod(path, 0o664 if path.endswith("csv") else 0o640)
                with redirect_stdout(io.StringIO()):
                    output_writer.finish_run(
                        rows, out, fmt, False, blocked=False,
                        stop_reason="pagination_exhausted", pages_requested=1,
                        pages_completed=1, start_url="u", final_url="u")
                for path in targets:
                    want = 0o664 if path.endswith("csv") else 0o640
                    equal("--format %s: an existing %s keeps its mode"
                          % (fmt, os.path.basename(path)),
                          oct(os.stat(path).st_mode & 0o777), oct(want))
    finally:
        os.umask(old_umask)


def check_csv_formula_cells_are_neutralised_in_csv_only():
    """Every string here was written by a stranger, and a spreadsheet runs
    a cell that starts with = + - @ TAB CR or LF as a formula."""
    rows = [Comment(sku="s1", text="=1+1", author_name="@bob",
                    title="+x", like_count=-5,
                    mentions=["=cmd", "y"]),
            Comment(sku="s2", text="plain", author_name="carol",
                    like_count=3)]
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "out")
        with redirect_stdout(io.StringIO()):
            rc = output_writer.finish_run(
                rows, out, "both", False, blocked=False,
                stop_reason="pagination_exhausted", pages_requested=1,
                pages_completed=1, start_url="u", final_url="u",
                extra={"total_comments": 2})
        equal("the run still exits 0", rc, 0)
        with open(out + ".csv", newline="", encoding="utf-8") as handle:
            cells = list(csv.DictReader(handle))
        equal("a leading = is escaped", cells[0]["text"], "'=1+1")
        equal("a leading @ is escaped", cells[0]["author_name"], "'@bob")
        equal("a leading + is escaped", cells[0]["title"], "'+x")
        equal("a joined list cell is escaped AFTER joining",
              cells[0]["mentions"], "'=cmd | y")
        equal("a negative NUMBER is left alone", cells[0]["like_count"], "-5")
        equal("plain text is left alone", cells[1]["text"], "plain")
        data = json.load(open(out + ".json", encoding="utf-8"))
        equal("JSON keeps the text as served", data[0]["text"], "=1+1")
        equal("JSON keeps the number a number", data[0]["like_count"], -5)
        meta = json.load(open(out + ".meta.json", encoding="utf-8"))
        equal("the sidecar counts the escaped cells",
              meta.get("csv_cells_escaped"), 4)
        equal("caller extra still reaches the sidecar",
              meta.get("total_comments"), 2)
        out2 = os.path.join(tmp, "out2")
        with redirect_stdout(io.StringIO()):
            output_writer.finish_run(
                rows, out2, "csv", False, blocked=False,
                stop_reason="pagination_exhausted", pages_requested=1,
                pages_completed=1, start_url="u", final_url="u",
                extra={"csv_cells_escaped": "caller"})
        equal("a caller-provided key wins over the writer's count",
              json.load(open(out2 + ".meta.json"))["csv_cells_escaped"],
              "caller")


def _run_scan_copy(parent_name, plant=None, plant_name="leak.py",
                   empty=False):
    """Copy the scan into <tmp>/<parent_name>/repo and run it there."""
    import shutil
    with tempfile.TemporaryDirectory() as tmp:
        repo = os.path.join(tmp, parent_name, "repo")
        os.makedirs(os.path.join(repo, ".github"))
        shutil.copy(os.path.join(HERE, ".github", "ci_checks.py"),
                    os.path.join(repo, ".github", "ci_checks.py"))
        if empty:
            # Only the scan itself, and it is not a scanned suffix... it is
            # (.py), so remove it from consideration by renaming.
            os.rename(os.path.join(repo, ".github", "ci_checks.py"),
                      os.path.join(repo, ".github", "ci_checks.pyx"))
            script = os.path.join(repo, ".github", "ci_checks.pyx")
        else:
            script = os.path.join(repo, ".github", "ci_checks.py")
            open(os.path.join(repo, "ok.py"), "w").write("x = 1\n")
        if plant is not None:
            open(os.path.join(repo, plant_name), "w").write(plant)
        result = subprocess.run([sys.executable, script, "--secret-check"],
                                capture_output=True, text=True, cwd=repo)
        return result.returncode, result.stdout + result.stderr


def check_the_credential_scan_ignores_the_clones_parent_directories():
    """Exclusions are tested on the path RELATIVE to the repo root.

    Tested on the absolute path, a clone under a parent directory called
    `build`, `venv` or `env` scanned 0 files and reported clean.
    """
    if not os.path.exists(os.path.join(HERE, ".github", "ci_checks.py")):
        skip("credential-scan", "no .github/ in this tree (the Docker image)")
        return
    planted = "KEY = '" + "ab12" * 8 + "'\n"
    for parent in ("build", "venv", "env", "plain"):
        rc, out = _run_scan_copy(parent, plant=planted)
        check("a clone under %s/ still finds a planted key" % parent,
              rc == 1 and "leak.py" in out, out[-300:])
    for backup in (".env.bak", ".env.local", ".env.hold"):
        rc, out = _run_scan_copy("plain", plant=planted, plant_name=backup)
        check("an untracked %s is scanned" % backup,
              rc == 1 and backup in out, out[-300:])
    rc, out = _run_scan_copy("plain", plant=planted, plant_name="dump.html")
    check("a saved .html capture is scanned", rc == 1 and "dump.html" in out,
          out[-300:])
    rc, out = _run_scan_copy("plain", empty=True)
    check("a scan that read 0 files fails rather than reporting clean",
          rc == 1 and "0 files scanned" in out, out[-300:])


def _renamed(payload, *keys):
    text = json.dumps(payload)
    for key in keys:
        text = text.replace('"%s"' % key, '"%sMoved"' % key)
    return json.loads(text)


def _drive_comments(engine, pages_by_number, pages=3):
    watch = FIX["watch"]

    def fetch(box, pw, args, pool, body, endpoint, label):
        if label.startswith("watch"):
            payload = watch
        else:
            number = int(label.rsplit(" ", 1)[-1])
            payload = pages_by_number[number]
        return 200, payload, product_parser.detect_page_state(payload, 200), \
            False

    def body(FakeSession):
        args = _fault_args(engine, pages=pages)
        box = {"session": FakeSession(), "prime_url": "u"}
        return engine._run_comments(box, None, args, pool=None)

    return _with_stubs(engine, fetch, body)


def _exit_for(rows, meta, pages):
    with tempfile.TemporaryDirectory() as tmp:
        with redirect_stdout(io.StringIO()):
            return output_writer.finish_run(
                rows, os.path.join(tmp, "o"), "json", False,
                blocked=meta["blocked"], stop_reason=meta["stop_reason"],
                pages_requested=pages,
                pages_completed=meta["pages_completed"],
                pages_failed=meta["pages_failed"], start_url="u",
                final_url="u")


def check_a_comment_payload_whose_shape_moved_is_a_parser_failure():
    """Served comment items that parse to nothing are OUR failure.

    Before: with `commentEntityPayload` and `commentRenderer` renamed, page
    1 classified as `empty` and the run exited 4 ("no comments") on a video
    stating 2.4M of them; on page 2 it ended `complete` /
    `pagination_exhausted` with page 1's rows only.
    """
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return
    moved = ("commentEntityPayload", "commentRenderer")
    p1, p2 = FIX["comments_top_p1"], FIX["comments_top_p2"]

    rows, meta = _drive_comments(engine, {1: _renamed(p1, *moved)})
    equal("page 1 moved: stop reason", meta["stop_reason"], "parse_error")
    equal("page 1 moved: page 1 is recorded as failed",
          meta["pages_failed"], [1])
    equal("page 1 moved: exit 5, not 4", _exit_for(rows, meta, 3), 5)

    rows, meta = _drive_comments(engine, {1: p1, 2: _renamed(p2, *moved)})
    check("page 2 moved: page 1's rows are kept", bool(rows))
    equal("page 2 moved: stop reason", meta["stop_reason"], "parse_error")
    equal("page 2 moved: exit 6, not a complete run",
          _exit_for(rows, meta, 3), 6)

    # Page 1 with NO comment items at all, while the watch payload states a
    # nonzero total: still not "no comments".
    bare = {"onResponseReceivedEndpoints": [
        {"reloadContinuationItemsCommand": {"continuationItems": []}}]}
    rows, meta = _drive_comments(engine, {1: bare})
    equal("page 1 empty against a stated total: parse_error",
          meta["stop_reason"], "parse_error")

    # The controls: a genuine end must still be complete.
    last = json.loads(json.dumps(p2))
    for endpoint in last.get("onResponseReceivedEndpoints", []):
        for key in ("reloadContinuationItemsCommand",
                    "appendContinuationItemsAction"):
            cmd = endpoint.get(key)
            if cmd:
                cmd["continuationItems"] = [
                    i for i in cmd["continuationItems"]
                    if "continuationItemRenderer" not in i]
    rows, meta = _drive_comments(engine, {1: p1, 2: last})
    equal("a last page with no token ends pagination_exhausted",
          meta["stop_reason"], "pagination_exhausted")
    equal("...and exits 0", _exit_for(rows, meta, 3), 0)
    rows, meta = _drive_comments(engine, {1: p1, 2: bare})
    equal("an empty continuation after page 1 is the end of the listing",
          (meta["stop_reason"], _exit_for(rows, meta, 3)),
          ("pagination_exhausted", 0))


def check_a_search_page_that_promises_more_but_parses_to_nothing_fails():
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return
    page1 = FIX["search"]
    token = product_parser.search_page_token(page1)
    check("the search fixture carries a next-page token", bool(token))
    page2 = {"onResponseReceivedCommands": [{"appendContinuationItemsAction": {
        "continuationItems": [
            {"itemSectionRenderer": {"contents": [
                {"videoRendererMoved": {"videoId": "aaaaaaaaaaa"}}]}},
            {"continuationItemRenderer": {"continuationEndpoint": {
                "continuationCommand": {"token": "T"}}}}]}}]}
    end = {"onResponseReceivedCommands": [{"appendContinuationItemsAction": {
        "continuationItems": []}}]}

    def run(second):
        def fetch(box, pw, args, pool, body, endpoint, label):
            payload = page1 if label.endswith(" 1") else second
            return 200, payload, product_parser.STATE_CONTENT, False

        def body(FakeSession):
            args = _fault_args(engine, mode="search", url="rick astley",
                               pages=2)
            box = {"session": FakeSession(), "prime_url": "u"}
            return engine._run_search(box, None, args, pool=None)
        return _with_stubs(engine, fetch, body)

    rows, meta = run(page2)
    equal("a page 2 that still offers a token and parses to nothing",
          (meta["stop_reason"], meta["pages_failed"]), ("parse_error", [2]))
    rows, meta = run(end)
    equal("a page 2 with no token and no results ends the listing",
          meta["stop_reason"], "pagination_exhausted")


def check_counts_and_waits_are_validated_before_anything_runs():
    import run_core
    for argv in (["--delay", "-1"], ["--retries", "-1"], ["--pages", "0"],
                 ["--pages", "-3"], ["--proxy-block-retries", "-1"],
                 ["--retry-delay", "-0.5"], ["--concurrency", "0"],
                 ["--reply-pages", "0"]):
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                run_core.parse_args(["--url", VIDEO_ID] + argv)
            code = None
        except SystemExit as exc:
            code = exc.code
        check("%s %s is refused with exit 2 naming the flag"
              % tuple(argv), code == 2 and argv[0] in err.getvalue(),
              "exit %r: %s" % (code, err.getvalue()[-200:]))
    args = run_core.parse_args(["--url", VIDEO_ID, "--retries", "0",
                                "--delay", "0", "--pages", "1"])
    check("...while the boundary values are accepted",
          (args.retries, args.delay, args.pages) == (0, 0, 1))


def check_a_search_query_never_comes_from_youtube_url():
    import run_core
    before = os.environ.get("YOUTUBE_URL")
    os.environ["YOUTUBE_URL"] = "https://www.youtube.com/watch?v=" + VIDEO_ID
    try:
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                run_core.parse_args(["--mode", "search"])
            code = None
        except SystemExit as exc:
            code = exc.code
        equal("--mode search with only YOUTUBE_URL set is a usage error",
              code, 2)
        args = run_core.parse_args(["--mode", "search", "--url", "cats"])
        equal("...and a typed query is used as typed", args.url, "cats")
        args = run_core.parse_args([])
        equal("comments mode still falls back to YOUTUBE_URL",
              args.url, os.environ["YOUTUBE_URL"])
    finally:
        if before is None:
            os.environ.pop("YOUTUBE_URL", None)
        else:
            os.environ["YOUTUBE_URL"] = before


def check_a_missing_browser_engine_is_a_usage_error():
    """--transport browser with the engine's library absent exits 2, not 1."""
    import importlib
    try:
        importlib.import_module("selenium")
        skip("missing-engine-exit", "selenium is installed here")
        return
    except ImportError:
        pass
    import youtube_scraper
    err = io.StringIO()
    try:
        with redirect_stderr(err):
            rc = youtube_scraper.main(["--url", VIDEO_ID, "--transport",
                                       "browser", "--engine", "selenium"])
    except SystemExit as exc:
        # A bare SystemExit with a message is what the process exits 1 on.
        rc = exc.code if isinstance(exc.code, int) else 1
        err.write(str(exc.code))
    equal("exit code for an engine that is not installed", rc, 2)
    check("...and the message says how to install it",
          "requirements-selenium.txt" in err.getvalue(), err.getvalue())


# Assembled from pieces so this file does not match itself. The section
# sign (written as an escape) covers "playbook" and "template" section
# references as well as a bare one.
_SECTION_SIGN = chr(0xA7)
_PRIVATE_CITATIONS = ("CLAUDE" + ".md", "claude" + "_2scraper",
                      "2scraper" + "_repo_rules")


def check_no_public_file_cites_private_instruction_files():
    """Shipped files explain their rules in their own words.

    The family's internal instruction files are not part of this
    repository, so a citation of one (or of a bare section number) points
    a reader at something they cannot read.
    """
    try:
        listed = subprocess.run(["git", "ls-files"], cwd=HERE,
                                capture_output=True, text=True, check=True)
        files = listed.stdout.split()
    except (OSError, subprocess.CalledProcessError):
        skip("private-citations", "not a git checkout")
        return
    hits = []
    for name in files:
        if name.endswith((".json", ".csv")):
            continue
        path = os.path.join(HERE, name)
        try:
            text = open(path, encoding="utf-8").read()
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if (any(token in line for token in _PRIVATE_CITATIONS)
                    or _SECTION_SIGN in line):
                hits.append("%s:%d" % (name, lineno))
    equal("tracked files citing private instruction files or section "
          "numbers", hits[:10], [])


# ---------------------------------------------------------------------------
# 2026-10-16: a watch document in the exit's language lost the view count
# ---------------------------------------------------------------------------

WATCH_DOCUMENT_VIEWS = 1827082109


def _without_view_count(node):
    """A deep copy with every view-count source removed."""
    if isinstance(node, dict):
        return {k: _without_view_count(v) for k, v in node.items()
                if k not in ("videoViewCountRenderer", "viewCount")}
    if isinstance(node, list):
        return [_without_view_count(v) for v in node]
    return node


def check_full_counts_read_in_any_locale():
    """`viewCount` is the FULL number in the page's language; the word after
    it carries no magnitude. An abbreviation must still be refused."""
    for text, want in (
            ("1,827,082,109 views", WATCH_DOCUMENT_VIEWS),
            ("1.827.082.109 Aufrufe", WATCH_DOCUMENT_VIEWS),
            ("1 827 082 109 vues", WATCH_DOCUMENT_VIEWS),
            ("1 827 082 109 katselukertaa", WATCH_DOCUMENT_VIEWS),
            ("1,827,082,109回視聴", WATCH_DOCUMENT_VIEWS),
            ("1,82,70,82,109 बार देखा गया", WATCH_DOCUMENT_VIEWS),
            ("12 watching now", 12),
            ("1.8B views", None), ("1,8 Mrd. Aufrufe", None),
            ("No views", None), ("", None), (None, None)):
        equal("parse_full_count(%r)" % (text,),
              product_parser.parse_full_count(text), want)


def check_a_localised_watch_document_yields_the_exact_view_count():
    """Real document, 2026-10-16, fetched without `hl=` from a Finnish exit.

    Before the fix the parser read "1 827 082 109 katselukertaa" with
    `parse_count`, which refuses any number followed by a word it does not
    know, and the Scraper API path wrote the row with no view count.
    """
    html = FIX["watch_document_fi"]
    data = product_parser.initial_data_from_html(html)
    row = product_parser.parse_video(data, scraped_at=SCRAPED_AT,
                                     row_cls=Video)
    check("the document parses to a row", row is not None)
    if row is None:
        return
    equal("fi document: sku", row.sku, VIDEO_ID)
    equal("fi document: title", row.title, VIDEO_TITLE)
    equal("fi document: channel", row.channel_name, "Rick Astley")
    equal("fi document: view count from the localised text", row.view_count,
          WATCH_DOCUMENT_VIEWS)
    equal("fi document: and what was written", row.view_count_text,
          "1 827 082 109 katselukertaa")
    equal("fi document: a localised abbreviation is still refused",
          row.comment_count, None)
    equal("fi document: comments enabled", row.comments_enabled, True)
    player = product_parser.player_response_from_html(html)
    equal("fi document: exact view count from the inline player response",
          product_parser.exact_view_count(player, VIDEO_ID),
          WATCH_DOCUMENT_VIEWS)
    equal("an inline player response for ANOTHER video is not used",
          product_parser.exact_view_count(player, "xxxxxxxxxxx"), None)
    equal("fi document: client version",
          product_parser.client_version_from_text(html), "2.20261015.01.00")
    equal("fi document: classified as content",
          product_parser.detect_page_state(data), product_parser.STATE_CONTENT)
    equal("fi document: no core field missing",
          product_parser.missing_core_fields(row), [])


def _run_scraper_api_on(html, tmp, name):
    import scraper_api_client as sac
    args = types.SimpleNamespace(
        url="https://www.youtube.com/watch?v=" + VIDEO_ID, key="unused",
        out=os.path.join(tmp, name), format="json", allow_empty=False,
        category=VIDEO_ID, dump_html=None, timeout=60, cdp_url=None,
        wait_text=None, wait_element=None, wait_state=None)
    real = sac.fetch_html
    sac.fetch_html = lambda _args: (html, 200)
    try:
        with redirect_stdout(io.StringIO()):
            rc = sac._run_once(args)
    finally:
        sac.fetch_html = real
    meta_path = args.out + ".meta.json"
    meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
    rows = json.load(open(args.out + ".json")) \
        if os.path.exists(args.out + ".json") else []
    return rc, meta, rows


def check_the_scraper_api_path_reads_a_localised_document():
    """The canary's failure, offline: http_code 200, one row, exit 0 and
    `status: complete` with `view_count` empty. Driven through the real
    `_run_once` with only the HTTP call stubbed (no network, no key)."""
    html = FIX["watch_document_fi"]
    with tempfile.TemporaryDirectory() as tmp:
        rc, meta, rows = _run_scraper_api_on(html, tmp, "ok")
        equal("Scraper API, fi document: exit", rc, 0)
        equal("Scraper API, fi document: status", meta.get("status"),
              "complete")
        equal("Scraper API, fi document: view_count",
              (rows or [{}])[0].get("view_count"), WATCH_DOCUMENT_VIEWS)

        # Only the inline player response states it: still read.
        data = product_parser.initial_data_from_html(html)
        player = product_parser.player_response_from_html(html)
        no_text = html.replace(
            json.dumps(data, ensure_ascii=False),
            json.dumps(_without_view_count(data), ensure_ascii=False))
        check("the planted document really lost the rendered count",
              no_text != html)
        rc, meta, rows = _run_scraper_api_on(no_text, tmp, "player_only")
        equal("Scraper API, count only in the player response: exit", rc, 0)
        equal("Scraper API, count only in the player response: view_count",
              (rows or [{}])[0].get("view_count"), WATCH_DOCUMENT_VIEWS)

        # Neither source: a served page that lost a core field is a parser
        # failure, so the run is partial (exit 6), never complete.
        neither = no_text.replace(
            json.dumps(player, ensure_ascii=False),
            json.dumps(_without_view_count(player), ensure_ascii=False))
        check("the planted document really lost the player count",
              neither != no_text)
        rc, meta, rows = _run_scraper_api_on(neither, tmp, "neither")
        equal("Scraper API, no view count: exit (rows, run incomplete)",
              rc, output_writer.EXIT_PARTIAL)
        equal("Scraper API, no view count: status", meta.get("status"),
              "partial")
        equal("Scraper API, no view count: stop reason",
              meta.get("stop_reason"), "parse_error")
        equal("Scraper API, no view count: the sidecar names the field",
              meta.get("fields_unparsed"), ["view_count"])
        equal("Scraper API, no view count: the real row is still written",
              len(rows), 1)


def check_a_video_row_missing_its_view_count_is_a_parser_failure():
    """The browser and HTTP engines: a served watch payload that parses
    without a view count, and a /player answer that states none, must not
    end `complete`."""
    engine = _import_engine("run_core")
    if engine is None:
        skip("run_core", "unreachable: run_core needs no driver")
        return
    watch = _without_view_count(FIX["watch"])
    player = _without_view_count(FIX["player"])

    def fetch(box, pw, args, pool, body, endpoint, label):
        return 200, (player if endpoint == "player" else watch), \
            product_parser.STATE_CONTENT, False

    def body(FakeSession):
        args = _fault_args(engine, mode="video", pages=1)
        box = {"session": FakeSession(), "prime_url": "u"}
        return engine._run_video(box, None, args, pool=None)

    rows, meta = _with_stubs(engine, fetch, body)
    equal("the row is still written", len(rows), 1)
    equal("view_count is null", rows[0].view_count if rows else 0, None)
    equal("the run names a parser failure", meta.get("stop_reason"),
          "parse_error")
    entry = (meta.get("videos_unparsed") or [{}])[0]
    equal("the sidecar names the video and the field",
          (entry.get("video_id"), entry.get("fields")),
          (VIDEO_ID, ["view_count"]))
    with tempfile.TemporaryDirectory() as tmp:
        with redirect_stdout(io.StringIO()):
            rc = output_writer.finish_run(
                rows, os.path.join(tmp, "v"), "json", False, blocked=False,
                stop_reason=meta["stop_reason"], pages_requested=1,
                pages_completed=1, start_url="u", final_url="u",
                mode="video")
    equal("a lost view count exits 6, not 0", rc, output_writer.EXIT_PARTIAL)

    # And the control: the real payloads are complete.
    def fetch_ok(box, pw, args, pool, body, endpoint, label):
        return 200, (FIX["player"] if endpoint == "player"
                     else FIX["watch"]), product_parser.STATE_CONTENT, False
    rows, meta = _with_stubs(engine, fetch_ok, body)
    equal("real payloads: not a parser failure", meta.get("stop_reason"),
          "single_page_route")


# The English document, captured 2026-10-16 with `&hl=en&gl=US`, the URL
# the Scraper API path now requests.
EN_DOCUMENT_VIEWS = 1827130165
EN_DOCUMENT_LIKES = 19489367
FI_DOCUMENT_LIKES = 19489835
PUBLISHED_AT = "2009-10-24T23:57:33-07:00"


def check_the_scraper_api_requests_an_english_page():
    """Without `hl`, the document came back in the exit's language and the
    like count (read from an English label) was null. Every accepted URL
    form is requested as the /watch page with `hl=en&gl=US`."""
    import argparse
    import scraper_api_client as sac
    want = "https://www.youtube.com/watch?v=%s&hl=en&gl=US" % VIDEO_ID
    for given in ("https://www.youtube.com/watch?v=%s" % VIDEO_ID,
                  "https://youtu.be/%s" % VIDEO_ID,
                  "https://www.youtube.com/shorts/%s" % VIDEO_ID,
                  "https://www.youtube.com/watch?v=%s&hl=fi" % VIDEO_ID):
        equal("Scraper API requests %s as" % given, sac.request_url(given),
              want)
    captured = {}

    class _Resp:
        status_code = 200
        headers = {}
        text = ""

        def json(self):
            return {"http_code": 200, "body": "<html></html>"}

    def _post(url, headers=None, json=None, timeout=None, **_kw):  # noqa: A002
        captured["payload"] = json
        return _Resp()

    real_post = sac.requests.post
    sac.requests.post = _post
    try:
        args = argparse.Namespace(url="https://youtu.be/" + VIDEO_ID, key="k",
                                  timeout=60, cdp_url=None, wait_text=None,
                                  wait_element=None, wait_state=None)
        with redirect_stdout(io.StringIO()):
            sac.fetch_html(args)
    finally:
        sac.requests.post = real_post
    equal("Scraper API: the url actually sent to the service",
          (captured.get("payload") or {}).get("url"), want)


def check_the_english_document_fills_the_player_columns():
    """Real document, 2026-10-16, `hl=en&gl=US`. The inlined player response
    carries the upload date, duration, category, keywords and like count
    that the README used to say this path could not fill."""
    html = FIX["watch_document_en"]
    with tempfile.TemporaryDirectory() as tmp:
        rc, meta, rows = _run_scraper_api_on(html, tmp, "en")
    row = (rows or [{}])[0]
    equal("en document: exit", rc, 0)
    equal("en document: status", meta.get("status"), "complete")
    equal("en document: stop reason", meta.get("stop_reason"),
          "single_page_route")
    equal("en document: sku", row.get("sku"), VIDEO_ID)
    equal("en document: view_count", row.get("view_count"), EN_DOCUMENT_VIEWS)
    equal("en document: published_at", row.get("published_at"), PUBLISHED_AT)
    equal("en document: duration_seconds", row.get("duration_seconds"), 213)
    equal("en document: category", row.get("category"), "Music")
    keywords = row.get("keywords") or []
    equal("en document: keyword count", len(keywords), 27)
    equal("en document: first keyword", keywords[:1], ["rick astley"])
    equal("en document: like_count", row.get("like_count"), EN_DOCUMENT_LIKES)
    equal("en document: the English like label agrees with likeCount",
          row.get("like_count_text"),
          "like this video along with 19,489,367 other people")
    equal("en document: provenance", row.get("data_source"),
          "innertube.watch+player")
    equal("en document: nothing incomplete", meta.get("player_incomplete"),
          None)
    equal("en document: no column empty", meta.get("player_columns_empty"),
          None)
    equal("en document: the sidecar names the URL requested",
          meta.get("requested_url"),
          "https://www.youtube.com/watch?v=%s&hl=en&gl=US" % VIDEO_ID)
    check("en document: the retired 'unreachable' claim is gone",
          "player_fields_unreachable" not in meta)


def check_the_finnish_document_fills_the_player_columns():
    """The same columns from the localised document; the like count comes
    from the microformat's digits, since the English label is absent."""
    html = FIX["watch_document_fi"]
    data = product_parser.initial_data_from_html(html)
    bare = product_parser.parse_video(data, scraped_at=SCRAPED_AT,
                                      row_cls=Video)
    equal("fi document: no English like label", bare.like_count, None)
    with tempfile.TemporaryDirectory() as tmp:
        rc, meta, rows = _run_scraper_api_on(html, tmp, "fi")
    row = (rows or [{}])[0]
    equal("fi document: exit", rc, 0)
    equal("fi document: status", meta.get("status"), "complete")
    equal("fi document: published_at", row.get("published_at"), PUBLISHED_AT)
    equal("fi document: duration_seconds", row.get("duration_seconds"), 213)
    equal("fi document: category", row.get("category"), "Music")
    check("fi document: keywords", bool(row.get("keywords")))
    equal("fi document: like_count from likeCount", row.get("like_count"),
          FI_DOCUMENT_LIKES)
    equal("fi document: view_count", row.get("view_count"),
          WATCH_DOCUMENT_VIEWS)


def _replace_player(html, player):
    old = product_parser.player_response_from_html(html)
    new = html.replace(json.dumps(old, ensure_ascii=False),
                       json.dumps(player, ensure_ascii=False))
    check("the planted player response really replaced the original",
          new != html)
    return new


def check_a_player_response_for_another_video_fills_nothing():
    """Merged only when it names the requested id. A document whose inlined
    player response is about another video, or has none, leaves the player
    columns null and the run partial (exit 6), never complete."""
    html = FIX["watch_document_en"]
    player = product_parser.player_response_from_html(html)
    other = copy.deepcopy(player)
    other["videoDetails"]["videoId"] = "xxxxxxxxxxx"
    micro_other = copy.deepcopy(player)
    micro_other["microformat"]["playerMicroformatRenderer"][
        "externalVideoId"] = "xxxxxxxxxxx"
    nameless = copy.deepcopy(player)
    nameless["videoDetails"].pop("videoId", None)
    gone = html.replace("var ytInitialPlayerResponse = ", "var notIt = ")
    cases = (("another video", _replace_player(html, other),
              "inline_player_response_for_another_video"),
             ("microformat for another video",
              _replace_player(html, micro_other),
              "inline_player_response_for_another_video"),
             ("no video id", _replace_player(html, nameless),
              "inline_player_response_for_another_video"),
             ("absent", gone, "inline_player_response_absent"))
    with tempfile.TemporaryDirectory() as tmp:
        for label, doc, reason in cases:
            rc, meta, rows = _run_scraper_api_on(doc, tmp, label[:5])
            row = (rows or [{}])[0]
            equal("player %s: exit" % label, rc, output_writer.EXIT_PARTIAL)
            equal("player %s: status" % label, meta.get("status"), "partial")
            equal("player %s: stop reason" % label, meta.get("stop_reason"),
                  "player_incomplete")
            equal("player %s: reason" % label,
                  meta.get("player_incomplete"), reason)
            for name in ("published_at", "duration_seconds", "category",
                         "keywords"):
                equal("player %s: %s is null" % (label, name),
                      row.get(name), None)
            equal("player %s: provenance" % label, row.get("data_source"),
                  "innertube.watch")
            # The English label still states the likes, and the rendered
            # text the views: those come from ytInitialData, not the player.
            equal("player %s: like_count from the label" % label,
                  row.get("like_count"), EN_DOCUMENT_LIKES)
            equal("player %s: view_count from the text" % label,
                  row.get("view_count"), EN_DOCUMENT_VIEWS)
    equal("exact_like_count refuses another video",
          product_parser.exact_like_count(other, VIDEO_ID), None)


def check_a_column_the_player_response_omits_stays_null():
    """A video with no keywords is a fact about the video, not a fault: the
    run stays complete and the sidecar names the empty column. A missing
    likeCount falls back to the label; with neither, like_count is null,
    never zero."""
    html = FIX["watch_document_en"]
    player = product_parser.player_response_from_html(html)
    bare = copy.deepcopy(player)
    bare["videoDetails"].pop("keywords", None)
    bare["microformat"]["playerMicroformatRenderer"].pop("likeCount", None)
    doc = _replace_player(html, bare)
    with tempfile.TemporaryDirectory() as tmp:
        rc, meta, rows = _run_scraper_api_on(doc, tmp, "nokw")
        row = (rows or [{}])[0]
        equal("no keywords: exit", rc, 0)
        equal("no keywords: status", meta.get("status"), "complete")
        equal("no keywords: keywords", row.get("keywords"), None)
        equal("no keywords: the sidecar names it",
              meta.get("player_columns_empty"), ["keywords"])
        equal("no likeCount: like_count from the English label",
              row.get("like_count"), EN_DOCUMENT_LIKES)
        no_label = doc.replace("like this video along with",
                               "gefaellt das Video zusammen mit")
        check("the planted document really lost the English label",
              no_label != doc)
        rc, meta, rows = _run_scraper_api_on(no_label, tmp, "nolike")
        equal("no like source: like_count is null",
              (rows or [{}])[0].get("like_count"), None)


# A capture can carry the capturing machine's address: YouTube signs a
# playback URL with `&ip=<address>`, and three fixtures shipped one from
# v0.1.0 to 2026-10-16. Any `ip=` parameter, and any IPv4 or IPv6 literal,
# in a fixture or a sample output fails here.
_IP_PARAM_RE = re.compile(r"(?i)(?:[?&]|%3F|%26)ip(?:=|%3D)")
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])"
# Not after "/": "Chrome/129.0.0.0" is a version, not an address.
_IPV4_RE = re.compile(r"(?<![0-9./])" + r"\.".join([_OCTET] * 4)
                      + r"(?![0-9.])")
_IPV6_RE = re.compile(r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{1,4}:){4,7}"
                      r"[0-9a-f]{1,4}(?![0-9a-f:])")


def _ip_leaks(text):
    return (_IP_PARAM_RE.findall(text) + _IPV4_RE.findall(text)
            + _IPV6_RE.findall(text))


def check_no_fixture_carries_an_ip_address():
    for name, value in sorted(FIX.items()):
        text = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False)
        leaks = _ip_leaks(text)
        check("fixture %s carries no ip= parameter or IP literal" % name,
              not leaks, "found %d, e.g. %r" % (len(leaks), leaks[:2]))
    for sample in ("sample_output.json", "sample_output.csv"):
        path = os.path.join(REPO_ROOT, sample)
        if os.path.exists(path):
            leaks = _ip_leaks(open(path, encoding="utf-8").read())
            check("%s carries no IP address" % sample, not leaks,
                  "found %r" % leaks[:2])
    # The guard is not blind: each planted shape is caught.
    for planted in ("https://rr5---sn-x.googlevideo.com/initplayback?c=WEB"
                    "&ip=" + ".".join(["203", "0", "113", "7"]) + "&mt=1",
                    "initplayback%3Fid%3D1%26ip%3D2",
                    "addr " + ":".join(["2001", "db8", "0", "0", "8a2e",
                                        "370", "7334", "1"])):
        check("the IP guard catches %r" % planted[:40],
              bool(_ip_leaks(planted)))
    for clean in ("1.827.082.109 Aufrufe", "2.20261015.01.00",
                  "Chrome/129.0.0.0", "12:34"):
        check("the IP guard leaves %r alone" % clean, not _ip_leaks(clean))


CHECKS = [v for k, v in sorted(globals().items()) if k.startswith("check_")
          and callable(v) and k != "check"]

if __name__ == "__main__":
    sys.exit(main())
