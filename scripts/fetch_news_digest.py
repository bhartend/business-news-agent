import datetime
import json
import os
import smtplib
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path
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
RSS_FEEDS = {
    "Moneycontrol Markets": "https://www.moneycontrol.com/rss/marketreports.xml",
    "Moneycontrol Business": "https://www.moneycontrol.com/rss/business.xml",
    "ET Markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "ET Stocks": "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms",
    "LiveMint Markets": "https://www.livemint.com/rss/markets",
    "NDTV Profit": "https://www.ndtvprofit.com/feed",
}

MAX_VIDEOS_PER_CHANNEL = 10
MAX_TRANSCRIPT_CHARS = 3500
MAX_RSS_ITEMS_PER_FEED = 20

IST = ZoneInfo("Asia/Kolkata")
TODAY_IST = datetime.datetime.now(IST).date()


def get_uploads_playlist_id(youtube, handle: str) -> str | None:
    resp = youtube.channels().list(part="contentDetails", forHandle=handle).execute()
    items = resp.get("items", [])
    if not items:
        return None
    return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]


def get_video_transcript(video_id: str) -> str:
    """Fetch Hindi/English manual or auto-generated transcript; fallback gracefully."""
    try:
        transcript_list = YouTubeTranscriptApi().list(video_id)
        try:
            transcript = transcript_list.find_transcript(["en", "hi", "en-IN"])
        except Exception:
            # Fallback to any available auto-generated transcript
            transcript = next(iter(transcript_list))
        fetched = transcript.fetch()
        full_text = " ".join(chunk.text for chunk in fetched if getattr(chunk, "text", ""))
        return " ".join(full_text.split())[:MAX_TRANSCRIPT_CHARS]
    except Exception:
        # Compatible fallback for older youtube-transcript-api versions (<1.0)
        try:
            raw = YouTubeTranscriptApi.get_transcript(video_id, languages=["en", "hi", "en-IN"])
            full_text = " ".join(item.get("text", "") for item in raw)
            return " ".join(full_text.split())[:MAX_TRANSCRIPT_CHARS]
        except Exception:
            return ""


def get_todays_videos(youtube, handle: str) -> list[dict]:
    playlist_id = get_uploads_playlist_id(youtube, handle)
    if not playlist_id:
        print(f"Skipping {handle}: channel not found.")
        return []

    resp = youtube.playlistItems().list(
        part="snippet", playlistId=playlist_id, maxResults=25
    ).execute()

    videos = []
    for item in resp.get("items", []):
        snippet = item["snippet"]
        published_utc = datetime.datetime.fromisoformat(
            snippet["publishedAt"].replace("Z", "+00:00")
        )
        if published_utc.astimezone(IST).date() != TODAY_IST:
            continue

        video_id = snippet["resourceId"]["videoId"]
        title = snippet.get("title", "").strip()
        description = snippet.get("description", "").strip()
        transcript_text = get_video_transcript(video_id)

        videos.append({
            "channel": handle,
            "title": title,
            "description": description[:1000],
            "transcript": transcript_text,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "published_ist": published_utc.astimezone(IST).strftime("%I:%M %p IST"),
        })
        if len(videos) >= MAX_VIDEOS_PER_CHANNEL:
            break
    return videos


def fetch_todays_rss_articles() -> list[dict]:
    """Pull same-day headlines and clean text snippets from Indian financial RSS feeds."""
    articles = []
    for source_name, feed_url in RSS_FEEDS.items():
        try:
            parsed = feedparser.parse(feed_url)
            count = 0
            for entry in parsed.entries:
                pub_raw = entry.get("published") or entry.get("updated") or ""
                if pub_raw:
                    try:
                        pub_dt = parsedate_to_datetime(pub_raw).astimezone(IST)
                        if pub_dt.date() != TODAY_IST:
                            continue
                    except Exception:
                        pass

                title = entry.get("title", "").strip()
                raw_summary = entry.get("summary", "") or entry.get("description", "")
                clean_summary = BeautifulSoup(raw_summary, "html.parser").get_text(" ", strip=True)
                link = entry.get("link", "").strip()

                if title:
                    articles.append({
                        "source": source_name,
                        "title": title,
                        "summary": clean_summary[:500],
                        "url": link,
                    })
                    count += 1
                if count >= MAX_RSS_ITEMS_PER_FEED:
                    break
        except Exception as exc:
            print(f"Warning: failed to fetch RSS feed {source_name}: {exc}")
    return articles


def generate_with_retry(client: genai.Client, prompt: str, attempts: int = 3) -> str:
    for attempt in range(1, attempts + 1):
        try:
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
            )
            return response.text.strip()
        except Exception as exc:
            if attempt == attempts:
                raise
            wait_sec = 5 * attempt
            print(f"Gemini call failed (attempt {attempt}/{attempts}): {exc}. Retrying in {wait_sec}s...")
            time.sleep(wait_sec)
    raise RuntimeError("Unreachable retry state")


def summarize_with_gemini(
    client: genai.Client, videos: list[dict], rss_articles: list[dict]
) -> dict:
    yt_block = "\n\n---\n\n".join(
        f"Channel: {v['channel']}\n"
        f"Title: {v['title']} ({v['published_ist']})\n"
        f"URL: {v['url']}\n"
        f"Description:\n{v['description']}\n"
        f"Transcript:\n{v['transcript'] or '[No transcript available]'}"
        for v in videos
    )

    rss_block = "\n".join(
        f"- [{a['source']}] {a['title']} — {a['summary']}"
        for a in rss_articles
    )

    prompt = f"""
You are a disciplined Indian equity research assistant. Analyze ALL business news YouTube segments (with Hindi/Hinglish/English transcripts) AND market-news RSS items from {TODAY_IST.isoformat()}.

CRITICAL EXHAUSTIVE EXTRACTION RULES:
1. Extract EVERY SINGLE stock, company, IPO, or sector ETF mentioned anywhere—whether by a panelist, guest, anchor in passing, or RSS headline. Do NOT skip minor or brief mentions.
2. Deduplicate only exact (ticker_or_company + channel/source) duplicates from the same day.
3. Classify EVERY item cleanly into `noise_vs_signal`:
   - Use "High Signal (fundamental catalyst)" ONLY for structural drivers: earnings, buybacks, capex, order wins, M&A, regulatory/policy changes, brokerage target revisions, IPO listings, or management shifts.
   - Use "Low Signal (intraday / anchor mention)" for technical/chart calls, intraday targets, stop-loss chatter, routine price moves, or brief passing anchor mentions.

=== LEVEL 1: YOUTUBE VIDEOS & TRANSCRIPTS ===
{yt_block or 'No YouTube videos found today.'}

=== LEVEL 2: MARKET NEWS RSS FEEDS ===
{rss_block or 'No RSS articles found today.'}

Return STRICT, valid JSON matching this schema (no markdown fences):
{{
  "date": "{TODAY_IST.isoformat()}",
  "market_mood_summary": "2-3 sentences summarizing the overarching market tone, index drivers, and key narratives across TV and news feeds.",
  "macro_and_corporate_catalysts": [
    {{
      "headline": "Short factual event/trigger",
      "impact": "Bullish / Bearish / Neutral",
      "details": "Concrete numbers, policy updates, or earnings facts worth deeper weekend reading"
    }}
  ],
  "panelist_stock_mentions": [
    {{
      "ticker_or_company": "NSE symbol or exact company name",
      "channel": "Source YouTube handle (e.g., @CNBCAwaaz) or RSS outlet (e.g., Moneycontrol Markets)",
      "stance": "Buy / Sell / Hold / Watch",
      "target_or_levels": "Exact target/stop-loss if stated, else N/A",
      "rationale": "Brief reason given in transcript, title, or news headline",
      "noise_vs_signal": "High Signal (fundamental catalyst) / Low Signal (intraday / anchor mention)"
    }}
  ]
}}
"""

    raw_text = generate_with_retry(client, prompt)
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`").removeprefix("json").strip()
    return json.loads(raw_text)


def send_email_digest(digest: dict) -> None:
    sender = os.getenv("GMAIL_SENDER")
    app_password = os.getenv("GMAIL_APP_PASSWORD")
    recipient = os.getenv("DIGEST_RECIPIENT")
    if not (sender and app_password and recipient):
        print("Email secrets not configured; skipping email delivery.")
        return

    catalysts_html = "".join(
        f"<li><b>{c['headline']}</b> ({c['impact']}): {c['details']}</li>"
        for c in digest.get("macro_and_corporate_catalysts", [])
    )
    stocks_html = "".join(
        f"<tr><td><b>{s['ticker_or_company']}</b></td><td>{s['channel']}</td>"
        f"<td>{s['stance']}</td><td>{s['target_or_levels']}</td>"
        f"<td>{s['rationale']}</td><td>{s['noise_vs_signal']}</td></tr>"
        for s in digest.get("panelist_stock_mentions", [])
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
    youtube_key = os.environ["YOUTUBE_API_KEY"]
    gemini_key = os.environ["GEMINI_API_KEY"]

    youtube = build("youtube", "v3", developerKey=youtube_key)
    gemini_client = genai.Client(api_key=gemini_key)

    all_videos = []
    for handle in CHANNEL_HANDLES:
        vids = get_todays_videos(youtube, handle)
        print(f"{handle}: {len(vids)} video(s) found today.")
        all_videos.extend(vids)

    rss_articles = fetch_todays_rss_articles()
    print(f"RSS Feeds: {len(rss_articles)} article(s) found today.")

    if not all_videos and not rss_articles:
        print(f"No videos or RSS articles found for {TODAY_IST.isoformat()}.")
        return

    print(
        f"Sending {len(all_videos)} video transcripts + {len(rss_articles)} RSS items to Gemini..."
    )
    digest = summarize_with_gemini(gemini_client, all_videos, rss_articles)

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
