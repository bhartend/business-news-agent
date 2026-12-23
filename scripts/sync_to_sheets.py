import datetime
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import gspread
from google.oauth2.service_account import Credentials

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
IST = ZoneInfo("Asia/Kolkata")
TODAY_IST = datetime.datetime.now(IST).date().isoformat()


def get_client() -> gspread.Client:
    creds_info = json.loads(os.environ["GCP_SERVICE_ACCOUNT_JSON"])
    creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
    return gspread.authorize(creds)


def main() -> None:
    digest_path = Path("data") / f"{TODAY_IST}.json"
    if not digest_path.exists():
        print(f"No digest file found at {digest_path}; skipping sheet sync.")
        return

    digest = json.loads(digest_path.read_text(encoding="utf-8"))
    date_str = digest.get("date", TODAY_IST)

    gc = get_client()
    sh = gc.open_by_key(os.environ["GOOGLE_SHEET_ID"])

    # 1. Sync Stock_Mentions (skip if date already logged to prevent duplicates)
    ws_stocks = sh.worksheet("Stock_Mentions")
    existing_stock_dates = set(ws_stocks.col_values(1)[1:])
    if date_str not in existing_stock_dates:
        stock_rows = [
            [
                date_str,
                s.get("ticker_or_company", ""),
                s.get("channel", ""),
                s.get("stance", ""),
                s.get("target_or_levels", "N/A"),
                s.get("rationale", ""),
                s.get("noise_vs_signal", ""),
            ]
            for s in digest.get("panelist_stock_mentions", [])
        ]
        if stock_rows:
            ws_stocks.append_rows(stock_rows, value_input_option="USER_ENTERED")
            print(f"Appended {len(stock_rows)} rows to Stock_Mentions.")
    else:
        print(f"Stock_Mentions already has data for {date_str}; skipping.")

    # 2. Sync Macro_Catalysts
    ws_macro = sh.worksheet("Macro_Catalysts")
    existing_macro_dates = set(ws_macro.col_values(1)[1:])
    if date_str not in existing_macro_dates:
        macro_rows = [
            [
                date_str,
                c.get("headline", ""),
                c.get("impact", ""),
                c.get("details", ""),
            ]
            for c in digest.get("macro_and_corporate_catalysts", [])
        ]
        if macro_rows:
            ws_macro.append_rows(macro_rows, value_input_option="USER_ENTERED")
            print(f"Appended {len(macro_rows)} rows to Macro_Catalysts.")
    else:
        print(f"Macro_Catalysts already has data for {date_str}; skipping.")

    # 3. Sync Market_Mood (with dynamic COUNTIFS formulas)
    ws_mood = sh.worksheet("Market_Mood")
    existing_mood_dates = set(ws_mood.col_values(1)[1:])
    if date_str not in existing_mood_dates:
        next_row = len(ws_mood.col_values(1)) + 1
        mood_row = [
            date_str,
            digest.get("market_mood_summary", ""),
            f'=COUNTIFS(Stock_Mentions!A:A, A{next_row}, Stock_Mentions!G:G, "*High Signal*")',
            f'=COUNTIFS(Stock_Mentions!A:A, A{next_row}, Stock_Mentions!G:G, "*Low Signal*")',
            f"=COUNTIF(Stock_Mentions!A:A, A{next_row})",
        ]
        ws_mood.append_row(mood_row, value_input_option="USER_ENTERED")
        print(f"Appended Market_Mood row {next_row} for {date_str}.")
    else:
        print(f"Market_Mood already has data for {date_str}; skipping.")


if __name__ == "__main__":
    main()
