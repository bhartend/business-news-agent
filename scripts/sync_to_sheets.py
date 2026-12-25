import datetime
import json
import os
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import gspread
from gspread.exceptions import APIError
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


RETRYABLE_STATUS_CODES = {429, 503}


def retry_sheets_call(func, *args, attempts: int = 3, base_delay: float = 10.0, **kwargs):
    """Retry a gspread API call with exponential backoff on HTTP 429 / 503."""
    for attempt in range(1, attempts + 1):
        try:
            return func(*args, **kwargs)
        except APIError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status not in RETRYABLE_STATUS_CODES or attempt == attempts:
                raise
            delay = base_delay * (2 ** (attempt - 1))
            print(
                f"Google Sheets API HTTP {status} (attempt {attempt}/{attempts}); "
                f"retrying in {delay:.0f}s..."
            )
            time.sleep(delay)


def _col_letter(col_num: int) -> str:
    result = ""
    while col_num > 0:
        col_num, rem = divmod(col_num - 1, 26)
        result = chr(65 + rem) + result
    return result or "A"


def _build_mood_row(row_num: int, date_str: str, summary: str) -> list[str]:
    return [
        date_str,
        summary,
        f'=COUNTIFS(Stock_Mentions!A:A, A{row_num}, Stock_Mentions!G:G, "*High Signal*")',
        f'=COUNTIFS(Stock_Mentions!A:A, A{row_num}, Stock_Mentions!G:G, "*Low Signal*")',
        f"=COUNTIF(Stock_Mentions!A:A, A{row_num})",
    ]


def sync_tab_rows(
    ws: gspread.Worksheet,
    date_str: str,
    new_rows: list[list],
    overwrite: bool,
    tab_label: str,
) -> None:
    """Sync rows for date_str using bulk operations (1 write on append, 1-2 on overwrite)."""
    existing = retry_sheets_call(ws.get_all_values)
    data_rows = existing[1:] if len(existing) > 1 else []
    has_date = any(row and row[0] == date_str for row in data_rows)

    if has_date and not overwrite:
        print(f"{tab_label} already has data for {date_str}; skipping.")
        return

    if not has_date:
        if new_rows:
            retry_sheets_call(ws.append_rows, new_rows, value_input_option="USER_ENTERED")
            print(f"Appended {len(new_rows)} rows to {tab_label}.")
        return

    # Overwrite path: rebuild data rows in memory and perform 1 bulk update (+1 clear if shrunk)
    kept_rows = [row for row in data_rows if not row or row[0] != date_str]
    final_rows = kept_rows + new_rows
    num_cols = max((len(r) for r in existing + final_rows), default=1)
    end_col = _col_letter(num_cols)

    if final_rows:
        padded_rows = [row + [""] * (num_cols - len(row)) for row in final_rows]
        retry_sheets_call(
            ws.update,
            range_name=f"A2:{end_col}{len(padded_rows) + 1}",
            values=padded_rows,
            value_input_option="USER_ENTERED",
        )

    if len(data_rows) > len(final_rows):
        clear_start = len(final_rows) + 2
        clear_end = len(data_rows) + 1
        retry_sheets_call(ws.batch_clear, [f"A{clear_start}:{end_col}{clear_end}"])

    removed_count = len(data_rows) - len(kept_rows)
    print(
        f"Replaced {removed_count} existing row(s) with {len(new_rows)} row(s) "
        f"for {date_str} in {tab_label}."
    )


def sync_market_mood_row(
    ws_mood: gspread.Worksheet,
    date_str: str,
    summary: str,
    overwrite: bool,
) -> None:
    """Sync Market_Mood row for date_str preserving row-indexed formulas (1-2 API writes)."""
    existing = retry_sheets_call(ws_mood.get_all_values)
    data_rows = existing[1:] if len(existing) > 1 else []
    matching_indices = [
        i for i, row in enumerate(data_rows, start=2) if row and row[0] == date_str
    ]

    if matching_indices and not overwrite:
        print(f"Market_Mood already has data for {date_str}; skipping.")
        return

    if not matching_indices:
        next_row = len(existing) + 1
        mood_row = _build_mood_row(next_row, date_str, summary)
        retry_sheets_call(ws_mood.append_rows, [mood_row], value_input_option="USER_ENTERED")
        print(f"Appended Market_Mood row {next_row} for {date_str}.")
        return

    if len(matching_indices) == 1:
        row_num = matching_indices[0]
        mood_row = _build_mood_row(row_num, date_str, summary)
        retry_sheets_call(
            ws_mood.update,
            range_name=f"A{row_num}:E{row_num}",
            values=[mood_row],
            value_input_option="USER_ENTERED",
        )
        print(f"Updated Market_Mood row {row_num} for {date_str}.")
        return

    # Multiple existing rows for date_str: compact in memory and rebuild row-indexed formulas
    kept_rows = [row for row in data_rows if not row or row[0] != date_str]
    final_rows = [
        _build_mood_row(idx, row[0] if row else "", row[1] if len(row) > 1 else "")
        for idx, row in enumerate(kept_rows, start=2)
    ]
    final_rows.append(_build_mood_row(len(final_rows) + 2, date_str, summary))

    retry_sheets_call(
        ws_mood.update,
        range_name=f"A2:E{len(final_rows) + 1}",
        values=final_rows,
        value_input_option="USER_ENTERED",
    )
    if len(data_rows) > len(final_rows):
        clear_start = len(final_rows) + 2
        clear_end = len(data_rows) + 1
        retry_sheets_call(ws_mood.batch_clear, [f"A{clear_start}:E{clear_end}"])
    print(f"Replaced {len(matching_indices)} Market_Mood row(s) for {date_str}.")


def ensure_weekly_audit_row(sh: gspread.Spreadsheet, date_str: str) -> None:
    d = datetime.date.fromisoformat(date_str)
    week_start = d - datetime.timedelta(days=d.weekday())  # Monday
    week_end = week_start + datetime.timedelta(days=6)     # Sunday
    ws_start_str = week_start.isoformat()
    ws_end_str = week_end.isoformat()

    ws = retry_sheets_call(sh.worksheet, "Weekly_Audit")
    existing_starts = set(retry_sheets_call(ws.col_values, 2)[4:])  # Column B, starting Row 5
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
    retry_sheets_call(ws.insert_row, row_values, index=r, value_input_option="USER_ENTERED")
    print(f"Inserted new Weekly_Audit row at Row {r} for {ws_start_str} to {ws_end_str}.")


def ensure_monthly_audit_row(sh: gspread.Spreadsheet, date_str: str) -> None:
    d = datetime.date.fromisoformat(date_str)
    month_label = d.strftime("%Y-%m")
    start_date = d.replace(day=1)
    if d.month == 12:
        end_date = d.replace(year=d.year + 1, month=1, day=1) - datetime.timedelta(days=1)
    else:
        end_date = d.replace(month=d.month + 1, day=1) - datetime.timedelta(days=1)

    ws = retry_sheets_call(sh.worksheet, "Monthly_Audit")
    existing_months = set(retry_sheets_call(ws.col_values, 2)[4:])  # Column B, starting Row 5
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
    retry_sheets_call(ws.insert_row, row_values, index=r, value_input_option="USER_ENTERED")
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

    ws = retry_sheets_call(sh.worksheet, "Quarterly_Audit")
    existing_quarters = set(retry_sheets_call(ws.col_values, 2)[4:])  # Column B, starting Row 5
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
    retry_sheets_call(ws.insert_row, row_values, index=r, value_input_option="USER_ENTERED")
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
    sh = retry_sheets_call(gc.open_by_key, os.environ["GOOGLE_SHEET_ID"])

    # 1. Sync Stock_Mentions (1-2 write requests); keep A:G frozen, append H:I
    ws_stocks = retry_sheets_call(sh.worksheet, "Stock_Mentions")
    stock_rows = [
        [
            date_str,
            s.get("ticker_or_company", ""),
            s.get("channel", ""),
            s.get("stance", ""),
            s.get("target_or_levels", "N/A"),
            s.get("rationale", ""),
            s.get("noise_vs_signal", ""),
            s.get("anchor_or_panelist") or "N/A",
            s.get("asset_class", ""),
        ]
        for s in (normalize_keys(item) for item in digest.get("panelist_stock_mentions", []))
    ]
    sync_tab_rows(ws_stocks, date_str, stock_rows, overwrite, "Stock_Mentions")

    # 2. Sync Macro_Catalysts (1-2 write requests)
    ws_macro = retry_sheets_call(sh.worksheet, "Macro_Catalysts")
    macro_rows = [
        [
            date_str,
            c.get("headline", ""),
            c.get("impact", ""),
            c.get("details", ""),
        ]
        for c in (normalize_keys(item) for item in digest.get("macro_and_corporate_catalysts", []))
    ]
    sync_tab_rows(ws_macro, date_str, macro_rows, overwrite, "Macro_Catalysts")

    # 3. Sync Market_Mood (1-2 write requests)
    ws_mood = retry_sheets_call(sh.worksheet, "Market_Mood")
    sync_market_mood_row(ws_mood, date_str, digest.get("market_mood_summary", ""), overwrite)

    # 4. Auto-insert new period rows at Row 5 (latest on top) if needed
    ensure_weekly_audit_row(sh, date_str)
    ensure_monthly_audit_row(sh, date_str)
    ensure_quarterly_audit_row(sh, date_str)


if __name__ == "__main__":
    main()
