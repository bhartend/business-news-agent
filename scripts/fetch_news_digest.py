import datetime
import json
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

from google import genai
from googleapiclient.discovery import build
from youtube_transcript_api import YouTubeTranscriptApi

# Target Indian business news channel handles
CHANNEL_HANDLES = [
    "@ZeeBusiness",
    "@CNBCAwaaz",
    "@cnbctv18digital",
    "@ETNow",
    "@NDTVProfitIndia",
    "@BizTak",
]

MAX_VIDEOS_PER_CHANNEL = 2
IST = ZoneInfo("Asia/Kolkata")
TODAY_IST = datetime.datetime.now(IST).date()


def get_uploads_playlist_id(youtube, handle: str) -> str | None:
    resp = youtube.channels().list(part="contentDetails", forHandle=handle).execute()
    items = resp.get("items", [])
    if not items:
        return None
    return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]


def fetch_transcript_text(video_id: str) -> str:
    try:
        ytt_api = YouTubeTranscriptApi()
        fetched = ytt_api.fetch(video_id, languages=["en", "hi"])
        text = " ".join(snippet.text for snippet in fetched)
        return text[:8000]  # Keep each video concise for fast processing
    except Exception as e:
        print(f"No transcript for {video_id}: {e}")
        return ""


def get_todays_videos(youtube, handle: str) -> list[dict]:
    playlist_id = get_uploads_playlist_id(youtube, handle)
    if not playlist_id:
        print(f"Skipping {handle}: channel not found.")
        return []

    resp = youtube.playlistItems().list(
        part="snippet", playlistId=playlist_id, maxResults=15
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
        transcript = fetch_transcript_text(video_id)
        if not transcript:
            continue

        videos.append({
            "channel": handle,
            "title": snippet["title"],
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "published_ist": published_utc.astimezone(IST).strftime("%I:%M %p IST"),
            "transcript": transcript,
        })
        if len(videos) >= MAX_VIDEOS_PER_CHANNEL:
            break
    return videos


def summarize_with_gemini(client: genai.Client, videos: list[dict]) -> dict:
    combined_content = "\n\n---\n\n".join(
        f"Channel: {v['channel']}\nTitle: {v['title']} ({v['published_ist']})\nURL: {v['url']}\nTranscript:\n{v['transcript']}"
        for v in videos
    )

    prompt = f"""
You are a disciplined Indian equity research assistant. Analyze these business news transcripts from {TODAY_IST.isoformat()} (handle Hinglish/Hindi seamlessly).

{combined_content}

Return STRICT, valid JSON matching this schema (no markdown fences):
{{
  "date": "{TODAY_IST.isoformat()}",
  "market_mood_summary": "2-3 sentences summarizing the overarching tone and index drivers.",
  "macro_and_corporate_catalysts": [
    {{
      "headline": "Short factual event/trigger",
      "impact": "Bullish / Bearish / Neutral",
      "details": "Concrete numbers, policy updates, or earnings facts mentioned"
    }}
  ],
  "panelist_stock_mentions": [
    {{
      "ticker_or_company": "NSE symbol or exact company name",
      "channel": "Source channel",
      "stance": "Buy / Sell / Hold / Watch",
      "target_or_levels": "Exact target/stop-loss if stated, else N/A",
      "rationale": "Brief reason given by anchor/panelist",
      "noise_vs_signal": "High Signal (fundamental catalyst) / Low Signal (intraday trading call)"
    }}
  ]
}}
"""

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
    )

    raw_text = response.text.strip()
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
      <h3>Macro & Corporate Catalysts</h3>
      <ul>{catalysts_html}</ul>
      <h3>Panelist Stock Mentions (Noise vs. Signal)</h3>
      <table border="1" cellpadding="6" cellspacing="0" style="border-collapse: collapse; font-size: 13px;">
        <tr style="background: #f2f2f2;">
          <th>Stock</th><th>Channel</th><th>Stance</th><th>Levels</th><th>Rationale</th><th>Signal</th>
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
        all_videos.extend(get_todays_videos(youtube, handle))

    if not all_videos:
        print(f"No segments with transcripts found for {TODAY_IST.isoformat()}.")
        return

    print(f"Found {len(all_videos)} transcripts. Sending to Gemini...")
    digest = summarize_with_gemini(gemini_client, all_videos)

    out_dir = Path("data")
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f"{TODAY_IST.isoformat()}.json"
    out_file.write_text(json.dumps(digest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved digest to {out_file}")

    send_email_digest(digest)


if __name__ == "__main__":
    main()
