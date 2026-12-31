"""Web-search orchestration: search(), query building, rate limiting."""

import collections
import json
import logging
import os
import threading
import time
import urllib.request
import shlex
import subprocess
import html as _html
import re as _re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse as _urlparse

from pollen.features.chat.retrieval.rag_common import *
from pollen.features.chat.retrieval.rag_ranking import is_blocked_domain, _source_rank, _extract_keywords, _relevance_score, _authority_score, _keyword_coverage
from pollen.features.chat.retrieval.rag_content import _enrich_results, _clean_search_title
from pollen.features.chat.retrieval.rag_fetchers import node_search, fetch_wikipedia
from pollen.features.chat.retrieval import rag_rerank
from pollen.features.chat.retrieval import rag_scholarly
from pollen.core.config import AUTHORITY_TIERS

# Topical-coverage gate: drop obvious off-topic single-incidental-keyword hits
# that pure keyword-overlap otherwise lets through (e.g. "List" -> Latin-phrases
# page, "Philadelphia" -> a TV-show clip). Tunable knobs.
_MIN_CORE_MATCHES = 2         # require >= this many DISTINCT core keywords to match
_MIN_TOPIC_COVERAGE = 0.15    # ...and >= this fraction of the query's core keywords
_MIN_KEYWORDS_TO_GATE = 4     # only gate keyword-rich queries (don't over-prune short ones)

# Two-stage selection: pull a bigger candidate pool from the DDG search
# (per_variant derives from THIS, not max_results), then snippet-rerank to
# SELECT the best max_results within-tier BEFORE the expensive enrich, so enrich
# cost stays flat (still only ~max_results pages fetched). Tunable.
RAG_CANDIDATE_POOL = 20

# Append the "statistics data" search hint ONLY for genuinely statistical
# queries (previously appended to every multi-word query, mangling e.g. an
# art-gallery lookup into a stats search).
_STATS_QUERY_RE = _re.compile(
    r"\b(statistic|percentage|percent|how many|how much|number of|average|median|"
    r"rate of|per capita|population|gdp|count of|data on|figures?|totals?)\b",
    _re.IGNORECASE,
)




# Rate limiter: track timestamps of recent searches
_search_timestamps = collections.deque()
_rate_lock = threading.Lock()


def _is_rate_limited():
    """Check if we've exceeded RAG_RATE_LIMIT searches in the last 60 seconds."""
    now = time.time()
    with _rate_lock:
        # Remove timestamps older than 60 seconds
        while _search_timestamps and _search_timestamps[0] < now - 60:
            _search_timestamps.popleft()
        if len(_search_timestamps) >= RAG_RATE_LIMIT:
            return True
        _search_timestamps.append(now)
        return False


def _build_source_filter():
    """Build a site: filter string from RAG_SOURCES env var."""
    if not RAG_SOURCES:
        return ""
    domains = [d.strip() for d in RAG_SOURCES.split(",") if d.strip()]
    if not domains:
        return ""
    return " " + " OR ".join(f"site:{d}" for d in domains)


_QUERY_STOPWORDS = {
    "a","an","and","or","but","of","to","in","on","at","for","is","are","was","were","be","been","being",
    "have","has","had","do","does","did","will","would","should","could","can","may","might",
    "i","you","he","she","it","we","they","this","that","these","those",
    "what","which","who","whom","whose","when","where","why","how",
    "my","your","his","her","its","our","their","me","us","them",
    "the","as","by","with","from","about","into","than","then","so","just","also","very",
}

# casual/interrogative -> data-oriented synonym map
_QUERY_SYNONYMS = {
    "eat": "consume", "eats": "consumes", "eating": "consumption",
    "drink": "consume", "drinks": "consumes", "drinking": "consumption",
    "sleep": "sleep duration", "sleeps": "sleep duration", "sleeping": "sleep duration",
    "earn": "income", "earns": "income", "earning": "income",
    "make": "earn", "makes": "earns", "making": "earning",
    "spend": "expenditure", "spends": "expenditure", "spending": "expenditure",
    "live": "lifespan", "lives": "lifespan", "living": "lifespan",
    "die": "mortality", "dies": "mortality", "dying": "mortality",
    "average": "mean", "typical": "mean",
    "american": "U.S.", "americans": "U.S.",
    "often": "frequency", "many": "number", "much": "amount",
    "kid": "child", "kids": "children",
    "guy": "person", "guys": "people",
}


def _reformulate_query(query):
    """Generate 2-3 query variants for broader DDG coverage. Always returns >=1 entry.

    Variant A: the original query, verbatim.
    Variant B: stopwords stripped, plus data-oriented hint ("statistics data").
    Variant C: synonym-substituted content words (e.g. "eat" -> "consume").
    """
    q = (query or "").strip()
    if not q:
        return [q]
    variants = [q]
    words = _re.findall(r"[A-Za-z0-9']+", q)
    if not words:
        return variants
    lower = [w.lower() for w in words]
    keywords = [w for w in lower if w not in _QUERY_STOPWORDS and len(w) > 1]

    if keywords and len(keywords) < len(lower):
        variant_b = " ".join(keywords)
        if _STATS_QUERY_RE.search(q):
            variant_b = variant_b + " statistics data"
        if variant_b and variant_b.lower() != q.lower() and variant_b not in variants:
            variants.append(variant_b)

    src_words = keywords if keywords else lower
    subbed = [_QUERY_SYNONYMS.get(w, w) for w in src_words]
    if subbed and subbed != src_words:
        variant_c = " ".join(subbed)
        if variant_c and variant_c.lower() != q.lower() and variant_c not in variants:
            variants.append(variant_c)

    return variants[:2]  # capped at 2 for token budget


# --- Recency detection -------------------------------------------------------
# Time-sensitive queries pass a ddgs timelimit window to the node search, so
# "latest news on X" stops ranking a 2019 page level with yesterday's. Tiers
# err wide (a too-narrow window starves results; search() falls back to an
# unfiltered pass when the windowed one comes back thin).

_RECENCY_WEEK_RE = _re.compile(
    r"\b(news|headlines?|breaking|today|tonight|yesterday|this week)\b", _re.IGNORECASE)
_RECENCY_MONTH_RE = _re.compile(
    r"\b(latest|newest|right now|currently|this month|just (released|announced|launched|published))\b",
    _re.IGNORECASE)
_RECENCY_YEAR_RE = _re.compile(
    r"\b(recent(ly)?|current|this year|update[sd]?)\b", _re.IGNORECASE)


def _recency_window(query):
    """ddgs timelimit for a query: 'w', 'm', 'y' or None (no time filter).

    The narrowest matching tier wins. A mention of the current year also
    maps to 'y' (asking about 2026 in 2026 is a freshness signal; a past
    year is not)."""
    q = query or ""
    if _RECENCY_WEEK_RE.search(q):
        return "w"
    if _RECENCY_MONTH_RE.search(q):
        return "m"
    if _RECENCY_YEAR_RE.search(q) or str(time.localtime().tm_year) in q:
        return "y"
    return None


_AUTHOR_TITLE_RE = _re.compile(r"^\s*(author|profile|contributor)\s*:", _re.IGNORECASE)
_AUTHOR_PATH_RE = _re.compile(r"/(authors?|contributors?|profiles?)(/|$)", _re.IGNORECASE)


def _is_author_page(r):
    """An author/profile index page ("Author: Jane Doe", /author/jane-doe/)
    is about a person, not the question, so it makes a useless source pill."""
    if _AUTHOR_TITLE_RE.match(r.get("title") or ""):
        return True
    url = (r.get("url") or "").split("?", 1)[0].split("#", 1)[0]
    return bool(_AUTHOR_PATH_RE.search(url))


def _title_dedupe_key(title):
    """Normalized key for cross-source duplicate detection: the same paper
    arrives as a scholarly result ("Title (Journal, 2022)"), a publisher page
    ("Title | Nature") and a PubMed/PMC page ("Title - PMC"). Strip one
    trailing parenthetical and everything after a trailing separator, keep
    lowercase alphanumerics, and require enough length that short generic
    titles ("Intermittent fasting") never collide. Returns '' when too short
    to be safe."""
    t = (title or "").strip()
    t = _re.sub(r"\s*\([^()]*\)\s*$", "", t)          # trailing "(venue, year)"
    t = _re.split(r"\s+[|—-]\s+", t)[0]           # trailing "| site" / "- PMC"
    key = _re.sub(r"[^a-z0-9]+", "", t.lower())
    return key[:70] if len(key) >= 25 else ""


def _dedupe_cross_source(results):
    """Drop results that are the same work fetched through different doors.
    The scholarly copy wins over a web copy (clean title, abstract, trust
    flag); otherwise the earlier (higher-ranked) copy wins."""
    by_key = {}
    out = []
    for r in results:
        key = _title_dedupe_key(r.get("title"))
        if not key:
            out.append(r)
            continue
        if key in by_key:
            prev = by_key[key]
            if r.get("_scholarly") and not prev.get("_scholarly"):
                out[out.index(prev)] = r
                by_key[key] = r
                log.info("RAG cross-source dedupe: replaced web copy with paper: %s", r.get("title", "")[:70])
            else:
                log.info("RAG cross-source dedupe: dropped duplicate: %s", r.get("title", "")[:70])
            continue
        by_key[key] = r
        out.append(r)
    return out


def is_enabled():
    return RAG_ENABLED


def search(query, max_results=None):
    """Search DuckDuckGo and return top results with snippets.

    Returns a list of dicts: [{"title": ..., "url": ..., "snippet": ...}, ...]
    Returns [] silently on rate limit, timeout, or any failure.
    """
    if not RAG_ENABLED:
        return []

    if max_results is None:
        max_results = RAG_MAX_RESULTS

    if _is_rate_limited():
        log.warning("RAG search rate limited (max %d/min), skipping query=%r", RAG_RATE_LIMIT, query)
        return []

    try:
        from ddgs import DDGS

        source_filter = _build_source_filter()
        # Strip prompt-wrapper tokens so they don't leak into node search queries.
        if query:
            for _tok in ("<s>", "</s>", "[INST]", "[/INST]"):
                query = query.replace(_tok, " ")
            query = query.strip()
        variants = _reformulate_query(query)
        per_variant = max(3, -(-RAG_CANDIDATE_POOL // max(1, len(variants))))  # ceil div: pull a bigger pool for the reranker to select from
        timelimit = _recency_window(query)
        log.info("RAG search starting: query=%r, %d variants=%r, filter=%r, max_results=%d, per_variant=%d, timelimit=%s",
                 query, len(variants), variants, source_filter.strip(), max_results, per_variant, timelimit)

        # Scholarly providers (OpenAlex, PubMed, arXiv...) are queried from the hub
        # in the background while the slower node search runs, then merged into
        # the same pool below. Keyword term, like the Wikipedia lookup: these
        # indexes match on topic words, not on a natural-language question.
        _sch_handle = rag_scholarly.start(" ".join(_extract_keywords(query)[:10]), query)

        results = []
        seen_urls = set()
        start = time.time()
        try:
            with DDGS() as ddgs:
                for v in variants:
                    fq = v  # curated site: filter no longer forced onto node query
                    try:
                        raw = node_search(fq, per_variant, timelimit=timelimit)
                    except Exception as ve:
                        log.warning("RAG DDG variant failed %r: %s", v, ve)
                        continue
                    added = 0
                    for r in raw:
                        url = r.get("href", "")
                        if not url or url in seen_urls:
                            continue
                        if is_blocked_domain(url):
                            log.info("RAG blocked domain: %s", url)
                            seen_urls.add(url)
                            continue
                        seen_urls.add(url)
                        results.append({
                            "title": _clean_search_title(r.get("title", "")),
                            "url": url,
                            "snippet": r.get("body", ""),
                        })
                        added += 1
                        if len(results) >= max_results:
                            break
                    log.info("RAG variant %r: %d new results (total=%d)", v, added, len(results))
                    if len(results) >= max_results:
                        break
        except Exception as de:
            log.error("RAG DDG session failed: %s", de)

        elapsed = time.time() - start
        if elapsed > RAG_SEARCH_TIMEOUT:
            log.warning("RAG search slow (%.1fs > %ds) for query=%r", elapsed, RAG_SEARCH_TIMEOUT, query)

        # A recency window that starves results is worse than no window: top
        # up from an unfiltered pass (recent hits stay first in the list).
        if timelimit and len(results) < min(3, max_results):
            log.info("RAG recency window %r thin (%d results), topping up unfiltered", timelimit, len(results))
            for v in variants:
                try:
                    extra = node_search(v, per_variant)
                except Exception as ve:
                    log.warning("RAG recency top-up variant failed %r: %s", v, ve)
                    continue
                for r in extra:
                    url = r.get("href", "")
                    if not url or url in seen_urls or is_blocked_domain(url):
                        seen_urls.add(url)
                        continue
                    seen_urls.add(url)
                    results.append({
                        "title": _clean_search_title(r.get("title", "")),
                        "url": url,
                        "snippet": r.get("body", ""),
                    })
                    if len(results) >= max_results:
                        break
                if len(results) >= max_results:
                    break

        # Fallback: if curated-source filter returned nothing across all variants, retry without the filter
        if not results and source_filter:
            log.warning("RAG curated multi-variant returned 0 results for query=%r, falling back to unfiltered DDG", query)
            fb_start = time.time()
            try:
                with DDGS() as ddgs:
                    for v in variants:
                        try:
                            fb_raw = node_search(v, per_variant)
                        except Exception as ve:
                            log.warning("RAG fallback variant failed %r: %s", v, ve)
                            continue
                        for r in fb_raw:
                            url = r.get("href", "")
                            if not url or url in seen_urls:
                                continue
                            if is_blocked_domain(url):
                                log.info("RAG blocked domain (fallback): %s", url)
                                seen_urls.add(url)
                                continue
                            seen_urls.add(url)
                            results.append({
                                "title": _clean_search_title(r.get("title", "")),
                                "url": url,
                                "snippet": r.get("body", ""),
                            })
                            if len(results) >= max_results:
                                break
                        if len(results) >= max_results:
                            break
                log.info("RAG fallback complete: %d results in %.1fs", len(results), time.time() - fb_start)
            except Exception as fe:
                log.error("RAG fallback failed for query=%r: %s", query, fe)

        # Relevance filter + ranking:
        # (1) score each result by how many query keywords appear in title+snippet
        # (title matches weighted 2x);
        # (2) drop results with score == 0 (off-topic noise);
        # (3) sort by (source_rank, -relevance, original_index): source rank is
        #     PRIMARY (curated < preferred < neutral < deprioritized), so a
        #     deprioritized domain always ranks below a non-deprioritized one
        #     even when its relevance score is higher. Within the same rank
        #     tier we fall back to relevance, then insertion order.
        # Directly fetch Wikipedia and merge into the pool. DDG deprioritizes
        # and often misses Wikipedia; these direct hits are deduped by URL
        # against the DDG results and exempted from the Wikipedia
        # deprioritization below so they can surface when DDG returned nothing.
        wiki_direct_urls = set()
        try:
            # Build a clean Wikipedia search term: strip any [INST]/<s> prompt
            # wrapper, then use extracted keywords (nouns) rather than the full
            # natural-language question. list=search returns junk for phrasings
            # like "how long does it take to..." but works on noun terms.
            _wq = query or ""
            for _tok in ("<s>", "</s>", "[INST]", "[/INST]"):
                _wq = _wq.replace(_tok, " ")
            _wiki_kw = _extract_keywords(_wq)
            # Drop weak words that pull irrelevant Wikipedia articles (e.g. "long"
            # -> "Nia Long" on a guitar question). This narrows the Wikipedia
            # search term ONLY; the relevance-scoring keywords below are unaffected.
            # Fall back to the full keyword list if dropping empties the term.
            _WIKI_WEAK = {"long", "take", "many", "much", "get", "make", "does",
                          "way", "work", "good", "best", "need", "learn"}
            _wiki_strong = [k for k in _wiki_kw if k not in _WIKI_WEAK]
            wiki_query = " ".join(_wiki_strong or _wiki_kw) or _wq.strip()
            for wr in fetch_wikipedia(wiki_query):
                wurl = wr.get("url", "")
                if not wurl or wurl in seen_urls or is_blocked_domain(wurl):
                    continue
                seen_urls.add(wurl)
                wiki_direct_urls.add(wurl)
                results.append(wr)
            if wiki_direct_urls:
                log.info("RAG wikipedia direct-fetch added %d result(s) for wiki_query=%r (query=%r)",
                         len(wiki_direct_urls), wiki_query, query)
        except Exception as we:
            log.warning("RAG wikipedia merge failed for query=%r: %s", query, we)

        # Merge scholarly results into the same pool. They go through the same
        # relevance gates, tiers and reranker as web results; nothing is forced in.
        try:
            _sch_added = 0
            _sch_too_old = 0
            _sch_min_year = rag_scholarly.min_year(query, bool(timelimit))
            for sr_ in rag_scholarly.collect(_sch_handle):
                surl = sr_.get("url", "")
                if not surl or surl in seen_urls or is_blocked_domain(surl):
                    continue
                if _sch_min_year and sr_.get("_year") and sr_["_year"] < _sch_min_year:
                    _sch_too_old += 1
                    continue
                seen_urls.add(surl)
                results.append(sr_)
                _sch_added += 1
            if _sch_too_old:
                log.info("RAG scholarly year floor %d dropped %d old paper(s) for query=%r",
                         _sch_min_year, _sch_too_old, query)
            if _sch_added:
                log.info("RAG scholarly added %d candidate(s) for query=%r", _sch_added, query)
        except Exception as se:
            log.warning("RAG scholarly merge failed for query=%r: %s", query, se)

        results = _dedupe_cross_source(results)

        keywords = _extract_keywords(query)
        scored = []
        dropped = 0
        # Dead / parked / interstitial pages by title: a "Page not found" / "404" /
        # "domain for sale" / Cloudflare-challenge result is never a real source and
        # must not be shown even if it keyword-matches. Conservative, specific phrases.
        _dead_re = _re.compile(
            r"(page not found|404 not found|404 error|error 404|access denied|"
            r"403 forbidden|just a moment\.\.\.|attention required|are you a (human|robot)|"
            r"domain (is )?for sale|this domain is for sale|site can.?t be reached)",
            _re.I,
        )
        for i, r in enumerate(results):
            _dt = (r.get("title") or "")
            if _dead_re.search(_dt):
                dropped += 1
                log.info("RAG dead-page drop: %s - %s", _dt[:60], r.get("url", ""))
                continue
            rs = _relevance_score(keywords, r.get("title", ""), r.get("snippet", ""))
            if rs <= 0:
                dropped += 1
                log.info("RAG relevance drop score=0: %s - %s", r.get("title", "")[:60], r.get("url", ""))
                continue
            # Topical-coverage gate: on keyword-rich queries, drop results that
            # match only an incidental keyword or two (not a meaningful share of
            # the query's DISTINCT core terms). Conservative: only fires when the
            # query itself has enough core keywords for coverage to be meaningful.
            if len(keywords) >= _MIN_KEYWORDS_TO_GATE:
                _nmatch, _cov = _keyword_coverage(keywords, r.get("title", ""), r.get("snippet", ""))
                if _nmatch < _MIN_CORE_MATCHES or _cov < _MIN_TOPIC_COVERAGE:
                    dropped += 1
                    log.info("RAG topical drop (matches=%d cov=%.2f): %s - %s",
                             _nmatch, _cov, r.get("title", "")[:60], r.get("url", ""))
                    continue
            sr = _source_rank(r.get("url", ""))
            # Exempt directly-fetched Wikipedia results from the Wikipedia
            # deprioritization (rank 2 -> neutral 1) so they compete on relevance
            # and can surface when DuckDuckGo missed them.
            if sr == 2 and r.get("url", "") in wiki_direct_urls:
                sr = 1
            # Authority-aware ORDER: add an authority delta (gov/edu/journal/
            # news boost, content-farm penalty) to the base relevance score.
            # This reorders results WITHIN their source_rank tier. The pure
            # relevance score `rs` still gates survival (the rs<=0 drop above)
            # and RAG_MAX_RESULTS is unchanged -- only ORDER changes.
            auth = _authority_score(r.get("url", ""))
            # A peer-reviewed paper is high authority whatever host its link uses
            # (doi.org is not on the domain list, the journal behind it is).
            if r.get("_peer_reviewed"):
                auth = max(auth, AUTHORITY_TIERS["high"])
            # Retain the PURE authority delta on the source dict so it survives
            # sorting and the downstream emit projections (frontend trust color).
            r["authority"] = auth
            # Stash the final source_rank tier on the dict so the post-enrich
            # cross-encoder reranker can sort WITHIN tier (curated-first preserved).
            r["_source_rank"] = sr
            combined = rs + auth
            scored.append((rs, sr, i, r, combined))
        # Snippet-rerank SELECTION (stage 1 of 2): score each candidate on its
        # (title + raw snippet) with the cross-encoder so the per-domain cap below
        # keeps the best-by-semantic-relevance WITHIN each source_rank tier, not
        # just best-by-keyword. Runs pre-enrich on cheap snippet text over the
        # bigger RAG_CANDIDATE_POOL. Fail-safe: if the reranker is unavailable or
        # returns a wrong-length list, fall back to the existing combined sort.
        _sel_ok = False
        try:
            _sel_docs = [((t[3].get("title") or "") + " " + (t[3].get("snippet") or "")) for t in scored]
            _sel_scores = rag_rerank.rerank_scores(query, _sel_docs)
            if _sel_scores and len(_sel_scores) == len(scored):
                for _t, _s in zip(scored, _sel_scores):
                    _t[3]["_snippet_rerank"] = _s
                _sel_ok = True
        except Exception as _selerr:
            log.debug("RAG snippet-rerank selection failed (%s); using keyword sort", _selerr)
        if _sel_ok:
            # Papers must earn their place: drop scholarly candidates below the
            # relevance bar (see rag_scholarly.min_rerank). Without this, a curated
            # host such as PubMed would put loosely related papers first on every
            # question, because the curated tier outranks relevance.
            _web_best = max((t[3].get("_snippet_rerank", 0.0) for t in scored
                             if not t[3].get("_scholarly")), default=None)
            _sch_floor = rag_scholarly.min_rerank(query, _web_best)
            _n_before = len(scored)
            scored = [t for t in scored
                      if not t[3].get("_scholarly") or t[3].get("_snippet_rerank", 0.0) >= _sch_floor]
            if len(scored) != _n_before:
                log.info("RAG scholarly relevance bar %.2f dropped %d paper(s)", _sch_floor, _n_before - len(scored))
            # source_rank tier stays PRIMARY; within a tier, best snippet-rerank
            # first (curated-first fully preserved), then original insertion order.
            scored.sort(key=lambda t: (t[1], -t[3].get("_snippet_rerank", 0.0), t[2]))
            log.info("RAG snippet-rerank selection applied to %d candidates (within-tier)", len(scored))
        else:
            # Fallback: original keyword-based order (source_rank, combined desc, index).
            scored.sort(key=lambda t: (t[1], -t[4], t[2]))
        # Light per-domain cap so a single domain (e.g. Wikipedia) can't be the
        # only source: allow at most _MAX_PER_DOMAIN results from any one domain
        # while still filling up to max_results. Preserves sorted order, so the
        # [n] citation numbering (format_context) stays consistent.
        _MAX_PER_DOMAIN = 2
        # Scholarly cap: papers should add to web sources, not crowd them out, so
        # at most _sch_cap make the first pass (more when the question asks for
        # research). Papers held back only fill slots the web could not.
        _sch_cap = rag_scholarly.result_cap(query)
        _sch_count = 0
        _sch_held = []
        _dom_counts = {}
        results = []
        for _t in scored:
            _r = _t[3]
            _dom = _domain_of(_r.get("url", ""))
            # doi.org is one host for every publisher, so the per-domain cap would
            # limit papers arbitrarily; the scholarly cap governs them instead.
            if _r.get("_scholarly"):
                if _sch_count >= _sch_cap:
                    _sch_held.append(_r)
                    continue
                _sch_count += 1
            else:
                if _dom and _dom_counts.get(_dom, 0) >= _MAX_PER_DOMAIN:
                    continue
                _dom_counts[_dom] = _dom_counts.get(_dom, 0) + 1
            results.append(_r)
            if len(results) >= max_results:
                break
        if len(results) < max_results and _sch_held:
            results.extend(_sch_held[:max_results - len(results)])
            results.sort(key=lambda r: (r.get("_source_rank", 1), -r.get("_snippet_rerank", 0.0)))

        log.info("RAG search complete: query=%r, %d relevant results (%d dropped) in %.1fs",
                 query, len(results), dropped, elapsed)
        for i, (rs, sr, _idx, r, comb) in enumerate(scored):
            log.info("  result[%d] relevance=%d authority=%+d combined=%d source_rank=%d: %s - %s",
                     i, rs, comb - rs, comb, sr, r.get("title", "")[:60], r.get("url", ""))
        if not results:
            log.warning("RAG search returned 0 relevant results for query=%r (variants=%r, dropped=%d)",
                        query, variants, dropped)

        # Enrich: fetch each URL and extract up to RAG_FETCH_CHARS of relevant paragraphs
        enrich_start = time.time()
        results = _enrich_results(results, query)
        # A pill titled with its own bare domain says nothing (seen live:
        # "pubmed.ncbi.nlm.nih.gov"). After enrichment had its chance to find a
        # real page title, drop such results while enough remain.
        _titled = [r for r in results
                   if _re.sub(r"[^a-z0-9]+", "", (r.get("title") or "").lower())
                   != _re.sub(r"[^a-z0-9]+", "", _domain_of(r.get("url", "")))]
        if _titled and len(_titled) >= min(3, len(results)):
            if len(_titled) != len(results):
                log.info("RAG dropped %d bare-domain-title result(s)", len(results) - len(_titled))
            results = _titled
        # An author/profile index page is about a person, not the question
        # (seen live 2026-12-24: an "Author: ..." pill on a fusion question).
        # Same guard as above: drop them only while enough results remain.
        _nonauthor = [r for r in results if not _is_author_page(r)]
        if _nonauthor and len(_nonauthor) >= min(3, len(results)):
            if len(_nonauthor) != len(results):
                log.info("RAG dropped %d author/profile page result(s)", len(results) - len(_nonauthor))
            results = _nonauthor
        log.info("RAG enrichment complete: %d results, %.1fs", len(results), time.time() - enrich_start)

        # Cross-encoder rerank (CPU), WITHIN source_rank tier. Runs on the final
        # enriched set (already per-domain-capped) so it scores the extracted
        # page text (r["snippet"]) rather than the raw DDG snippet. NEVER fatal:
        # if the reranker is unavailable or returns a wrong-length list, the
        # existing order is left completely untouched.
        try:
            _docs = [(r.get("snippet") or r.get("title") or "") for r in results]
            _rr = rag_rerank.rerank_scores(query, _docs)
            if _rr and len(_rr) == len(results):
                for _i, _r in enumerate(results):
                    _r["_rerank"] = _rr[_i]
                # source_rank stays PRIMARY (curated -1 first, preferred 0,
                # neutral 1, deprioritized 2); rerank score is the secondary key
                # (desc) so the cross-encoder only reorders WITHIN each tier.
                results.sort(key=lambda r: (r.get("_source_rank", 1), -r.get("_rerank", 0.0)))
                log.info("RAG rerank applied within-tier to %d results", len(results))
            else:
                log.debug("RAG rerank skipped (unavailable or length mismatch: %d scores for %d results)",
                          len(_rr) if _rr else 0, len(results))
        except Exception as _rerr:
            log.debug("RAG rerank pass failed (%s); keeping existing order", _rerr)

        return results

    except Exception as e:
        log.error("RAG search failed for query=%r: %s (response will proceed without search)", query, e)
        return []


# ==================== Bounded reranker-triggered re-search ====================
# One extra search at most, ZERO extra LLM calls. If the initial result set is
# weak (empty, or the best cross-encoder score < RERANK_SUFFICIENCY_THRESHOLD),
# run ONE simplified re-search and keep whichever set has the higher top rerank
# score -- so a failed re-search can never make things worse. Never raises.
RERANK_SUFFICIENCY_THRESHOLD = 1.0  # good sets score ~9+, off-topic negative; ~1.0 catches genuinely weak sets

# Structural / constraint words to strip when simplifying a query to its core
# topical nouns for the re-search (distinct from the existing 2 variants, which
# only strip stopwords). Dropping these turns e.g. "list a website in
# philadelphia ... not owned by a bigger company ... contact information" into
# "philadelphia abstract art artist".
_REFINE_DROP_WORDS = frozenset({
    # ONLY structural "list a website/site/page located ..." wrapper scaffolding.
    # NO semantic/constraint/negative words -- those (not, without, only, single,
    # owned, bigger, company, featuring, contact, information, ...) must survive
    # into the simplified query so the re-search never discards user intent.
    "list", "lists", "website", "websites", "site", "sites", "located", "location",
    "page", "pages",
})


def _top_rerank(results):
    """Best cross-encoder score attached by search()'s rerank pass, or None."""
    scores = [r.get("_rerank") for r in (results or []) if r.get("_rerank") is not None]
    return max(scores) if scores else None


# Keep enough words that a long constraint tail (negatives, qualifiers) survives
# simplification -- 6 was too short and silently dropped later constraints.
_SIMPLIFY_MAX_WORDS = 12


def _simplify_query(query):
    """Reduce a query to its core topical nouns (drop structural/constraint
    words). Returns '' if it can't build a distinct, non-empty simplification."""
    kws = _extract_keywords(query or "")
    core = [k for k in kws if k not in _REFINE_DROP_WORDS] or kws
    return " ".join(core[:_SIMPLIFY_MAX_WORDS])


def search_with_refine(query, max_results=None):
    """search() plus a BOUNDED, reranker-triggered single re-search.

    Runs the normal pipeline once; if the set is weak (empty or top rerank below
    RERANK_SUFFICIENCY_THRESHOLD), runs ONE simplified re-search and returns
    whichever set has the higher top rerank. At most one extra search, no extra
    LLM calls, never loops. Returns the original results on ANY error.
    """
    try:
        results = search(query, max_results=max_results)
    except Exception as e:
        log.warning("search_with_refine: initial search failed (%s)", e)
        return []
    try:
        top0 = _top_rerank(results)
        weak = (not results) or (top0 is None) or (top0 < RERANK_SUFFICIENCY_THRESHOLD)
        if not weak:
            log.info("search_with_refine: sufficient (top_rerank=%.2f >= %.2f); no re-search",
                     top0, RERANK_SUFFICIENCY_THRESHOLD)
            return results

        reformed = _simplify_query(query)
        if not reformed or reformed.lower() == (query or "").strip().lower():
            log.info("search_with_refine: weak (top=%s) but no distinct reformulation; keeping original",
                     ("%.2f" % top0) if top0 is not None else "None")
            return results

        log.info("search_with_refine: weak (top=%s < %.2f); re-searching with %r",
                 ("%.2f" % top0) if top0 is not None else "None", RERANK_SUFFICIENCY_THRESHOLD, reformed)
        try:
            results2 = search(reformed, max_results=max_results)
        except Exception as e:
            log.warning("search_with_refine: re-search failed (%s); keeping original", e)
            return results
        if not results2:
            log.info("search_with_refine: re-search returned nothing; keeping original")
            return results

        top1 = _top_rerank(results2)
        s0 = top0 if top0 is not None else float("-inf")
        s1 = top1 if top1 is not None else float("-inf")
        if s1 > s0:
            log.info("search_with_refine: kept RE-SEARCH set (top %.2f > %.2f)", s1, s0)
            return results2
        log.info("search_with_refine: kept ORIGINAL set (re-search top %s <= %s)",
                 ("%.2f" % top1) if top1 is not None else "None",
                 ("%.2f" % top0) if top0 is not None else "None")
        return results
    except Exception as e:
        log.warning("search_with_refine: refine logic failed (%s); returning original results", e)
        return results
