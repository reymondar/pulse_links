
# ============================== EDITABLES (Personal Setup) ==============================
# Required environment variables (set these in your shell/CI before running):
#   - SLACK_BOT_TOKEN     : Slack Bot User OAuth Token (starts with "xoxb-...")
#   - SLACK_CHANNEL_ID    : Channel ID to post into (e.g., "C0123ABCD")
#
# Optional environment variables (reasonable defaults in code or leave unset):
#   - PULSE_TIMEZONE           : e.g., "Europe/Madrid" (affects date grouping/labels)
#   - PULSE_INTERVAL_HOURS     : If autorun loop is enabled, how often to run (default 6)
#   - PULSE_SEEN_HISTORY_DAYS  : De-dupe window for URLs/titles (default 21)
#   - PULSE_AUTORUN            : "1" to loop forever; otherwise runs once and exits
#   - PULSE_DEBUG              : "1" for verbose logs to console/Slack; "0" otherwise
#   - PULSE_USE_NITTER         : "1" to rewrite Twitter links via Nitter; "0" to keep as-is
#   - PULSE_HUBSPOT_CSV        : Path to an optional CSV of domains to treat as "known"
#
# What you can customize in-code (optional, but useful):
#   - RSS_* lists: add/remove feeds you care about.
#   - INCLUDE / AND_RULES / EXCLUDES: keyword-based relevance rules.
#   - PREFERRED_DOMAINS: if multiple sites post the same story, prefer these.
#   - CATEGORY_ORDER: how sections are ordered in the Slack post.
#   - HEADER_PREFIXES: top-of-message lines shown before the digest.
#
# Quick start:
#   1) export SLACK_BOT_TOKEN="xoxb-..."
#   2) export SLACK_CHANNEL_ID="C0123ABCD"
#   3) python news_pulse.py
#      (or set PULSE_AUTORUN=1 to keep it running with intervals)
#
# NOTE: This is a de-branded, personal-use version of the original script.
#       All original company-specific names are removed; functionality is unchanged.
# =======================================================================================
# -*- coding: utf-8 -*-
"""
News Pulse (V18)

Strict relevance (NO PRICE ACTION) + safer de-dupe + lightweight debug:

- Relevance rules are IDENTICAL to the strict version BUT with a hard ban on
  *any* price-action content (if a title/summary mentions price moves at all,
  it is dropped — regardless of other signals).
- Title de-dupe: blocks only repeats from the IMMEDIATELY PREVIOUS Pulse.
- Global URL de-dupe: exact URLs seen in the last N days are still blocked.
- Prefer authoritative sources: if a preferred/official source covered the same
  normalized title (tnorm) in the history window, suppress later cross-posts
  from non-preferred domains.
- Fingerprint comparison only against the LAST Pulse (prevents whole-digest
  skips due to long-ago runs).
- Debug mode (set `PULSE_DEBUG=1`) prints precise DROP/KEEP reasons.

Why this change?
----------------
Previously, we built a global "seen title" (tnorm) set across the last N days and dropped
any candidate whose tnorm appeared anywhere in that window, regardless of domain.
That meant a headline repeated by another outlet days later could be silently filtered.

> When you build the “seen set,” you store normalized TLDR titles (tnorm) in a global set from past Pulses.
> Later, select_fresh(...) drops any candidate whose tnorm is in that set — regardless of domain.
> So if you ever posted a very similar headline before (even from a different site), the new one is silently filtered.
> Your Solana/ETF/SEC headline is the kind that multiple outlets run with minor wording changes, so it’s a prime victim.

This version only prevents repeating **from one message to the next**, while still:
- never reposting the exact same URL within the lookback window, and
- suppressing non-preferred reprints when a preferred/official source already covered it,
- and **completely excluding price-action content** from relevance.

Required env:
  SLACK_BOT_TOKEN, SLACK_CHANNEL_ID

Optional env:
  PULSE_TIMEZONE (default Europe/London)
  LOOKBACK_HOURS (overrides 24h/72h logic)
  PULSE_SEEN_HISTORY_DAYS (default 14)
  PULSE_USE_NITTER (true/false; default false)
  PULSE_HUBSPOT_CSV (optional CSV with Website/Domain to guess RSS feeds)
  PULSE_DEBUG (1/true to enable debug logs)
"""

import os, re, html, time, csv, json, hashlib, requests, feedparser, pytz
from urllib.parse import urlparse, parse_qs, urlunparse, urlencode, quote
from datetime import datetime, timedelta
from dateutil import parser as dtp
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# =========================
# Debug helper
# =========================
PULSE_DEBUG = os.environ.get("PULSE_DEBUG", "0").lower() in {"1","true","yes"}

def dbg(*args):
    if PULSE_DEBUG:
        print("[PULSE-DEBUG]", *args)

# =========================
# Timezone / Lookback
# =========================
TIMEZONE = os.environ.get("PULSE_TIMEZONE", "Europe/London")
TZ = pytz.timezone(TIMEZONE)

def now_tz():
    return datetime.now(TZ)

def _is_monday_first_run(now_local: datetime) -> bool:
    # Monday 07:00–08:00 local and no earlier Pulse today => 72h
    if now_local.weekday() != 0:
        return False
    if not (7 <= now_local.hour < 8):
        return False
    try:
        earliest = now_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        hist = slack_get("conversations.history", {"channel": CHAN, "limit": 100, "oldest": str(earliest)})
        for m in hist.get("messages", []):
            t = (m.get("text","") or "")
            if t.startswith(":satellite_antenna: News Pulse") \
               or t.startswith("📡 News Pulse") \
               or t.startswith("*📡 News Pulse"):
                return False
    except Exception:
        # If Slack check fails, be conservative and use 72h
        return True
    return True

def compute_lookback_hours(now_local: datetime) -> int:
    lb_env = (os.getenv("LOOKBACK_HOURS") or "").strip()
    if lb_env.isdigit():
        hours = int(lb_env)
        dbg(f"lookback_hours={hours} (env override) tz={TIMEZONE}")
        return hours
    hours = 72 if _is_monday_first_run(now_local) else 24
    dbg(f"lookback_hours={hours} tz={TIMEZONE}")
    return hours

# History scan window for global URL de-dupe & preferred echo logic
SEEN_HISTORY_DAYS = int(os.environ.get("PULSE_SEEN_HISTORY_DAYS", "14"))

# =========================
# Autorun (disabled in CI)
# =========================
AUTORUN = os.environ.get("PULSE_AUTORUN", "false").lower() in {"1","true","yes"}
if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
    AUTORUN = False

# =========================
# Slack
# =========================
TOKEN  = os.environ.get("SLACK_BOT_TOKEN", "").strip()
CHAN   = os.environ.get("SLACK_CHANNEL_ID", "").strip()
if not TOKEN.startswith("xoxb-"):
    raise SystemExit("❌ Missing/invalid SLACK_BOT_TOKEN")
if not re.match(r"^[CG][A-Z0-9]+$", CHAN or ""):
    raise SystemExit(f"❌ Missing/invalid SLACK_CHANNEL_ID: {repr(CHAN)}")

HDRS = {"Authorization": f"Bearer {TOKEN}", "Content-type": "application/json; charset=utf-8"}

def slack_post(method, payload):
    r = requests.post(f"https://slack.com/api/{method}", headers=HDRS, json=payload, timeout=30)
    try:
        js = r.json()
    except Exception:
        raise RuntimeError(f"Slack API parse error (POST {method}): HTTP {r.status_code} body={r.text[:500]}")
    if not js.get("ok"):
        raise RuntimeError(f"Slack API error (POST {method}): {js}")
    return js

def slack_get(method, params):
    r = requests.get(f"https://slack.com/api/{method}", headers={"Authorization": HDRS["Authorization"]}, params=params, timeout=30)
    try:
        js = r.json()
    except Exception:
        raise RuntimeError(f"Slack API parse error (GET {method}): HTTP {r.status_code} body={r.text[:500]}")
    if not js.get("ok"):
        raise RuntimeError(f"Slack API error (GET {method}): {js} (params={params})")
    return js

# =========================
# Sources
# =========================
RSS_MEDIA = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://www.theblock.co/rss",
    "https://blockworks.co/feed",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://cryptoslate.com/feed/",
    "https://www.reuters.com/finance/markets/crypto/rss",
    "https://www.thedefiant.io/feed",
    "https://bitcoinmagazine.com/.rss/full/",
]
RSS_PROTOCOLS = [
    "https://blog.ethereum.org/feed.xml",
    "https://solana.com/news/rss.xml",
    "https://aptosfoundation.org/feed.xml",
    "https://blog.injective.com/rss/",
    "https://blog.ton.org/rss.xml",
    "https://blog.celestia.org/rss.xml",
    "https://near.org/blog/rss/",
    "https://blog.polygon.technology/rss.xml",
    "https://osmosis.zone/blog/rss.xml",
    "https://dymension.xyz/blog/rss.xml",
    "https://sui.io/rss.xml",
    "https://www.avalanche.blog/rss/",
    "https://www.polkadot.network/blog/rss.xml",
    "https://hub.cosmos.network/blog/rss.xml",
    "https://www.cardano.org/en/feed/",
    "https://tezos.com/feed.xml",
    "https://www.jito.network/blog/rss.xml",
]
RSS_CORE_CLIENTS = [
    "https://blog.prylabs.network/index.xml",
    "https://lighthouse.sigmaprime.io/feed.xml",
    "https://blog.nethermind.io/rss.xml",
    "https://consensys.net/blog/feed/",
    "https://status.solana.com/history.atom",
    "https://blog.solana.com/rss",
]
RSS_RESTAKING_DVT = [
    "https://blog.eigenlayer.xyz/feed",
    "https://eigenda.xyz/blog/rss.xml",
    "https://ssv.network/feed/",
    "https://blog.obol.org/feed",
    "https://symbiotic.fi/blog/rss.xml",
    "https://blog.karak.network/rss.xml",
    "https://blog.altlayer.io/feed",
    "https://espresso.systems/feed.xml",
    "https://lagrangelabs.xyz/blog/rss.xml",
]
RSS_LST_LRT = [
    "https://blog.lido.fi/rss/",
    "https://www.rocketpool.net/rss.xml",
    "https://medium.com/feed/etherfi",
    "https://puffer-finance.medium.com/feed",
    "https://renzoprotocol.medium.com/feed",
    "https://kelpdao.medium.com/feed",
    "https://blog.swellnetwork.io/rss.xml",
    "https://alluvialfinance.medium.com/feed",
    "https://stakewise.medium.com/feed",
    "https://fraxfinance.medium.com/feed",
]
RSS_PROVIDERS = [
    "https://blog.figment.io/rss.xml",
    "https://www.kiln.fi/feed.xml",
    "https://blog.blockdaemon.com/feed",
    "https://chorus.one/feed.xml",
    "https://p2p.org/blog/rss.xml",
    "https://www.staked.us/feed.xml",
    "https://stakely.io/en/blog/rss",
    "https://stakin.com/blog/rss.xml",
    "https://allnodes.com/blog/rss.xml",
    "https://rockx.com/feed/",
    "https://hashquark.medium.com/feed",
    "https://dsrvlabs.medium.com/feed",
    "https://bwarelabs.medium.com/feed",
    "https://chainflow.io/feed/",
    "https://01node.com/feed/",
    "https://forbole.com/blog/rss.xml",
    "https://stakingfacilities.com/feed.xml",
    "https://stake.capital/feed/",
    "https://stake.fish/feed",
    "https://everstake.one/feed",
]
RSS_EXCHANGES = [
    "https://blog.kraken.com/feed",
    "https://blog.coinbase.com/feed",
    "https://www.binance.com/en/feed/rss",
    "https://www.okx.com/rss/en/blog",
    "https://announcements.bybit.com/en-US/rss",
    "https://blog.crypto.com/feed/",
    "https://www.kucoin.com/blog/rss",
    "https://www.gate.io/blog/rss",
    "https://www.mexc.com/support/rss",
    "https://blog.revolut.com/rss/",
]
RSS_CUSTODY = [
    "https://www.fireblocks.com/blog/feed/",
    "https://blog.bitgo.com/feed",
    "https://www.komainu.com/feed/",
    "https://www.anchorage.com/blog/rss.xml",
    "https://www.taurus.xyz/feed/",
    "https://www.copper.co/insights/rss.xml",
    "https://www.zodia.io/feed/",
    "https://www.hextrust.com/feed",
    "https://www.ledger.com/enterprise/feed",
    "https://www.polysign.io/feed/",
    "https://gk8.io/feed/",
    "https://www.metaco.com/feed/",
    "https://www.standardcustody.com/feed/",
    # Expanded custody / prime
    "https://www.cobo.com/feed/",
    "https://www.qredo.com/feed/",
    "https://www.fidelitydigitalassets.com/resources/rss.xml",
    "https://www.bcbgroup.com/feed/",
    "https://www.gemini.com/blog/rss.xml",
    "https://www.bakkt.com/feed/",
    "https://www.sygnum.com/feed/",
    "https://www.seba.swiss/feed/",
    "https://www.finoa.io/feed/",
    "https://www.custodiabank.com/feed/",
    "https://www.tangany.com/blog/rss.xml",
    "https://www.coincover.com/feed/",
    "https://onrampinvest.com/feed/",
]
RSS_REDDIT = [
    "https://www.reddit.com/r/ethstaker/.rss",
    "https://www.reddit.com/r/ethereum/.rss",
    "https://www.reddit.com/r/solana/.rss",
    "https://www.reddit.com/r/cosmosnetwork/.rss",
    "https://www.reddit.com/r/polkadot/.rss",
    "https://www.reddit.com/r/tezos/.rss",
    "https://www.reddit.com/r/cardano/.rss",
    "https://www.reddit.com/r/avalanche/.rss",
    "https://www.reddit.com/r/aptos/.rss",
    "https://www.reddit.com/r/SuiNetwork/.rss",
]
USE_NITTER = os.environ.get("PULSE_USE_NITTER", "false").lower() in {"1","true","yes"}
NITTER = [
    "https://nitter.net/EigenLayer/rss",
    "https://nitter.net/lidofinance/rss",
    "https://nitter.net/ssv_network/rss",
    "https://nitter.net/ObolNetwork/rss",
    "https://nitter.net/solana/rss",
    "https://nitter.net/SolanaFdn/rss",
    "https://nitter.net/coinbaseinsto/rss",
    "https://nitter.net/SECGov/rss",
    "https://nitter.net/TheFCA/rss",
]

# =========================
# Entities & Signals
# =========================
INCLUDE = [s.lower() for s in [
    # Core themes
    "restaking","staking","validator","validators",
    # Restaking / DVT / AVS / DA
    "eigenlayer","eigenda","ssv network","ssv","obol","dvt","distributed validator technology",
    "avs","actively validated services","symbiotic","karak","altlayer","lagrange","espresso",
    # LST / LRT
    "lido","rocket pool","etherfi","puffer","renzo","kelp dao","swell","liquid collective","alluvial","stakewise",
    "frax ether","frxeth","sfrxeth","steth","reth","eeth","weeth","pufeth","ezeth","sweth",
    # Providers / competitors
    "figment","kiln","blockdaemon","chorus one","chorusone","p2p.org","p2p validator","allnodes",
    "staked.us","stakely","stakin","rockx","hashquark","dsrv","bware labs","chainflow","01node","forbole",
    "staking facilities","stake capital","stakefish","everstake","coinbase cloud","coinbase institutional",
    # Custody / MPC / prime
    "fireblocks","bitgo","komainu","anchorage digital","anchorage","taurus","copper.co","clearloop",
    "ledger enterprise","standard custody","zodia","zodia custody","hex trust","gk8","metaco","polysign",
    "cobo","qredo","fidelity digital assets","bcb group","gemini custody","bakkt","sygnum","seba","finoa",
    "custodia bank","tangany","coincover","onramp",
    # PoS networks (names + tickers)
    "ethereum","eth","solana","sol","aptos","apt","injective","inj","ton","celestia","tia","dymension","dym",
    "osmosis","osmo","near","polygon","matic","pol","avalanche","avax","polkadot","dot","atom","cardano","ada",
    "tezos","xtz","sui","sei","fantom","ftm",
    # Issuers / institutions / VCs / asset managers
    "blackrock","ishares","fidelity","franklin templeton","vaneck","wisdomtree","grayscale","bitwise",
    "21shares","hashdex","3iq","coinshares","ark invest","ark 21shares","galaxy digital",
    "jump crypto","multicoin","a16z","andreessen horowitz","paradigm","polychain","pantera","dragonfly","coinfund",
    "goldman sachs","jpmorgan","citigroup","hsbc","standard chartered",
]]
AND_RULES = [
    ("kraken","staking"),
    ("binance","staking"), ("binance","earn"),
    ("coinbase","cloud"), ("coinbase","institutional"),
    ("chorus","one"), ("rocket","pool"),
    ("copper","clearloop"), ("zodia","custody"),
    ("anchorage","digital"), ("ledger","enterprise"),
    ("liquid","collective"), ("p2p","validator"),
    ("stake","capital"),
]
MARKET_WORDS  = {"etp","etf","etn","ucits","prospectus","filing","approval","authorization","authorisation","license","licence",
                 "creation unit","authorized participant","ap","aum","creation","redemption","net flow","unlock","issuance",
                 "form s-1","form 19b-4","consultation paper","policy statement","treasury","ecosystem fund","allocation","liquidity program","incentive program"}
PRODUCT_WORDS = {"testnet","mainnet","upgrade","hard fork","fork","epoch","release","genesis","apr","inflation","emissions",
                 "unbonding","withdrawal","mev","pbs","validator set","dvt","avs","eigenda","client release","config change",
                 "parameter change","param change","slashing params","min self-bond","validator cap","max validators","firedancer",
                 "light client","finality","checkpoint","genesis file","fix","patch","repo","github"}
GOV_WORDS     = {"governance","proposal","vote","snapshot","temperature check","consultation","final rule","nprm"}
RISK_WORDS    = {"incident","exploit","cve","slashing","penalty","downtime","halt","remediation","recovery","outage","double-sign","equivocation","inactivity leak","liveness","chain split","hotfix","rollback"}
CLIENT_WORDS  = {"client","custody","mpc","hsm","integration","partnership","listing","rfp","mandate","onboarding","isda","msa","sla","soc 2","iso 27001"}
FLOW_WORDS    = {"creation","redemption","inflow","outflow","net flow","flow","creations","redemptions"}
SIGNALS = set().union(MARKET_WORDS, PRODUCT_WORDS, GOV_WORDS, RISK_WORDS, CLIENT_WORDS, FLOW_WORDS, {"staking","restaking","validator","validators"})
NETWORK_HINTS = {"ethereum","eth","solana","sol","aptos","apt","injective","inj","ton","celestia","tia","dymension","dym",
                 "osmosis","osmo","near","polygon","matic","pol","avalanche","avax","polkadot","dot","atom","cardano","ada","tezos","xtz","sui","sei","fantom","ftm"}

# =========================
# Noise filters / domain preference
# =========================
EXCLUDES = [
  re.compile(r"\bsteak(house| houses)?\b", re.I),
  re.compile(r"\bstakeholder(s)?\b", re.I),
  re.compile(r"\bceramic(s)?\b", re.I),
  re.compile(r"\b(video )?game(s)?\b", re.I),
  re.compile(r"\b(football|soccer|rugby|basketball)\b", re.I),
  re.compile(r"\b(price\s*prediction|giveaway|airdrop\s+guide|meme|webinar\s+replay|weekly\s+recap|trading\s+bot)s?\b", re.I),
]
PREFERRED_DOMAINS = [
  "blog.ethereum.org","solana.com","aptosfoundation.org","blog.injective.com","blog.ton.org","blog.celestia.org",
  "near.org","blog.polygon.technology","osmosis.zone","dymension.xyz","jito.network",
  "sec.gov","cftc.gov","fca.org.uk","esma.europa.eu","eba.europa.eu","finma.ch","bafin.de","sfc.hk","asic.gov.au","mas.gov.sg","dfs.ny.gov",
  "fireblocks.com","figment.io","kiln.fi","p2p.org","blockdaemon.com","chorus.one","anchorage.com","komainu.com","taurus.xyz",
  "copper.co","zodia.io","hextrust.com","polysign.io","ledger.com","metaco.com","gk8.io","standardcustody.com",
  "ishares.com","vaneck.com","franklintempleton.com","wisdomtree.com","bitwiseinvestments.com","21shares.com","hashdex.com","3iq.io","coinshares.com",
]

# =========================
# Utils
# =========================
def has_any(words, text):
    return any(re.search(rf"\b{re.escape(w)}\b", text) for w in words)

def canonical_url(u: str) -> str:
    try:
        p = urlparse((u or "").strip(), "https")
        if not p.netloc:
            p = urlparse("https://" + (u or "").lstrip("/"))
        q = parse_qs(p.query)
        q = {k:v for k,v in q.items() if not k.lower().startswith("utm_") and k.lower() not in {"ref","s","feature","fbclid"}}
        path = (p.path or "").rstrip("/")
        return urlunparse((p.scheme, p.netloc.lower(), path, "", urlencode(q, doseq=True), ""))
    except Exception:
        return u

def angle_link(url: str) -> str:
    try:
        p = urlparse((url or "").strip(), "https")
        if not p.netloc:
            p = urlparse("https://" + (url or "").lstrip("/"))
        safe_path  = quote(p.path or "", safe="/:%@&=?#[]+!$,;'()*")
        safe_query = quote(p.query or "", safe="/:%@&=?#[]+!$,;'()*=&")
        clean = urlunparse((p.scheme, p.netloc.lower(), safe_path, "", safe_query, ""))
        return f"<{clean}|link>"
    except Exception:
        return f"<{url}|link>"

def is_recent(when, entry=None, lookback_hours=24):
    try:
        if not when and entry is not None and getattr(entry, "published_parsed", None):
            dt = datetime.fromtimestamp(time.mktime(entry.published_parsed), tz=pytz.utc)
        else:
            dt = dtp.parse(when)
            if not dt.tzinfo:
                dt = pytz.utc.localize(dt)
        return dt, (datetime.now(pytz.utc) - dt) <= timedelta(hours=lookback_hours)
    except Exception:
        return None, False

def tldr(title: str) -> str:
    return re.sub(r"\s+\|\s+.*$", "", (title or "")).strip()

def normalize_tldr_key(title: str) -> str:
    base = tldr(title).lower()
    base = re.sub(r"[\-|—]\s*(blog|medium|announcement|update|news)$", "", base).strip()
    return re.sub(r"[^a-z0-9]+", "", base)

# =========================
# HubSpot CSV ingest -> extra RSS (optional)
# =========================
def normalize_host(u: str) -> str:
    try:
        p = urlparse(u if re.match(r"^https?://", u or "") else f"https://{u}")
        host = (p.netloc or "").lower().replace("www.", "")
        return host
    except Exception:
        return ""

COMMON_FEED_PATHS = ["/feed", "/rss", "/feed.xml", "/blog/rss", "/blog/feed", "/news/rss", "/insights/rss", "/atom.xml"]

def guessed_feeds_from_domain(domain: str):
    feeds = []
    if not domain:
        return feeds
    base = f"https://{domain}"
    for path in COMMON_FEED_PATHS:
        feeds.append(base + path)
    feeds.append(base + "/.rss")
    return feeds

def load_hubspot_sources(csv_path: str):
    extra = []
    try:
        if not os.path.exists(csv_path):
            return extra
        with open(csv_path, "r", encoding="utf-8", newline="") as f:
            rdr = csv.DictReader(f)
            for row in rdr:
                raw = row.get("Website", "") or row.get("website", "") or row.get("Domain", "") or row.get("domain", "")
                raw = (raw or "").strip()
                if not raw:
                    continue
                host = normalize_host(raw)
                if not host or not re.match(r"^[a-z0-9.-]+$", host):
                    continue
                if host.endswith((".local", ".internal")):
                    continue
                extra += guessed_feeds_from_domain(host)
    except Exception:
        pass
    seen = set(); out = []
    for u in extra:
        if u not in seen:
            seen.add(u); out.append(u)
    return out

# =========================
# Slack seen-set & fingerprints
# =========================
HEADER_PREFIXES = [  # EDITABLE: shown at the top of the Slack post
    ":satellite_antenna: News Pulse",
    "📡 News Pulse",
    "*📡 News Pulse",
]
META_EVENT = "news.pulse.v1"
def extract_urls_titles_from_text(text: str):
    urls, titles = set(), set()
    text = (text or "").strip()
    for u in re.findall(r"<(https?://[^>|]+)", text):
        urls.add(canonical_url(u))
    for line in text.splitlines():
        if "TLDR:" in line:
            tl = line.split("TLDR:",1)[1]
            m2 = re.search(r"^(.*?)(?:\.\s*<|$)", tl.strip())
            if m2:
                t = m2.group(1).strip()
                tnorm = normalize_tldr_key(t)
                if tnorm:
                    titles.add(tnorm)
    return urls, titles

def compute_fingerprint(urls_sorted, tnorms_sorted):
    base = "||".join(urls_sorted + tnorms_sorted)
    if not base:
        return "FP::EMPTY"
    return "FP::" + hashlib.sha1(base.encode("utf-8")).hexdigest()

def find_last_pulse_message():
    """Return most recent Pulse Slack message JSON (or None)."""
    cursor = None
    while True:
        params = {"channel": CHAN, "limit": 200}
        if cursor: params["cursor"] = cursor
        hist = slack_get("conversations.history", params)
        for m in hist.get("messages", []):
            meta  = m.get("metadata") or {}
            text  = (m.get("text","") or "")
            if meta.get("event_type") == META_EVENT:
                return m
            if any(text.startswith(pfx) for pfx in HEADER_PREFIXES):
                return m
        cursor = hist.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return None

def last_pulse_seen_and_fp():
    """Seen sets from the immediately previous Pulse only."""
    m = find_last_pulse_message()
    if not m:
        return set(), set(), set()
    text = (m.get("text","") or "")
    meta = m.get("metadata") or {}
    if meta.get("event_type") == META_EVENT:
        payload = meta.get("event_payload") or {}
        urls = {canonical_url(u) for u in payload.get("urls", []) if u}
        tnorms = {t for t in payload.get("tnorms", []) if t}
        fp = payload.get("fp","") or ""
        if not urls or not tnorms:
            up, tp = extract_urls_titles_from_text(text)
            urls |= up; tnorms |= tp
        return urls, tnorms, ({fp} if fp else set())
    urls, tnorms = extract_urls_titles_from_text(text)
    fp = compute_fingerprint(sorted(urls), sorted(tnorms))
    return urls, tnorms, ({fp} if fp else set())

def recent_history_maps(days: int):
    """
    Return
      - urls_seen_global: set of canonical URLs posted in the window
      - tnorm_to_domains: map tnorm -> set(domains) posted in the window
      - tnorm_preferred_seen: set of tnorms that appeared on preferred domains
    """
    urls_seen, tnorm_to_domains = set(), {}
    tnorm_preferred_seen = set()
    oldest = str(time.time() - days * 86400)
    cursor = None
    scanned_msgs = 0
    while True:
        params = {"channel": CHAN, "limit": 200, "oldest": oldest}
        if cursor: params["cursor"] = cursor
        hist = slack_get("conversations.history", params)
        for m in hist.get("messages", []):
            scanned_msgs += 1
            text = (m.get("text","") or "")
            meta  = m.get("metadata") or {}
            urls, tnorms = set(), set()
            if meta.get("event_type") == META_EVENT:
                payload = meta.get("event_payload") or {}
                for u in payload.get("urls", []):
                    if u: urls.add(canonical_url(u))
                for t in payload.get("tnorms", []):
                    if t: tnorms.add(t)
            elif any(text.startswith(pfx) for pfx in HEADER_PREFIXES):
                u2, t2 = extract_urls_titles_from_text(text)
                urls |= u2; tnorms |= t2
            else:
                continue
            urls_seen |= urls
            for u in urls:
                dom = urlparse(u).netloc.lower().replace("www.","")
                for t in tnorms:
                    tnorm_to_domains.setdefault(t, set()).add(dom)
                    if any(dom.endswith(p) for p in PREFERRED_DOMAINS):
                        tnorm_preferred_seen.add(t)
        cursor = hist.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    dbg(f"history_scanned_msgs={scanned_msgs} unique_urls={len(urls_seen)} tnorms={len(tnorm_to_domains)} preferred_tnorms={len(tnorm_preferred_seen)}")
    return urls_seen, tnorm_to_domains, tnorm_preferred_seen

# =========================
# Relevance & classification
# =========================
PRICE_MOVE_PAT = re.compile(
    r"\b(price|prices|rally|rallies|surge|soar|spike|pump|dump|plunge|sell(?:-)?off|slump|drop|"
    r"gain|gains|loss|losses|up\s*\d+%|down\s*\d+%|\+\s*\d+%|-\s*\d+%|percent|percentage|"
    r"market\s*cap|market\s*(move|moves|movement|movements)|bullish|bearish|ATH|all[-\s]*time\s*high)\b",
    re.I
)

def qualifies(title: str, summary: str) -> bool:
    """
    STRICT relevance with a hard ban on price action.
    If it mentions price/rally/surge/% move/etc. anywhere, we DROP it unconditionally.
    """
    t = f"{(title or '').strip()} — {(summary or '').strip()}"
    tlower = t.lower()

    # 1) No ultra-short spammy entries
    if len(tlower.split()) < 6:
        return False

    # 2) Noise terms
    for pat in EXCLUDES:
        if re.search(pat, tlower):
            return False

    # 3) HARD BAN: any price-action phrasing → drop
    if PRICE_MOVE_PAT.search(tlower):
        return False

    # 4) Domain/topic relevance (strict, as before)
    has_entity = has_any(INCLUDE, tlower) or any((a in tlower and b in tlower) for a, b in AND_RULES)
    if has_entity:
        return True

    stakingish = has_any({"staking","restaking","validator","validators"}, tlower)
    has_signal = has_any(SIGNALS, tlower)
    chain_hint = has_any(NETWORK_HINTS, tlower)
    return bool(stakingish or (has_signal and chain_hint))

# =========================
# Category mapping
# =========================
CATEGORY_ORDER = [
    ("Upgrades / Clients / Repos",            ":gear:"),
    ("LST / LRT",                             ":coin:"),
    ("Exchanges / ETP / Issuers",             ":bank:"),
    ("Regulatory / Governance",               ":classical_building:"),
    ("Market / Flows",                        ":chart_with_upwards_trend:"),
    ("Clients / Partnerships",                ":handshake:"),
    ("Validators / Providers (Competitors)",  ":toolbox:"),
    ("Custody / MPC",                         ":closed_lock_with_key:"),
    ("Protocols / Networks",                  ":test_tube:"),
    ("DATCOs",                                ":office:"),
]

PROVIDER_HINTS = {"figment","kiln","blockdaemon","chorus one","chorusone","p2p.org","p2p validator","allnodes",
                  "staked.us","stakely","stakin","rockx","hashquark","dsrv","bware labs","chainflow","01node",
                  "forbole","staking facilities","stake capital","stakefish","everstake"}
ISSUER_EXCHANGE_HINTS = {"binance","kraken","coinbase","okx","bybit","crypto.com","kucoin","gate.io","mexc","revolut",
                         "ishares","vaneck","wisdomtree","franklin templeton","bitwise","hashdex","3iq","21shares","coinshares","blackrock","grayscale"}
LST_HINTS = {"lido","rocket pool","etherfi","puffer","renzo","kelp dao","swell","liquid collective","alluvial","stakewise",
             "frax ether","frxeth","sfrxeth","steth","reth","eeth","weeth","pufeth","ezeth","sweth"}
REGULATOR_HINTS_DOMAINS = {"sec.gov","cftc.gov","fca.org.uk","esma.europa.eu","eba.europa.eu","finma.ch","bafin.de","sfc.hk","asic.gov.au","mas.gov.sg","dfs.ny.gov"}
CUSTODY_NAMES = {"fireblocks","bitgo","komainu","anchorage","anchorage digital","taurus","copper","copper.co","zodia","hex trust","ledger enterprise","polysign","gk8","metaco","standard custody",
                 "cobo","qredo","fidelity digital assets","bcb group","gemini","bakkt","sygnum","seba","finoa","custodia","tangany","coincover","onrampinvest"}

def which_category(it_lower: str, domain: str) -> str:
    t = it_lower
    d = (domain or "").lower()
    if any(d.endswith(h) for h in REGULATOR_HINTS_DOMAINS) or has_any(GOV_WORDS, t):
        return "Regulatory / Governance"
    if has_any(PRODUCT_WORDS, t) or "status.solana.com" in d or "github" in d:
        return "Upgrades / Clients / Repos"
    if has_any(LST_HINTS, t):
        return "LST / LRT"
    if any(x in t for x in ISSUER_EXCHANGE_HINTS) or has_any(MARKET_WORDS, t):
        if has_any(FLOW_WORDS, t):
            return "Market / Flows"
        return "Exchanges / ETP / Issuers"
    if has_any(CLIENT_WORDS, t) or "partnership" in t or "integration" in t:
        return "Clients / Partnerships"
    if any(p in t for p in PROVIDER_HINTS):
        return "Validators / Providers (Competitors)"
    if any(c in t for c in CUSTODY_NAMES) or d.endswith(("zodia.io","taurus.xyz","hextrust.com","komainu.com","anchorage.com","bitgo.com","fireblocks.com","copper.co","standardcustody.com","metaco.com","gk8.io","polysign.io","cobo.com","qredo.com","fidelitydigitalassets.com","bcbgroup.com","gemini.com","bakkt.com","sygnum.com","seba.swiss","finoa.io","custodiabank.com","tangany.com","coincover.com","onrampinvest.com")):
        return "Custody / MPC"
    if "digital asset treasury" in t or "datcos" in t:
        return "DATCOs"
    return "Protocols / Networks"

# =========================
# Fetch & intra-run de-dupe
# =========================
def fetch_items(rss_list, lookback_hours) -> list:
    items = []
    for url in rss_list:
        try:
            d = feedparser.parse(url)
        except Exception as e:
            dbg(f"feed_error url={url} err={e}")
            continue
        got, kept = 0, 0
        for e in d.get("entries", []):
            got += 1
            title = html.unescape(getattr(e, "title", "")).strip()
            summary = html.unescape(getattr(e, "summary", "")).strip()
            when = getattr(e, "published", getattr(e, "updated", "")) or ""
            dt, ok = is_recent(when, e, lookback_hours=lookback_hours)
            if not ok:
                dbg(f"DROP: old title={title[:90]}")
                continue
            link = canonical_url(getattr(e, "link", "") or getattr(e, "id", ""))
            if not qualifies(title, summary):
                dbg(f"DROP: relevance title={title[:90]} url={link}")
                continue
            kept += 1
            items.append({
                "dt": dt,
                "title": title,
                "summary": summary,
                "url": link,
                "lower": f"{title} {summary}".lower(),
                "domain": urlparse(link).netloc.lower().replace("www.",""),
                "tnorm": normalize_tldr_key(title),
            })
        dbg(f"feed_done url={url} entries={got} kept={kept}")
    # intra-run dedupe (exact URL, and (tnorm,domain))
    items.sort(key=lambda x: x["dt"], reverse=True)
    seen_urls = set()
    seen_title_dom = set()
    out = []
    for it in items:
        u = it["url"]
        key = (it["tnorm"], it["domain"])
        if u in seen_urls or key in seen_title_dom:
            continue
        seen_urls.add(u); seen_title_dom.add(key); out.append(it)
    # rank: prefer authoritative domains, then recency
    def score(it):
        pref = any(it["domain"].endswith(d) for d in PREFERRED_DOMAINS)
        return (0 if pref else 1, -it["dt"].timestamp())
    out.sort(key=score)
    return out

# =========================
# Cross-run selection
# =========================
def select_fresh(candidates: list,
                 prev_urls: set, prev_titles: set,
                 urls_seen_global: set,
                 tnorm_to_domains_hist: dict,
                 tnorm_preferred_seen: set) -> list:
    """
    Keep if:
      - URL NOT in global history (exact-URL de-dupe across SEEN_HISTORY_DAYS)
      - tnorm NOT in previous Pulse (no consecutive repeats)
      - if tnorm was seen on a preferred domain in history, suppress echoes from non-preferred domains
    """
    fresh = []
    for it in candidates:
        # global URL de-dupe
        if it["url"] in urls_seen_global:
            dbg(f"DROP: url_seen_global t={it['tnorm'][:40]} dom={it['domain']}")
            continue
        # consecutive title/url de-dupe
        if it["tnorm"] in prev_titles or it["url"] in prev_urls:
            dbg(f"DROP: title_prev_pulse t={it['tnorm'][:40]} dom={it['domain']}")
            continue
        # preferred-domain echo suppression
        if it["tnorm"] in tnorm_preferred_seen:
            is_current_preferred = any(it["domain"].endswith(p) for p in PREFERRED_DOMAINS)
            if not is_current_preferred:
                hist_domains = tnorm_to_domains_hist.get(it["tnorm"], set())
                if any(any(hd.endswith(p) for p in PREFERRED_DOMAINS) for hd in hist_domains):
                    dbg(f"DROP: preferred_echo t={it['tnorm'][:40]} dom={it['domain']}")
                    continue
        fresh.append(it)
    dbg(f"candidates={len(candidates)} fresh={len(fresh)}")
    for it in fresh[:20]:
        cat = which_category(it["lower"], it["domain"])
        dbg(f"KEEP: cat={cat} pref={any(it['domain'].endswith(p) for p in PREFERRED_DOMAINS)} dom={it['domain']} t={it['tnorm'][:40]}")
    return fresh

# =========================
# Format
# =========================
def header(now_local, lookback_hours) -> str:
    span = f"{lookback_hours}h"
    return f":satellite_antenna: News Pulse (last {span} · {now_local.strftime('%a %d %b %Y')})"

def build_text_grouped(fresh: list, now_local, lookback_hours) -> str:
    if not fresh:
        return header(now_local, lookback_hours) + "\n" + \
               "• No new high-signal items since last digest.\n" + \
               f"Posted at {now_local.strftime('%H:%M %Z')}"

    buckets = {name: [] for name, _ in CATEGORY_ORDER}
    for it in fresh:
        cat = which_category(it["lower"], it["domain"])
        bullet = f"• TLDR: {tldr(it['title'])}. {angle_link(it['url'])}"
        buckets[cat].append((bullet, it))
    for cat in buckets:
        buckets[cat].sort(key=lambda pair: (
            0 if any(pair[1]["domain"].endswith(d) for d in PREFERRED_DOMAINS) else 1,
            -pair[1]["dt"].timestamp()
        ))
    lines = [header(now_local, lookback_hours), ""]
    for cat, emoji in CATEGORY_ORDER:
        if not buckets[cat]:
            continue
        lines.append(f"{emoji} *{cat}*")
        for bullet, _ in buckets[cat]:
            lines.append(bullet)
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    lines.append(f"Posted at {now_local.strftime('%H:%M %Z')}")
    return "\n".join(lines)

# =========================
# One run
# =========================
def run_once():
    now_local = now_tz()
    lookback_hours = compute_lookback_hours(now_local)

    base_rss = (
        RSS_MEDIA + RSS_PROTOCOLS + RSS_CORE_CLIENTS + RSS_RESTAKING_DVT +
        RSS_LST_LRT + RSS_PROVIDERS + RSS_EXCHANGES + RSS_CUSTODY + RSS_REDDIT +
        (NITTER if USE_NITTER else [])
    )
    hubspot_csv = os.environ.get("PULSE_HUBSPOT_CSV", "").strip()
    hubspot_extra = load_hubspot_sources(hubspot_csv) if hubspot_csv else []
    RSS = list(dict.fromkeys(base_rss + hubspot_extra))

    # Fetch
    candidates = fetch_items(RSS, lookback_hours=lookback_hours)

    # Seen from last Pulse (for consecutive de-dupe)
    prev_urls, prev_titles, last_fps = last_pulse_seen_and_fp()

    # Global history (URLs + authoritative-title tracking)
    urls_seen_global, tnorm_to_domains_hist, tnorm_preferred_seen = recent_history_maps(SEEN_HISTORY_DAYS)

    # Fresh
    fresh = select_fresh(
        candidates,
        prev_urls=prev_urls, prev_titles=prev_titles,
        urls_seen_global=urls_seen_global,
        tnorm_to_domains_hist=tnorm_to_domains_hist,
        tnorm_preferred_seen=tnorm_preferred_seen
    )

    # Fingerprint for this would-be post (compare only to last Pulse)
    urls_sorted  = sorted({it["url"] for it in fresh})
    tnorms_sorted = sorted({it["tnorm"] for it in fresh})
    fp = compute_fingerprint(urls_sorted, tnorms_sorted)
    if fp and fp in last_fps:
        dbg("SKIP: duplicate_fingerprint matches last pulse")
        print("ℹ️ Duplicate fingerprint matches the last Pulse; skipping post.")
        return

    # Build text
    text = build_text_grouped(fresh, now_local=now_local, lookback_hours=lookback_hours)

    # Attach metadata
    metadata = {
        "event_type": META_EVENT,
        "event_payload": {
            "fp": fp,
            "urls": urls_sorted,
            "tnorms": tnorms_sorted,
            "span_h": lookback_hours,
            "ts_local": now_local.strftime("%Y-%m-%d %H:%M"),
            "tz": TIMEZONE,
        },
    }

    # Post
    try:
        slack_post("chat.postMessage", {
            "channel": CHAN,
            "text": text,
            "unfurl_links": False,
            "unfurl_media": False,
            "metadata": metadata,
        })
        print("✅ Posted with metadata.")
    except Exception as e:
        print(f"⚠️ Metadata post failed ({e}); retrying without metadata…")
        slack_post("chat.postMessage", {
            "channel": CHAN,
            "text": text,
            "unfurl_links": False,
            "unfurl_media": False,
        })
        print("✅ Posted without metadata.")

# =========================
# Main
# =========================
def main():
    if AUTORUN:
        interval_s = max(300, int(float(os.environ.get("PULSE_INTERVAL_HOURS","4")) * 3600))
        while True:
            try:
                run_once()
            except Exception as e:
                try:
                    slack_post("chat.postMessage", {"channel": CHAN, "text": f":warning: Pulse run error: `{e}`"})
                except Exception:
                    print(f"Slack log failed: {e}")
            time.sleep(interval_s)
    else:
        try:
            run_once()
        except Exception as e:
            # Make failures obvious in CI logs
            raise

if __name__ == "__main__":
    main()
