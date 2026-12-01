"""
Google Sheets CSV reader module for Smart Money 200 DMA Paper Trading Engine.
Reads unified single Google Sheet containing 757+ stocks with technical indicators,
moving averages (50 DMA, 200 DMA), liquidity metrics, and DMA cross signals.
"""
import csv
import io
import re
import urllib.request
import urllib.error
from datetime import datetime
from typing import List, Dict, Any, Tuple, Optional
from .config import load_config
from .database import log_event, add_watchlist_items

# Default Unified Google Sheet ID (configurable via config.json)
DEFAULT_SHEET_ID = "1_rWhyap8gO-u8ehP1vDCiad-RwnFjGBCn2R5qiis4_A"

GVIZ_URL_TEMPLATE = "https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?tqx=out:csv&gid={gid}"
EXPORT_URL_TEMPLATE = "https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"


def parse_number(val: Any) -> float:
    """Safely extracts float from string with currencies, commas, percentages, etc."""
    if isinstance(val, (int, float)):
        return float(val)
    if not val:
        return 0.0
    text = str(val).replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").replace("%", "").strip()
    match = re.search(r"[-+]?\d*\.?\d+", text)
    if match:
        try:
            return float(match.group(0))
        except ValueError:
            return 0.0
    return 0.0


# Known ticker aliases mapping shorthand sheet names or numeric codes to valid NSE/BSE tickers
SYMBOL_ALIASES = {
    "SUPREME": "SUPREMEIND.NS",
    "SUPREME.NS": "SUPREMEIND.NS",
    "SUNDARAM": "SUNDARMFIN.NS",
    "SUNDARAM.NS": "SUNDARMFIN.NS",
    "RAJOO": "RAJOOENG.NS",
    "RAJOO.NS": "RAJOOENG.NS",
    "522257": "RAJOOENG.NS",
    "522257.NS": "RAJOOENG.NS",
    "522257.BO": "RAJOOENG.NS",
    "JINDAL": "JINDALPHOT.NS",
    "JINDAL.NS": "JINDALPHOT.NS",
    "AJANTA": "519216.BO",
    "AJANTA.NS": "519216.BO",
    "ANSAL": "ANSALBUIL.BO",
    "ANSAL.NS": "ANSALBUIL.BO",
    "512068": "DECNGOLD.BO",
    "512068.BO": "DECNGOLD.BO",
    "544467": "NSDL.BO",
    "544467.BO": "NSDL.BO",
    "544783": "E2E.BO",
    "544783.BO": "E2E.BO",
    "GSPL": "GSPLTRANS.NS",
    "GSPL.NS": "GSPLTRANS.NS",
}

def clean_sheet_symbol(raw_symbol: str) -> str:
    """
    Normalizes sheet symbol to NSE/BSE ticker format.
    Resolves known aliases and formats numeric BSE codes properly.
    """
    clean = str(raw_symbol).strip()
    if not clean:
        return ""
    
    # Remove 'NSE:' or 'BSE:' prefix
    if ":" in clean:
        clean = clean.split(":", 1)[1]
    
    clean = clean.strip().upper()
    if not clean:
        return ""
    
    # Check alias map
    if clean in SYMBOL_ALIASES:
        return SYMBOL_ALIASES[clean]
    clean_ns = f"{clean}.NS"
    if clean_ns in SYMBOL_ALIASES:
        return SYMBOL_ALIASES[clean_ns]

    # Numeric symbols are standard BSE scrip codes
    if clean.isdigit():
        return f"{clean}.BO"
        
    if not clean.endswith(".NS") and not clean.endswith(".BO"):
        return f"{clean}.NS"
    return clean


def fetch_sheet_csv(sheet_id: str, gid: int = 0) -> Tuple[bool, str, str]:
    """
    Downloads public Google Sheet as CSV text.
    First tries Google Visualization CSV endpoint (which evaluates all formulas),
    with fallback to standard /export?format=csv.
    Returns (success, message, csv_text).
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) PaperTradingBot/2.0"}

    # 1. Try GViz CSV endpoint (guarantees dynamic formula columns are evaluated)
    gviz_url = GVIZ_URL_TEMPLATE.format(sheet_id=sheet_id, gid=gid)
    try:
        req = urllib.request.Request(gviz_url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as response:
            csv_text = response.read().decode("utf-8", errors="ignore")
            if csv_text and len(csv_text) >= 100:
                return True, "OK (GViz)", csv_text
    except Exception as gviz_err:
        log_event("DEBUG", f"GViz CSV fetch failed ({gviz_err}), attempting standard export URL...")

    # 2. Fallback to standard export URL
    export_url = EXPORT_URL_TEMPLATE.format(sheet_id=sheet_id, gid=gid)
    try:
        req = urllib.request.Request(export_url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as response:
            csv_text = response.read().decode("utf-8", errors="ignore")
            if not csv_text or len(csv_text) < 50:
                return False, f"Empty or too-small response from sheet {sheet_id}", ""
            return True, "OK (Standard Export)", csv_text
    except urllib.error.HTTPError as e:
        return False, f"HTTP error fetching sheet {sheet_id}: {e.code} {e.reason}", ""
    except urllib.error.URLError as e:
        return False, f"URL error fetching sheet {sheet_id}: {e.reason}", ""
    except Exception as e:
        return False, f"Error fetching sheet {sheet_id}: {str(e)}", ""


def parse_combined_sheet(
    csv_text: str,
    gc_crossover_symbols: Optional[Dict[str, Dict[str, Any]]] = None,
    symbol_overrides: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """
    Parses single unified Google Sheet CSV.
    Expected columns: Symbol, Stock Name, Current Price (₹), Volume, 1 Month Avg Volume,
                     Vol. %, 5 DMA, 10 DMA, 20 DMA, 50 DMA (₹), 100 DMA, 200 DMA (₹),
                     52W High (₹), 52W Low (₹), DMA Signal, Last 5 Trading Session High (₹), Trigger, Stop Loss

    Applies trading logic:
    - Filters: CMP > min_stock_price (₹20), 1M Avg Volume >= min_1m_avg_volume (10,000), Vol. % >= 50%
    - Rule A (200 DMA + 1%): CMP >= 200 DMA, CMP >= 50 DMA, CMP <= 200 DMA + 5%
    - Rule B (Death Cross -> Golden Cross): If DMA Signal flipped from Death Cross to Golden Cross
      within the last 5 trading sessions, bypasses the 5% cap and sets trigger_price = Last 5 Trading Session High (₹).
    - Custom Trigger: Custom Trigger from sheet overrides if specified.
    """
    cfg = load_config()
    buffer_pct = cfg.get("trigger_buffer_pct", 1.0)
    max_buffer_pct = cfg.get("max_breakout_buffer_pct", 5.0)
    require_50_dma = cfg.get("require_above_50_dma", True)
    min_price = cfg.get("min_stock_price", 20.0)
    min_volume = cfg.get("min_1m_avg_volume", 10000.0)
    min_vol_pct = cfg.get("min_volume_pct", 50.0)
    only_above_200 = cfg.get("only_above_200_dma", True)
    today_str = datetime.now().strftime("%Y-%m-%d")
    gc_map = gc_crossover_symbols or {}
    overrides = symbol_overrides or {}
    results = []

    reader = csv.DictReader(io.StringIO(csv_text))

    for raw_row in reader:
        try:
            # Clean keys by stripping spaces
            row = {k.strip(): v.strip() for k, v in raw_row.items() if k}

            raw_symbol = row.get("Symbol", "")
            if not raw_symbol:
                continue

            symbol = clean_sheet_symbol(raw_symbol)
            symbol = overrides.get(symbol, symbol)
            if not symbol:
                continue

            stock_name = row.get("Stock Name", "") or raw_symbol

            # Current market price & moving averages
            cmp_val = parse_number(row.get("Current Price (₹)") or row.get("Current Price") or row.get("CMP"))
            dma_200 = parse_number(row.get("200 DMA (₹)") or row.get("200 DMA"))
            dma_50 = parse_number(row.get("50 DMA (₹)") or row.get("50 DMA"))
            volume = parse_number(row.get("Volume"))
            avg_vol_1m = parse_number(row.get("1 Month Avg Volume"))
            vol_pct = parse_number(row.get("Vol. %") or row.get("Vol %") or row.get("Volume %"))
            if vol_pct <= 0 and volume > 0 and avg_vol_1m > 0:
                vol_pct = round((volume / avg_vol_1m) * 100.0, 2)
            dma_signal = str(row.get("DMA Signal", "")).strip()
            prev_dma_signal = str(row.get("Prev DMA Signal", "")).strip()
            last_5_high = parse_number(
                row.get("Last 5 Trading Session High (₹)")
                or row.get("Last 5 Trading Session High")
                or row.get("5D High")
            )

            # Custom Trigger and Stop Loss from Google Sheet
            raw_trig_str = str(row.get("Trigger", "")).strip()
            sheet_trig_val = parse_number(raw_trig_str) if raw_trig_str else 0.0

            raw_sl_str = str(row.get("Stop Loss", "")).strip()
            sheet_sl_val = parse_number(raw_sl_str) if raw_sl_str else 0.0

            is_gc_crossover = (
                "golden" in dma_signal.lower()
                and (
                    symbol in gc_map
                    or "death" in prev_dma_signal.lower()
                )
                and last_5_high > 0
            )
            gc_trigger_date = ""
            is_golden = False

            # If user explicitly specifies a trigger price in the sheet, prioritize it
            if sheet_trig_val > 0:
                trigger_price = round(sheet_trig_val, 2)
                section = "above_200_dma"
            elif is_gc_crossover:
                # Death Cross -> Golden Cross rule: trigger above Last 5 Trading Session High, bypass 5% cap
                if cmp_val <= 0:
                    continue
                trigger_price = round(last_5_high, 2)
                section = "above_200_dma"
                is_golden = True
                gc_trigger_date = str((gc_map.get(symbol) or {}).get("golden_cross_date") or today_str)
            else:
                if cmp_val <= 0 or dma_200 <= 0:
                    continue

                # Trend condition: Above 200 DMA
                is_above_200 = (cmp_val >= dma_200)
                section = "above_200_dma" if is_above_200 else "below_200_dma"

                if only_above_200 and section == "below_200_dma":
                    continue

                # Option 4: Trend Alignment — CMP must be >= 50 DMA
                if require_50_dma and dma_50 > 0 and cmp_val < dma_50:
                    continue

                # Option 1: Fresh Breakout Zone — CMP must NOT be overextended above 200 DMA (default max 5%)
                if max_buffer_pct > 0 and cmp_val > round(dma_200 * (1 + (max_buffer_pct / 100.0)), 2):
                    continue

                # Breakout trigger price: 200 DMA + 1% buffer
                trigger_price = round(dma_200 * (1 + (buffer_pct / 100.0)), 2)

            # Strict Filter 1: Ignore penny stocks (CMP <= 20)
            if cmp_val <= min_price:
                continue

            # Strict Filter 2: Ignore illiquid stocks (1-Month Avg Daily Volume < 10,000)
            if avg_vol_1m > 0 and avg_vol_1m < min_volume:
                continue

            # Strict Filter 3: Volume Participation — Avoid stocks where Today's Vol. % < 50%
            has_vol_pct_col = any(k in row for k in ["Vol. %", "Vol %", "Volume %"])
            if min_vol_pct > 0 and (has_vol_pct_col or vol_pct > 0) and vol_pct < min_vol_pct:
                continue

            results.append({
                "report_date": today_str,
                "stock_name": stock_name,
                "symbol": symbol,
                "section": section,
                "cmp_report": cmp_val,
                "dma_200": dma_200,
                "dma_50": dma_50,
                "trigger_price": trigger_price,
                "sheet_trigger": round(sheet_trig_val, 2) if sheet_trig_val > 0 else None,
                "sheet_stop_loss": round(sheet_sl_val, 2) if sheet_sl_val > 0 else None,
                "sheet_stop_loss_raw": raw_sl_str if raw_sl_str else None,
                "avg_volume_1m": avg_vol_1m,
                "volume_today": volume,
                "vol_pct": vol_pct,
                "golden_cross": 1 if is_golden else 0,
                "last_5_high": round(last_5_high, 2) if last_5_high > 0 else 0.0,
                "dma_signal": dma_signal,
                "gc_trigger_date": gc_trigger_date,
            })
        except Exception:
            continue

    return results


def extract_sheet_universe(csv_text: str) -> List[Dict[str, Any]]:
    """
    Extracts all NSE symbols and BSE scrip codes from Column A of the Google Sheet,
    plus DMA Signal and Last 5 Trading Session High when present.
    Works whether Column A has a header ('Symbol') or is a plain list of tickers/codes.
    """
    items: List[Dict[str, Any]] = []
    seen = set()
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)
    if not rows:
        return items

    header_tokens = {"symbol", "ticker", "stock", "stock symbol", "nse/bse", "code"}
    start_idx = 0
    first_cell = (rows[0][0] or "").strip().lower()
    stock_name_col = None
    dma_signal_col = None
    last_5_high_col = None
    dma_50_col = None
    dma_200_col = None

    if first_cell in header_tokens:
        start_idx = 1
        for idx, col in enumerate(rows[0]):
            c = (col or "").strip().lower()
            if c in {"stock name", "company", "name", "company name"}:
                stock_name_col = idx
            elif c in {"dma signal", "signal"}:
                dma_signal_col = idx
            elif c in {"last 5 trading session high (₹)", "last 5 trading session high", "5d high"}:
                last_5_high_col = idx
            elif c in {"50 dma (₹)", "50 dma"}:
                dma_50_col = idx
            elif c in {"200 dma (₹)", "200 dma"}:
                dma_200_col = idx

    for row in rows[start_idx:]:
        if not row:
            continue
        raw_sym = (row[0] or "").strip()
        if not raw_sym or raw_sym.lower() in header_tokens:
            continue
        sym = clean_sheet_symbol(raw_sym)
        if not sym or sym in seen:
            continue
        seen.add(sym)
        stock_name = (row[stock_name_col] or "").strip() if (stock_name_col is not None and len(row) > stock_name_col) else raw_sym
        dma_sig = (row[dma_signal_col] or "").strip() if (dma_signal_col is not None and len(row) > dma_signal_col) else ""
        last_5_high = parse_number(row[last_5_high_col]) if (last_5_high_col is not None and len(row) > last_5_high_col) else 0.0
        dma_50 = parse_number(row[dma_50_col]) if (dma_50_col is not None and len(row) > dma_50_col) else 0.0
        dma_200 = parse_number(row[dma_200_col]) if (dma_200_col is not None and len(row) > dma_200_col) else 0.0
        items.append({
            "symbol": sym,
            "raw_symbol": raw_sym,
            "stock_name": stock_name or raw_sym,
            "dma_signal": dma_sig,
            "last_5_high": last_5_high,
            "dma_50": dma_50,
            "dma_200": dma_200,
        })
    return items


def _detect_initial_gc_crossovers(
    universe_items: List[Dict[str, Any]],
    existing_signals: Dict[str, Dict[str, Any]],
    max_sessions: int = 5,
) -> None:
    """
    On initial seed (when a symbol has no prior dma_signal in sheet_universe),
    checks Yahoo Finance 50 SMA vs 200 SMA over the last ~6 sessions for any Golden Cross
    stock whose 50 DMA is within 5% of 200 DMA, and sets golden_cross_date if crossed recently.
    """
    to_check = []
    for it in universe_items:
        sym = it["symbol"]
        if (existing_signals.get(sym) or {}).get("dma_signal"):
            continue  # Already tracked in DB history
        if "golden" not in str(it.get("dma_signal") or "").lower():
            continue
        d50 = float(it.get("dma_50") or 0.0)
        d200 = float(it.get("dma_200") or 0.0)
        if d200 > 0 and abs(d50 - d200) / d200 <= 0.05:
            to_check.append(it)

    if not to_check:
        return

    try:
        import yfinance as yf
        syms = [it["symbol"] for it in to_check]
        df = yf.download(tickers=syms, period="1y", interval="1d", progress=False, group_by="ticker", threads=True)
        if df.empty:
            return
        for it in to_check:
            sym = it["symbol"]
            try:
                t_df = df if len(syms) == 1 else (df[sym] if hasattr(df.columns, "levels") and sym in df.columns.levels[0] else None)
                if t_df is None or "Close" not in t_df.columns:
                    continue
                closes = t_df["Close"].dropna()
                if len(closes) < 205:
                    continue
                sma50 = closes.rolling(50).mean()
                sma200 = closes.rolling(200).mean()
                diff = (sma50 - sma200).dropna()
                recent = diff.iloc[-(max_sessions + 1):]
                if len(recent) < 2:
                    continue
                # Find if diff transitioned from <= 0 to > 0 within the last max_sessions bars
                for i in range(1, len(recent)):
                    if float(recent.iloc[i - 1]) <= 0 and float(recent.iloc[i]) > 0:
                        it["golden_cross_date"] = str(recent.index[i].date())
                        break
            except Exception:
                continue
    except Exception:
        pass


def _resolve_sheet_tickers_with_yfinance(universe_items: List[Dict[str, str]]) -> Dict[str, str]:
    """
    Verifies numeric BSE codes (.BO) or unresolved tickers via Yahoo Finance and maps any
    non-resolving ticker (e.g. 512068.BO -> DECNGOLD.BO) using yfinance Search.
    Returns mapping of old_symbol -> resolved_symbol.
    """
    overrides: Dict[str, str] = {}
    candidates = [it for it in universe_items if it["symbol"].endswith(".BO") or it["raw_symbol"].strip().isdigit()]
    if not candidates:
        return overrides

    try:
        import yfinance as yf
        check_syms = [it["symbol"] for it in candidates]
        df = yf.download(tickers=check_syms, period="5d", progress=False, group_by="ticker", threads=True)
        for it in candidates:
            sym = it["symbol"]
            has_data = False
            try:
                if len(check_syms) == 1:
                    has_data = "Close" in df.columns and not df["Close"].dropna().empty
                elif hasattr(df.columns, "levels") and sym in df.columns.levels[0]:
                    has_data = not df[sym]["Close"].dropna().empty
            except Exception:
                has_data = False

            if not has_data:
                query = it.get("stock_name") or it.get("raw_symbol")
                if not query:
                    continue
                try:
                    quotes = yf.Search(query).quotes or []
                    for q in quotes:
                        q_sym = (q.get("symbol") or "").strip().upper()
                        if q_sym.endswith(".BO") or q_sym.endswith(".NS"):
                            overrides[sym] = q_sym
                            break
                except Exception:
                    pass
    except Exception:
        pass
    return overrides


def _build_candidates_from_yfinance(missing_items: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    """
    For any Column A symbols that have no CMP/200 DMA data in the Google Sheet,
    computes CMP, 50 DMA, 200 DMA, and 1M avg volume via Yahoo Finance and applies Portfolio 1 rules.
    """
    if not missing_items:
        return []
    cfg = load_config()
    buffer_pct = cfg.get("trigger_buffer_pct", 1.0)
    max_buffer_pct = cfg.get("max_breakout_buffer_pct", 5.0)
    require_50_dma = cfg.get("require_above_50_dma", True)
    min_price = cfg.get("min_stock_price", 20.0)
    min_volume = cfg.get("min_1m_avg_volume", 10000.0)
    min_vol_pct = cfg.get("min_volume_pct", 50.0)
    only_above_200 = cfg.get("only_above_200_dma", True)
    today_str = datetime.now().strftime("%Y-%m-%d")

    enriched: List[Dict[str, Any]] = []
    try:
        import yfinance as yf
        syms = [it["symbol"] for it in missing_items]
        df = yf.download(tickers=syms, period="1y", interval="1d", progress=False, group_by="ticker", threads=True)
        if df.empty:
            return enriched

        for it in missing_items:
            sym = it["symbol"]
            try:
                t_df = df if len(syms) == 1 else (df[sym] if hasattr(df.columns, "levels") and sym in df.columns.levels[0] else None)
                if t_df is None or "Close" not in t_df.columns:
                    continue
                closes = t_df["Close"].dropna()
                vols = t_df["Volume"].dropna() if "Volume" in t_df.columns else None
                if len(closes) < 50:
                    continue
                cmp_val = round(float(closes.iloc[-1]), 2)
                dma_50 = round(float(closes.tail(50).mean()), 2)
                dma_200 = round(float(closes.tail(200).mean()), 2) if len(closes) >= 200 else round(float(closes.mean()), 2)
                avg_vol_1m = round(float(vols.tail(21).mean()), 0) if (vols is not None and len(vols) > 0) else 0.0
                vol_today = round(float(vols.iloc[-1]), 0) if (vols is not None and len(vols) > 0) else 0.0
                vol_pct = round((vol_today / avg_vol_1m) * 100.0, 2) if avg_vol_1m > 0 else 0.0

                if cmp_val <= min_price or dma_200 <= 0:
                    continue
                section = "above_200_dma" if cmp_val >= dma_200 else "below_200_dma"
                if only_above_200 and section == "below_200_dma":
                    continue
                if require_50_dma and cmp_val < dma_50:
                    continue
                if max_buffer_pct > 0 and cmp_val > round(dma_200 * (1 + (max_buffer_pct / 100.0)), 2):
                    continue
                if avg_vol_1m > 0 and avg_vol_1m < min_volume:
                    continue
                if min_vol_pct > 0 and vol_pct > 0 and vol_pct < min_vol_pct:
                    continue

                enriched.append({
                    "report_date": today_str,
                    "stock_name": it.get("stock_name") or sym,
                    "symbol": sym,
                    "section": section,
                    "cmp_report": cmp_val,
                    "dma_200": dma_200,
                    "dma_50": dma_50,
                    "trigger_price": round(dma_200 * (1 + (buffer_pct / 100.0)), 2),
                    "sheet_trigger": None,
                    "sheet_stop_loss": None,
                    "sheet_stop_loss_raw": None,
                    "avg_volume_1m": avg_vol_1m,
                    "volume_today": vol_today,
                    "vol_pct": vol_pct,
                    "golden_cross": 0,
                    "dma_signal": ""
                })
            except Exception:
                continue
    except Exception:
        pass
    return enriched


def fetch_and_process_sheets() -> Tuple[bool, str, List[Dict[str, Any]]]:
    """
    Main entry point for Google Sheets ingestion.
    1. Fetches unified single Google Sheet as CSV.
    2. Extracts the full Column A stock universe (NSE symbols & BSE codes) and saves to sheet_universe.
    3. Parses candidate stocks for Portfolio 1 (enriching symbols with missing sheet metrics via yfinance).
    4. Expires any PENDING stocks in Portfolio 1 & Portfolio 2 that are no longer in Column A.
    5. Checks open holdings against sheet Stop Loss — triggers immediate exit & Telegram alert if hit!
    6. Dispatches evening watchlist notification (email + Telegram) once per day.
    Returns (success, message, candidates).
    """
    cfg = load_config()
    sheet_id = cfg.get("google_sheet_id") or cfg.get("google_sheet_id_1") or DEFAULT_SHEET_ID
    today_str = datetime.now().strftime("%Y-%m-%d")

    # 1. Fetch Google Sheet CSV
    ok, msg, csv_text = fetch_sheet_csv(sheet_id)
    if not ok:
        log_event("ERROR", f"Failed to fetch Google Sheet ({sheet_id}): {msg}")
        return False, f"Google Sheet fetch failed: {msg}", []

    # 2. Extract Column A master stock list and resolve any unmapped BSE numeric codes
    universe_items = extract_sheet_universe(csv_text)
    overrides = _resolve_sheet_tickers_with_yfinance(universe_items)
    if overrides:
        for it in universe_items:
            if it["symbol"] in overrides:
                it["symbol"] = overrides[it["symbol"]]

    from .database import (
        replace_sheet_universe, expire_unlisted_watchlist_items,
        expire_unlisted_p2_watchlist_items, get_sheet_universe_signal_map,
        get_active_gc_crossover_symbols
    )
    existing_signals = get_sheet_universe_signal_map()
    _detect_initial_gc_crossovers(universe_items, existing_signals, max_sessions=5)
    universe_symbols = replace_sheet_universe(universe_items, max_gc_sessions=5)
    gc_crossover_map = get_active_gc_crossover_symbols(max_sessions=5)
    if gc_crossover_map:
        log_event("INFO", f"Golden Cross Watch (Death->Golden <=5 sessions): {', '.join(gc_crossover_map.keys())}")
    log_event("INFO", f"Google Sheets Universe: Synced {len(universe_symbols)} stocks from Column A.")

    # 3. Parse Portfolio 1 candidates (plus yfinance fallback for rows that only list symbols in Col A)
    candidates = parse_combined_sheet(csv_text, gc_crossover_symbols=gc_crossover_map, symbol_overrides=overrides)

    # Check which symbols in Column A lacked CMP/200 DMA columns in the sheet
    rows_with_metrics = set()
    try:
        for raw_row in csv.DictReader(io.StringIO(csv_text)):
            row = {k.strip(): v.strip() for k, v in raw_row.items() if k}
            raw_sym = row.get("Symbol", "")
            if not raw_sym:
                continue
            sym = clean_sheet_symbol(raw_sym)
            sym = overrides.get(sym, sym)
            cmp_v = parse_number(row.get("Current Price (₹)") or row.get("Current Price") or row.get("CMP"))
            dma_v = parse_number(row.get("200 DMA (₹)") or row.get("200 DMA"))
            if cmp_v > 0 and dma_v > 0:
                rows_with_metrics.add(sym)
    except Exception:
        pass

    missing_metric_items = [it for it in universe_items if it["symbol"] not in rows_with_metrics]
    if missing_metric_items:
        candidates.extend(_build_candidates_from_yfinance(missing_metric_items))

    # Clean up both watchlists so trades are ONLY taken from the current Column A list
    expired_p2 = expire_unlisted_p2_watchlist_items(universe_symbols)
    if expired_p2 > 0:
        log_event("INFO", f"Portfolio 2 cleanup: Expired {expired_p2} stocks removed from Google Sheet.")

    if not candidates:
        expired_p1 = expire_unlisted_watchlist_items(universe_symbols)
        log_event("INFO", f"Google Sheet fetched ({len(universe_symbols)} stocks in Col A), but 0 stocks matched Portfolio 1 200 DMA screening filters (expired {expired_p1} old items).")
        return True, f"Synced {len(universe_symbols)} stocks from Column A; 0 matched Portfolio 1 breakout filters right now.", []

    # 4. Sort candidates: Custom Triggers first, then nearest to trigger price (proximity)
    custom_trig_count = sum(1 for c in candidates if c.get("sheet_trigger"))
    dma_trig_count = len(candidates) - custom_trig_count
    candidates.sort(key=lambda x: (
        not bool(x.get("sheet_trigger")),   # Explicit custom triggers highest priority
        0 if x["section"] == "above_200_dma" else 1,
        abs(x["cmp_report"] - x["trigger_price"]) / (x["trigger_price"] or 1.0), # Nearest to trigger first
        x["symbol"]
    ))

    # 5. Add to watchlist DB & expire non-qualifying PENDING items
    added = add_watchlist_items(candidates)
    active_symbols = [c["symbol"] for c in candidates]
    expired_count = expire_unlisted_watchlist_items(active_symbols)
    if expired_count > 0:
        log_event("INFO", f"Watchlist cleanup: Expired {expired_count} stocks no longer meeting screening rules or removed from sheet.")
    log_event("INFO", f"Google Sheets: Parsed {len(candidates)} candidate stocks ({custom_trig_count} custom triggers, {dma_trig_count} 200 DMA + 1% triggers). {added} new added to watchlist.")

    # 5. Check if any currently open position has an indicated Stop Loss in the sheet
    try:
        from .database import get_open_positions, update_position_stop_loss
        from .trading_engine import execute_stop_loss_exit
        from .market_data import fetch_market_quotes

        open_positions = get_open_positions()
        if open_positions:
            candidate_map = {c["symbol"]: c for c in candidates}
            symbols_to_check = [p["symbol"] for p in open_positions if p["symbol"] in candidate_map]
            live_quotes = fetch_market_quotes(symbols_to_check) if symbols_to_check else {}

            for pos in open_positions:
                pos_sym = pos["symbol"]
                sheet_item = candidate_map.get(pos_sym)
                if not sheet_item:
                    continue

                raw_sl = sheet_item.get("sheet_stop_loss_raw")
                sl_num = sheet_item.get("sheet_stop_loss")
                if not raw_sl and not sl_num:
                    continue

                q = live_quotes.get(pos_sym, {})
                cmp_val = q.get("price") or pos.get("current_price") or pos.get("buy_price")
                is_exit_signal = str(raw_sl).strip().upper() in ["EXIT", "SL", "SELL", "CLOSE", "HIT", "STOP LOSS", "STOPLOSS"]

                if is_exit_signal or (sl_num and sl_num > 0 and cmp_val <= sl_num):
                    execute_stop_loss_exit(pos, cmp_val, exit_reason="STOP_LOSS_HIT")
                    log_event("TRADE", f"🛑 Position {pos_sym} closed due to Google Sheet Stop-Loss indicator: {raw_sl or sl_num}")
                elif sl_num and sl_num > 0 and sl_num != pos.get("stop_loss"):
                    update_position_stop_loss(pos["id"], sl_num)
                    log_event("INFO", f"Updated Stop-Loss on holding {pos_sym} to ₹{sl_num:.2f} based on Google Sheet.")
    except Exception as sl_check_err:
        log_event("WARNING", f"Error checking holdings against sheet stop loss: {sl_check_err}")

    # 5. Dispatch evening watchlist notification (email + Telegram) — ONCE PER DAY
    from .database import is_notification_sent, record_notification_sent
    already_sent = is_notification_sent(today_str, "EVENING_WATCHLIST")

    if not already_sent:
        try:
            from .notifier import send_evening_watchlist_email, notify_evening_watchlist_telegram
            send_evening_watchlist_email(candidates)
            notify_evening_watchlist_telegram(candidates)
            record_notification_sent(today_str, "EVENING_WATCHLIST", f"Sent for {len(candidates)} candidate stocks ({custom_trig_count} custom triggers, {dma_trig_count} 200 DMA + 1% triggers)")
            log_event("INFO", f"Evening candidate watchlist notification dispatched for {today_str}.")
        except Exception as notify_err:
            log_event("WARNING", f"Evening watchlist notification dispatch warning: {notify_err}")
    else:
        log_event("INFO", f"Evening candidate watchlist for {today_str} already dispatched today. Skipping duplicate notifications.")

    return True, f"Successfully fetched {len(candidates)} candidate stocks from Google Sheets. {added} added to watchlist ({custom_trig_count} custom triggers, {dma_trig_count} 200 DMA + 1% triggers).", candidates


def parse_bull_run_sheet(
    csv_text: str,
    universe_name_map: Dict[str, str],
) -> List[Dict[str, Any]]:
    """
    Parses the 'Stocks In Bull Run' tab (gid=27029997):
      Columns: Stocks In Bull Run Stock Name, CMP, Differance from 200 DMA,
               Trigger Price for GTT, Last 5 Trading Session High, Signal
    - Only includes stocks matched in sheet_universe (master stock list).
    - Sets must_buy=1 if Signal contains 'Must Buy'.
    - Sets trigger_price = Trigger Price for GTT (buying when CMP > Trigger Price for GTT).
    """
    def _norm(s: str) -> str:
        return "".join(c for c in s.lower().replace("&", "and") if c.isalnum())

    cfg = load_config()
    min_price = cfg.get("min_stock_price", 20.0)
    today_str = datetime.now().strftime("%Y-%m-%d")
    results: List[Dict[str, Any]] = []
    seen = set()

    reader = csv.DictReader(io.StringIO(csv_text))
    for raw_row in reader:
        try:
            row = {k.strip(): v.strip() for k, v in raw_row.items() if k}
            raw_name = (
                row.get("Stocks In Bull Run Stock Name")
                or row.get("Stock Name")
                or row.get("Symbol")
                or ""
            ).strip()
            if not raw_name:
                continue

            symbol = universe_name_map.get(_norm(raw_name))
            if not symbol or symbol in seen:
                continue
            seen.add(symbol)

            cmp_val = parse_number(row.get("CMP") or row.get("Current Price (₹)") or row.get("Current Price"))
            gtt_trigger = parse_number(row.get("Trigger Price for GTT") or row.get("Trigger"))
            last_5_high = parse_number(row.get("Last 5 Trading Session High") or row.get("Last 5 Trading Session High (₹)"))
            signal_str = str(row.get("Signal", "")).strip()
            is_must_buy = "must buy" in signal_str.lower()

            if cmp_val <= min_price:
                continue
            if not is_must_buy and gtt_trigger <= 0:
                continue

            trigger_price = round(gtt_trigger, 2) if gtt_trigger > 0 else round(cmp_val, 2)
            results.append({
                "report_date": today_str,
                "stock_name": raw_name,
                "symbol": symbol,
                "section": "above_200_dma",
                "cmp_report": cmp_val,
                "dma_200": 0.0,
                "dma_50": 0.0,
                "trigger_price": trigger_price,
                "sheet_trigger": trigger_price,
                "sheet_stop_loss": None,
                "sheet_stop_loss_raw": None,
                "avg_volume_1m": 0.0,
                "volume_today": 0.0,
                "vol_pct": 0.0,
                "golden_cross": 0,
                "last_5_high": round(last_5_high, 2) if last_5_high > 0 else 0.0,
                "dma_signal": signal_str,
                "gc_trigger_date": "",
                "must_buy": 1 if is_must_buy else 0,
                "source": "bull_run",
            })
        except Exception:
            continue
    return results


def fetch_and_process_bull_run_sheet() -> Tuple[bool, str, List[Dict[str, Any]]]:
    """
    Morning 9:30 AM IST sync for the 'Stocks In Bull Run' tab (gid=27029997).
    Only matches stocks present in sheet_universe, adds GTT trigger & Must Buy candidates
    into watchlist (source='bull_run'), and expires old bull_run entries not in the tab.
    """
    cfg = load_config()
    sheet_id = cfg.get("google_sheet_id") or cfg.get("google_sheet_id_1") or DEFAULT_SHEET_ID
    bull_gid = int(cfg.get("bull_run_sheet_gid", 27029997))

    from .database import get_sheet_universe_name_map, expire_unlisted_watchlist_items
    name_map = get_sheet_universe_name_map()
    if not name_map:
        # Ensure sheet_universe is populated from gid=0 first
        fetch_and_process_sheets()
        name_map = get_sheet_universe_name_map()

    ok, msg, csv_text = fetch_sheet_csv(sheet_id, gid=bull_gid)
    if not ok:
        log_event("ERROR", f"Failed to fetch Bull Run sheet (gid={bull_gid}): {msg}")
        return False, f"Bull Run sheet fetch failed: {msg}", []

    candidates = parse_bull_run_sheet(csv_text, name_map)
    if not candidates:
        expired = expire_unlisted_watchlist_items(["__NONE__"], source="bull_run")
        log_event("INFO", f"Bull Run sheet (gid={bull_gid}) checked: 0 matching candidates (expired {expired} old bull_run entries).")
        return True, "0 Bull Run candidates matched.", []

    added = add_watchlist_items(candidates)
    active_syms = [c["symbol"] for c in candidates]
    expired = expire_unlisted_watchlist_items(active_syms, source="bull_run")
    must_buy_cnt = sum(1 for c in candidates if c.get("must_buy"))
    log_event(
        "INFO",
        f"Bull Run Sheet (9:30 AM sync): Loaded {len(candidates)} stocks from gid={bull_gid} "
        f"({must_buy_cnt} Must Buy, {len(candidates) - must_buy_cnt} GTT watch). {added} new, {expired} expired."
    )
    return True, f"Loaded {len(candidates)} Bull Run candidates ({must_buy_cnt} Must Buy).", candidates
