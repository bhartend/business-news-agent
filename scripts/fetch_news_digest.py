import datetime
import json
import os
import re
import smtplib
import time
import urllib.error
import urllib.request
from collections import Counter
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
from bs4 import BeautifulSoup
from google import genai
from googleapiclient.discovery import build
from youtube_transcript_api import YouTubeTranscriptApi

# Target Indian business news YouTube channel handles (Level 1)
CHANNEL_HANDLES = [
    "@ZeeBusiness",
    "@CNBCAwaaz",
    "@CNBC-TV18",
    "@ETNow",
    "@ETNowSwadesh",  # UCD3CdwT8lTCe5ZGHbUBxmWA
    "@NDTVProfitIndia",
    "@BizTak",
]

# Target Indian market news RSS feeds (Level 2)
# Verified HTTP 200 & active (Dec 2026) with browser User-Agent headers.
# Skipped dead/stale/blocked feeds:
# - Moneycontrol XMLs (stale Apr 2024; brokeragerecommendations.xml returns HTTP 503)
# - Financial Express / ZeeBiz (HTTP 403)
# - NDTV Profit (HTTP 403 Akamai; legacy bloombergquint S3 feed stale Jan 2026)
# - Business Standard Quarterly Results (stale Apr 2022)
RSS_FEEDS = {
    "ET Markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "ET Stocks": "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms",
    "ET Results": "https://economictimes.indiatimes.com/markets/stocks/earnings/rssfeeds/2146843.cms",
    "ET IPO": "https://economictimes.indiatimes.com/markets/ipos/fpos/rssfeeds/14655708.cms",
    "LiveMint Markets": "https://www.livemint.com/rss/markets",
    "LiveMint Companies": "https://www.livemint.com/rss/companies",
    "BS Markets": "https://www.business-standard.com/rss/markets-106.rss",
    "BS Companies": "https://www.business-standard.com/rss/companies-101.rss",
    "CNBC-TV18 Market": "https://www.cnbctv18.com/commonfeeds/v1/cne/rss/market.xml",
    "CNBC-TV18 Business": "https://www.cnbctv18.com/commonfeeds/v1/cne/rss/business.xml",
    "Hindu BL Markets": "https://www.thehindubusinessline.com/markets/feeder/default.rss",
    "Hindu BL Companies": "https://www.thehindubusinessline.com/companies/feeder/default.rss",
}

RSS_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
RSS_REQUEST_HEADERS = {
    "User-Agent": RSS_USER_AGENT,
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
RSS_TIMEOUT_SEC = 15

TRANSCRIPT_CHUNK_CHARS = 12000
TRANSCRIPT_CHUNK_OVERLAP = 400
VIDEO_BATCH_SIZE = 8
GEMINI_CALL_PAUSE_SEC = 5
GEMINI_MAX_BACKOFF_SEC = 60.0
MAX_RSS_ITEMS_PER_FEED = 100
MAX_SAMPLE_DATES = 3

ASSET_CLASSES = (
    "Indian Equity",
    "Indian IPO",
    "Index",
    "Global Equity",
    "Sector/ETF",
    "Unlisted/Group",
)
ASSET_CLASS_LOOKUP = {label.lower(): label for label in ASSET_CLASSES}

# Confirmed canonical ticker/company mappings (lowercased keys -> canonical display label).
# Intentionally excludes unverified IPO names (e.g., Ujin Pharma, Appl Containers).
ALIAS_MAP: dict[str, str] = {
    "bel": "BEL",
    "bharat electronics": "BEL",
    "bharat electronics ltd": "BEL",
    "bharat electronics limited": "BEL",
    "bel (bharat electronics)": "BEL",
    "bharat electronics (bel)": "BEL",
    "bharat electronics limited (bel)": "BEL",
    "sbi": "SBI",
    "sbin": "SBI",
    "state bank of india": "SBI",
    "state bank of india (sbi)": "SBI",
    "yes bank": "Yes Bank",
    "yesbank": "Yes Bank",
    "adanipower": "Adani Power",
    "adani power": "Adani Power",
    "adani power ltd": "Adani Power",
    "sundaram clayton": "Sundaram-Clayton",
    "sundaram-clayton": "Sundaram-Clayton",
    "bondata engineering": "Bondada Engineering",
    "bondada engineering": "Bondada Engineering",
    "svatanra microfin": "Svatantra Microfin",
    "svatanra": "Svatantra Microfin",
    "svatantra": "Svatantra Microfin",
    "svatantra microfin": "Svatantra Microfin",
    "iif finance": "IIFL Finance",
    "iifl finance": "IIFL Finance",
}

# Pre-LLM speech-to-text / ticker-spelling normalization (longest phrase first).
STT_ALIAS_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bbondata\s+engineering\b", re.I), "Bondada Engineering"),
    (re.compile(r"\bsvatanra\s+microfin\b", re.I), "Svatantra Microfin"),
    (re.compile(r"\bsvatanra\b(?!\s+microfin)", re.I), "Svatantra Microfin"),
    (re.compile(r"\biif\s+finance\b", re.I), "IIFL Finance"),
    (re.compile(r"\bsundaram\s+clayton\b", re.I), "Sundaram-Clayton"),
    (re.compile(r"\badanipower\b", re.I), "Adani Power"),
    (re.compile(r"\byesbank\b", re.I), "Yes Bank"),
    (re.compile(r"\bSBIN\b"), "SBI"),
]

# Conservative fallback sets used only when the LLM omits or garbles asset_class.
KNOWN_INDEX_NAMES = {
    "nifty",
    "nifty 50",
    "nifty bank",
    "bank nifty",
    "sensex",
    "gift nifty",
    "india vix",
    "nifty it",
    "nifty midcap",
    "nifty smallcap",
    "dow jones",
    "nasdaq",
    "s&p 500",
    "hang seng",
    "nikkei",
    "ftse",
    "dax",
    "kospi",
}
KNOWN_GLOBAL_NAMES = {
    "apple",
    "nvidia",
    "intel",
    "amd",
    "meta",
    "spacex",
    "asml",
    "broadcom",
    "ibm",
    "samsung",
    "nissan",
    "xerox",
    "kodak",
    "decathlon",
    "ikea",
    "h&m",
    "flydubai",
    "carlsberg",
    "mp materials",
    "microsoft",
    "alphabet",
    "google",
    "amazon",
    "tesla",
    "tsmc",
    "toyota",
    "qualcomm",
    "oracle",
}
KNOWN_SECTOR_NAMES = {
    "psu banks",
    "psu bank",
    "it sector",
    "pharma sector",
    "auto sector",
}

# Light pre-filter to skip obvious non-market general news before fetching YouTube transcripts.
# Only skips when NON_MARKET_TITLE_RE matches AND MARKET_KEEP_TITLE_RE does not.
NON_MARKET_TITLE_RE = re.compile(
    r"(?:"
    r"\b(?:weather|snowfall|fog|rain(?:fall)?|imd alert|heatwave|earthquake|cyclone|pollution|aqi|"
    r"election|elections|assembly poll|vidhan sabha|election commission|nda meeting|congress|bjp|aap|tmc|dmk|samajwadi|"
    r"firing|murder|rape|robbery|theft|arrested|police|crime|encounter|traffic|blast|accident|"
    r"t20i?|ipl|odi|test match|cricket|stadium|football|olympics|world cup|"
    r"bollywood|trailer|movie|box office|web series|celebrity|bigg boss|entertainment|"
    r"temple|school|annual function|festival|"
    r"pakistan|afghanistan|bangladesh|roast|empty chair|obama|clint eastwood|"
    r"rahul gandhi|amit shah|akhilesh|kejriwal|cm kamal yojana)\b"
    r"|मौसम|बर्फबारी|बर्फ|कोहरे|कोहरा|बारिश|धुंध|प्रदूषण|"
    r"चुनाव|गठबंधन|रैली|जन संवाद|सपा|कांग्रेस|बीजेपी|"
    r"फायरिंग|हत्या|पुलिस|ट्रैफिक|हादसा|अपराध|चोरी|लूट|"
    r"क्रिकेट|मैच|बॉलीवुड|सिनेमा|समारोह|मंदिर|दर्शन|स्कूल|"
    r"पाकिस्तान|अफगानिस्तान|बांग्लादेश|हसीना|ढाका"
    r")",
    re.I,
)

MARKET_KEEP_TITLE_RE = re.compile(
    r"(?:"
    r"\b(?:stock|stocks|share|shares|market|markets|nifty|sensex|bank nifty|bse|nse|ipo|listing|"
    r"earnings|q[1-4]|results|profit|revenue|margin|capex|order|dividend|buyback|split|bonus|"
    r"target|stop[- ]?loss|buy|sell|hold|bull|bear|rally|crash|fall|fii|dii|f&o|btst|stbt|"
    r"gdp|inflation|cpi|wpi|rbi|fed|rate cut|tariff|budget|tax|gst|ltcg|sebi|fdi|rupee|usd|"
    r"crude|oil|gold|silver|copper|bond|yield|bank|banking|it sector|it stocks|pharma|auto|metal|power|defence|"
    r"telecom|aviation|airline|steel|cement|realty|fmcg|infra|energy|solar|ev|ai|chip|semiconductor|"
    r"brokerage|broker|dealer|dealing room|watchlist|buzzing|radar|outlook|picks|gems|chart|"
    r"multibagger|valuation|portfolio|mutual fund|etf|amc|finance|financial|loan|credit|debt|merger|"
    r"acquisition|export|import|fta|trade|manufacturing|startup|sector|economy|economic|reform|bill|"
    r"business|company|corporate|ceo|cfo|md|management|interview|founder|promoter|invest|investor|"
    r"coal|mining|mine|railway|defense|cyber|fraud|scam|ed|cbi|wealth|money)\b"
    r"|शेयर|बाजार|निफ्टी|सेंसेक्स|बैंक निफ्टी|आईपीओ|कमाई|नतीजे|मुनाफा|निवेश|कारोबार|अर्थव्यवस्था|"
    r"बजट|टैक्स|आरबीआई|रुपया|सोना|चांदी|कच्चा तेल|प्रॉपर्टी|डिफेंस|बैंक|कंपनी|बिजनेस|इकोनॉमी"
    r")",
    re.I,
)

IST = ZoneInfo("Asia/Kolkata")


def resolve_target_date(
    now_ist: datetime.datetime | None = None,
    env_date: str | None = None,
) -> datetime.date:
    """Resolve digest target date (IST), honoring TARGET_DATE override or rolling back early-morning runs."""
    raw = (os.getenv("TARGET_DATE", "") if env_date is None else env_date).strip()
    if raw:
        return datetime.date.fromisoformat(raw)

    now_ist = now_ist or datetime.datetime.now(IST)
    target = now_ist.date()
    if 0 <= now_ist.hour < 9:
        target -= datetime.timedelta(days=1)
        while target.weekday() >= 5:
            target -= datetime.timedelta(days=1)
    return target


TODAY_IST = resolve_target_date()


def normalize_keys(item: dict) -> dict:
    """Lowercase all keys in a dict so LLM casing drift (e.g. Noise_vs_signal) doesn't drop fields."""
    if not isinstance(item, dict):
        return {}
    return {str(k).strip().lower(): v for k, v in item.items()}


def normalize_url(url: str) -> str:
    """Normalize a URL for deduplication while preserving meaningful query params (e.g. YouTube ?v=)."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ]
    return urlunsplit((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        parsed.path.rstrip("/") or "/",
        urlencode(filtered_query),
        "",
    ))


def get_uploads_playlist_id(youtube, handle: str) -> str | None:
    resp = youtube.channels().list(part="contentDetails", forHandle=handle).execute()
    items = resp.get("items", [])
    if not items:
        return None
    return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]


def should_skip_transcript(title: str) -> bool:
    """Return True for obvious non-market general news clips (politics/crime/weather/sports)."""
    if not title:
        return False
    return bool(NON_MARKET_TITLE_RE.search(title) and not MARKET_KEEP_TITLE_RE.search(title))


def normalize_transcript_aliases(text: str) -> str:
    """Apply pre-LLM Hindi/Hinglish STT and ticker-spelling normalizations."""
    if not text:
        return ""
    out = text
    for pattern, replacement in STT_ALIAS_REPLACEMENTS:
        out = pattern.sub(replacement, out)
    return out


def canonicalize_ticker(name: object) -> str:
    """Map confirmed spelling/ticker variants to a single canonical display label."""
    cleaned = " ".join(str(name or "").split()).strip()
    if not cleaned:
        return ""
    return ALIAS_MAP.get(cleaned.lower(), cleaned)


def normalize_speaker(value: object) -> str:
    """Normalize anchor/panelist attribution, defaulting to 'N/A' when absent."""
    cleaned = " ".join(str(value or "").split()).strip()
    if not cleaned or cleaned.lower() in {"n/a", "na", "none", "null", "unknown", "unattributed"}:
        return "N/A"
    return cleaned


def normalize_asset_class(value: object, ticker_name: str = "") -> str:
    """Validate LLM asset_class against ASSET_CLASSES with conservative fallbacks."""
    cleaned = " ".join(str(value or "").split()).strip()
    if cleaned.lower() in ASSET_CLASS_LOOKUP:
        return ASSET_CLASS_LOOKUP[cleaned.lower()]

    tl = " ".join(str(ticker_name or "").split()).strip().lower()
    if tl in KNOWN_INDEX_NAMES:
        return "Index"
    if tl in KNOWN_GLOBAL_NAMES:
        return "Global Equity"
    if tl in KNOWN_SECTOR_NAMES or tl.endswith(" etf"):
        return "Sector/ETF"
    if re.search(r"\bipo\b", tl):
        return "Indian IPO"
    return "Indian Equity"


def _sanitize_error_text(raw: object, api_key: str = "", max_len: int = 240) -> str:
    """Collapse whitespace, redact API keys/tokens, and truncate error text for logs."""
    snippet = re.sub(r"\s+", " ", str(raw or "")).strip()
    if api_key:
        snippet = snippet.replace(api_key, "***")
    snippet = re.sub(r"(key=)[^&\s\"']+", r"\1***", snippet, flags=re.I)
    snippet = re.sub(r"AIza[A-Za-z0-9_-]{16,}", "***", snippet)
    if len(snippet) > max_len:
        snippet = snippet[: max_len - 3].rstrip() + "..."
    return snippet


def _parse_retry_delay_seconds(raw_error: str, max_delay: float = GEMINI_MAX_BACKOFF_SEC) -> float | None:
    """Parse Gemini 429 retryDelay seconds from RPC error text, capped at max_delay."""
    if not raw_error:
        return None
    for pat in (
        r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s",
        r"Please retry in\s+(\d+(?:\.\d+)?)s",
    ):
        match = re.search(pat, raw_error, re.I)
        if match:
            try:
                delay = float(match.group(1))
                if delay >= 0:
                    return min(max_delay, delay + 1.0)
            except ValueError:
                continue
    return None


YT_TRANSCRIPT_BREAKER_ERRORS = frozenset({"RequestBlocked", "IpBlocked"})
DEFAULT_YT_TRANSCRIPT_BREAKER_THRESHOLD = 3


def resolve_yt_breaker_threshold(env_val: str | None = None) -> int:
    """Parse YT_TRANSCRIPT_BREAKER_THRESHOLD (>= 1), falling back to default 3."""
    raw = (
        os.getenv("YT_TRANSCRIPT_BREAKER_THRESHOLD", "") if env_val is None else env_val
    ).strip()
    if not raw:
        return DEFAULT_YT_TRANSCRIPT_BREAKER_THRESHOLD
    try:
        parsed = int(raw)
        return parsed if parsed >= 1 else DEFAULT_YT_TRANSCRIPT_BREAKER_THRESHOLD
    except ValueError:
        return DEFAULT_YT_TRANSCRIPT_BREAKER_THRESHOLD


class TranscriptCircuitBreaker:
    """Open after consecutive RequestBlocked/IpBlocked errors to skip remaining fetches."""

    def __init__(self, threshold: int | None = None) -> None:
        if threshold is None:
            threshold = resolve_yt_breaker_threshold()
        self.threshold = max(1, int(threshold))
        self.consecutive_blocks = 0
        self.is_open = False
        self._warned = False

    def record_result(self, status: str, error_name: str = "") -> None:
        if status == "error" and error_name in YT_TRANSCRIPT_BREAKER_ERRORS:
            self.consecutive_blocks += 1
            if not self.is_open and self.consecutive_blocks >= self.threshold:
                self.is_open = True
                if not self._warned:
                    self._warned = True
                    print(
                        "YouTube transcript circuit-breaker OPEN (RequestBlocked): "
                        "skipping remaining transcript fetches for this run."
                    )
        else:
            self.consecutive_blocks = 0


def new_transcript_stats() -> dict:
    return {
        "ok": 0,
        "empty": 0,
        "skipped_non_market": 0,
        "skipped_circuit_open": 0,
        "error": 0,
        "errors": Counter(),
    }


def format_transcript_stats(stats: dict) -> str:
    base = (
        f"ok={stats['ok']}, empty={stats['empty']}, "
        f"skipped_non_market={stats['skipped_non_market']}, "
        f"skipped_circuit_open={stats.get('skipped_circuit_open', 0)}, "
        f"error={stats['error']}"
    )
    errors: Counter = stats.get("errors") or Counter()
    if errors:
        top = ", ".join(f"{name}={count}" for name, count in errors.most_common(5))
        return f"{base} (errors: {top})"
    return base


def fetch_video_transcript_with_status(video_id: str) -> tuple[str, str, str]:
    """Fetch Hindi/English manual or auto transcript and return (text, status, error_name)."""
    try:
        transcript_list = YouTubeTranscriptApi().list(video_id)
        try:
            transcript = transcript_list.find_transcript(["en", "hi", "en-IN"])
        except Exception:
            transcript = next(iter(transcript_list))
        fetched = transcript.fetch()
        full_text = " ".join(chunk.text for chunk in fetched if getattr(chunk, "text", ""))
        cleaned = " ".join(full_text.split())
        return (cleaned, "ok", "") if cleaned else ("", "empty", "")
    except (AttributeError, TypeError) as api_exc:
        # Fallback strictly for legacy youtube-transcript-api < 1.0 where .list() does not exist
        if not hasattr(YouTubeTranscriptApi, "get_transcript"):
            return "", "error", type(api_exc).__name__
        try:
            raw = YouTubeTranscriptApi.get_transcript(video_id, languages=["en", "hi", "en-IN"])
            full_text = " ".join(item.get("text", "") for item in raw)
            cleaned = " ".join(full_text.split())
            return (cleaned, "ok", "") if cleaned else ("", "empty", "")
        except Exception as exc:
            return "", "error", type(exc).__name__
    except Exception as exc:
        return "", "error", type(exc).__name__


def get_video_transcript(video_id: str) -> str:
    """Fetch full Hindi/English manual or auto-generated transcript; fallback gracefully."""
    text, _, _ = fetch_video_transcript_with_status(video_id)
    return text


def get_todays_videos(
    youtube,
    handle: str,
    seen_urls: set[str] | None = None,
    transcript_stats: dict | None = None,
    circuit_breaker: TranscriptCircuitBreaker | None = None,
) -> list[dict]:
    playlist_id = get_uploads_playlist_id(youtube, handle)
    if not playlist_id:
        print(f"Skipping {handle}: channel not found.")
        return []

    if seen_urls is None:
        seen_urls = set()

    videos = []
    page_token: str | None = None
    reached_older_date = False

    while not reached_older_date:
        req_kwargs = {
            "part": "snippet",
            "playlistId": playlist_id,
            "maxResults": 50,
        }
        if page_token:
            req_kwargs["pageToken"] = page_token
        resp = youtube.playlistItems().list(**req_kwargs).execute()

        items = resp.get("items", [])
        if not items:
            break

        for item in items:
            snippet = item["snippet"]
            published_utc = datetime.datetime.fromisoformat(
                snippet["publishedAt"].replace("Z", "+00:00")
            )
            published_ist = published_utc.astimezone(IST)
            pub_date_ist = published_ist.date()

            if pub_date_ist < TODAY_IST:
                reached_older_date = True
                break
            if pub_date_ist > TODAY_IST:
                continue

            video_id = snippet["resourceId"]["videoId"]
            video_url = f"https://www.youtube.com/watch?v={video_id}"
            norm_url = normalize_url(video_url)
            if norm_url and norm_url in seen_urls:
                continue
            if norm_url:
                seen_urls.add(norm_url)

            title = snippet.get("title", "").strip()
            description = snippet.get("description", "").strip()

            if should_skip_transcript(title):
                transcript_text = ""
                if transcript_stats is not None:
                    transcript_stats["skipped_non_market"] += 1
            elif circuit_breaker is not None and circuit_breaker.is_open:
                transcript_text = ""
                if transcript_stats is not None:
                    transcript_stats["skipped_circuit_open"] += 1
            else:
                transcript_text, tx_status, tx_error = fetch_video_transcript_with_status(video_id)
                if circuit_breaker is not None:
                    circuit_breaker.record_result(tx_status, tx_error)
                if transcript_stats is not None:
                    transcript_stats[tx_status] += 1
                    if tx_error:
                        transcript_stats["errors"][tx_error] += 1

            videos.append({
                "channel": handle,
                "title": title,
                "description": description[:1000],
                "transcript": transcript_text,
                "url": video_url,
                "published_ist": published_ist.strftime("%I:%M %p IST"),
            })

        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return videos


def parse_rss_entry_date(entry) -> datetime.datetime | None:
    """Parse an RSS/Atom entry publish date as IST datetime, falling back to feedparser structs."""
    pub_raw = entry.get("published") or entry.get("updated") or ""
    if pub_raw:
        try:
            pub_dt = parsedate_to_datetime(pub_raw)
            if pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=datetime.timezone.utc)
            return pub_dt.astimezone(IST)
        except Exception:
            pass

    for field in ("published_parsed", "updated_parsed"):
        parsed_struct = entry.get(field)
        if parsed_struct:
            try:
                return datetime.datetime(*parsed_struct[:6], tzinfo=datetime.timezone.utc).astimezone(IST)
            except Exception:
                pass
    return None


def fetch_rss_feed(feed_url: str, timeout: int = RSS_TIMEOUT_SEC):
    """Fetch an RSS/Atom feed with browser User-Agent headers and parse via feedparser."""
    req = urllib.request.Request(feed_url, headers=RSS_REQUEST_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, "status", None)
        raw = resp.read()
    return feedparser.parse(raw), status


def fetch_todays_rss_articles() -> list[dict]:
    """Pull same-day headlines and clean text snippets from Indian financial RSS feeds."""
    articles = []
    seen_urls: set[str] = set()
    for source_name, feed_url in RSS_FEEDS.items():
        kept = 0
        skipped_date = 0
        skipped_dup = 0
        sample_skipped_dates: list[str] = []
        try:
            try:
                parsed, status = fetch_rss_feed(feed_url)
            except urllib.error.HTTPError as http_exc:
                print(
                    f"  Warning: RSS [{source_name}] returned HTTP {http_exc.code} "
                    f"({http_exc.reason}, url={feed_url})"
                )
                continue
            if status is not None and status >= 400:
                print(f"  Warning: RSS [{source_name}] returned HTTP {status} (url={feed_url})")
                continue
            if not parsed.entries:
                bozo_exc = getattr(parsed, "bozo_exception", None)
                print(
                    f"  Warning: RSS [{source_name}] returned 0 entries "
                    f"(status={status}, bozo={bozo_exc}, url={feed_url})"
                )

            for entry in parsed.entries:
                pub_raw = entry.get("published") or entry.get("updated") or ""
                pub_dt_ist = parse_rss_entry_date(entry)
                if pub_dt_ist is None:
                    if pub_raw:
                        print(f"Skipping RSS item from {source_name}: unparseable date {pub_raw!r}")
                        if len(sample_skipped_dates) < MAX_SAMPLE_DATES:
                            sample_skipped_dates.append(f"raw={pub_raw!r} (unparseable)")
                    skipped_date += 1
                    continue
                if pub_dt_ist.date() != TODAY_IST:
                    if len(sample_skipped_dates) < MAX_SAMPLE_DATES:
                        sample_skipped_dates.append(
                            f"raw={pub_raw!r} -> {pub_dt_ist.strftime('%Y-%m-%d %H:%M IST')}"
                        )
                    skipped_date += 1
                    continue

                title = entry.get("title", "").strip()
                if not title:
                    continue

                link = entry.get("link", "").strip()
                norm_url = normalize_url(link)
                if norm_url and norm_url in seen_urls:
                    skipped_dup += 1
                    continue
                if norm_url:
                    seen_urls.add(norm_url)

                raw_summary = entry.get("summary", "") or entry.get("description", "")
                clean_summary = BeautifulSoup(raw_summary, "html.parser").get_text(" ", strip=True)

                articles.append({
                    "source": source_name,
                    "title": title,
                    "summary": clean_summary[:500],
                    "url": link,
                    "published_ist": pub_dt_ist.strftime("%I:%M %p IST"),
                })
                kept += 1
                if kept >= MAX_RSS_ITEMS_PER_FEED:
                    break
            print(
                f"  RSS [{source_name}]: kept={kept}, skipped_date={skipped_date}, "
                f"skipped_dup={skipped_dup} (entries={len(parsed.entries)})"
            )
            if kept == 0 and sample_skipped_dates:
                print(f"  RSS [{source_name}] sample skipped dates: {sample_skipped_dates}")
        except Exception as exc:
            print(f"Warning: failed to fetch RSS feed {source_name}: {exc}")
    return articles


def generate_json_with_retry(
    client: genai.Client,
    prompt: str,
    attempts: int = 3,
    api_key: str = "",
    sleep_fn=time.sleep,
) -> dict:
    key = api_key or os.getenv("GEMINI_API_KEY", "")
    for attempt in range(1, attempts + 1):
        try:
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
            )
            raw_text = response.text.strip()
            if raw_text.startswith("```"):
                raw_text = raw_text.strip("`").removeprefix("json").strip()
            return json.loads(raw_text)
        except Exception as exc:
            raw_exc = str(exc)
            sanitized = _sanitize_error_text(raw_exc, api_key=key)
            if attempt == attempts:
                print(f"Gemini call failed after {attempts} attempts: {sanitized}")
                return {}
            parsed_delay = _parse_retry_delay_seconds(raw_exc) if "429" in raw_exc or "resource_exhausted" in raw_exc.lower() else None
            wait_sec = parsed_delay if parsed_delay is not None else float(5 * attempt)
            print(
                f"Gemini call failed (attempt {attempt}/{attempts}): {sanitized}. "
                f"Retrying in {wait_sec:.1f}s..."
            )
            sleep_fn(wait_sec)
    return {}


def chunk_text(
    text: str,
    chunk_size: int = TRANSCRIPT_CHUNK_CHARS,
    overlap: int = TRANSCRIPT_CHUNK_OVERLAP,
) -> list[str]:
    """Split long transcript text into overlapping chunks without truncating content."""
    if not text:
        return [""]
    if len(text) <= chunk_size:
        return [text]
    step = max(chunk_size - overlap, 1)
    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start += step
    return chunks


def build_video_batches(
    videos: list[dict],
    batch_size: int = VIDEO_BATCH_SIZE,
    chunk_size: int = TRANSCRIPT_CHUNK_CHARS,
    overlap: int = TRANSCRIPT_CHUNK_OVERLAP,
) -> list[list[dict]]:
    """Expand long video transcripts into overlapping chunks and group into fixed-size batches."""
    expanded: list[dict] = []
    for v in videos:
        chunks = chunk_text(v.get("transcript", ""), chunk_size=chunk_size, overlap=overlap)
        if len(chunks) == 1:
            expanded.append(v)
        else:
            total = len(chunks)
            for idx, chunk in enumerate(chunks, start=1):
                item = dict(v)
                item["transcript"] = chunk
                item["chunk_label"] = f"part {idx}/{total}"
                expanded.append(item)
    return [expanded[i:i + batch_size] for i in range(0, len(expanded), batch_size)]


def extract_from_channel(client: genai.Client, handle: str, videos: list[dict]) -> dict:
    yt_block = "\n\n---\n\n".join(
        f"Title: {normalize_transcript_aliases(v['title'])} ({v['published_ist']}"
        f"{', ' + v['chunk_label'] if v.get('chunk_label') else ''})\n"
        f"Description:\n{normalize_transcript_aliases(v['description'])}\n"
        f"Transcript:\n{normalize_transcript_aliases(v['transcript']) or '[No transcript available]'}"
        for v in videos
    )

    prompt = f"""
You are a disciplined Indian equity research assistant. Extract EVERY stock, company, IPO, index, or sector ETF mentioned by {handle} on {TODAY_IST.isoformat()} (handle Hindi/Hinglish/English seamlessly).

RULES:
1. Extract EVERY single stock, company, IPO, or index mentioned by any panelist, guest, or anchor—even brief mentions. Do NOT skip any.
2. Deduplicate only exact duplicate tickers within this channel.
3. Classify `noise_vs_signal` strictly as:
   - "High Signal (fundamental catalyst)" for earnings, buybacks, capex, order wins, M&A, policy/regulatory changes, brokerage target revisions, IPO listings, or management shifts.
   - "Low Signal (intraday / anchor mention)" for chart/technical calls, intraday targets, stop-loss chatter, routine price moves, or brief passing anchor mentions.
4. Populate `anchor_or_panelist` with the named anchor, guest, analyst, management executive, or brokerage if explicitly mentioned in the title/description/transcript, else "N/A".
5. Classify `asset_class` strictly as one of:
   - "Indian Equity" (NSE/BSE listed Indian stocks)
   - "Indian IPO" (upcoming or newly listing Indian IPOs)
   - "Index" (Nifty, Nifty 50, Bank Nifty, Sensex, Dow Jones, Nasdaq, S&P 500, etc.)
   - "Global Equity" (foreign/non-Indian listed companies like Apple, Nvidia, ASML, Xerox, Kodak, etc.)
   - "Sector/ETF" (sector buckets or ETFs like PSU Banks, Gold ETF, etc.)
   - "Unlisted/Group" (private/unlisted companies, mutual funds/AMCs, or conglomerates without a specific listed ticker mentioned)

=== {handle} VIDEOS & TRANSCRIPTS ===
{yt_block}

Return STRICT, valid JSON matching this schema (no markdown fences):
{{
  "macro_and_corporate_catalysts": [
    {{
      "headline": "Short factual event/trigger",
      "impact": "Bullish / Bearish / Neutral",
      "details": "Concrete numbers, policy updates, or earnings facts"
    }}
  ],
  "panelist_stock_mentions": [
    {{
      "ticker_or_company": "NSE symbol or exact company name",
      "channel": "{handle}",
      "stance": "Buy / Sell / Hold / Watch",
      "target_or_levels": "Exact target/stop-loss if stated, else N/A",
      "rationale": "Brief reason given",
      "noise_vs_signal": "High Signal (fundamental catalyst) / Low Signal (intraday / anchor mention)",
      "anchor_or_panelist": "Named anchor/guest/analyst/brokerage/executive if stated, else N/A",
      "asset_class": "Indian Equity | Indian IPO | Index | Global Equity | Sector/ETF | Unlisted/Group"
    }}
  ]
}}
"""
    return generate_json_with_retry(client, prompt)


def extract_from_rss(client: genai.Client, rss_articles: list[dict]) -> dict:
    rss_block = "\n".join(
        f"- [{a['source']}] {normalize_transcript_aliases(a['title'])} — {normalize_transcript_aliases(a['summary'])}"
        for a in rss_articles
    )

    prompt = f"""
You are a disciplined Indian equity research assistant. Extract EVERY stock, company, IPO, index, or sector ETF and major macro/corporate catalyst from these market-news RSS items on {TODAY_IST.isoformat()}.

RULES:
1. Extract EVERY single stock/company mentioned. Do NOT skip brief mentions.
2. Provide a 2-3 sentence `market_mood_summary` capturing the overall market tone and index drivers.
3. Classify `noise_vs_signal` strictly as:
   - "High Signal (fundamental catalyst)"
   - "Low Signal (intraday / anchor mention)"
4. Populate `anchor_or_panelist` with the named analyst, brokerage, or management executive if stated, else "N/A".
5. Classify `asset_class` strictly as one of:
   - "Indian Equity" | "Indian IPO" | "Index" | "Global Equity" | "Sector/ETF" | "Unlisted/Group"

=== MARKET NEWS RSS FEEDS ===
{rss_block}

Return STRICT, valid JSON matching this schema (no markdown fences):
{{
  "market_mood_summary": "2-3 sentences summarizing the overarching market tone and index drivers.",
  "macro_and_corporate_catalysts": [
    {{
      "headline": "Short factual event/trigger",
      "impact": "Bullish / Bearish / Neutral",
      "details": "Concrete numbers, policy updates, or earnings facts"
    }}
  ],
  "panelist_stock_mentions": [
    {{
      "ticker_or_company": "NSE symbol or exact company name",
      "channel": "Exact RSS source name (e.g., LiveMint Markets, ET Markets)",
      "stance": "Buy / Sell / Hold / Watch",
      "target_or_levels": "Exact target/stop-loss if stated, else N/A",
      "rationale": "Brief reason given",
      "noise_vs_signal": "High Signal (fundamental catalyst) / Low Signal (intraday / anchor mention)",
      "anchor_or_panelist": "Named analyst/brokerage/executive if stated, else N/A",
      "asset_class": "Indian Equity | Indian IPO | Index | Global Equity | Sector/ETF | Unlisted/Group"
    }}
  ]
}}
"""
    return generate_json_with_retry(client, prompt)


def summarize_per_source(
    client: genai.Client,
    videos_by_channel: dict[str, list[dict]],
    rss_articles: list[dict],
) -> dict:
    all_mentions: list[dict] = []
    all_catalysts: list[dict] = []
    seen_mentions: set[tuple[str, str]] = set()
    seen_catalysts: set[str] = set()
    mood_summary = ""
    gemini_calls = 0

    def _merge_results(mentions: list[dict], catalysts: list[dict], default_channel: str) -> None:
        for m in mentions:
            raw_ticker = m.get("ticker_or_company", "")
            canonical_ticker = canonicalize_ticker(raw_ticker)
            if not canonical_ticker:
                continue
            channel = str(m.get("channel", default_channel)).strip() or default_channel
            key = (canonical_ticker.lower(), channel.lower())
            if key not in seen_mentions:
                seen_mentions.add(key)
                normalized = dict(m)
                normalized["ticker_or_company"] = canonical_ticker
                normalized["channel"] = channel
                normalized["anchor_or_panelist"] = normalize_speaker(m.get("anchor_or_panelist"))
                normalized["asset_class"] = normalize_asset_class(m.get("asset_class"), canonical_ticker)
                all_mentions.append(normalized)

        for c in catalysts:
            h = str(c.get("headline", "")).strip().lower()
            if h and h not in seen_catalysts:
                seen_catalysts.add(h)
                all_catalysts.append(c)

    # 1. Process each YouTube channel in chunked batches so none get truncated or dropped
    for handle, vids in videos_by_channel.items():
        if not vids:
            continue
        batches = build_video_batches(vids)
        total_chunk_items = sum(len(b) for b in batches)
        channel_mentions = 0
        channel_catalysts = 0
        for batch_idx, batch in enumerate(batches, start=1):
            if gemini_calls > 0:
                time.sleep(GEMINI_CALL_PAUSE_SEC)
            res = normalize_keys(extract_from_channel(client, handle, batch))
            gemini_calls += 1
            mentions = [normalize_keys(m) for m in res.get("panelist_stock_mentions", []) if isinstance(m, dict)]
            catalysts = [normalize_keys(c) for c in res.get("macro_and_corporate_catalysts", []) if isinstance(c, dict)]
            channel_mentions += len(mentions)
            channel_catalysts += len(catalysts)
            _merge_results(mentions, catalysts, handle)
            if len(batches) > 1:
                print(
                    f"    - {handle} batch {batch_idx}/{len(batches)} "
                    f"({len(batch)} item(s)): {len(mentions)} mention(s), {len(catalysts)} catalyst(s)."
                )
        print(
            f"  -> {handle}: {len(vids)} video(s) ({total_chunk_items} chunk item(s), "
            f"{len(batches)} batch(es)) -> extracted {channel_mentions} stock mention(s), "
            f"{channel_catalysts} catalyst(s)."
        )

    # 2. Process RSS feeds in their own call
    if rss_articles:
        if gemini_calls > 0:
            time.sleep(GEMINI_CALL_PAUSE_SEC)
        res = normalize_keys(extract_from_rss(client, rss_articles))
        gemini_calls += 1
        mood_summary = str(res.get("market_mood_summary", "")).strip()
        mentions = [normalize_keys(m) for m in res.get("panelist_stock_mentions", []) if isinstance(m, dict)]
        catalysts = [normalize_keys(c) for c in res.get("macro_and_corporate_catalysts", []) if isinstance(c, dict)]
        print(f"  -> RSS Feeds: extracted {len(mentions)} stock mention(s), {len(catalysts)} catalyst(s).")
        _merge_results(mentions, catalysts, "")

    fetched_items = [
        {
            "type": "youtube",
            "source": v.get("channel", handle),
            "title": v.get("title", ""),
            "url": v.get("url", ""),
            "published_ist": v.get("published_ist", ""),
        }
        for handle, vids in videos_by_channel.items()
        for v in vids
    ] + [
        {
            "type": "rss",
            "source": a.get("source", ""),
            "title": a.get("title", ""),
            "url": a.get("url", ""),
            "published_ist": a.get("published_ist", ""),
        }
        for a in rss_articles
    ]

    return {
        "date": TODAY_IST.isoformat(),
        "market_mood_summary": mood_summary or "Daily market digest aggregated across YouTube business news channels and financial RSS feeds.",
        "macro_and_corporate_catalysts": all_catalysts,
        "panelist_stock_mentions": all_mentions,
        "fetched_items": fetched_items,
    }


def send_email_digest(digest: dict) -> None:
    sender = os.getenv("GMAIL_SENDER")
    app_password = os.getenv("GMAIL_APP_PASSWORD")
    recipient = os.getenv("DIGEST_RECIPIENT")
    if not (sender and app_password and recipient):
        print("Email secrets not configured; skipping email delivery.")
        return

    digest = normalize_keys(digest)
    catalysts_html = "".join(
        f"<li><b>{c.get('headline', '')}</b> ({c.get('impact', '')}): {c.get('details', '')}</li>"
        for c in (normalize_keys(item) for item in digest.get("macro_and_corporate_catalysts", []))
    )
    stocks_html = "".join(
        f"<tr><td><b>{s.get('ticker_or_company', '')}</b></td><td>{s.get('channel', '')}</td>"
        f"<td>{s.get('stance', '')}</td><td>{s.get('target_or_levels', 'N/A')}</td>"
        f"<td>{s.get('rationale', '')}</td><td>{s.get('noise_vs_signal', '')}</td>"
        f"<td>{s.get('anchor_or_panelist', 'N/A')}</td><td>{s.get('asset_class', '')}</td></tr>"
        for s in (normalize_keys(item) for item in digest.get("panelist_stock_mentions", []))
    )

    html = f"""
    <html>
    <body style="font-family: Arial, sans-serif; color: #111;">
      <h2>Daily Business News Digest — {digest.get('date')}</h2>
      <p>{digest.get('market_mood_summary')}</p>
      <h3>Macro & Corporate Catalysts (Weekend Deep-Reading Queue)</h3>
      <ul>{catalysts_html}</ul>
      <h3>All Stock Mentions (Exhaustive — Noise vs. Signal)</h3>
      <table border="1" cellpadding="6" cellspacing="0" style="border-collapse: collapse; font-size: 13px;">
        <tr style="background: #f2f2f2;">
          <th>Stock</th><th>Source</th><th>Stance</th><th>Levels</th><th>Rationale</th><th>Signal</th><th>Anchor/Panelist</th><th>Asset Class</th>
        </tr>
        {stocks_html}
      </table>
    </body>
    </html>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Market Close Digest — {digest.get('date')}"
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(html, "html"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender, app_password)
        server.sendmail(sender, [recipient], msg.as_string())
    print("Email digest sent.")


def main() -> None:
    print(f"Target digest date (IST): {TODAY_IST.isoformat()}")
    youtube_key = os.environ["YOUTUBE_API_KEY"]
    gemini_key = os.environ["GEMINI_API_KEY"]

    youtube = build("youtube", "v3", developerKey=youtube_key)
    gemini_client = genai.Client(api_key=gemini_key)

    videos_by_channel: dict[str, list[dict]] = {}
    seen_video_urls: set[str] = set()
    transcript_breaker = TranscriptCircuitBreaker()
    total_videos = 0
    for handle in CHANNEL_HANDLES:
        tx_stats = new_transcript_stats()
        vids = get_todays_videos(
            youtube,
            handle,
            seen_urls=seen_video_urls,
            transcript_stats=tx_stats,
            circuit_breaker=transcript_breaker,
        )
        print(
            f"{handle}: {len(vids)} video(s) found today | "
            f"transcripts: {format_transcript_stats(tx_stats)}"
        )
        videos_by_channel[handle] = vids
        total_videos += len(vids)

    rss_articles = fetch_todays_rss_articles()
    print(f"RSS Feeds: {len(rss_articles)} article(s) found today.")

    if total_videos == 0 and not rss_articles:
        print(f"No videos or RSS articles found for {TODAY_IST.isoformat()}.")
        return

    print("Running per-source extraction with Gemini...")
    digest = summarize_per_source(gemini_client, videos_by_channel, rss_articles)

    out_dir = Path("data")
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f"{TODAY_IST.isoformat()}.json"
    out_file.write_text(json.dumps(digest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"Saved digest to {out_file} "
        f"({len(digest.get('panelist_stock_mentions', []))} stock mentions, "
        f"{len(digest.get('macro_and_corporate_catalysts', []))} catalysts)."
    )

    send_email_digest(digest)


if __name__ == "__main__":
    main()
