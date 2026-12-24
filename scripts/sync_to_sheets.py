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


TODAY_IST = resolve_target_date().isoformat()


def get_client() -> gspread.Client:
    creds_info = json.loads(os.environ["GCP_SERVICE_ACCOUNT_JSON"])
    creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
    return gspread.authorize(creds)


def normalize_keys(item: dict) -> dict:
    """Lowercase all keys in a dict so LLM casing drift (e.g. Noise_vs_signal) doesn't drop values."""
    if not isinstance(item, dict):
        return {}
    return {str(k).strip().lower(): v for k, v in item.items()}


def delete_rows_for_date(ws: gspread.Worksheet, date_str: str) -> None:
    col_a = ws.col_values(1)
    # Delete bottom-to-top so row indices don't shift
    rows_to_delete = [
        i for i, val in enumerate(col_a, start=1) if i > 1 and val == date_str
    ]
    for row_idx in reversed(rows_to_delete):
        ws.delete_rows(row_idx)
    if rows_to_delete:
        print(f"Deleted {len(rows_to_delete)} existing row(s) for {date_str} in {ws.title}.")


def ensure_weekly_audit_row(sh: gspread.Spreadsheet, date_str: str) -> None:
    d = datetime.date.fromisoformat(date_str)
    week_start = d - datetime.timedelta(days=d.weekday())  # Monday
    week_end = week_start + datetime.timedelta(days=6)     # Sunday
    ws_start_str = week_start.isoformat()
    ws_end_str = week_end.isoformat()

    ws = sh.worksheet("Weekly_Audit")
    existing_starts = set(ws.col_values(2)[4:])  # Column B, starting Row 5
    if ws_start_str in existing_starts:
        print(f"Weekly_Audit already has week starting {ws_start_str}; skipping.")
        return

    r = 5
    row_values = [
        "",  # Col A gutter
        ws_start_str,
        ws_end_str,
        f'=IF(COUNTIFS(Stock_Mentions!$A:$A, ">="&B{r}, Stock_Mentions!$A:$A, "<="&C{r})=0, "", COUNTIFS(Stock_Mentions!$A:$A, ">="&B{r}, Stock_Mentions!$A:$A, "<="&C{r}))',
        f'=IF(D{r}="", "", COUNTIFS(Stock_Mentions!$A:$A, ">="&B{r}, Stock_Mentions!$A:$A, "<="&C{r}, Stock_Mentions!$G:$G, "*High Signal*"))',
        f'=IF(D{r}="", "", COUNTIFS(Stock_Mentions!$A:$A, ">="&B{r}, Stock_Mentions!$A:$A, "<="&C{r}, Stock_Mentions!$G:$G, "*Low Signal*"))',
        f'=IF(D{r}="", "", IFERROR(TEXTJOIN(", ", TRUE, UNIQUE(FILTER(Stock_Mentions!$B:$B, Stock_Mentions!$A:$A>=B{r}, Stock_Mentions!$A:$A<=C{r}))), ""))',
        f'=IF(D{r}="", "", IFERROR(TEXTJOIN(" | ", TRUE, FILTER(Macro_Catalysts!$B:$B, Macro_Catalysts!$A:$A>=B{r}, Macro_Catalysts!$A:$A<=C{r}, ISNUMBER(SEARCH("Bullish", Macro_Catalysts!$C:$C)))), ""))',
        f'=IF(D{r}="", "", IFERROR(TEXTJOIN(" | ", TRUE, FILTER(Macro_Catalysts!$B:$B, Macro_Catalysts!$A:$A>=B{r}, Macro_Catalysts!$A:$A<=C{r}, ISNUMBER(SEARCH("Bearish", Macro_Catalysts!$C:$C)))), ""))',
        "",  # Key_Narrative_Notes (manual)
    ]
    ws.insert_row(row_values, index=r, value_input_option="USER_ENTERED")
    print(f"Inserted new Weekly_Audit row at Row {r} for {ws_start_str} to {ws_end_str}.")


def ensure_monthly_audit_row(sh: gspread.Spreadsheet, date_str: str) -> None:
    d = datetime.date.fromisoformat(date_str)
    month_label = d.strftime("%Y-%m")
    start_date = d.replace(day=1)
    if d.month == 12:
        end_date = d.replace(year=d.year + 1, month=1, day=1) - datetime.timedelta(days=1)
    else:
        end_date = d.replace(month=d.month + 1, day=1) - datetime.timedelta(days=1)

    ws = sh.worksheet("Monthly_Audit")
    existing_months = set(ws.col_values(2)[4:])  # Column B, starting Row 5
    if month_label in existing_months:
        print(f"Monthly_Audit already has {month_label}; skipping.")
        return

    r = 5
    row_values = [
        "",  # Col A gutter
        month_label,
        start_date.isoformat(),
        end_date.isoformat(),
        f'=IF(COUNTIFS(Stock_Mentions!$A:$A, ">="&C{r}, Stock_Mentions!$A:$A, "<="&D{r})=0, "", COUNTIFS(Stock_Mentions!$A:$A, ">="&C{r}, Stock_Mentions!$A:$A, "<="&D{r}))',
        f'=IF(E{r}="", "", COUNTIFS(Stock_Mentions!$A:$A, ">="&C{r}, Stock_Mentions!$A:$A, "<="&D{r}, Stock_Mentions!$G:$G, "*High Signal*"))',
        f'=IF(E{r}="", "", COUNTIFS(Stock_Mentions!$A:$A, ">="&C{r}, Stock_Mentions!$A:$A, "<="&D{r}, Stock_Mentions!$G:$G, "*Low Signal*"))',
        f'=IF(E{r}="", "", IFERROR(TEXTJOIN(" | ", TRUE, FILTER(Macro_Catalysts!$B:$B, Macro_Catalysts!$A:$A>=C{r}, Macro_Catalysts!$A:$A<=D{r}, ISNUMBER(SEARCH("Bullish", Macro_Catalysts!$C:$C)))), ""))',
        f'=IF(E{r}="", "", IFERROR(TEXTJOIN(" | ", TRUE, FILTER(Macro_Catalysts!$B:$B, Macro_Catalysts!$A:$A>=C{r}, Macro_Catalysts!$A:$A<=D{r}, ISNUMBER(SEARCH("Bearish", Macro_Catalysts!$C:$C)))), ""))',
        f'=IF(E{r}="", "", IFERROR(TEXTJOIN(", ", TRUE, UNIQUE(FILTER(Stock_Mentions!$B:$B, Stock_Mentions!$A:$A>=C{r}, Stock_Mentions!$A:$A<=D{r}))), ""))',
        "",  # Narrative_Shift_Notes (manual)
    ]
    ws.insert_row(row_values, index=r, value_input_option="USER_ENTERED")
    print(f"Inserted new Monthly_Audit row at Row {r} for {month_label}.")


def ensure_quarterly_audit_row(sh: gspread.Spreadsheet, date_str: str) -> None:
    d = datetime.date.fromisoformat(date_str)
    q = (d.month - 1) // 3 + 1
    q_label = f"{d.year}-Q{q}"
    start_month = (q - 1) * 3 + 1
    start_date = datetime.date(d.year, start_month, 1)
    if q == 4:
        end_date = datetime.date(d.year, 12, 31)
    else:
        end_date = datetime.date(d.year, start_month + 3, 1) - datetime.timedelta(days=1)

    ws = sh.worksheet("Quarterly_Audit")
    existing_quarters = set(ws.col_values(2)[4:])  # Column B, starting Row 5
    if q_label in existing_quarters:
        print(f"Quarterly_Audit already has {q_label}; skipping.")
        return

    r = 5
    row_values = [
        "",  # Col A gutter
        q_label,
        start_date.isoformat(),
        end_date.isoformat(),
        f'=IF(COUNTIFS(Stock_Mentions!$A:$A, ">="&C{r}, Stock_Mentions!$A:$A, "<="&D{r})=0, "", COUNTIFS(Stock_Mentions!$A:$A, ">="&C{r}, Stock_Mentions!$A:$A, "<="&D{r}))',
        f'=IF(E{r}="", "", COUNTIFS(Stock_Mentions!$A:$A, ">="&C{r}, Stock_Mentions!$A:$A, "<="&D{r}, Stock_Mentions!$G:$G, "*High Signal*"))',
        f'=IF(E{r}="", "", COUNTIFS(Stock_Mentions!$A:$A, ">="&C{r}, Stock_Mentions!$A:$A, "<="&D{r}, Stock_Mentions!$G:$G, "*Low Signal*"))',
        f'=IF(E{r}="", "", IFERROR(TEXTJOIN(" | ", TRUE, FILTER(Macro_Catalysts!$B:$B, Macro_Catalysts!$A:$A>=C{r}, Macro_Catalysts!$A:$A<=D{r}, ISNUMBER(SEARCH("Bullish", Macro_Catalysts!$C:$C)))), ""))',
        f'=IF(E{r}="", "", IFERROR(TEXTJOIN(" | ", TRUE, FILTER(Macro_Catalysts!$B:$B, Macro_Catalysts!$A:$A>=C{r}, Macro_Catalysts!$A:$A<=D{r}, ISNUMBER(SEARCH("Bearish", Macro_Catalysts!$C:$C)))), ""))',
        f'=IF(E{r}="", "", IFERROR(TEXTJOIN(" | ", TRUE, UNIQUE(FILTER(Macro_Catalysts!$B:$B, Macro_Catalysts!$A:$A>=C{r}, Macro_Catalysts!$A:$A<=D{r}))), ""))',
        "",  # Quarterly_Narrative_Audit (manual)
    ]
    ws.insert_row(row_values, index=r, value_input_option="USER_ENTERED")
    print(f"Inserted new Quarterly_Audit row at Row {r} for {q_label}.")


def main() -> None:
    print(f"Sync target date (IST): {TODAY_IST}")
    digest_path = Path("data") / f"{TODAY_IST}.json"
    if not digest_path.exists():
        print(f"No digest file found at {digest_path}; skipping sheet sync.")
        return

    digest = normalize_keys(json.loads(digest_path.read_text(encoding="utf-8")))
    date_str = digest.get("date", TODAY_IST)
    overwrite = os.environ.get("OVERWRITE_TODAY", "false").lower() == "true"

    gc = get_client()
    sh = gc.open_by_key(os.environ["GOOGLE_SHEET_ID"])

    # 1. Sync Stock_Mentions
    ws_stocks = sh.worksheet("Stock_Mentions")
    existing_stock_dates = set(ws_stocks.col_values(1)[1:])
    if overwrite and date_str in existing_stock_dates:
        delete_rows_for_date(ws_stocks, date_str)
        existing_stock_dates.discard(date_str)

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
            for s in (normalize_keys(item) for item in digest.get("panelist_stock_mentions", []))
        ]
        if stock_rows:
            ws_stocks.append_rows(stock_rows, value_input_option="USER_ENTERED")
            print(f"Appended {len(stock_rows)} rows to Stock_Mentions.")
    else:
        print(f"Stock_Mentions already has data for {date_str}; skipping.")

    # 2. Sync Macro_Catalysts
    ws_macro = sh.worksheet("Macro_Catalysts")
    existing_macro_dates = set(ws_macro.col_values(1)[1:])
    if overwrite and date_str in existing_macro_dates:
        delete_rows_for_date(ws_macro, date_str)
        existing_macro_dates.discard(date_str)

    if date_str not in existing_macro_dates:
        macro_rows = [
            [
                date_str,
                c.get("headline", ""),
                c.get("impact", ""),
                c.get("details", ""),
            ]
            for c in (normalize_keys(item) for item in digest.get("macro_and_corporate_catalysts", []))
        ]
        if macro_rows:
            ws_macro.append_rows(macro_rows, value_input_option="USER_ENTERED")
            print(f"Appended {len(macro_rows)} rows to Macro_Catalysts.")
    else:
        print(f"Macro_Catalysts already has data for {date_str}; skipping.")

    # 3. Sync Market_Mood
    ws_mood = sh.worksheet("Market_Mood")
    existing_mood_dates = set(ws_mood.col_values(1)[1:])
    if overwrite and date_str in existing_mood_dates:
        delete_rows_for_date(ws_mood, date_str)
        existing_mood_dates.discard(date_str)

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

    # 4. Auto-insert new period rows at Row 5 (latest on top) if needed
    ensure_weekly_audit_row(sh, date_str)
    ensure_monthly_audit_row(sh, date_str)
    ensure_quarterly_audit_row(sh, date_str)


if __name__ == "__main__":
    main()
