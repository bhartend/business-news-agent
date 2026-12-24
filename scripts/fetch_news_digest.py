import datetime
import json
import os
import smtplib
import time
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
    "@NDTVProfitIndia",
    "@BizTak",
]

# Target Indian market news RSS feeds (Level 2)
# Note: Read-only check (2026-12-24) found Moneycontrol feeds stale since Apr/Jun 2024
# and NDTV Profit returning HTTP 403 (Akamai). Kept here pending replacement URLs.
RSS_FEEDS = {
    "Moneycontrol Markets": "https://www.moneycontrol.com/rss/marketreports.xml",
    "Moneycontrol Business": "https://www.moneycontrol.com/rss/business.xml",
    "ET Markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "ET Stocks": "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms",
    "LiveMint Markets": "https://www.livemint.com/rss/markets",
    "NDTV Profit": "https://www.ndtvprofit.com/feed",
}

TRANSCRIPT_CHUNK_CHARS = 12000
TRANSCRIPT_CHUNK_OVERLAP = 400
VIDEO_BATCH_SIZE = 8
GEMINI_CALL_PAUSE_SEC = 3
MAX_RSS_ITEMS_PER_FEED = 100
MAX_SAMPLE_DATES = 3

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


def get_video_transcript(video_id: str) -> str:
    """Fetch full Hindi/English manual or auto-generated transcript; fallback gracefully."""
    try:
        transcript_list = YouTubeTranscriptApi().list(video_id)
        try:
            transcript = transcript_list.find_transcript(["en", "hi", "en-IN"])
        except Exception:
            transcript = next(iter(transcript_list))
        fetched = transcript.fetch()
        full_text = " ".join(chunk.text for chunk in fetched if getattr(chunk, "text", ""))
        return " ".join(full_text.split())
    except Exception:
        try:
            raw = YouTubeTranscriptApi.get_transcript(video_id, languages=["en", "hi", "en-IN"])
            full_text = " ".join(item.get("text", "") for item in raw)
            return " ".join(full_text.split())
        except Exception:
            return ""


def get_todays_videos(youtube, handle: str, seen_urls: set[str] | None = None) -> list[dict]:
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
            transcript_text = get_video_transcript(video_id)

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
            parsed = feedparser.parse(feed_url)
            status = getattr(parsed, "status", None)
            if status is not None and status >= 400:
                print(f"  Warning: RSS [{source_name}] returned HTTP {status} (url={feed_url})")
            elif not parsed.entries:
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


def generate_json_with_retry(client: genai.Client, prompt: str, attempts: int = 3) -> dict:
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
            if attempt == attempts:
                print(f"Gemini call failed after {attempts} attempts: {exc}")
                return {}
            wait_sec = 5 * attempt
            print(f"Gemini call failed (attempt {attempt}/{attempts}): {exc}. Retrying in {wait_sec}s...")
            time.sleep(wait_sec)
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
        f"Title: {v['title']} ({v['published_ist']}"
        f"{', ' + v['chunk_label'] if v.get('chunk_label') else ''})\n"
        f"Description:\n{v['description']}\n"
        f"Transcript:\n{v['transcript'] or '[No transcript available]'}"
        for v in videos
    )

    prompt = f"""
You are a disciplined Indian equity research assistant. Extract EVERY stock, company, IPO, or sector ETF mentioned by {handle} on {TODAY_IST.isoformat()} (handle Hindi/Hinglish/English seamlessly).

RULES:
1. Extract EVERY single stock, company, or index mentioned by any panelist, guest, or anchor—even brief mentions. Do NOT skip any.
2. Deduplicate only exact duplicate tickers within this channel.
3. Classify `noise_vs_signal` strictly as:
   - "High Signal (fundamental catalyst)" for earnings, buybacks, capex, order wins, M&A, policy/regulatory changes, brokerage target revisions, IPO listings, or management shifts.
   - "Low Signal (intraday / anchor mention)" for chart/technical calls, intraday targets, stop-loss chatter, routine price moves, or brief passing anchor mentions.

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
      "noise_vs_signal": "High Signal (fundamental catalyst) / Low Signal (intraday / anchor mention)"
    }}
  ]
}}
"""
    return generate_json_with_retry(client, prompt)


def extract_from_rss(client: genai.Client, rss_articles: list[dict]) -> dict:
    rss_block = "\n".join(
        f"- [{a['source']}] {a['title']} — {a['summary']}"
        for a in rss_articles
    )

    prompt = f"""
You are a disciplined Indian equity research assistant. Extract EVERY stock, company, IPO, or sector ETF and major macro/corporate catalyst from these market-news RSS items on {TODAY_IST.isoformat()}.

RULES:
1. Extract EVERY single stock/company mentioned. Do NOT skip brief mentions.
2. Provide a 2-3 sentence `market_mood_summary` capturing the overall market tone and index drivers.
3. Classify `noise_vs_signal` strictly as:
   - "High Signal (fundamental catalyst)"
   - "Low Signal (intraday / anchor mention)"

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
      "channel": "Exact RSS source name (e.g., LiveMint Markets, Moneycontrol Markets)",
      "stance": "Buy / Sell / Hold / Watch",
      "target_or_levels": "Exact target/stop-loss if stated, else N/A",
      "rationale": "Brief reason given",
      "noise_vs_signal": "High Signal (fundamental catalyst) / Low Signal (intraday / anchor mention)"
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
            key = (
                str(m.get("ticker_or_company", "")).strip().lower(),
                str(m.get("channel", default_channel)).strip().lower(),
            )
            if key[0] and key not in seen_mentions:
                seen_mentions.add(key)
                all_mentions.append(m)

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
        f"<td>{s.get('rationale', '')}</td><td>{s.get('noise_vs_signal', '')}</td></tr>"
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
          <th>Stock</th><th>Source</th><th>Stance</th><th>Levels</th><th>Rationale</th><th>Signal</th>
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
    total_videos = 0
    for handle in CHANNEL_HANDLES:
        vids = get_todays_videos(youtube, handle, seen_urls=seen_video_urls)
        print(f"{handle}: {len(vids)} video(s) found today.")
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
