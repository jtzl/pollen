"""Regression tests for the answer-pipeline bugs fixed on 2026-10-11.

Every test here is a real production bug that reached users once. Run before
any deploy that touches postprocessing.py, chat_service.py or fastapi_app.py:

    python -m unittest tests.test_answer_regressions -v

Runs anywhere: postprocessing imports cleanly; the three pure helpers that
live in chat_service.py sit behind torch/hivemind imports, so they are loaded
by extracting their source (a rename there fails these tests loudly, which is
the point).
"""
import re
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from pollen.features.chat.postprocessing import (  # noqa: E402
    _filter_cited_sources,
    _normalize_citation_markers,
    _renumber_citations,
    _strip_model_reference_list,
    _strip_orphan_markers,
    wants_reference_list,
)


def _load_chat_service_helpers():
    src = (REPO / "pollen" / "features" / "chat" / "chat_service.py").read_text(encoding="utf-8")
    ns = {"time": time}
    for name in ("_last_sentence_end", "_runon_limit", "_self_repeat_start"):
        m = re.search(r"^def %s\(.*?(?=^\S)" % name, src, re.S | re.M)
        if not m:
            raise AssertionError("helper %s not found in chat_service.py (renamed?)" % name)
        exec(m.group(0), ns)
    return ns["_last_sentence_end"], ns["_runon_limit"], ns["_self_repeat_start"]


_last_sentence_end, _runon_limit, _self_repeat_start = _load_chat_service_helpers()

SOURCES8 = ["S%d" % i for i in range(1, 9)]


class CitationNumbering(unittest.TestCase):
    """Markers in the text must match the pills shown (bug: [3] with 2 pills)."""

    def _final(self, text, sources):
        text = _strip_orphan_markers(text, len(sources))
        cited = _filter_cited_sources(text, sources)
        if cited:
            text = _renumber_citations(text, len(sources))
        return text, cited

    def test_subset_renumbered_to_pill_order(self):
        text, cited = self._final("A meta-analysis [3]. Another study [2].", SOURCES8)
        self.assertEqual(cited, ["S2", "S3"])
        self.assertEqual(text, "A meta-analysis [2]. Another study [1].")

    def test_already_ordered_unchanged(self):
        text, cited = self._final("First [1] then [2].", SOURCES8)
        self.assertEqual(cited, ["S1", "S2"])
        self.assertEqual(text, "First [1] then [2].")

    def test_compound_and_repeat_markers(self):
        text, cited = self._final("Compound [2, 5] single [8] repeat [5].", SOURCES8)
        self.assertEqual(cited, ["S2", "S5", "S8"])
        self.assertEqual(text, "Compound [1, 2] single [3] repeat [2].")

    def test_out_of_range_marker_removed(self):
        text, cited = self._final("Out of range [9] valid [4].", SOURCES8)
        self.assertEqual(cited, ["S4"])
        self.assertNotIn("[9]", text)
        self.assertIn("[1]", text)

    def test_year_in_brackets_dropped_as_orphan(self):
        text, cited = self._final("A study from [2021] cites [6].", SOURCES8)
        self.assertEqual(cited, ["S6"])
        self.assertNotIn("2021", text)

    def test_no_markers_untouched(self):
        text, cited = self._final("Plain answer, no citations.", SOURCES8)
        self.assertEqual(cited, [])
        self.assertEqual(text, "Plain answer, no citations.")

    def test_source_prefix_markers_normalized(self):
        # Production 2026-11-01: the model wrote '[Source: 3]', the parser saw
        # no markers, and all 8 pills attached instead of the cited subset.
        raw = "OpenAI news [Source: 3]. EU act (Sources: 1, 4). Plain sources: fine."
        text = _normalize_citation_markers(raw)
        self.assertEqual(text, "OpenAI news [3]. EU act [1, 4]. Plain sources: fine.")
        final, cited = self._final(text, SOURCES8)
        self.assertEqual(cited, ["S1", "S3", "S4"])
        self.assertEqual(final, "OpenAI news [2]. EU act [1, 3]. Plain sources: fine.")

    def test_prose_mentioning_sources_untouched(self):
        for s in ("The sources above agree.", "See sources: the list below.",
                  "I checked 3 sources for this."):
            self.assertEqual(_normalize_citation_markers(s), s)


class ReferenceListStripping(unittest.TestCase):
    """Model-written bibliographies carry fabricated details and must go."""

    PROD_BRACKET = (
        "Several studies demonstrate the impact [1]. Another review [2] agrees.\n"
        '[1] Estruch, R., et al. "Primary Prevention." New England Journal of '
        "Medicine, vol. 368, no. 17, pp. 193-1204. DOI: 10.105/NEJMoa 12090,\n"
        "[2] Schwingshackl, Lukas, et al."
    )
    PROD_NUMBERED = (
        "Studies show a clear association [1]. Attributed to olive oil [2].\n\n"
        "References:\n"
        "1. Trichopoulou, A., Bes-Rastroll, M. (2019). Adherence to mediterranean "
        "diet. Public Health Nutrition, 22(1), 12-134.\n"
        "2. Estruch, R., Ros, E., Salas-Salvado, J."
    )

    def test_bracket_style_stripped(self):
        out = _strip_model_reference_list(self.PROD_BRACKET, 2)
        self.assertNotIn("Estruch", out)
        self.assertNotIn("Schwingshackl", out)
        self.assertTrue(out.endswith("agrees."))

    def test_numbered_style_with_header_stripped(self):
        out = _strip_model_reference_list(self.PROD_NUMBERED, 8)
        self.assertNotIn("Trichopoulou", out)
        self.assertTrue(out.endswith("[2]."))

    def test_plain_numbered_list_survives(self):
        text = ("Top diets:\n1. Mediterranean diet is rich in olive oil.\n"
                "2. DASH diet lowers blood pressure.\n3. Nordic diet uses rye.")
        self.assertEqual(_strip_model_reference_list(text, 3), text)

    def test_list_under_non_reference_heading_survives(self):
        text = ("Good options:\n1. Mediterranean diet is rich in olive oil.\n"
                "2. DASH diet lowers blood pressure.")
        self.assertEqual(_strip_model_reference_list(text, 2), text)

    def test_whole_answer_bibliography_survives(self):
        text = ("References:\n1. Smith, J., et al. Journal, vol. 1, 2020.\n"
                "2. Jones, K., et al. Journal, vol. 2, 2021.")
        self.assertEqual(_strip_model_reference_list(text, 2), text)

    def test_requested_reference_list_is_detected(self):
        for q in ("give me a bibliography on sleep research",
                  "list references in APA format",
                  "show me the reference list for this topic"):
            self.assertTrue(wants_reference_list(q), q)
        for q in ("what do studies show about the Mediterranean diet",
                  "what are good reference books for chemistry"):
            self.assertFalse(wants_reference_list(q), q)


class RunOnBackstop(unittest.TestCase):
    """The cut-off must never eat real prose (bug: NEJM sentence cut twice)."""

    NEJM_TAIL = (
        " A 2013 randomized controlled trial published in The New England Journal "
        "of Medicine found that among high-risk individuals without a previous "
        "cardiovascular event, those assigned to a Mediterranean diet supplemented "
        "with extra-virgin olive oil or nuts had a significantly reduced risk of "
        "developing"
    )
    WORD_CHAIN = " " + " ".join(["highway bridge travel road city transport vehicle route"] * 8)

    def test_single_comma_formal_sentence_not_cut(self):
        limit = _runon_limit(self.NEJM_TAIL, 300, 600)
        self.assertEqual(limit, 600)
        self.assertLess(len(self.NEJM_TAIL), limit)

    def test_unpunctuated_word_chain_cut(self):
        limit = _runon_limit(self.WORD_CHAIN, 300, 600)
        self.assertEqual(limit, 300)
        self.assertGreaterEqual(len(self.WORD_CHAIN), limit)

    def test_sentence_end_catches_period_quote(self):
        text = 'He said "it ends on highways." then drifted'
        pos = _last_sentence_end(text)
        self.assertGreater(pos, 0)
        self.assertTrue(text[:pos].endswith('"'))


class SelfRepeatBackstop(unittest.TestCase):
    """Loop guard sees only the answer, never the prompt (replaced
    no_repeat_ngram_size, which garbled years and split words)."""

    def test_loop_detected_and_cut_at_sentence(self):
        loop = ("Sleep matters. Studies show that sleep deprivation impairs memory "
                "consolidation in adults and children. Studies show that sleep "
                "deprivation impairs memory consolidation in adults and children. "
                "Studies show that sleep")
        start = _self_repeat_start(loop, 80)
        self.assertGreater(start, 0)
        kept = loop[:_last_sentence_end(loop[:start])]
        self.assertTrue(kept.endswith("children."))

    def test_normal_answer_with_repeated_citations_not_cut(self):
        good = ("Research indicates sleep consolidates memory. A 2012 study [1] "
                "showed impairment after one night awake. A 2018 study [2] found "
                "emotional effects. Sleep also affects mood [1], and a 2012 review "
                "agrees [1] on the broad picture of cognitive health.")
        self.assertEqual(_self_repeat_start(good, 80), -1)

    def test_numbered_list_not_cut(self):
        lst = "\n".join("%d. Item number %d is described here briefly." % (i, i)
                        for i in range(1, 9))
        self.assertEqual(_self_repeat_start(lst, 80), -1)

    def test_short_answer_not_cut(self):
        self.assertEqual(_self_repeat_start("Yes.", 80), -1)


def _load_rag_pipeline_helpers():
    """rag_pipeline imports the retrieval stack (requests, dotenv), so load its
    pure helpers by source extraction, like the chat_service ones."""
    import logging
    src = (REPO / "pollen" / "features" / "chat" / "rag_pipeline.py").read_text(encoding="utf-8")
    ns = {"log": logging.getLogger("test"), "re": re,
          "_CHARS_PER_TOKEN": 3, "_PROMPT_TOKEN_BUDGET": 2200}
    for name in ("_FOLLOWUP_OPENER_RE", "_FOLLOWUP_PRONOUN_RE", "_SEARCH_STOPWORDS"):
        m = re.search(r"^%s = .*?(?=^\S)" % name, src, re.S | re.M)
        if not m:
            raise AssertionError("constant %s not found in rag_pipeline.py (renamed?)" % name)
        exec(m.group(0), ns)
    for name in ("_estimate_tokens", "format_context", "_fit_prompt_to_budget",
                 "_content_terms", "is_followup", "_contextualize_followup"):
        m = re.search(r"^def %s\(.*?(?=^\S)" % name, src, re.S | re.M)
        if not m:
            raise AssertionError("helper %s not found in rag_pipeline.py (renamed?)" % name)
        exec(m.group(0), ns)
    return ns


class ContextBudgetFitting(unittest.TestCase):
    """Every retrieved source must reach the prompt (bug: the old tail-chop cut
    the lower-ranked sources out of the prompt while their pills still showed)."""

    @classmethod
    def setUpClass(cls):
        cls.ns = _load_rag_pipeline_helpers()
        cls.results = [
            {"title": "Result %d" % i,
             "snippet": ("Fact %d. " % i) + ("evidence detail " * 60),
             "url": "https://example%d.org/article" % i}
            for i in range(1, 9)
        ]

    def test_under_budget_block_unchanged(self):
        fc = self.ns["format_context"]
        self.assertEqual(fc(self.results), fc(self.results, max_chars=10**6))

    def test_trim_keeps_all_sources_numbered(self):
        block = self.ns["format_context"](self.results, max_chars=3000)
        for i in range(1, 9):
            self.assertIn("\n%d. Result %d" % (i, i), "\n" + block)
            self.assertIn("Fact %d." % i, block)  # each snippet's head survives
        self.assertLessEqual(len(block), 3200)  # share floor allows slight overshoot
        self.assertIn("[End of Search Results]", block)

    def test_trim_weights_top_ranked_sources(self):
        block = self.ns["format_context"](self.results, max_chars=3000)
        lines = block.split("\n")
        snippets = {}
        for i, line in enumerate(lines):
            m = re.match(r"^(\d)\. Result \d$", line)
            if m:
                snippets[int(m.group(1))] = lines[i + 1]
        self.assertGreater(len(snippets[1]), len(snippets[8]) * 2)
        self.assertGreater(len(snippets[2]), len(snippets[7]))

    def test_fit_rebuilds_with_every_source_present(self):
        fc, fit = self.ns["format_context"], self.ns["_fit_prompt_to_budget"]
        block = fc(self.results)
        prompt = "<|im_start|>user\n" + block + "\n\nInstruction text here.\nUser question: test<|im_end|>"
        fitted, fitted_block = fit(prompt, block, self.results)
        self.assertLess(len(fitted), len(prompt))
        self.assertLessEqual(self.ns["_estimate_tokens"](fitted), 2200 + 40)
        for i in range(1, 9):
            self.assertIn("%d. Result %d" % (i, i), fitted)
        self.assertNotIn("context truncated", fitted)

    def test_fit_without_results_falls_back_to_tailchop(self):
        fc, fit = self.ns["format_context"], self.ns["_fit_prompt_to_budget"]
        block = fc(self.results)
        prompt = "<|im_start|>user\n" + block + "\nUser question: test<|im_end|>"
        fitted, _ = fit(prompt, block)
        self.assertIn("context truncated", fitted)
        self.assertIn("[End of Search Results]", fitted)


def _load_recency_helper():
    """_recency_window lives in rag_retrieval.py behind the retrieval imports;
    load it and its regexes by source extraction."""
    src = (REPO / "pollen" / "features" / "chat" / "retrieval" / "rag_retrieval.py").read_text(encoding="utf-8")
    ns = {"_re": re, "time": time}
    for name in ("_RECENCY_WEEK_RE", "_RECENCY_MONTH_RE", "_RECENCY_YEAR_RE"):
        m = re.search(r"^%s = .*?(?=^\S)" % name, src, re.S | re.M)
        if not m:
            raise AssertionError("constant %s not found in rag_retrieval.py (renamed?)" % name)
        exec(m.group(0), ns)
    m = re.search(r"^def _recency_window\(.*?(?=^\S)", src, re.S | re.M)
    if not m:
        raise AssertionError("_recency_window not found in rag_retrieval.py (renamed?)")
    exec(m.group(0), ns)
    return ns["_recency_window"]


class RecencyWindow(unittest.TestCase):
    """Time-sensitive queries get a ddgs window; timeless ones must get None."""

    @classmethod
    def setUpClass(cls):
        cls.win = staticmethod(_load_recency_helper())

    def test_news_query_gets_week(self):
        self.assertEqual(self.win("latest news about artificial intelligence"), "w")
        self.assertEqual(self.win("what happened today in ukraine"), "w")

    def test_latest_gets_month(self):
        self.assertEqual(self.win("latest iphone model"), "m")
        self.assertEqual(self.win("just released linux kernel"), "m")

    def test_recent_and_current_year_get_year(self):
        self.assertEqual(self.win("recent studies on intermittent fasting"), "y")
        self.assertEqual(self.win("inflation rate %d" % time.localtime().tm_year), "y")

    def test_timeless_queries_get_none(self):
        for q in ("why do cats purr",
                  "what caused the fall of the roman empire",
                  "effects of sleep deprivation on memory",
                  "inflation rate 2019"):
            self.assertIsNone(self.win(q), q)


class FollowupSearchQuery(unittest.TestCase):
    """Follow-ups must search with the previous question's topic words; a
    self-contained question must pass through UNCHANGED."""

    @classmethod
    def setUpClass(cls):
        cls.ns = _load_rag_pipeline_helpers()

    def _q(self, msgs):
        return self.ns["_contextualize_followup"](msgs)

    def test_followup_gets_topic_terms(self):
        q = self._q(["what does research say about sleep deprivation and memory",
                     "what about in children?"])
        self.assertTrue(q.startswith("what about in children?"))
        for term in ("sleep", "deprivation", "memory"):
            self.assertIn(term, q)

    def test_pronoun_followup_detected(self):
        q = self._q(["effects of the mediterranean diet on heart disease",
                     "does it help with depression"])
        self.assertIn("mediterranean", q)
        self.assertIn("diet", q)

    def test_chain_of_followups_reaches_topic_question(self):
        q = self._q(["effects of sleep deprivation on memory",
                     "what about in children?",
                     "and in teenagers?"])
        self.assertTrue(q.startswith("and in teenagers?"))
        self.assertIn("sleep", q)

    def test_self_contained_question_unchanged(self):
        msg = "what is the population of france"
        self.assertEqual(self._q(["tell me about the roman empire", msg]), msg)

    def test_single_message_unchanged(self):
        msg = "what about ethics in journalism"
        self.assertEqual(self._q([msg]), msg)

    def test_long_standalone_with_pronoun_unchanged(self):
        msg = ("how did the roman empire manage the logistics of feeding its "
               "legions during extended military campaigns far from home")
        self.assertEqual(self._q(["unrelated earlier question about gardening", msg]), msg)

    def test_bare_why_gets_context(self):
        q = self._q(["why do cats purr", "why?"])
        self.assertIn("cats", q)
        self.assertIn("purr", q)


def _load_rate_limiter(fake_time):
    """Extract _api_rate_limited from fastapi_app.py (torch-heavy, so no
    import) and bind it to a fresh hits map and a controllable clock."""
    import collections
    import threading

    src = (REPO / "fastapi_app.py").read_text(encoding="utf-8")
    m = re.search(r"^def _api_rate_limited\(.*?(?=^\S)", src, re.S | re.M)
    if not m:
        raise AssertionError("_api_rate_limited not found in fastapi_app.py (renamed?)")
    ns = {
        "time": fake_time,
        "collections": collections,
        "_api_hits_lock": threading.Lock(),
        "_api_hits": {},
    }
    exec(m.group(0), ns)
    return ns["_api_rate_limited"], ns["_api_hits"]


class _FakeTime:
    def __init__(self, start=1000.0):
        self.now = start

    def time(self):
        return self.now


def _load_node_search(canned_stdout):
    """Extract node_search from rag_fetchers.py (the package imports torch via
    rag_common/config, so no import) and bind it to a fake subprocess whose
    ssh call returns canned_stdout."""
    import json as _json
    import shlex as _shlex

    src = (REPO / "pollen" / "features" / "chat" / "retrieval" / "rag_fetchers.py").read_text(encoding="utf-8")
    # node_search is the last top-level def in the file, so the usual
    # (?=^\S) terminator never matches; allow end-of-file too.
    m = re.search(r"^def node_search\(.*?(?=^\S|\Z)", src, re.S | re.M)
    if not m:
        raise AssertionError("node_search not found in rag_fetchers.py (renamed?)")

    class _Proc:
        returncode = 0
        stdout = canned_stdout
        stderr = ""

    class _FakeSubprocess:
        @staticmethod
        def run(cmd, **kwargs):
            return _Proc()

    class _NullLog:
        def warning(self, *a, **k):
            pass

    ns = {"subprocess": _FakeSubprocess, "json": _json, "shlex": _shlex, "log": _NullLog()}
    exec(m.group(0), ns)
    return ns["node_search"]


class TestHtmlTagStripQuoteAware(unittest.TestCase):
    """Attribute values holding '>' (Wikipedia data-mw JSON) must not leak
    into extracted text (fixed 2026-12-24; the naive <[^>]+> ended early)."""

    def _extract(self, html):
        from pollen.features.chat.retrieval.rag_content import _html_to_paragraphs
        return "\n".join(_html_to_paragraphs(html))

    def test_data_mw_json_attribute_does_not_leak(self):
        para = ("The winter solstice is the day with the shortest period of "
                "daylight in the year, observed across many cultures.")
        html = ('<p data-mw=\'{"parts":[{"template":{"params":{"d1":{"wt":'
                '"21 December<br/>([[Northern Hemisphere]])"}}}}]}\'>'
                + para + '</p>')
        text = self._extract(html)
        self.assertIn("winter solstice", text)
        for junk in ('{"wt"', "[[", "<br", "parts"):
            self.assertNotIn(junk, text)

    def test_plain_tags_still_strip(self):
        para = ("Plain paragraphs with ordinary markup keep their full text "
                "when tags are removed from around and inside of them.")
        html = "<div><p>" + para.replace("ordinary", '<b class="x">ordinary</b>') + "</p></div>"
        text = self._extract(html)
        self.assertIn("ordinary markup keep", text)
        self.assertNotIn("<", text.split("http")[0])

    def test_unbalanced_quote_falls_back(self):
        para = ("Malformed pages with an unbalanced quote in one tag still "
                "yield the readable paragraph text after the fallback pass.")
        html = '<p title="unclosed>' + para + "</p>"
        text = self._extract(html)
        self.assertIn("readable paragraph text", text)


class TestNodeSearchUrlGate(unittest.TestCase):
    """Search results with non-absolute URLs are dropped at intake. Some ddgs
    backend intermittently returns its own relative redirect path
    ('/go/v1/<token>') as the result URL; passed through, it became a source
    pill linking to pollen.organized.info/go/v1/... and 404ing (seen live
    2026-12-20, fixed in f1902c5 at both this end and pollen_search.py)."""

    def _results(self, payload):
        import json as _json
        search = _load_node_search(_json.dumps(payload))
        return search("any query", 8)

    def test_relative_redirect_paths_dropped(self):
        got = self._results([
            {"title": "real", "url": "https://example.org/a", "snippet": "s1"},
            {"title": "redirect", "url": "/go/v1/AbCdEf123", "snippet": "s2"},
            {"title": "real2", "url": "http://example.net/b", "snippet": "s3"},
        ])
        self.assertEqual([r["href"] for r in got],
                         ["https://example.org/a", "http://example.net/b"])

    def test_other_junk_urls_dropped(self):
        got = self._results([
            {"title": "empty", "url": "", "snippet": ""},
            {"title": "scheme", "url": "javascript:alert(1)", "snippet": ""},
            {"title": "none", "url": None, "snippet": ""},
            {"title": "ok", "url": "https://ok.example/x", "snippet": ""},
        ])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["href"], "https://ok.example/x")

    def test_all_dropped_means_empty_not_error(self):
        got = self._results([{"title": "r", "url": "/go/v1/zzz", "snippet": ""}])
        self.assertEqual(got, [])


def _load_fetch_meta_parser():
    """Extract _parse_fetch_meta from fastapi_app.py (torch-heavy, so no import)."""
    src = (REPO / "fastapi_app.py").read_text(encoding="utf-8")
    m = re.search(r"^def _parse_fetch_meta\(.*?(?=^\S)", src, re.S | re.M)
    if not m:
        raise AssertionError("_parse_fetch_meta not found in fastapi_app.py (renamed?)")
    ns = {}
    exec(m.group(0), ns)
    return ns["_parse_fetch_meta"]


class TestFetchMetaParsing(unittest.TestCase):
    """The curl -w trailer for the summarizer's URL fetch. Fields are
    newline-separated because content_type can contain a space
    ("text/html; charset=UTF-8"): the old space-split pushed the redirect
    URL into the wrong field, so every charset-carrying redirect was
    refused as "only http(s) links can be fetched" (found 2026-12-05 on an
    NPR 301)."""

    def setUp(self):
        self.parse = _load_fetch_meta_parser()

    def test_redirect_with_charset_content_type(self):
        code, ctype, redirect = self.parse(
            "301\ntext/html; charset=UTF-8\nhttps://www.npr.org/sections/news/")
        self.assertEqual(code, "301")
        self.assertEqual(ctype, "text/html")
        self.assertEqual(redirect, "https://www.npr.org/sections/news/")

    def test_plain_200(self):
        code, ctype, redirect = self.parse("200\ntext/html\n")
        self.assertEqual((code, ctype, redirect), ("200", "text/html", ""))

    def test_empty_content_type(self):
        code, ctype, redirect = self.parse("200\n\n")
        self.assertEqual((code, ctype, redirect), ("200", "", ""))

    def test_failed_connection(self):
        code, ctype, redirect = self.parse("000\n\n")
        self.assertEqual(code, "000")


def _load_ip_allowlist():
    """Extract _api_ip_allowed from fastapi_app.py (torch-heavy, so no import)."""
    import ipaddress

    src = (REPO / "fastapi_app.py").read_text(encoding="utf-8")
    m = re.search(r"^def _api_ip_allowed\(.*?(?=^\S)", src, re.S | re.M)
    if not m:
        raise AssertionError("_api_ip_allowed not found in fastapi_app.py (renamed?)")
    ns = {"ipaddress": ipaddress}
    exec(m.group(0), ns)
    return ns["_api_ip_allowed"]


class TestApiIpAllowlist(unittest.TestCase):
    """API_IP_ALLOWLIST on /api/v1/generate: empty means off (everyone passes,
    today's behavior); set, only listed IPs or CIDR members pass. The flag
    ships OFF until the homosapien production address is confirmed."""

    def setUp(self):
        self.allowed = _load_ip_allowlist()

    def test_empty_allowlist_allows_everyone(self):
        self.assertTrue(self.allowed("139.162.82.70", ()))
        self.assertTrue(self.allowed("not-an-ip", ()))

    def test_exact_ip_match(self):
        acl = ("145.79.29.46", "145.79.24.154")
        self.assertTrue(self.allowed("145.79.29.46", acl))
        self.assertTrue(self.allowed("145.79.24.154", acl))
        self.assertFalse(self.allowed("139.162.82.70", acl))

    def test_cidr_match(self):
        acl = ("145.79.0.0/16",)
        self.assertTrue(self.allowed("145.79.29.46", acl))
        self.assertFalse(self.allowed("146.79.29.46", acl))

    def test_unparseable_client_refused_when_active(self):
        acl = ("145.79.29.46",)
        self.assertFalse(self.allowed("?", acl))
        self.assertFalse(self.allowed("evil, 145.79.29.46", acl))

    def test_bad_allowlist_entry_skipped_not_fatal(self):
        acl = ("not-a-network", "145.79.29.46")
        self.assertTrue(self.allowed("145.79.29.46", acl))
        self.assertFalse(self.allowed("139.162.82.70", acl))

    def test_ipv6_client(self):
        acl = ("2a01:4f8::/32",)
        self.assertTrue(self.allowed("2a01:4f8:1:2::3", acl))
        self.assertFalse(self.allowed("2a02:4f8:1:2::3", acl))


class TestApiRateLimiter(unittest.TestCase):
    """The sliding-window limiter guards every external API route, including
    the keyless /api/summarize behind the page's summarizer panel. These pin
    the window arithmetic, bucket isolation and the pruning that keeps the
    hits map bounded (commits 8ed6d27, 8c3d0fa)."""

    def test_allows_up_to_limit_then_blocks(self):
        limited, _ = _load_rate_limiter(_FakeTime())
        for _ in range(4):
            self.assertFalse(limited("sum:1.2.3.4", 4))
        self.assertTrue(limited("sum:1.2.3.4", 4))

    def test_window_slides_after_60s(self):
        clock = _FakeTime()
        limited, _ = _load_rate_limiter(clock)
        for _ in range(4):
            self.assertFalse(limited("sum:1.2.3.4", 4))
        self.assertTrue(limited("sum:1.2.3.4", 4))
        clock.now += 61
        self.assertFalse(limited("sum:1.2.3.4", 4))

    def test_buckets_are_independent(self):
        # The same client exhausting the summarize bucket must not consume
        # its image or generate quota: the routes prefix the client id.
        limited, _ = _load_rate_limiter(_FakeTime())
        for _ in range(4):
            limited("sum:1.2.3.4", 4)
        self.assertTrue(limited("sum:1.2.3.4", 4))
        self.assertFalse(limited("img:1.2.3.4", 2))
        self.assertFalse(limited("1.2.3.4", 6))

    def test_clients_are_independent(self):
        limited, _ = _load_rate_limiter(_FakeTime())
        for _ in range(4):
            limited("sum:1.2.3.4", 4)
        self.assertTrue(limited("sum:1.2.3.4", 4))
        self.assertFalse(limited("sum:5.6.7.8", 4))

    def test_stale_clients_pruned_so_map_stays_bounded(self):
        clock = _FakeTime()
        limited, hits = _load_rate_limiter(clock)
        for i in range(4200):
            limited("scan:%d" % i, 4)
        clock.now += 301  # all of those are now stale
        limited("fresh-client", 4)  # one call past the 4096 threshold prunes
        self.assertLess(len(hits), 4200)
        self.assertIn("fresh-client", hits)


class _FakeSocket:
    """getaddrinfo stub: maps hostname -> list of IPs, or raises OSError."""
    IPPROTO_TCP = 6

    def __init__(self, table):
        self.table = table

    def getaddrinfo(self, host, port, proto=None):
        if host not in self.table:
            raise OSError("NXDOMAIN")
        return [(2, 1, 6, "", (ip, port)) for ip in self.table[host]]


def _load_url_guard(dns_table):
    """Extract _summarize_url_guard from fastapi_app.py (torch-heavy, so no
    import) and bind it to a fake resolver."""
    import ipaddress

    src = (REPO / "fastapi_app.py").read_text(encoding="utf-8")
    m = re.search(r"^def _summarize_url_guard\(.*?(?=^\S)", src, re.S | re.M)
    if not m:
        raise AssertionError("_summarize_url_guard not found in fastapi_app.py (renamed?)")
    ns = {"socket": _FakeSocket(dns_table), "ipaddress": ipaddress}
    exec(m.group(0), ns)
    return ns["_summarize_url_guard"]


class TestSummarizeUrlGuard(unittest.TestCase):
    """SSRF guard for the summarizer's URL mode. Loopback reaches this app's
    key-exempt routes and 169.254.169.254 is the EC2 credential store, so a
    user-supplied URL must never resolve anywhere non-public."""

    def test_public_host_passes_and_pins_an_ip(self):
        guard = _load_url_guard({"example.com": ["93.184.216.34"]})
        self.assertEqual(guard("https://example.com/article"),
                         ("example.com", 443, "93.184.216.34"))

    def test_loopback_blocked(self):
        guard = _load_url_guard({"evil.test": ["127.0.0.1"]})
        with self.assertRaises(ValueError):
            guard("http://evil.test/")

    def test_private_ranges_blocked(self):
        for ip in ("10.0.0.5", "192.168.1.1", "172.16.0.9", "::1", "fd00::1"):
            guard = _load_url_guard({"evil.test": [ip]})
            with self.assertRaises(ValueError):
                guard("http://evil.test/")

    def test_ec2_metadata_blocked(self):
        guard = _load_url_guard({"evil.test": ["169.254.169.254"]})
        with self.assertRaises(ValueError):
            guard("http://evil.test/")

    def test_one_private_record_poisons_a_mixed_host(self):
        guard = _load_url_guard({"evil.test": ["93.184.216.34", "127.0.0.1"]})
        with self.assertRaises(ValueError):
            guard("http://evil.test/")

    def test_non_http_scheme_blocked(self):
        guard = _load_url_guard({"example.com": ["93.184.216.34"]})
        for url in ("ftp://example.com/", "file:///etc/passwd", "gopher://example.com/"):
            with self.assertRaises(ValueError):
                guard(url)

    def test_odd_port_blocked(self):
        guard = _load_url_guard({"example.com": ["93.184.216.34"]})
        with self.assertRaises(ValueError):
            guard("http://example.com:5001/")

    def test_unresolvable_host_blocked(self):
        guard = _load_url_guard({})
        with self.assertRaises(ValueError):
            guard("https://nonexistent.test/")



def _load_author_page_helper():
    """_is_author_page lives in rag_retrieval.py behind the retrieval imports;
    load it and its regexes by source extraction."""
    src = (REPO / "pollen" / "features" / "chat" / "retrieval" / "rag_retrieval.py").read_text(encoding="utf-8")
    ns = {"_re": re}
    for name in ("_AUTHOR_TITLE_RE", "_AUTHOR_PATH_RE"):
        m = re.search(r"^%s = .*?(?=^\S)" % name, src, re.S | re.M)
        if not m:
            raise AssertionError("constant %s not found in rag_retrieval.py (renamed?)" % name)
        exec(m.group(0), ns)
    m = re.search(r"^def _is_author_page\(.*?(?=^\S)", src, re.S | re.M)
    if not m:
        raise AssertionError("_is_author_page not found in rag_retrieval.py (renamed?)")
    exec(m.group(0), ns)
    return ns["_is_author_page"]


class AuthorPageDrop(unittest.TestCase):
    """Author/profile index pages make useless source pills (seen live
    2026-12-24: an "Author: Michael Heumann" pill on a fusion question)."""

    def setUp(self):
        self.is_author = _load_author_page_helper()

    def test_author_title_dropped(self):
        self.assertTrue(self.is_author({"title": "Author: Michael Heumann", "url": "https://example.com/x"}))
        self.assertTrue(self.is_author({"title": "  Profile: Jane Doe", "url": "https://example.com/y"}))

    def test_author_url_path_dropped(self):
        self.assertTrue(self.is_author({"title": "Michael Heumann", "url": "https://site.com/author/michael-heumann/"}))
        self.assertTrue(self.is_author({"title": "Posts", "url": "https://site.com/authors/jdoe"}))
        self.assertTrue(self.is_author({"title": "X", "url": "https://site.com/contributors/jdoe?page=2"}))

    def test_real_articles_kept(self):
        self.assertFalse(self.is_author({"title": "Fusion energy milestones of 2026", "url": "https://news.com/fusion-2026"}))
        # "authors" inside a slug or domain is not an author index page
        self.assertFalse(self.is_author({"title": "The authors of change", "url": "https://site.com/article/authors-of-change/"}))
        self.assertFalse(self.is_author({"title": "Study", "url": "https://authorsguild.org/news/new-study/"}))
        # a paper on a publisher page often names authors in the title body
        self.assertFalse(self.is_author({"title": "Deep learning (Nature, 2015)", "url": "https://nature.com/articles/x"}))


def _load_scholarly_min_year():
    """min_year lives in rag_scholarly.py behind urllib/env imports; load it and
    is_research_query by source extraction with a fixed 5-year window."""
    import time as _time
    src = (REPO / "pollen" / "features" / "chat" / "retrieval" / "rag_scholarly.py").read_text(encoding="utf-8")
    ns = {"_re": re, "time": _time, "SCHOLARLY_RECENT_MAX_AGE_YEARS": 5}
    # This constant's closing ")" sits at column 0, so match through that line
    # instead of stopping at the first non-indented line.
    m = re.search(r"^_RESEARCH_QUERY_RE = .*?^\)$", src, re.S | re.M)
    if not m:
        raise AssertionError("_RESEARCH_QUERY_RE not found in rag_scholarly.py (renamed?)")
    exec(m.group(0), ns)
    for name in ("is_research_query", "min_year"):
        m = re.search(r"^def %s\(.*?(?=^\S)" % name, src, re.S | re.M)
        if not m:
            raise AssertionError("%s not found in rag_scholarly.py (renamed?)" % name)
        exec(m.group(0), ns)
    return ns["min_year"]


class ScholarlyYearFloor(unittest.TestCase):
    """A 'latest X' question must not surface decades-old papers (seen live
    2026-12-24: a 1992 paper pill on 'latest developments in fusion energy'),
    but explicit research questions keep their history."""

    def setUp(self):
        import time as _time
        self.min_year = _load_scholarly_min_year()
        self.this_year = _time.localtime().tm_year

    def test_recency_query_gets_floor(self):
        floor = self.min_year("latest developments in fusion energy", True)
        self.assertEqual(floor, self.this_year - 5)

    def test_no_recency_no_floor(self):
        self.assertIsNone(self.min_year("how do tokamaks work", False))

    def test_research_query_exempt(self):
        # asks for studies explicitly: old meta-analyses stay eligible
        self.assertIsNone(self.min_year("latest studies on intermittent fasting", True))

    def test_empty_query_no_floor(self):
        self.assertIsNone(self.min_year("", True))


if __name__ == "__main__":
    unittest.main()
