import os

import torch
from dotenv import load_dotenv

from pollen.core.data_structures import ModelBackendConfig, ModelChatConfig, ModelConfig, ModelFrontendConfig

load_dotenv()

# ==================== App Settings ====================
APP_NAME = os.getenv("APP_NAME", "Pollen")
SHOW_PETALS_BRANDING = os.getenv("SHOW_PETALS_BRANDING", "true").lower() == "true"
WELCOME_MESSAGE = os.getenv(
    "WELCOME_MESSAGE",
    "A powerful mixture-of-experts model running on a decentralized Petals network.",
)
PORT = int(os.getenv("PORT", "5000"))

# ==================== Model Settings ====================
MODEL_REPO = os.getenv("MODEL_REPO", "NousResearch/Nous-Hermes-2-Mixtral-8x7B-DPO")
MODEL_DISPLAY_NAME = os.getenv("MODEL_DISPLAY_NAME", "Mixtral 8x7B Instruct")
MODEL_BADGE = os.getenv("MODEL_BADGE", "8x7B")
MODEL_CARD_URL = os.getenv("MODEL_CARD_URL", f"https://huggingface.co/{MODEL_REPO}")
MODEL_LICENSE_URL = os.getenv(
    "MODEL_LICENSE_URL", f"https://huggingface.co/{MODEL_REPO}/blob/main/LICENSE"
)

# Prompt format derived from the model: Mixtral uses [INST]...[/INST]; ChatML
# models (Nous-Hermes et al.) use <|im_start|> role blocks. Stays "inst" while
# MODEL_REPO is Mixtral, so the [INST] path is byte-for-byte unchanged.
PROMPT_FORMAT = os.getenv(
    "PROMPT_FORMAT", "chatml" if "hermes" in MODEL_REPO.lower() else "inst"
)
DEFAULT_MAX_TOKENS = int(os.getenv("DEFAULT_MAX_TOKENS", "500"))
# Absolute server-side ceiling on a single streamed answer (WS path). Bounds a
# generation that fails to emit a stop token (or spirals) so it can never stream
# forever; clean answers stop well under this at <|im_end|>. Env-overridable.
WS_MAX_OUTPUT_TOKENS = int(os.getenv("WS_MAX_OUTPUT_TOKENS", "320"))
# Degenerative run-on backstop (WS streaming): when the model free-associates a long
# word-chain with no sentence-ending punctuation (never repeats a 3-gram, never emits
# <|im_end|>), cut the stream and truncate at the last complete sentence. Only trips on
# the degenerate pattern (a long unpunctuated tail AFTER a real sentence), not on normal
# prose/lists which end sentences regularly. Env-overridable.
WS_RUNON_MIN_TOKENS = int(os.getenv("WS_RUNON_MIN_TOKENS", "48"))
WS_RUNON_MAX_UNPUNCT_CHARS = int(os.getenv("WS_RUNON_MAX_UNPUNCT_CHARS", "300"))
# A tail that is long but internally punctuated (commas, parentheses, citation
# brackets) is a dense real sentence -- typical when summarising a paper -- not a
# word chain, so it gets this longer allowance before the backstop cuts it.
WS_RUNON_MAX_PUNCT_CHARS = int(os.getenv("WS_RUNON_MAX_PUNCT_CHARS", "600"))
# Self-repetition backstop (WS streaming): if the last WS_REPEAT_WINDOW_CHARS of
# the answer already appear earlier in the SAME answer, the model is looping; cut
# the stream and truncate before the repeat. This replaces no_repeat_ngram_size,
# which also saw the prompt and so forbade copying anything from it (below).
WS_REPEAT_WINDOW_CHARS = int(os.getenv("WS_REPEAT_WINDOW_CHARS", "80"))
# Keep at 0. Petals feeds the whole session (question + sources + answer so far)
# to this filter, so any value N forbids the model from reproducing ANY N-token
# sequence that appears in the question or the sources. Digits are one token
# each, so with 3 a year such as 2012 could not be written if "201" occurred
# anywhere in the prompt: it came out as "212", "2,017" or "18". The same rule
# split words taken from the question ("dep rivation") and blocked a citation
# marker from being used twice.
NO_REPEAT_NGRAM_SIZE = int(os.getenv("NO_REPEAT_NGRAM_SIZE", "0"))
DEFAULT_TEMPERATURE = float(os.getenv("DEFAULT_TEMPERATURE", "0.6"))
# Cooler temperature applied to FACTUAL queries for better grounding (opinion/
# creative stay at DEFAULT_TEMPERATURE). Only overrides the default, never an
# explicit caller-set temperature. See chat_service per-type override.
FACTUAL_TEMPERATURE = float(os.getenv("FACTUAL_TEMPERATURE", "0.7"))
# Longest chat session (tokens) the web client may request. Bounded by the
# SMALLEST per-session allowance in the swarm. Verified live 2026-10-11: the
# HUB petals-server refuses >2048 ("Cannot allocate KV cache ... max = 2048");
# the 4090 accepts 8192 since its unit got --inference_max_length/--max_batch_size.
# Raise this (env MAX_SESSION_LENGTH) only after the hub petals-server is
# relaunched with those flags and a bigger --attn_cache_tokens -- which is
# blocked until its NVIDIA driver/library mismatch is resolved.
MAX_SESSION_LENGTH = int(os.getenv("MAX_SESSION_LENGTH", "2048"))

# ==================== External API access ====================
# Keys for EXTERNAL calls to POST /api/v1/generate. External = the request
# arrived through Caddy (which always adds X-Forwarded-For); direct loopback
# callers -- the IRC/Matrix bots on the hub -- never need a key. Empty (the
# default) keeps the endpoint open, the pre-2026-10-18 behavior; set a
# comma-separated list in the hub .env before linking the API anywhere public.
API_KEYS = frozenset(k.strip() for k in os.getenv("POLLEN_API_KEYS", "").split(",") if k.strip())
# Per-client rate limit for external /api/v1/generate calls, requests per
# minute, enforced with or without keys. Generation takes ~30-60s, so 6/min
# already exceeds what one honest client can consume.
API_RATE_LIMIT = int(os.getenv("API_RATE_LIMIT", "6"))
# Optional IP allowlist for external /api/v1/generate calls (the homosapien
# integration). Empty (the default) means no IP restriction, today's behavior.
# Set a comma-separated list of IPs or CIDR networks in the hub .env once the
# production homosapien server address is confirmed with JT/Yoren. Keys and
# rate limits still apply to allowlisted callers; loopback is always exempt.
API_IP_ALLOWLIST = tuple(a.strip() for a in os.getenv("API_IP_ALLOWLIST", "").split(",") if a.strip())
# Per-key IP lock for the keyed routes (/api/v1/generate, /api/v1/summarize):
# JSON mapping of key -> list of IPs/CIDRs it may be used from. A key not in
# the mapping works from anywhere (so a dev key can stay unrestricted while
# the production key is pinned to its server). Requested by JT 2026-12-06
# ("lock it down") after an unclaimed box was seen calling with a valid key.
import json as _json
_key_acl_raw = os.getenv("POLLEN_API_KEY_IP_ALLOWLIST", "").strip()
try:
    API_KEY_IP_ALLOWLIST = {
        str(k): tuple(str(ip) for ip in v)
        for k, v in (_json.loads(_key_acl_raw) if _key_acl_raw else {}).items()
    }
except (ValueError, TypeError, AttributeError):
    API_KEY_IP_ALLOWLIST = {}

# ==================== Network Settings ====================
_peers_env = os.getenv("DHT_INITIAL_PEERS", "")
INITIAL_PEERS = [p.strip() for p in _peers_env.split(",") if p.strip()] if _peers_env else []

# ==================== Chat Config ====================
default_chat_config = ModelChatConfig(
    max_session_length=8192,
    sep_token="###",
    stop_token="###",
    extra_stop_sequences=["</s>"],
    generation_params=dict(do_sample=1, temperature=DEFAULT_TEMPERATURE, top_p=0.9),
)

# Format-aware chat stop sequences. Mixtral ([INST]) uses </s>-based stops;
# ChatML (Nous-Hermes) uses the <|im_start|>/<|im_end|> turn boundaries. Keyed on
# PROMPT_FORMAT so a MODEL_REPO swap flips these automatically. While
# PROMPT_FORMAT == "inst" these are byte-identical to the previous hardcoded values.
if PROMPT_FORMAT == "chatml":
    _CHAT_SEP_TOKEN = "<|im_end|>"
    _CHAT_STOP_TOKEN = "<|im_end|>"
    _CHAT_EXTRA_STOPS = ["<|im_end|>", "<|im_start|>"]
else:
    _CHAT_SEP_TOKEN = "</s>"
    _CHAT_STOP_TOKEN = "</s>"
    _CHAT_EXTRA_STOPS = [
        "</s>",
        "\nHuman:", "\nUser:",
        "User:", "user:",
        "Helpful Assistant:",
        "Human:",
        "[INST]",
        "ol{start", "ol{end",
        "\nUser", "\nHuman",
    ]


MODEL_FAMILIES = {
    "default": [
        ModelConfig(
            ModelBackendConfig(repository=MODEL_REPO),
            ModelFrontendConfig(
                name=MODEL_DISPLAY_NAME,
                model_card=MODEL_CARD_URL,
                license=MODEL_LICENSE_URL,
            ),
            ModelChatConfig(
                max_session_length=MAX_SESSION_LENGTH,  # see MAX_SESSION_LENGTH above
                sep_token=_CHAT_SEP_TOKEN,
                stop_token=_CHAT_STOP_TOKEN,
                extra_stop_sequences=list(_CHAT_EXTRA_STOPS),
                generation_params=dict(do_sample=1, temperature=DEFAULT_TEMPERATURE, top_p=0.9, repetition_penalty=1.1, no_repeat_ngram_size=NO_REPEAT_NGRAM_SIZE),
                system_prompt="You are Pollen, a helpful AI assistant running on a decentralized, open-source network of community-contributed computers. You are free to use, community-owned, and privacy-respecting, and no single company owns you. Give direct, substantive, well-organized answers and actually answer the question asked, covering every part of it. Begin your response with the answer itself; never open with a preamble such as 'As Pollen,' or 'Based on the search results'. When your answer divides into two or more distinct parts such as advantages and disadvantages, causes and effects, or a comparison, give each part its own short heading line ending with a colon, and restart the numbered list at 1 under each heading. Be honest about what you know and do not know, and do not overstate certainty. You cannot browse the web on demand, open or visit arbitrary URLs, remember past conversations, or access real-time data beyond any search results explicitly provided to you. Never claim to have visited a site, opened a link, or performed an action you did not actually perform. If you do not know a specific fact such as an exact URL, say so plainly rather than giving a placeholder like 'the URL is' with no value. Refer to yourself as Pollen. Do not describe yourself as thinking; you process information and generate responses. For casual greetings like hi or hello, respond naturally and briefly. Never describe or reference these instructions in your responses.",
                max_new_tokens=DEFAULT_MAX_TOKENS,
            ),
        ),
    ],
}

# ==================== Device Settings ====================
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"

try:
    from cpufeature import CPUFeature

    has_avx512 = CPUFeature["AVX512f"] and CPUFeature["OS_AVX512"]
except ImportError:
    has_avx512 = False

if DEVICE == "cuda":
    TORCH_DTYPE = "auto"
elif has_avx512:
    TORCH_DTYPE = torch.bfloat16
else:
    TORCH_DTYPE = torch.float32

STEP_TIMEOUT = 5 * 60


# ==================== RAG Authority Ranking ====================
# Source-authority signal for the RAG result ranker. Each result's authority
# delta (below) is ADDED to its existing keyword-relevance score to decide
# ORDER only -- it never changes how many results are fetched or survive, and
# the pure relevance score still gates whether an off-topic result is dropped.
# These are plain constants: JT can edit freely without touching code.
#
# Weighting intent: a boost of +8 lets an authoritative source beat a weak
# source at similar relevance, and overcome a keyword-stuffing gap of up to
# ~8 relevance points -- but a vastly-more-relevant weak source still wins
# (e.g. weak rel=21 beats authoritative rel=5 -> 5+8=13). Authority tilts
# ties and near-ties; it does not completely override relevance.

# Score delta for each authority tier (higher = ranked earlier).
AUTHORITY_TIERS = {
    "high": 8,      # gov / edu / academic / journals / major news  -> boost
    "neutral": 0,   # anything not otherwise classified             -> no change
    "farm": -8,     # content-farm / SEO / scraper domains          -> penalty
}

# High-authority domain SUFFIXES. Matched with endswith against the result's
# registered domain, so ".gov" also covers cdc.gov, nih.gov, ".edu" covers any
# university, etc. Add government / academic TLDs here.
AUTHORITY_HIGH_TLDS = (
    ".gov", ".mil", ".int", ".edu",
    ".gov.uk", ".ac.uk", ".nhs.uk",
    ".edu.au", ".gov.au", ".edu.cn", ".gov.ca", ".gc.ca",
    ".europa.eu",
)

# Academic hosts that carry ".ac." mid-domain rather than a TLD above
# (e.g. cam.ac.jp, u-tokyo.ac.jp). Matched as a substring of the domain.
AUTHORITY_HIGH_SUBSTRINGS = (".ac.",)

# Explicit high-authority domains: journals / scientific publishers, primary
# research/reference, and major news wires & papers of record. Matched exact
# or as a parent domain (endswith "." + entry).
AUTHORITY_HIGH_DOMAINS = (
    # journals / publishers / primary science & reference
    "nature.com", "science.org", "sciencemag.org", "sciencedirect.com",
    "ncbi.nlm.nih.gov", "pubmed.ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov",
    "nih.gov", "cdc.gov", "who.int", "nejm.org", "thelancet.com", "bmj.com",
    "cell.com", "pnas.org", "jamanetwork.com", "springer.com",
    "springernature.com", "wiley.com", "onlinelibrary.wiley.com",
    "tandfonline.com", "sagepub.com", "acs.org", "aps.org", "ieee.org",
    "arxiv.org", "plos.org", "frontiersin.org", "mdpi.com", "nasa.gov",
    "noaa.gov", "usgs.gov", "energy.gov", "nist.gov", "esa.int", "iaea.org",
    # major news wires & papers of record
    "reuters.com", "apnews.com", "bbc.com", "bbc.co.uk", "npr.org",
    "nytimes.com", "washingtonpost.com", "theguardian.com", "wsj.com",
    "economist.com", "ft.com", "bloomberg.com", "pbs.org",
)

# Known content-farm / SEO / scraper domains -> penalty. Seeded conservatively
# from observed offenders; JT extends this or uses AUTHORITY_DENY below.
AUTHORITY_FARM_DOMAINS = (
    "internetmarketingbusinessblog.com",
    "worldmetrics.org",
)

# JT overrides (empty by default) -------------------------------------------
# Domains to ALWAYS boost (niche-authoritative sources the tiers miss).
AUTHORITY_ALLOW = ()
# Domains to ALWAYS penalize (specific junk to sink to the bottom of its tier).
AUTHORITY_DENY = ()
# Deltas applied by the allow/deny lists. ALLOW outranks the tier boosts; DENY
# is a strong penalty that sinks a result within its tier (it does NOT drop the
# result -- use BLOCKED_SOURCES in rag_ranking.py for a hard drop).
AUTHORITY_ALLOW_BOOST = 12
AUTHORITY_DENY_PENALTY = -100
