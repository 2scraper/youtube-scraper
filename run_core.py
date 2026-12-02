#!/usr/bin/env python3
"""run_core.py — the run, once, for every transport.

Every engine in this repo used to carry its own copy of what follows.
Measured on 2026-09-25, the day before this module existed: of the 29
definitions the three engines shared, **24 were byte-identical** — 1,078
lines each, 2,156 of them duplicated — and the five that differed were
exactly the five that touch a browser library. `scrape()` differed by one
line, the engine's own name.

So this is a move, not a rewrite, and it is the family's shared-loop pattern
(binance-scraper: one fetch loop, three drivers) applied to a repo whose
duplication had already been measured and left in place.

Two things follow, and both were the point:

* **The HTTP transport no longer needs a browser library to exist.**
  `playwright_scraper.py` imports Playwright at module level — it
  must, so the suite's skip and CI's import check keep working —
  and it used to be the only CLI, including for the path that opens no
  browser. A reader following this repo's own quick start, which installs
  `requirements.txt` and no engine, met `ModuleNotFoundError: No module
  named 'playwright'` on their first command. `youtube_scraper.py`
  imports this module and no driver.
* **A fix lands once.** Four of the 2026-09-25 audit's findings live in
  the code below; before this module they were twelve edits with three
  chances to disagree.

The driver interface is deliberately tiny and was DERIVED rather than
designed: exactly four members, because exactly four names in the shared
code reached into a browser.

    name                      "playwright" | "selenium" | "puppeteer"
    context()                 the driver's own lifetime as a context
                              manager, yielding the driver with its
                              handle bound
    launch_local(args, pool)  -> a session
    connect_remote(args)      -> a session

No JavaScript crosses that boundary: Selenium's
`execute_script` takes a function BODY with an explicit return while the
other two take an arrow expression, so a shared module that passed JS
would quietly acquire one driver's dialect.
"""


import argparse
import json
import logging
import queue
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from captcha_solver import (detect_recaptcha_v3, detect_recaptcha_in_page,
                            reconcile_detections, solve_recaptcha,
                            CaptchaUnsolvable, INJECT_TOKEN_JS,
                            RECAPTCHA_DISCOVERY_JS)
from output_writer import (COMPLETE_STOP_REASONS, Comment, Video,
                           dedupe_by_key, finish_run,
                           utc_now, EXIT_API_ERROR, EXIT_NO_PRODUCTS,
                           SOURCE_DEFAULT)
import page_flow
from page_flow import SolveBudget
from http_transport import HttpSession, TransportError
import product_parser as parser
from product_parser import (CLIENT_VERSION_URL, DEFAULT_LOCALE, DEFAULT_REGION,
                            DEFAULT_SORT, FALLBACK_CLIENT_VERSION, SORTS,
                            canonical_video_url, client_version_from_text,
                            continuation_body, innertube_headers,
                            innertube_url, is_supported_url, parse_comments,
                            parse_search, parse_video, player_body,
                            search_body, video_body, video_id_from_url)
from proxy_pool import (from_args as proxy_pool_from_args, to_playwright, mask,
                        ROTATE_MODES, ProxyError, ProxyPool)
import env_config

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("youtube_scraper")

# "The driver failed" is a property of the SESSION here, not a module
# constant: each session carries `errors`, the tuple its own library
# raises. A module-level binding would have been written by whichever
# engine imported last, which is the kind of quiet global this extraction
# exists to remove.

MODES = ("comments", "video", "search")
DEFAULT_MODE = "comments"

# Every remote call is bounded. Playwright's request API
# takes a per-call timeout and does not impose one of its own.
REQUEST_TIMEOUT_MS = 30_000
NAVIGATION_TIMEOUT_MS = 60_000

# How many comments a `--pages N` run expects, used only to make the
# closing log honest about what N meant.
# The columns only `/youtubei/v1/player` publishes. A video row missing
# any of them was built from half its sources, and half an identity is worse than none precisely because it
# looks whole.
PLAYER_ONLY_FIELDS = ("published_at", "duration_seconds", "category",
                      "keywords")

COMMENTS_PER_PAGE = parser.PAGE_SIZE
REPLIES_PER_PAGE = parser.REPLY_PAGE_SIZE



@dataclass
class PageOutcome:
    """One fetch attempt's result, in page order rather than arrival order.

    Merging by arrival order makes the output depend on which
    worker finished first. Workers return these and the caller sorts.
    """
    number: int
    # Which video this outcome is about. The sidecar used to name a
    # position instead ("number": 2), which a reader can only resolve by
    # re-deriving the input order — and cannot resolve at all once a
    # worker fails before the order is established (2026-09-25 audit, F06).
    video_id: Optional[str] = None
    rows: List[Any] = field(default_factory=list)
    state: str = parser.STATE_UNKNOWN
    status: Optional[int] = None
    blocked: bool = False
    error: Optional[str] = None
    next_token: Optional[str] = None
    # Which of the /player-only columns the SITE left empty on a row whose
    # /player call DID answer. Information for the sidecar, never a fault.
    player_fields_empty: List[str] = field(default_factory=list)
    # Core video columns a SERVED watch page states and the parser lost.
    # A fault, unlike the field above: the run is a parser failure.
    fields_missing: List[str] = field(default_factory=list)
    payload: Optional[Any] = None
    attempted: bool = True

def _mask_credentials(text: Any) -> str:
    """Mask every credential in a string, not just the first.

    A masker that handles the first occurrence prints the
    password the other four times and looks like it is working — Playwright
    repeats a CDP endpoint five times in one error, once in the message and
    four more in its call log.
    """
    import re
    out = str(text)
    out = re.sub(r"(?i)\b((?:client)?key|token|api[_-]?key|password)=[^&\s\"']+",
                 r"\1=***", out)
    out = re.sub(r"(wss?://)([^:/@\s]+):([^@\s]+)@", r"\1***:***@", out)
    return out

def _chrome_ua(chromium_version: str) -> str:
    """A user agent built from the Chromium actually installed.

    A hardcoded version drifts from whatever is installed,
    and claiming an older Chrome than the JS engine and TLS handshake
    report is itself a mismatch.
    """
    major = (chromium_version or "").split(".")[0] or "140"
    return (f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")

def _proxy_failure(exc: Exception) -> str:
    """Name a dead proxy, or "" for anything else.

    Chromium reports a dead proxy as a generic error, not a
    timeout, and the two want opposite responses — a timeout deserves
    another try at the SAME exit, a dead proxy a DIFFERENT one. Catching
    only the timeout type let this escape as a traceback in a sibling repo.
    """
    text = str(exc)
    for marker in ("ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
                   "ERR_PROXY_AUTH_UNSUPPORTED", "ERR_UNEXPECTED_PROXY_AUTH",
                   "ERR_PROXY_CERTIFICATE_INVALID"):
        if marker in text:
            return marker
    return ""

class _TransportError(RuntimeError):
    """A transport-level failure, already masked."""

def _open_http(args, pool: Optional[ProxyPool]) -> HttpSession:
    """The default transport: the endpoint, without a browser in front.

    Measured on this machine, one page of twenty comments — browser 3.1 s
    against 0.9 s here, for identical work and identical rows. The browser
    is what `--transport auto` falls back to when the site actually
    challenges, which on YouTube it never has.
    """
    proxy_url = pool.current if pool else (args.proxy or None)
    user_agent = _chrome_ua("")
    if args.fingerprint:
        # An HTTP client can carry the user agent and the language list but
        # not the client hints, the platform or the WebGL strings — so it
        # can only ever wear HALF an identity, which was measured on a sibling
        # site as worse than none. Refused rather than half-applied.
        logger.warning("--fingerprint is ignored on the HTTP transport: an "
                       "HTTP client cannot carry client hints, so it would "
                       "wear half an identity, which is worse than none. "
                       "Use --transport browser for a full one.")
    return HttpSession(proxy_url, user_agent, FALLBACK_CLIENT_VERSION)

def _open_session(pw, args, pool: Optional[ProxyPool], transport=None):
    """Open the transport this WORKER is on.

    `transport` is passed explicitly rather than read from `args` because
    the `auto` fallback used to escalate by assigning
    `args.transport = "browser"` — and `args` is one object shared by
    every worker, so one worker meeting a refusal silently switched all of
    them (2026-09-25 audit). The escalation is now recorded on the
    worker's own session box.
    """
    transport = transport or getattr(args, "transport", "auto")
    if transport in ("auto", "http") and not args.cdp_endpoint:
        return _open_http(args, pool)
    session = (pw.connect_remote(args) if args.cdp_endpoint
               else pw.launch_local(args, pool))
    if args.proxy_rotate == "per-run" or not pool:
        logger.info("Browser up%s", f" via {mask(session.proxy_url)}"
                    if session.proxy_url else "")
    return session

def _prime_session(session, args, url: str) -> Optional[int]:
    """Load a real page so the context carries the site's own cookies.

    Also where the client version comes from, at no extra cost: the watch
    page states `INNERTUBE_CLIENT_VERSION` and the browser already has it.
    A hardcoded version drifts from what the site is serving, which is the
    same objection that applies to a hardcoded user agent.

    Falls back to `/sw.js_data` — 2.8 KB against the watch page's 1.4 MB —
    and then to the constant, and says which it used.
    """
    status = None
    try:
        status = session.goto(url)
    except session.errors as exc:
        failure = _proxy_failure(exc)
        if failure:
            raise
        logger.warning("Could not open %s (%s) — the InnerTube calls are "
                       "tried anyway, they do not need the page.",
                       url, _mask_credentials(exc))

    if not isinstance(session, HttpSession):
        # Skipped for the HTTP transport rather than allowed to poll: with
        # no DOM the count is 0 forever, so the wait could only ever cost
        # its full budget and then proceed anyway.
        page_flow.wait_for_count(session.count_selector,
                                 page_flow.ready_selector(args.mode),
                                 page_flow.min_matches(args.mode),
                                 timeout_ms=min(10_000,
                                                page_flow.content_timeout_ms(
                                                    args.mode)))

    version = client_version_from_text(session.content())
    if not version:
        try:
            _, text = session.get_text(CLIENT_VERSION_URL)
            version = client_version_from_text(text)
        except (_TransportError, TransportError) as exc:
            logger.debug("sw.js_data unreachable: %s", exc)
    if version:
        session.client_version = version
        logger.info("InnerTube client version %s (read from the site)", version)
    else:
        logger.warning("Could not read the live InnerTube client version; "
                       "falling back to %s. If calls start failing with 400, "
                       "this is the first thing to check.",
                       FALLBACK_CLIENT_VERSION)
    return status

def handle_captcha_if_present(session, args, budget: SolveBudget) -> bool:
    """Route to the browser handler, or say why there is nothing to do.

    The annotation on this used to promise a browser session, which
    stopped being true the moment a transport without a page existed. On
    the HTTP transport there is no document to inject a token into and no
    DOM to detect a widget in, so this returns False and says so ONCE per
    run rather than per page — a warning repeated forty times is a warning
    nobody reads.
    """
    if isinstance(session, HttpSession):
        if args.solve_captcha != "never" and not getattr(
                args, "_http_solve_warned", False):
            args._http_solve_warned = True
            logger.warning("A challenge cannot be solved on the HTTP "
                           "transport: there is no page to inject a token "
                           "into. --transport auto (the default) starts a "
                           "browser when the site refuses.")
        return False
    return _handle_captcha_in_browser(session, args, budget)

def _handle_captcha_in_browser(session, args,
                               budget: SolveBudget) -> bool:
    """Detect and, if it is worth paying for, solve a challenge.

    Both call sites — before classification and after — go through the same
    `SolveBudget`. `SOLVES_PER_PAGE` once read
    like an enforced limit in every repo in this family and was not one,
    because only the second of the two calls was counted. One page bought
    three solves on a site where a challenge rendered on every fetch.

    A missing key or a solver error is a WARNING and the run continues
: detection is not the same as blocking, and a run that
    already has data must not die because a solve failed.
    """
    if args.solve_captcha == "never":
        return False
    html = session.content()
    if not html:
        return False
    static = detect_recaptcha_v3(html, session.url)
    live = None
    try:
        live = detect_recaptcha_in_page(session.evaluate, session.url)
    except Exception:                              # noqa: BLE001
        live = None
    challenge = reconcile_detections(static, live)
    if challenge is None:
        return False
    if not budget.may_spend():
        logger.warning("A challenge is present and this page's solve budget "
                       "(%d) is already spent — not paying twice for one "
                       "page.", budget.limit)
        return False
    if not args.twocaptcha_key:
        logger.warning("A captcha is present and no --twocaptcha-key was "
                       "given; continuing unsolved. The run reports exit 3 "
                       "if it really was blocked.")
        return False
    if not budget.spend():
        return False
    if args.cdp_endpoint:
        # The token is MINTED over plain HTTPS from this machine and then
        # installed into a browser that is somewhere else entirely. A
        # Scraping Browser endpoint carries a `country-` segment, so the
        # solve can be issued on one continent and replayed from another —
        # and a token a challenge issuer binds to the solving address is
        # then worthless on arrival. Said out loud rather than left to be
        # discovered from a bill: nothing here can fix it, and the remedy
        # is the endpoint's own auto-solve (`Captcha.setAutoSolve`), which
        # runs where the browser is.
        logger.warning("Solving over --cdp-endpoint mints the token from "
                       "THIS machine and installs it into a remote browser, "
                       "so it may be issued on a different exit than the one "
                       "that will use it. If the token is refused, that is "
                       "the likeliest reason.")
    try:
        token = solve_recaptcha(challenge, args.twocaptcha_key,
                                min_score=args.min_score,
                                api_version=args.captcha_api)
    except CaptchaUnsolvable as exc:
        logger.warning("Captcha not solved: %s", _mask_credentials(exc))
        return False
    except Exception as exc:                      # noqa: BLE001
        logger.warning("Captcha solver failed: %s", _mask_credentials(exc))
        return False
    if session.evaluate(INJECT_TOKEN_JS, token) is None:
        logger.warning("Could not inject the solved token into the page.")
        return False
    logger.info("Captcha solved and token injected.")
    return True

def _dump(args, name: str, payload: Any) -> None:
    """Write the exact bytes a call returned.

    On SUCCESS too, not only on failure: a run can return
    the right count with a field silently unpopulated, and then the exact
    payload is the only way to tell a parsing bug from a too-early
    snapshot.
    """
    if not args.dump_html:
        return
    path = f"{args.out}_{name}.json"
    try:
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(payload, (dict, list)):
                json.dump(payload, handle, ensure_ascii=False)
            else:
                handle.write(str(payload))
        logger.info("Wrote %s", path)
    except OSError as exc:
        logger.warning("Could not write %s: %s", path, exc)

def _call(session, args, body: Dict[str, Any],
          endpoint: str, budget: SolveBudget,
          label: str) -> Tuple[Optional[int], Any, str]:
    """POST once and classify the answer. No retries here — that is above."""
    url = innertube_url(endpoint)
    headers = innertube_headers(session.client_version)
    status, payload = session.post_json(url, headers, body)
    state = page_flow.classify(payload, status, url, args.mode, endpoint)
    logger.debug("%s -> http %s, state %s", label, status, state)
    return status, payload, state

def _fetch_with_policy(session_box: Dict[str, Any], pw, args,
                       pool: Optional[ProxyPool], body: Dict[str, Any],
                       endpoint: str, label: str
                       ) -> Tuple[Optional[int], Any, str, bool]:
    """One call plus the retry / rotate / solve policy around it.

    `session_box` holds the live session so a rotation can replace it: a
    rotation is a fresh browser, never a proxy swapped under a live
    session.
    """
    budget = SolveBudget()
    attempts = max(1, int(args.retries) + 1)
    blocked_seen = False
    status = payload = None
    state = parser.STATE_UNKNOWN

    for attempt in range(1, attempts + 1):
        session = session_box["session"]
        # First of the two solve call sites: clear a challenge BEFORE the
        # answer is judged, so a gated page is not classified on its
        # interstitial.
        if args.solve_captcha == "always":
            handle_captcha_if_present(session, args, budget)
        try:
            status, payload, state = _call(session, args, body, endpoint,
                                           budget, label)
        except (_TransportError, TransportError) as exc:
            state = parser.STATE_ERROR
            payload = str(exc)
            status = None
            exit_failed = _proxy_failure(exc)
            if exit_failed:
                # A dead proxy is NOT a timeout, and the two want opposite
                # responses: a timeout deserves another try at the SAME
                # exit, a dead proxy a DIFFERENT one. Chromium reports it
                # as a generic error rather than as a timeout, which is how
                # this escaped as a traceback in a sibling repo.
                logger.warning("%s failed at the EXIT, not at the site: %s "
                               "via %s. %s", label, exit_failed,
                               mask(session.proxy_url),
                               "Rotating rather than retrying the same "
                               "address." if pool else
                               "No proxy pool, so there is no other exit to "
                               "rotate to.")
                if pool:
                    pool.advance(exit_failed)
                    session_box["session"].close()
                    session_box["session"] = _open_session(
                        pw, args, pool, session_box.get("transport"))
                    _prime_session(session_box["session"], args,
                                   session_box["prime_url"])
            else:
                logger.warning("%s failed after %d attempt(s): %s",
                               label, attempt, exc)

        if page_flow.counts_as_blocked(state):
            blocked_seen = True
            # `auto` means HTTP until the site says otherwise, and this is
            # otherwise. An HTTP client has nowhere to put a solved token,
            # no cookie jar a challenge issuer will accept and no DOM to
            # find a widget in, so the only useful response to a refusal is
            # to stop being an HTTP client.
            #
            # Once per run, and then never again: a site that challenged
            # once will challenge again, and flapping between transports
            # would pay the browser's start-up cost on every page while
            # looking like it was trying something new.
            if (session_box.get("transport",
                                getattr(args, "transport", "auto")) == "auto"
                    and isinstance(session_box["session"], HttpSession)):
                logger.warning("%s was refused over plain HTTP (%s) — "
                               "starting a browser and retrying. This is "
                               "what --transport auto is for, and it happens "
                               "once per run.", label, state)
                session_box["session"].close()
                session_box["transport"] = "browser"
                session_box.setdefault("fallbacks", []).append(
                    {"at": label, "from": "http", "to": "browser",
                     "reason": state})
                session_box["session"] = _open_session(
                    pw, args, pool, transport="browser")
                _prime_session(session_box["session"], args,
                               session_box["prime_url"])
                continue
            # Second call site, same budget.
            if page_flow.should_solve(state):
                handle_captcha_if_present(session, args, budget)

        if not page_flow.should_retry(state) or attempt >= attempts:
            break
        if page_flow.counts_as_blocked(state):
            if not page_flow.RETRY_ON_BLOCKED:
                break
            budget_left = (args.proxy_block_retries if pool
                           else page_flow.BLOCK_RETRIES_WITHOUT_POOL)
            if attempt > budget_left:
                break
            if pool and pool.rotates_per_page():
                pool.advance(f"state {state}")
                logger.info("Rotating exit and rebuilding the browser — a "
                            "rotation is a fresh browser, never a proxy "
                            "swapped under a live session.")
                session_box["session"].close()
                session_box["session"] = _open_session(
                    pw, args, pool, session_box.get("transport"))
                _prime_session(session_box["session"], args,
                               session_box["prime_url"])
        logger.info("%s: state %s, retrying (%d/%d) in %.1fs",
                    label, state, attempt, attempts - 1, args.retry_delay)
        time.sleep(args.retry_delay)

    return status, payload, state, blocked_seen

def _rotate_if_per_page(session_box, pw, args, pool, why: str) -> bool:
    """Take a new exit between pages, when `--proxy-rotate per-page` asked.

    This is what that mode NAMES and, before this, not what it did:
    `pool.advance()` was reached only from a dead exit or a refusal, so a
    run whose pages all succeeded stayed on one address for its whole
    life. The flag read like a traffic-spreading control and was a
    recovery control — a setting that looks configurable and is not
    (the same defect as a `.env` setting the code never reads).

    A rotation is a FRESH BROWSER: cookies a bot manager
    issued against exit A and replayed from exit B are a stronger signal
    than either address alone, so the session is torn down and rebuilt
    rather than having its proxy swapped underneath it.

    Safe to do mid-chain on this site, and that is measured rather than
    assumed: a continuation token fetched by one client was replayed
    successfully by a bare HTTP client with no cookies at all, so the
    token is not bound to the session that received it.
    """
    if not pool or not pool.rotates_per_page() or len(pool) < 2:
        return False
    pool.advance(why)
    session_box["session"].close()
    session_box["session"] = _open_session(pw, args, pool,
                                           session_box.get("transport"))
    _prime_session(session_box["session"], args, session_box["prime_url"])
    return True

def _run_comments(session_box, pw, args, pool) -> Tuple[List[Any], Dict[str, Any]]:
    """Walk the continuation chain, page by page, in the order it is given."""
    video_id = video_id_from_url(args.url)
    session = session_box["session"]
    scraped_at = utc_now()

    status, watch, state, blocked = _fetch_with_policy(
        session_box, pw, args, pool,
        video_body(video_id, session_box["session"].client_version,
                   args.locale, args.region),
        "next", f"watch {video_id}")
    _dump(args, "watch", watch)

    meta: Dict[str, Any] = {"video_id": video_id, "sort": args.sort,
                            "replies": bool(args.replies),
                            "client_version": session_box["session"].client_version}

    if state == parser.STATE_VIDEO_UNAVAILABLE:
        logger.error("Video %s is unavailable — private, deleted, or never "
                     "there. That is the site's answer, not a block.", video_id)
        return [], dict(meta, stop_reason="video_unavailable", pages_completed=0,
                        blocked=False)
    if state == parser.STATE_COMMENTS_DISABLED:
        reason = parser.disabled_reason(watch) or "comments are turned off"
        logger.error("Comments are turned off for %s (%s). The site answered "
                     "the question; there is nothing to fetch.", video_id, reason)
        return [], dict(meta, stop_reason="comments_disabled", pages_completed=0,
                        blocked=False)
    if state != parser.STATE_CONTENT:
        return [], dict(meta, stop_reason=f"watch_{state}", pages_completed=0,
                        blocked=blocked)

    video_row = parse_video(watch, video_id=video_id, scraped_at=scraped_at,
                            row_cls=Video)
    video_title = video_row.title if video_row else None
    meta["video_title"] = video_title

    # The site hands out TWO kinds of first token and they are not
    # interchangeable. The comment SECTION's token is what the page itself
    # uses on load, and its response carries the `commentsHeaderRenderer`
    # with the video's exact comment total in it. A token taken from the
    # SORT MENU fetches the same comments and omits that header — measured,
    # and it is why the first live run recorded `total_comments: null` on a
    # video with two and a half million of them. So the section token is
    # used for the site's own default ordering, and the menu token only
    # when a different one was asked for.
    tokens = parser.sort_tokens(watch)
    section_token = parser.comments_token(watch)
    if args.sort == DEFAULT_SORT and section_token:
        token = section_token
    else:
        token = tokens.get(args.sort) or section_token
        if args.sort not in tokens:
            logger.warning("The site's sort menu did not offer %r on this "
                           "video; using its default ordering and recording "
                           "that in the rows.", args.sort)
    if not token:
        return [], dict(meta, stop_reason="no_comment_token", pages_completed=0,
                        blocked=blocked)

    if not page_flow.pagination_is_addressable("", args.mode):
        # Said once, in the run's own log, rather than left to be inferred
        # from the absence of workers: page 5's address is inside page 4,
        # so this walk cannot be planned ahead or split.
        logger.info("This listing is not independently addressable — each "
                    "page's token comes from the page before it, so the "
                    "walk is sequential.")

    rows: List[Any] = []
    seen: set = set()
    pages_failed: List[int] = []
    total_comments = None
    pending_replies: List[Tuple[str, str]] = []
    pages = page_flow.pages_to_plan(args.pages, None)
    completed = 0
    stop_reason = "page_cap_reached"

    for page_no in range(1, pages + 1):
        status, payload, state, blocked_here = _fetch_with_policy(
            session_box, pw, args, pool,
            continuation_body(token, session_box["session"].client_version,
                              args.locale, args.region),
            "next", f"comments page {page_no}")
        blocked = blocked or blocked_here
        if page_no == 1:
            _dump(args, "comments_p1", payload)

        if state == parser.STATE_EMPTY:
            stated = (parser.total_comment_count(payload)
                      or parser.panel_comment_count(watch)[0])
            if page_no == 1 and stated:
                # The first page held no comment items, yet the site states
                # a nonzero total for this video. That is not "no comments":
                # the response's shape moved and nothing here read it.
                logger.error("Comments page 1 held no comment items although "
                             "the site states %s comments. That is a parser "
                             "failure, not an empty video. Re-run with "
                             "--dump-html and read the payload.", stated)
                pages_failed.append(page_no)
                stop_reason = "parse_error"
                break
            stop_reason = "pagination_exhausted"
            break
        if not page_flow.should_parse(state):
            pages_failed.append(page_no)
            stop_reason = f"page_{state}"
            break

        page_rows = parse_comments(
            payload, video_id=video_id, video_title=video_title,
            sort=parser.selected_sort(payload) or args.sort, page=page_no,
            scraped_at=scraped_at, row_cls=Comment)
        if not page_rows:
            # A payload the site plainly served that parsed to nothing is
            # OUR bug, and it gets its own name so it cannot be reported as
            # "this video has no comments".
            logger.error("Page %d was served (%d bytes) and parsed to zero "
                         "rows. That is a parser failure, not an empty "
                         "video. Re-run with --dump-html and read the "
                         "payload.", page_no, len(json.dumps(payload or {})))
            pages_failed.append(page_no)
            stop_reason = "parse_error"
            break

        if total_comments is None:
            # Exact, from the comment section's own header. The watch
            # payload's panel states an ABBREVIATED total ("2.4M") and is
            # the fallback, so the sidecar is never simply blank about how
            # big a sample this run is.
            total_comments = parser.total_comment_count(payload)
            if total_comments is None:
                total_comments = parser.panel_comment_count(watch)[0]
        kept = dedupe_by_key(page_rows, seen, key="sku")
        if len(kept) != len(page_rows):
            logger.info("Page %d: %d of %d comments were already seen — the "
                        "ranking moved under the run.", page_no,
                        len(page_rows) - len(kept), len(page_rows))
        rows.extend(kept)
        completed = page_no
        if args.replies:
            pending_replies.extend(parser.reply_tokens(payload))

        token = parser.next_page_token(payload)
        logger.info("Page %d: %d comments (%d total so far)%s", page_no,
                    len(kept), len(rows), "" if token else " — last page")
        if not token:
            stop_reason = "pagination_exhausted"
            break
        # Only when another page is actually going to be asked for. The
        # first version rotated after the LAST page too, which tore down a
        # browser and built a fresh one for a request that never came —
        # one wasted launch per run, invisible except in a rotation count.
        if page_no < pages:
            _rotate_if_per_page(session_box, pw, args, pool,
                                f"per-page, before page {page_no + 1}")
        if args.delay:
            time.sleep(args.delay)

    reply_failures: List[dict] = []
    pagination_stop_reason = stop_reason
    if pending_replies:
        reply_rows, reply_failures = _run_replies(
            session_box, pw, args, pool, pending_replies, video_id,
            video_title, scraped_at, seen)
        rows.extend(reply_rows)
        if reply_failures:
            # The run asked for these threads and did not get them, so it
            # is not complete — whatever the top-level loop stopped for.
            # The loop's own reason is kept in `extra` rather than
            # overwritten, because "we reached the page cap" and "three
            # reply threads failed" are two different facts and a reader
            # needs both.
            logger.warning("%d reply thread(s) did not come back: %s. The "
                           "run is PARTIAL — see reply_failures in the "
                           "sidecar.", len(reply_failures),
                           ", ".join(f["parent_id"] for f in reply_failures[:3])
                           + ("…" if len(reply_failures) > 3 else ""))
            stop_reason = "reply_threads_failed"

    meta.update({
        "stop_reason": stop_reason,
        "pages_completed": completed,
        "pages_failed": pages_failed,
        "blocked": blocked,
        "total_comments": total_comments,
        "comments_collected": len(rows),
        "sample_share_pct": page_flow.sample_share(len(rows), total_comments),
        # Requested, completed and failed, rather than one number that
        # counted the threads we INTENDED to expand. `reply_threads_expanded`
        # reported 20 whether all twenty came back or none did.
        "reply_threads_requested": len(pending_replies),
        "reply_threads_completed": len(pending_replies) - len(reply_failures),
        "reply_threads_failed": len(reply_failures),
        "reply_failures": reply_failures or None,
        "pagination_stop_reason": pagination_stop_reason,
        "video": video_row.__dict__ if video_row else None,
    })
    return rows, meta

def _run_replies(session_box, pw, args, pool, threads, video_id, video_title,
                 scraped_at, seen) -> Tuple[List[Any], List[dict]]:
    """Expand each thread that has replies, `--reply-pages` pages deep.

    Returns the rows and a list of FAILURES, each naming the thread it
    belongs to. It used to return a list of thread INDEXES, which the
    caller then merged into `pages_failed` — a field that holds top-level
    PAGE NUMBERS. Two numbering spaces in one list: `[3, 7]` could mean
    pages three and seven, or the third and seventh reply thread, and
    nothing in the sidecar said which. `parent_id` is unambiguous and is
    also the thing a reader would actually go and re-fetch.
    """
    rows: List[Any] = []
    failures: List[dict] = []
    logger.info("Expanding %d reply threads, up to %d page(s) each.",
                len(threads), args.reply_pages)
    for parent, token in threads:
        depth = 0
        while token and depth < args.reply_pages:
            depth += 1
            status, payload, state, _ = _fetch_with_policy(
                session_box, pw, args, pool,
                continuation_body(token, session_box["session"].client_version,
                                  args.locale, args.region),
                "next", f"replies {parent} page {depth}")
            if not page_flow.should_parse(state) or state == parser.STATE_EMPTY:
                if state != parser.STATE_EMPTY:
                    # An EMPTY reply page is the end of the thread, which
                    # is a complete answer. Anything else is a thread this
                    # run asked for and did not get.
                    failures.append({"parent_id": parent, "depth": depth,
                                     "state": state, "status": status})
                break
            batch = parse_comments(payload, video_id=video_id,
                                   video_title=video_title, sort=args.sort,
                                   page=depth, scraped_at=scraped_at,
                                   row_cls=Comment)
            if not batch:
                # The page held reply items and none of them parsed: the
                # thread was served and lost here, so it counts as failed.
                failures.append({"parent_id": parent, "depth": depth,
                                 "state": "parse_error", "status": status})
                break
            rows.extend(dedupe_by_key(batch, seen, key="sku"))
            token = parser.next_page_token(payload)
            if args.delay:
                time.sleep(args.delay)
    logger.info("Replies: %d rows from %d thread(s), %d failed.",
                len(rows), len(threads), len(failures))
    return rows, failures

def _video_ids(args) -> List[str]:
    """The videos a `--mode video` run covers.

    `--url` takes one video, or several separated by commas — which is the
    unit that HAS independent addresses on this site and therefore the one
    `--concurrency` can actually use.
    """
    out: List[str] = []
    for chunk in str(args.url or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        vid = video_id_from_url(chunk)
        if vid and vid not in out:
            out.append(vid)
        elif not vid:
            logger.warning("Skipping %r: no video id in it.", chunk)
    return out

def _fetch_one_video(session_box, pw, args, pool, video_id: str,
                     number: int, scraped_at: str) -> PageOutcome:
    version = session_box["session"].client_version
    status, watch, state, blocked = _fetch_with_policy(
        session_box, pw, args, pool,
        video_body(video_id, version, args.locale, args.region),
        "next", f"watch {video_id}")
    if state == parser.STATE_VIDEO_UNAVAILABLE:
        return PageOutcome(number=number, video_id=video_id, state=state,
                           status=status, error="video unavailable")
    if state not in (parser.STATE_CONTENT, parser.STATE_COMMENTS_DISABLED):
        return PageOutcome(number=number, video_id=video_id, state=state,
                           status=status, blocked=blocked,
                           error=f"state {state}")

    row = parse_video(watch, video_id=video_id, scraped_at=scraped_at,
                      row_cls=Video)
    if row is None:
        return PageOutcome(number=number, video_id=video_id,
                           state="parse_error", status=status,
                           error="watch payload parsed to no row")

    # The second call, and the only reason this mode makes two: `/player`
    # is where the exact ISO upload date, the duration in seconds, the
    # category and the keyword list live. `next` publishes none of them.
    status2, player, state2, _ = _fetch_with_policy(
        session_box, pw, args, pool,
        player_body(video_id, version, args.locale, args.region),
        "player", f"player {video_id}")
    if isinstance(player, dict):
        parser.apply_player(player, row)
    if number == 1:
        _dump(args, "watch", watch)
        _dump(args, "player", player)

    # `/player` is the ONLY source for these four, which is the whole
    # reason this mode makes a second call. If it did not answer, the row
    # goes out with them null and a reader has no way to tell that from a
    # video that genuinely has no category — so the row says which sources
    # it was built from, and the run reports itself incomplete.
    #
    # Before this, a `/player` failure logged a warning and returned a
    # SUCCESSFUL outcome: exit 0, status complete, four empty columns.
    # Three different facts, which this used to collapse into one
    # (2026-09-25 audit, F05):
    #
    #   1. did `/player` answer with a payload we could read?
    #   2. if it did, which of its columns did the SITE leave empty?
    #   3. is the run therefore incomplete?
    #
    # The old code asked only "is any of the four fields empty?" and
    # answered all three with it. A video whose uploader set no tags —
    # `keywords` is an uploader's choice, not a fact about the video —
    # came back `player_incomplete: keywords`, `data_source:
    # innertube.watch`, and made the whole run partial, while the values
    # from `/player` were already merged into the row. Both the status and
    # the provenance were wrong, in opposite directions.
    #
    # Whether the source answered is structural: `apply_player` reads
    # `videoDetails` and `microformat`, so their presence is exactly the
    # question "was there anything to apply".
    micro = ((player or {}).get("microformat") or {}) \
        if isinstance(player, dict) else {}
    player_answered = bool(
        isinstance(player, dict)
        and (player.get("videoDetails")
             or micro.get("playerMicroformatRenderer")))
    empty = [name for name in PLAYER_ONLY_FIELDS
             if getattr(row, name, None) in (None, "", [])]
    row.data_source = ("innertube.watch+player" if player_answered
                       else "innertube.watch")
    missing = parser.missing_core_fields(row)
    if missing:
        logger.error("%s: the served watch page parsed without %s. That is "
                     "a parser failure, so the run is not complete.",
                     video_id, ", ".join(missing))
    if not player_answered:
        # Name WHY, which is now possible: since the classifier reads
        # `playabilityStatus` structurally, `state2` says "challenge",
        # "auth_required" or "video_unavailable" instead of the "content"
        # that a refusal used to be mistaken for.
        logger.warning("/player did not answer for %s (state %s), so %s "
                       "%s null on this row. The run is PARTIAL rather than "
                       "complete, because those columns are why this mode "
                       "makes a second call.", video_id, state2,
                       ", ".join(PLAYER_ONLY_FIELDS), "are")
        return PageOutcome(number=number, video_id=video_id, rows=[row],
                           state=parser.STATE_CONTENT, status=status,
                           blocked=blocked, fields_missing=missing,
                           error="player_unanswered: %s" % state2)
    if empty:
        # The source answered and the site published nothing for these.
        # Information, not a fault: the run stays complete.
        logger.info("%s: /player answered and published no %s.",
                    video_id, ", ".join(empty))
    return PageOutcome(number=number, video_id=video_id, rows=[row],
                       state=parser.STATE_CONTENT, status=status,
                       blocked=blocked, player_fields_empty=empty,
                       fields_missing=missing)

def _run_video(session_box, pw, args, pool) -> Tuple[List[Any], Dict[str, Any]]:
    ids = _video_ids(args)
    if not ids:
        return [], {"stop_reason": "no_video_id", "pages_completed": 0,
                    "blocked": False}
    scraped_at = utc_now()
    planned = page_flow.pages_to_plan(max(args.pages, len(ids)), len(ids))
    ids = ids[:planned]

    workers = page_flow.concurrency_for_mode(args.mode, args.concurrency)
    limit = page_flow.concurrency_limit(args.cdp_endpoint)
    if limit:
        workers = min(workers, limit)

    outcomes: List[PageOutcome] = []
    if workers <= 1 or len(ids) == 1:
        for number, vid in enumerate(ids, start=1):
            outcomes.append(_fetch_one_video(session_box, pw, args, pool, vid,
                                             number, scraped_at))
            if number < len(ids):
                _rotate_if_per_page(session_box, pw, args, pool,
                                    f"per-page, before video {number + 1}")
                if args.delay:
                    time.sleep(args.delay)
    else:
        outcomes = _fetch_videos_concurrently(pw, args, pool, ids, scraped_at,
                                              workers)

    outcomes.sort(key=lambda o: o.number)      # page order, not arrival order
    rows = [row for outcome in outcomes for row in outcome.rows]
    failed = [o.number for o in outcomes if not o.rows and o.attempted]
    blocked = any(o.blocked for o in outcomes)
    completed = len([o for o in outcomes if o.rows])
    # A row built from only half its sources is not a failure — it is a
    # row — but the run that produced it did not get what it asked for.
    # Counted separately so the sidecar can say which videos are short and
    # of what, rather than folding them into `pages_failed` where a reader
    # would take them for videos that never arrived at all.
    # Named by VIDEO, not by position. A sidecar entry reading
    # `{"number": 2}` can only be resolved by re-deriving the input order,
    # and cannot be resolved at all when the failure happened before that
    # order was established (2026-09-25 audit, F06).
    incomplete = [{"video_id": o.video_id, "number": o.number,
                   "reason": (o.error or "").split(": ", 1)[-1]}
                  for o in outcomes if o.rows and o.error
                  and o.error.startswith("player_unanswered")]
    failed_videos = [{"video_id": o.video_id, "number": o.number,
                      "reason": o.error}
                     for o in outcomes if not o.rows and o.attempted]
    # The site answered and published nothing for these columns. Not a
    # fault and not a reason to be partial — recorded so a consumer can
    # tell "YouTube has no category for this video" from "we never asked".
    empty_columns = sorted({name for o in outcomes
                            for name in o.player_fields_empty})
    # A row the parser lost a core column of. Checked FIRST: it is our
    # fault, and a reader must not see it folded into a source gap.
    unparsed = [{"video_id": o.video_id, "number": o.number,
                 "fields": list(o.fields_missing)}
                for o in outcomes if o.rows and o.fields_missing]
    if unparsed:
        stop_reason = "parse_error"
    elif incomplete:
        stop_reason = "player_incomplete"
    elif len(ids) == 1 and rows:
        stop_reason = "single_page_route"
    else:
        stop_reason = "completed" if not failed else "partial"
    return rows, {"stop_reason": stop_reason, "pages_completed": completed,
                  "pages_failed": failed, "blocked": blocked,
                  "videos_requested": len(ids),
                  "video_ids": list(ids),
                  "videos_failed": failed_videos or None,
                  "videos_incomplete": incomplete or None,
                  "videos_unparsed": unparsed or None,
                  "player_columns_empty": empty_columns or None,
                  "client_version": session_box["session"].client_version}

def _fetch_videos_concurrently(pw, args, pool, ids, scraped_at, workers):
    """One browser per worker, each worker owning ONE exit for its lifetime.

    Workers start on DIFFERENT exits — each gets its own pool object holding
    the same exits rotated to a different offset — so no thread needs a
    lock: the concurrency is safe by construction rather than by discipline
.
    """
    work: "queue.Queue[Tuple[int, str]]" = queue.Queue()
    for number, vid in enumerate(ids, start=1):
        work.put((number, vid))
    results: List[PageOutcome] = []
    lock = threading.Lock()

    startup_errors: List[str] = []

    def worker(index: int):
        # EVERYTHING a worker does is inside this try, including opening
        # its browser and priming it. The 2026-09-25 audit's F04: those
        # three lines used to sit OUTSIDE it, so a worker that died before
        # its first fetch printed a traceback to stderr, left its queued
        # videos untouched, and `thread.join()` reported nothing — a run
        # that never reached the site came back `stop_reason: completed`,
        # `pages_failed: []`, and `finish_run` then called zero rows an
        # empty catalogue. Reproduced by making `_open_session` raise.
        try:
            worker_pool = _worker_pool(pool, index)
            with pw.context() as own_pw:
                box = {"transport": getattr(args, "transport", "auto"),
                       "prime_url": canonical_video_url(ids[0])}
                box["session"] = _open_session(own_pw, args, worker_pool,
                                               box["transport"])
                try:
                    _prime_session(box["session"], args, box["prime_url"])
                    while True:
                        try:
                            number, vid = work.get_nowait()
                        except queue.Empty:
                            return
                        try:
                            outcome = _fetch_one_video(box, own_pw, args,
                                                       worker_pool, vid,
                                                       number, scraped_at)
                        except Exception as exc:           # noqa: BLE001
                            # A worker that raises must neither hang the run
                            # nor lose its siblings' pages.
                            outcome = PageOutcome(
                                number=number, video_id=vid, state="error",
                                error=_mask_credentials(exc))
                        with lock:
                            results.append(outcome)
                finally:
                    box["session"].close()
        except Exception as exc:                           # noqa: BLE001
            reason = _mask_credentials(exc)
            logger.error("Worker %d could not start: %s", index, reason)
            with lock:
                startup_errors.append(reason)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True)
               for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Reconcile: every id asked for must be accounted for, as a row or as
    # a named failure. A worker dying at startup leaves its queue entries
    # untouched, and counting outcomes would silently under-report — the
    # defect this whole block exists to close. The set comparison cannot
    # miss a case a list of reasons has not been taught about.
    accounted = {o.number for o in results}
    if startup_errors:
        why = "; ".join(sorted(set(startup_errors))[:3])
    else:
        why = ("no worker reported an outcome for it, and none reported "
               "why — this should not happen and nothing can be concluded "
               "about the video from it")
    for number, vid in enumerate(ids, start=1):
        if number not in accounted:
            results.append(PageOutcome(
                number=number, video_id=vid, state="error",
                error="not fetched: %s" % why))
    return results

def _worker_pool(pool: Optional[ProxyPool], worker_index: int):
    """A private ProxyPool for one worker, starting at a different exit.

    Each worker gets its OWN pool object holding the same exits rotated to
    a different offset, so workers start on distinct addresses and no
    thread needs a lock — the concurrency is safe by construction rather
    than by discipline.
    """
    if not pool:
        return None
    proxies = pool.proxies
    offset = worker_index % len(proxies)
    return ProxyPool(proxies[offset:] + proxies[:offset], rotate="per-run")

def _run_search(session_box, pw, args, pool) -> Tuple[List[Any], Dict[str, Any]]:
    query = (args.url or "").strip()
    if not query:
        return [], {"stop_reason": "no_query", "pages_completed": 0,
                    "blocked": False}
    scraped_at = utc_now()
    version = session_box["session"].client_version
    body = search_body(query, version, args.locale, args.region)
    rows: List[Any] = []
    seen: set = set()
    pages_failed: List[int] = []
    estimated = None
    completed = 0
    blocked = False
    stop_reason = "page_cap_reached"

    for page_no in range(1, max(1, args.pages) + 1):
        status, payload, state, blocked_here = _fetch_with_policy(
            session_box, pw, args, pool, body, "search",
            f"search page {page_no}")
        blocked = blocked or blocked_here
        if page_no == 1:
            _dump(args, "search_p1", payload)
            estimated = parser.search_total(payload)
        if state == parser.STATE_EMPTY:
            stop_reason = "pagination_exhausted"
            break
        if state not in (parser.STATE_CONTENT, parser.STATE_COMMENTS_DISABLED):
            pages_failed.append(page_no)
            stop_reason = f"page_{state}"
            break
        page_rows = parse_search(payload, query=query, scraped_at=scraped_at,
                                 page=page_no, row_cls=Video)
        if not page_rows:
            # A later page that parses to nothing ends the listing only if
            # the site also stopped offering a next page. A page that still
            # carries a continuation token was served as part of a longer
            # listing, so zero rows from it means the parser lost them.
            if page_no > 1 and not parser.search_page_token(payload):
                stop_reason = "pagination_exhausted"
            else:
                logger.error("Search page %d was served and parsed to zero "
                             "videos. That is a parser failure, not the end "
                             "of the results.", page_no)
                stop_reason = "parse_error"
                pages_failed.append(page_no)
            break
        rows.extend(dedupe_by_key(page_rows, seen, key="sku"))
        completed = page_no
        logger.info("Search page %d: %d videos (%d total).", page_no,
                    len(page_rows), len(rows))
        token = parser.search_page_token(payload)
        if not token:
            stop_reason = "pagination_exhausted"
            break
        body = continuation_body(token, version, args.locale, args.region)
        if page_no < max(1, args.pages):
            _rotate_if_per_page(session_box, pw, args, pool,
                                f"per-page, before search page {page_no + 1}")
        if args.delay:
            time.sleep(args.delay)

    return rows, {"stop_reason": stop_reason, "pages_completed": completed,
                  "pages_failed": pages_failed, "blocked": blocked,
                  "query": query, "estimated_results": estimated,
                  "client_version": version}

def scrape(driver, args) -> int:
    pool = proxy_pool_from_args(args)
    if pool and args.concurrency > 1 and args.mode == "video":
        logger.info("%d workers over %d exit(s).", args.concurrency, len(pool))
    elif args.concurrency > 1 and not pool:
        # Warn, do not refuse.
        logger.warning("--concurrency %d with no proxy pool sends %dx the "
                       "traffic from one address, which is a faster way to "
                       "get it scored than to gather data.",
                       args.concurrency, args.concurrency)

    # The ids are normalised ONCE, here, before any session is opened.
    # `--mode video` takes a comma-separated list, and this line used to
    # hand the whole list to `video_id_from_url`, which recognises one id
    # and returned None — so `prime_url` became the bare
    # "https://www.youtube.com/watch?v=" that then went into the sidecar as
    # both start_url and final_url (2026-09-25 audit, F06). Every batch run
    # recorded an address that identifies nothing.
    input_ids = _video_ids(args) if args.mode == "video" else []
    if args.mode == "search":
        prime_url = ("https://www.youtube.com/results?search_query="
                     + (args.url or "").replace(" ", "+"))
    elif input_ids:
        prime_url = canonical_video_url(input_ids[0])
    else:
        prime_url = canonical_video_url(video_id_from_url(args.url) or "")

    rows: List[Any] = []
    meta: Dict[str, Any] = {}
    with driver.context() as pw:
        session_box = {"transport": getattr(args, "transport", "auto"),
                       "prime_url": prime_url}
        session_box["session"] = _open_session(pw, args, pool,
                                               session_box["transport"])
        try:
            _prime_session(session_box["session"], args, prime_url)
            rows, meta = _RUNNERS[args.mode](session_box, pw, args, pool)
        finally:
            session_box["session"].close()

    video = meta.pop("video", None)
    extra = {k: v for k, v in meta.items()
             if k not in ("stop_reason", "pages_completed", "pages_failed",
                          "blocked")}
    # WHICH transport ran, not just which CLI was invoked. Every HTTP
    # sidecar used to say `engine: playwright` and nothing else, so a
    # reader could not tell an HTTP run from a browser run, nor see that a
    # fallback had happened (2026-09-25 audit, F07). The engine name stays
    # — it identifies the CLI, which is a real fact — and the transport is
    # recorded beside it.
    extra["engine"] = driver.name
    extra["transport_requested"] = args.transport
    extra["transports_used"] = sorted(
        {t for t in ([getattr(session_box.get("session"), "transport", None)]
                     + [f["from"] for f in session_box.get("fallbacks", [])]
                     + [f["to"] for f in session_box.get("fallbacks", [])])
         if t})
    extra["fallback_events"] = session_box.get("fallbacks") or None
    extra["category"] = args.category
    if video:
        extra["video_title"] = video.get("title")

    total = extra.get("total_comments")
    if args.mode == "comments" and total:
        # The sentence about completeness is only printed for a run that
        # IS complete. It used to be unconditional, so a partial run said
        # "a run that fetched every page it asked for is COMPLETE" one line
        # above "Partial run: …" — two contradictory lines about the same
        # run, and the reassuring one first.
        complete = not meta.get("blocked") and not meta.get("pages_failed") \
            and meta.get("stop_reason") in COMPLETE_STOP_REASONS
        tail = ("A run that fetched every page it asked for is COMPLETE; it "
                "is not exhaustive." if complete else
                "This run did NOT get everything it asked for — see the "
                "sidecar.")
        logger.info("Collected %d of the video's %s comments (%.4f%%). %s",
                    len(rows), f"{total:,}",
                    extra.get("sample_share_pct") or 0.0, tail)

    return finish_run(
        rows, args.out, args.format, args.allow_empty,
        blocked=bool(meta.get("blocked")),
        stop_reason=meta.get("stop_reason", "completed"),
        pages_requested=args.pages,
        pages_completed=int(meta.get("pages_completed") or 0),
        pages_failed=meta.get("pages_failed") or None,
        # What the CALLER asked for, and what was actually addressed.
        # For a batch these differ: the request is a list and the priming
        # navigation is its first member.
        start_url=(args.url if args.mode == "video" and len(input_ids) > 1
                   else prime_url),
        final_url=prime_url,
        mode=args.mode, source=SOURCE_DEFAULT, extra=extra)

def parse_args(argv: Optional[List[str]] = None):
    p = argparse.ArgumentParser(
        description="Scrape YouTube comments, video metadata or video search "
                    "results through the site's own InnerTube endpoint.")
    p.add_argument("--url", default=None,
                   help="A YouTube video URL (/watch, /shorts, /live, "
                        "youtu.be) or a bare 11-character video id. In "
                        "--mode video, a comma-separated list of them. In "
                        "--mode search, the SEARCH QUERY instead. Comments "
                        "and video modes fall back to YOUTUBE_URL from the "
                        "environment or .env; search never does.")
    p.add_argument("--mode", choices=MODES, default=DEFAULT_MODE,
                   help="comments (default): a video's comment threads. "
                        "video: one video's metadata, including the exact "
                        "upload date that the comment rows cannot have. "
                        "search: a query -> videos, to feed --mode comments.")
    p.add_argument("--sort", choices=SORTS, default=DEFAULT_SORT,
                   help="Which of the site's two orderings to read. 'top' is "
                        "YouTube's relevance ranking and is what the site "
                        "selects; 'newest' is chronological. These are "
                        "DIFFERENT SAMPLES of the same video, not the same "
                        "rows reordered, so the ordering is a column and "
                        "diff_runs.py refuses to compare across it.")
    p.add_argument("--replies", action="store_true",
                   help="Also fetch each thread's replies. Costs one extra "
                        "request per thread that has any — about 20 more "
                        "requests per page of comments.")
    p.add_argument("--reply-pages", type=int, default=1,
                   help="How deep to follow one thread's replies, 10 per "
                        "page. Default 1.")
    p.add_argument("--pages", type=int, default=1,
                   help="Continuations to fetch. In --mode comments a page "
                        "is 20 top-level comments; in --mode search it is a "
                        "page of results; in --mode video it is capped by "
                        "how many videos --url named.")
    p.add_argument("--category", default=None,
                   help="Label to tag the run with in the sidecar. Defaults "
                        "to the video id or the query. YouTube has no "
                        "category route, so this names the RUN rather than a "
                        "site concept; the site's own category for a video "
                        "is the `category` column on a --mode video row.")
    p.add_argument("--locale", default=DEFAULT_LOCALE,
                   help="InnerTube `hl`. Default 'en', and that is load "
                        "bearing: a localised payload writes '1 год назад' "
                        "and '318 тыс.', which this parser refuses to guess "
                        "at rather than mis-dating every row. Comment TEXT "
                        "is unaffected either way.")
    p.add_argument("--region", default=DEFAULT_REGION,
                   help="InnerTube `gl`. Default 'US'.")
    p.add_argument("--format", choices=("json", "csv", "both"), default="json")
    p.add_argument("--out", default="youtube_comments",
                   help="Output file prefix.")
    p.add_argument("--delay", type=float, default=0.0,
                   help="Seconds to wait between requests.")
    p.add_argument("--retries", type=int, default=2,
                   help="Retries per request for a transient fault.")
    p.add_argument("--retry-delay", type=float, default=2.0)
    p.add_argument("--concurrency", type=int, default=1,
                   help="Workers. Usable only in --mode video, where a page "
                        "is one video and every video has its own address. "
                        "A comments run walks a token chain and is refused "
                        "more than one worker, with that reason.")
    p.add_argument("--proxy", default=None,
                   help="One proxy URL. Credentials go through the driver's "
                        "own fields, never onto a command line.")
    p.add_argument("--proxy-file", default=None,
                   help="File of proxy URLs, one per line.")
    p.add_argument("--proxy-rotate", choices=ROTATE_MODES, default="per-run")
    p.add_argument("--proxy-shuffle", action="store_true")
    p.add_argument("--proxy-block-retries", type=int, default=2,
                   help="Exits to try when a request is refused.")
    p.add_argument("--twocaptcha-key", default=None,
                   help="2Captcha API key. Also read from TWOCAPTCHA_KEY.")
    p.add_argument("--captcha-api", choices=("v1", "v2"), default="v2")
    p.add_argument("--solve-captcha", choices=("never", "when-blocked", "always"),
                   default="when-blocked",
                   help="when-blocked (default) pays only for a page that is "
                        "actually gated. No challenge has ever been observed "
                        "on this site from the address this repo was built "
                        "on, so this path is readiness rather than routine.")
    p.add_argument("--min-score", type=float, default=0.3,
                   help="Minimum reCAPTCHA v3 score to accept.")
    p.add_argument("--engine", choices=("playwright", "selenium", "puppeteer"),
                   default="playwright",
                   help="Which browser engine youtube_scraper.py should "
                        "reach for when one is actually needed. Ignored by "
                        "the three engine scripts, which are already one. "
                        "The library is imported only if a browser is "
                        "opened, so naming an engine you have not installed "
                        "costs nothing until it is used.")
    p.add_argument("--transport", choices=("auto", "http", "browser"),
                   default="auto",
                   help="auto (default): the InnerTube endpoint over plain "
                        "HTTPS, falling back to a browser if the site ever "
                        "challenges. http: never start a browser, and report "
                        "a challenge rather than trying to clear it. "
                        "browser: always drive one, which is what this repo "
                        "did unconditionally before. Measured end to end, "
                        "two pages, median of three: 2.0 s over HTTP against "
                        "3.4 s through Chromium, for identical rows. "
                        "(The fetch alone is 0.9 s against 3.1 s; the CLI "
                        "figure is the one you feel, and it is the smaller "
                        "ratio because process start, parsing and writing "
                        "cost the same either way.) --cdp-endpoint implies "
                        "browser.")
    p.add_argument("--cdp-endpoint", default=None,
                   help="ws:// endpoint of the 2Captcha Scraping Browser API. "
                        "Also read from YOUTUBE_CDP_ENDPOINT.")
    p.add_argument("--fingerprint", action="store_true",
                   help="Fetch a device fingerprint from the 2Captcha "
                        "Fingerprint API and apply it.")
    p.add_argument("--fp-country", default=None)
    p.add_argument("--fp-tags", default="Windows",
                   help="ONE OS-family tag. The API rejects a list, and "
                        "rejects 'Chrome' and 'Desktop' — measured, and the "
                        "reason this default is a single word.")
    p.add_argument("--dump-html", action="store_true",
                   help="Write the exact payloads a run received, on success "
                        "too. A run can return the right count with a field "
                        "silently unpopulated.")
    p.add_argument("--allow-empty", action="store_true",
                   help="Write an empty result instead of leaving the "
                        "previous good output in place.")
    headless = p.add_mutually_exclusive_group()
    headless.add_argument("--headless", dest="headless", action="store_true",
                          default=True)
    headless.add_argument("--headful", dest="headless", action="store_false")

    args = p.parse_args(argv)

    # Counts and waits are validated before anything runs. A negative
    # --delay used to fetch page 1 and then crash in time.sleep with the
    # gathered rows lost; a negative --retries or --pages 0 ran silently
    # with numbers the run never honoured.
    for flag, dest, floor in (("--pages", "pages", 1),
                              ("--reply-pages", "reply_pages", 1),
                              ("--concurrency", "concurrency", 1),
                              ("--retries", "retries", 0),
                              ("--proxy-block-retries", "proxy_block_retries", 0),
                              ("--delay", "delay", 0),
                              ("--retry-delay", "retry_delay", 0)):
        value = getattr(args, dest)
        if value < floor:
            p.error(f"{flag} must be at least {floor}, got {value}.")

    # What was TYPED, before the environment fills anything in. A search
    # query is only ever taken from the command line: YOUTUBE_URL names a
    # video, and a video URL silently searched for as text is not a query
    # anyone asked for.
    typed_url = args.url
    env_config.apply(args)

    if args.mode == "search":
        args.url = typed_url
        if not args.url:
            p.error("--mode search needs a query in --url (YOUTUBE_URL is "
                    "not used as a search query).")
    else:
        if not args.url:
            p.error("no --url given, and YOUTUBE_URL is not set in the "
                    "environment or .env.")
        first = str(args.url).split(",")[0].strip()
        ok, reason = is_supported_url(first)
        if not ok:
            p.error(reason)

    if args.cdp_endpoint and (args.proxy or args.proxy_file):
        p.error("--cdp-endpoint already proxies; attaching --proxy to it "
                "stacks two exits and is refused on purpose.")
    if args.concurrency > 1:
        allowed = page_flow.concurrency_for_mode(args.mode, args.concurrency)
        if allowed < args.concurrency:
            logger.warning("--concurrency %d clamped to %d in --mode %s: a "
                           "page here is addressed by a token the PREVIOUS "
                           "page handed out, so a second worker would have "
                           "no address to fetch.",
                           args.concurrency, allowed, args.mode)
            args.concurrency = allowed
        limit = page_flow.concurrency_limit(args.cdp_endpoint)
        if limit and args.concurrency > limit:
            p.error("the Scraping Browser API allows one live connection per "
                    "profile, so workers collide (profile_locked). Use "
                    "several pids, one run each.")
    if args.category is None:
        args.category = (args.url if args.mode == "search"
                         else (video_id_from_url(str(args.url).split(",")[0])
                               or args.mode))
    return args


_RUNNERS = {"comments": _run_comments, "video": _run_video,
            "search": _run_search}


# ---------------------------------------------------------------------------
# The driver interface
# ---------------------------------------------------------------------------

class Driver:
    """What the loop above needs from a browser library, and nothing else.

    Four members, and the number is not a design choice: it is how many
    names in the shared code reached into a browser when this module was
    split out of `playwright_scraper.py` on 2026-09-25.
    """

    name = "none"

    def context(self):
        """The driver's own lifetime. Yields the driver with its handle
        bound, so a worker that opens its own can do so the same way."""
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def launch_local(self, args, pool):
        raise NotImplementedError

    def connect_remote(self, args):
        raise NotImplementedError


class NoDriver(Driver):
    """The HTTP transport's driver: it starts nothing.

    `youtube_scraper.py` runs with this, which is what lets a core-only
    install work. Asking it for a browser names the engine to install
    rather than raising ImportError from somewhere inside a run — the
    reader is one `pip install` from what they wanted, and an
    ImportError's text does not say so.
    """

    name = "http"

    def _refuse(self, why):
        raise ProxyError(
            "%s, and no browser engine is installed. Install one:\n"
            "    pip install -r requirements-playwright.txt "
            "&& playwright install chromium\n"
            "then run playwright_scraper.py (or selenium_/puppeteer_) "
            "instead of youtube_scraper.py." % why)

    def launch_local(self, args, pool):
        self._refuse("This run needs a browser")

    def connect_remote(self, args):
        self._refuse("--cdp-endpoint needs a browser engine")


def main(driver, argv=None) -> int:
    """The CLI, shared. Each engine's `__main__` is three lines around it."""
    args = parse_args(argv)
    if args.fingerprint and not args.twocaptcha_key:
        logger.error("--fingerprint needs --twocaptcha-key (the Fingerprint "
                     "API uses the same key, though it is a separate "
                     "subscription from solving).")
        return 2
    if args.fingerprint and args.cdp_endpoint:
        logger.warning("--fingerprint is ignored with --cdp-endpoint: the "
                       "Scraping Browser supplies its own fingerprint, and "
                       "stacking a second creates a mismatch rather than "
                       "better cover.")
    try:
        return scrape(driver, args)
    except ProxyError as exc:
        logger.error("%s", exc)
        return 2
