"""
Database layer for Paper Trading using SQLite.
Stores portfolio state, daily watchlists, open positions, trade history, and logs.
"""
import sqlite3
import json
import math
from datetime import datetime, date
from typing import List, Dict, Any, Optional
from .config import get_db_path, load_config

_DB_INITIALIZED = False

def _setup_tables(conn):
    cursor = conn.cursor()
    # Portfolio Summary Table
    # id=1 => Portfolio 1 (200 DMA Breakout), id=2 => Portfolio 2 (Wyckoff Swing Delivery)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS portfolio_state (
            id INTEGER PRIMARY KEY,
            total_capital REAL NOT NULL,
            cash_balance REAL NOT NULL,
            invested_capital REAL NOT NULL,
            realized_pnl REAL NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # Watchlist Table (Parsed from Google Sheets or manual entry)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS watchlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_date TEXT NOT NULL,
            stock_name TEXT NOT NULL,
            symbol TEXT NOT NULL,
            section TEXT NOT NULL,          -- 'above_200_dma' or 'below_200_dma'
            cmp_report REAL NOT NULL,
            dma_200 REAL NOT NULL,
            dma_50 REAL DEFAULT 0,
            trigger_price REAL NOT NULL,    -- 200 DMA + 1%
            status TEXT DEFAULT 'PENDING',  -- 'PENDING', 'TRIGGERED', 'EXPIRED', 'SKIPPED'
            current_price REAL,
            last_checked TIMESTAMP,
            golden_cross INTEGER DEFAULT 0, -- 1 if confirmed Golden Cross from Sheet 2
            avg_volume_1m REAL DEFAULT 0,   -- 1-month avg volume from Google Sheet
            volume_today REAL DEFAULT 0,    -- Today's traded volume from Sheet
            vol_pct REAL DEFAULT 0,         -- Today's Volume vs 1-Month Avg Volume %
            sheet_trigger REAL DEFAULT NULL,
            sheet_stop_loss REAL DEFAULT NULL,
            sheet_stop_loss_raw TEXT DEFAULT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # Migration: add golden_cross and avg_volume_1m columns if missing (existing DBs)
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN golden_cross INTEGER DEFAULT 0")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN avg_volume_1m REAL DEFAULT 0")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN volume_today REAL DEFAULT 0")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN vol_pct REAL DEFAULT 0")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN sheet_trigger REAL DEFAULT NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN sheet_stop_loss REAL DEFAULT NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN sheet_stop_loss_raw TEXT DEFAULT NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN dma_50 REAL DEFAULT 0")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN last_5_high REAL DEFAULT 0")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN dma_signal TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN gc_trigger_date TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN must_buy INTEGER DEFAULT 0")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE watchlist ADD COLUMN source TEXT DEFAULT 'sheet_main'")
    except Exception:
        pass
    
    # Auto-deduplicate watchlist: keep only the latest record per symbol for PENDING/REJECTED
    try:
        cursor.execute("""
            DELETE FROM watchlist 
            WHERE id NOT IN (
                SELECT MAX(id) 
                FROM watchlist 
                GROUP BY symbol
            )
            AND status IN ('PENDING', 'REJECTED')
        """)
        # Ensure stocks already open in positions are marked TRIGGERED in watchlist
        cursor.execute("""
            UPDATE watchlist 
            SET status = 'TRIGGERED' 
            WHERE status = 'PENDING' 
              AND symbol IN (SELECT symbol FROM positions WHERE status = 'OPEN')
        """)
    except Exception:
        pass
    
    # Open / Closed Positions (Portfolio 1)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            watchlist_id INTEGER,
            stock_name TEXT NOT NULL,
            symbol TEXT NOT NULL,
            section TEXT NOT NULL,
            buy_price REAL NOT NULL,
            quantity INTEGER NOT NULL,
            invested_amount REAL NOT NULL,
            stop_loss REAL NOT NULL,        -- buy_price * 0.98 (-2%)
            target_price REAL NOT NULL,     -- buy_price * 1.05 (+5%)
            buy_timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            current_price REAL,
            unrealized_pnl REAL DEFAULT 0.0,
            status TEXT DEFAULT 'OPEN',     -- 'OPEN', 'CLOSED'
            close_price REAL,
            close_timestamp TIMESTAMP,
            realized_pnl REAL DEFAULT 0.0,
            exit_reason TEXT                -- 'TARGET_HIT', 'STOP_LOSS_HIT', 'MANUAL'
        )
    """)

    # ── Portfolio 2: Wyckoff Swing Watchlist ──────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS p2_watchlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_date TEXT NOT NULL,
            stock_name TEXT NOT NULL,
            symbol TEXT NOT NULL,
            cmp_report REAL NOT NULL,
            wyckoff_score REAL DEFAULT 0.0,
            phase_label TEXT DEFAULT 'UNKNOWN',
            support REAL DEFAULT 0.0,
            resistance REAL DEFAULT 0.0,
            range_width_pct REAL DEFAULT 0.0,
            absorption_score REAL DEFAULT 0.0,
            demand_score REAL DEFAULT 0.0,
            spring_detected INTEGER DEFAULT 0,
            spring_low REAL DEFAULT 0.0,
            sos_detected INTEGER DEFAULT 0,
            sos_candle_date TEXT,
            avg_volume_20d REAL DEFAULT 0.0,
            ema_10 REAL DEFAULT 0.0,
            entry_price REAL DEFAULT 0.0,
            suggested_stop_loss REAL DEFAULT 0.0,
            sl_pct REAL DEFAULT 0.0,
            suggested_target REAL DEFAULT 0.0,
            target_pct REAL DEFAULT 0.0,
            status TEXT DEFAULT 'PENDING',  -- 'PENDING', 'TRIGGERED', 'EXPIRED', 'REJECTED'
            current_price REAL,
            last_checked TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ── Portfolio 2: Wyckoff Swing Positions ──────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS p2_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            p2_watchlist_id INTEGER,
            stock_name TEXT NOT NULL,
            symbol TEXT NOT NULL,
            buy_price REAL NOT NULL,
            quantity INTEGER NOT NULL,
            invested_amount REAL NOT NULL,
            stop_loss REAL NOT NULL,         -- -3.5% to -5% below Spring low / support
            target_price REAL NOT NULL,      -- +8% to +14%
            sl_pct REAL DEFAULT 3.5,
            target_pct REAL DEFAULT 8.0,
            trailing_active INTEGER DEFAULT 0,  -- 1 once gain hits +5%
            trailing_sl REAL DEFAULT 0.0,       -- Updated trailing SL
            sessions_held INTEGER DEFAULT 0,    -- Incremented daily; exit after 10
            wyckoff_score REAL DEFAULT 0.0,
            phase_label TEXT DEFAULT 'UNKNOWN',
            buy_timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            current_price REAL,
            unrealized_pnl REAL DEFAULT 0.0,
            status TEXT DEFAULT 'OPEN',      -- 'OPEN', 'CLOSED'
            close_price REAL,
            close_timestamp TIMESTAMP,
            realized_pnl REAL DEFAULT 0.0,
            exit_reason TEXT,                -- 'TARGET_HIT', 'STOP_LOSS_HIT', 'TIME_STOP', 'TRAILING_STOP', 'MANUAL'
            initial_quantity INTEGER DEFAULT 0,
            partial_exit_done INTEGER DEFAULT 0
        )
    """)

    # ── Portfolio 2: Trades log ───────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS p2_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            position_id INTEGER,
            symbol TEXT NOT NULL,
            stock_name TEXT NOT NULL,
            trade_type TEXT NOT NULL,    -- 'BUY', 'SELL'
            price REAL NOT NULL,
            quantity INTEGER NOT NULL,
            total_value REAL NOT NULL,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            pnl REAL DEFAULT 0.0,
            exit_reason TEXT
        )
    """)
    
    # Trades execution log
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            position_id INTEGER,
            symbol TEXT NOT NULL,
            stock_name TEXT NOT NULL,
            trade_type TEXT NOT NULL,       -- 'BUY', 'SELL'
            price REAL NOT NULL,
            quantity INTEGER NOT NULL,
            total_value REAL NOT NULL,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            pnl REAL DEFAULT 0.0,
            exit_reason TEXT
        )
    """)
    
    # System activity & audit logs
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            level TEXT NOT NULL,            -- 'INFO', 'WARNING', 'ERROR', 'TRADE'
            message TEXT NOT NULL,
            details TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # Notification deduplication tracking table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sent_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_date TEXT NOT NULL,
            notification_type TEXT NOT NULL,  -- 'EVENING_WATCHLIST', 'DAILY_SUMMARY'
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            details TEXT
        )
    """)

    # Master Stock Universe from Column A of Google Sheet
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sheet_universe (
            symbol TEXT PRIMARY KEY,
            raw_symbol TEXT,
            stock_name TEXT,
            dma_signal TEXT DEFAULT '',
            prev_dma_signal TEXT DEFAULT '',
            golden_cross_date TEXT DEFAULT '',
            last_5_high REAL DEFAULT 0.0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    for col_def in [
        "dma_signal TEXT DEFAULT ''",
        "prev_dma_signal TEXT DEFAULT ''",
        "golden_cross_date TEXT DEFAULT ''",
        "last_5_high REAL DEFAULT 0.0",
    ]:
        try:
            cursor.execute(f"ALTER TABLE sheet_universe ADD COLUMN {col_def}")
        except Exception:
            pass
    conn.commit()

def get_db():
    global _DB_INITIALIZED
    conn = sqlite3.connect(get_db_path(), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    if not _DB_INITIALIZED:
        _DB_INITIALIZED = True
        _setup_tables(conn)
    return conn

def init_db():
    cfg = load_config()
    with get_db() as conn:
        cursor = conn.cursor()
        # Initialize Portfolio 1 if empty
        cursor.execute("SELECT COUNT(*) FROM portfolio_state WHERE id = 1")
        if cursor.fetchone()[0] == 0:
            cursor.execute("""
                INSERT INTO portfolio_state (id, total_capital, cash_balance, invested_capital, realized_pnl)
                VALUES (1, ?, ?, 0.0, 0.0)
            """, (cfg["total_capital"], cfg["total_capital"]))

        # Initialize Portfolio 2 if empty (separate ₹1,00,000 capital)
        p2_capital = cfg.get("p2_total_capital", 100000.0)
        cursor.execute("SELECT COUNT(*) FROM portfolio_state WHERE id = 2")
        if cursor.fetchone()[0] == 0:
            cursor.execute("""
                INSERT INTO portfolio_state (id, total_capital, cash_balance, invested_capital, realized_pnl)
                VALUES (2, ?, ?, 0.0, 0.0)
            """, (p2_capital, p2_capital))

        conn.commit()

def is_notification_sent(report_date: str, notification_type: str) -> bool:
    """Checks if a specific notification has already been dispatched on the given date."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT id FROM sent_notifications 
            WHERE report_date = ? AND notification_type = ?
        """, (report_date, notification_type)).fetchone()
        return row is not None

def record_notification_sent(report_date: str, notification_type: str, details: str = ""):
    """Records that a notification has been dispatched for the date to prevent duplicates."""
    with get_db() as conn:
        conn.execute("""
            INSERT INTO sent_notifications (report_date, notification_type, details)
            VALUES (?, ?, ?)
        """, (report_date, notification_type, details))
        conn.commit()

def log_event(level: str, message: str, details: Any = None, conn: Optional[sqlite3.Connection] = None):
    try:
        dtls = json.dumps(details) if isinstance(details, (dict, list)) else (str(details) if details else None)
        if conn:
            conn.execute("INSERT INTO logs (level, message, details) VALUES (?, ?, ?)", (level, message, dtls))
        else:
            with get_db() as c:
                c.execute("INSERT INTO logs (level, message, details) VALUES (?, ?, ?)", (level, message, dtls))
                c.commit()
    except Exception as e:
        print(f"Failed to write log: {e}")

def get_portfolio_summary() -> Dict[str, Any]:
    with get_db() as conn:
        state = conn.execute("SELECT * FROM portfolio_state WHERE id = 1").fetchone()
        if not state:
            return {}
            
        # Get active positions to compute live invested capital & unrealized P&L
        positions = conn.execute("SELECT * FROM positions WHERE status = 'OPEN'").fetchall()
        
        total_invested = sum(p["invested_amount"] for p in positions)
        current_market_val_positions = sum((p["current_price"] or p["buy_price"]) * p["quantity"] for p in positions)
        unrealized_pnl = sum((((p["current_price"] or p["buy_price"]) - p["buy_price"]) * p["quantity"]) for p in positions)
        
        cash = state["cash_balance"]
        total_val = cash + current_market_val_positions
        realized_pnl = state["realized_pnl"]
        
        # Update state row with live total_invested
        conn.execute("UPDATE portfolio_state SET invested_capital = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1", (total_invested,))
        conn.commit()
        
        return {
            "initial_capital": state["total_capital"],
            "cash_balance": round(cash, 2),
            "invested_capital": round(total_invested, 2),
            "positions_market_value": round(current_market_val_positions, 2),
            "total_portfolio_value": round(total_val, 2),
            "realized_pnl": round(realized_pnl, 2),
            "unrealized_pnl": round(unrealized_pnl, 2),
            "total_pnl": round(realized_pnl + unrealized_pnl, 2),
            "total_return_pct": round(((total_val - state["total_capital"]) / state["total_capital"]) * 100, 2),
            "open_positions_count": len(positions)
        }

def reset_portfolio():
    cfg = load_config()
    with get_db() as conn:
        conn.execute("UPDATE portfolio_state SET cash_balance = ?, invested_capital = 0, realized_pnl = 0 WHERE id = 1", (cfg["total_capital"],))
        conn.execute("DELETE FROM positions")
        conn.execute("DELETE FROM trades")
        conn.execute("DELETE FROM watchlist")
        conn.commit()
    log_event("WARNING", "Portfolio 1 has been reset to initial capital ₹1,00,000")


def reset_p2_portfolio(preserve_history: bool = True):
    """Resets Portfolio 2 to ₹1,00,000 all-cash baseline. Closes any open positions and keeps historical records."""
    with get_db() as conn:
        conn.execute("UPDATE portfolio_state SET cash_balance = 100000.0, invested_capital = 0.0, realized_pnl = 0.0 WHERE id = 2")
        if preserve_history:
            conn.execute("UPDATE p2_positions SET status = 'CLOSED', exit_reason = 'PORTFOLIO_RESET', close_timestamp = CURRENT_TIMESTAMP WHERE status = 'OPEN'")
        else:
            conn.execute("DELETE FROM p2_positions")
            conn.execute("DELETE FROM p2_trades")
        conn.execute("UPDATE p2_watchlist SET status = 'PENDING'")
        conn.commit()
    log_event("INFO", "Portfolio 2 reset to 100% cash (₹1,00,000.00). Historical trade records preserved; positions cleanly closed.")
    export_p2_snapshot()
    export_portfolio_snapshot()


def add_watchlist_items(items: List[Dict[str, Any]]) -> int:
    added = 0
    incoming_symbols = set()
    with get_db() as conn:
        cursor = conn.cursor()
        for item in items:
            sym = item["symbol"]
            incoming_symbols.add(sym)
            avg_vol = float(item.get("avg_volume_1m") or 0.0)
            vol_today = float(item.get("volume_today") or 0.0)
            vol_pct = float(item.get("vol_pct") or 0.0)
            dma_50 = float(item.get("dma_50") or 0.0)

            sheet_trig = item.get("sheet_trigger")
            sheet_sl = item.get("sheet_stop_loss")
            sheet_sl_raw = item.get("sheet_stop_loss_raw")

            # 1. If stock is already an open position in the portfolio, do not create a duplicate PENDING trade
            cursor.execute("SELECT id FROM positions WHERE symbol = ? AND status = 'OPEN'", (sym,))
            if cursor.fetchone():
                cursor.execute("""
                    UPDATE watchlist SET
                        report_date = ?,
                        cmp_report = ?,
                        dma_200 = ?,
                        dma_50 = ?,
                        trigger_price = ?,
                        sheet_trigger = ?,
                        sheet_stop_loss = ?,
                        sheet_stop_loss_raw = ?,
                        avg_volume_1m = CASE WHEN ? > 0 THEN ? ELSE avg_volume_1m END,
                        volume_today = CASE WHEN ? > 0 THEN ? ELSE volume_today END,
                        vol_pct = CASE WHEN ? > 0 THEN ? ELSE vol_pct END,
                        golden_cross = ?,
                        last_5_high = ?,
                        dma_signal = ?,
                        gc_trigger_date = ?,
                        must_buy = ?,
                        source = ?,
                        status = 'TRIGGERED'
                    WHERE symbol = ?
                """, (
                    item["report_date"], item["cmp_report"], item["dma_200"],
                    dma_50,
                    item["trigger_price"], sheet_trig, sheet_sl, sheet_sl_raw,
                    avg_vol, avg_vol,
                    vol_today, vol_today,
                    vol_pct, vol_pct,
                    int(item.get("golden_cross") or 0),
                    float(item.get("last_5_high") or 0.0),
                    str(item.get("dma_signal") or ""),
                    str(item.get("gc_trigger_date") or ""),
                    int(item.get("must_buy") or 0),
                    str(item.get("source") or "sheet_main"),
                    sym
                ))
                continue

            # 2. If symbol already exists in watchlist, update existing row (keep status: PENDING or REJECTED)
            cursor.execute("""
                SELECT id, status FROM watchlist 
                WHERE symbol = ?
                ORDER BY id DESC LIMIT 1
            """, (sym,))
            row = cursor.fetchone()
            if row:
                sold_today = get_sold_today_symbols()
                if sym in sold_today:
                    new_status = 'TRIGGERED'
                elif row["status"] == 'REJECTED':
                    new_status = 'REJECTED'
                else:
                    new_status = 'PENDING'
                cursor.execute("""
                    UPDATE watchlist SET
                        report_date = ?,
                        stock_name = ?,
                        section = ?,
                        cmp_report = ?,
                        dma_200 = ?,
                        dma_50 = ?,
                        trigger_price = ?,
                        sheet_trigger = ?,
                        sheet_stop_loss = ?,
                        sheet_stop_loss_raw = ?,
                        avg_volume_1m = CASE WHEN ? > 0 THEN ? ELSE avg_volume_1m END,
                        volume_today = CASE WHEN ? > 0 THEN ? ELSE volume_today END,
                        vol_pct = CASE WHEN ? > 0 THEN ? ELSE vol_pct END,
                        golden_cross = ?,
                        last_5_high = ?,
                        dma_signal = ?,
                        gc_trigger_date = ?,
                        must_buy = ?,
                        source = ?,
                        status = ?
                    WHERE id = ?
                """, (
                    item["report_date"], item["stock_name"], item["section"],
                    item["cmp_report"], item["dma_200"], dma_50, item["trigger_price"],
                    sheet_trig, sheet_sl, sheet_sl_raw,
                    avg_vol, avg_vol,
                    vol_today, vol_today,
                    vol_pct, vol_pct,
                    int(item.get("golden_cross") or 0),
                    float(item.get("last_5_high") or 0.0),
                    str(item.get("dma_signal") or ""),
                    str(item.get("gc_trigger_date") or ""),
                    int(item.get("must_buy") or 0),
                    str(item.get("source") or "sheet_main"),
                    new_status,
                    row["id"]
                ))
                continue

            # 3. New symbol not previously in watchlist: insert fresh PENDING row (or TRIGGERED if sold today)
            sold_today = get_sold_today_symbols()
            initial_status = 'TRIGGERED' if sym in sold_today else 'PENDING'
            cursor.execute("""
                INSERT INTO watchlist (
                    report_date, stock_name, symbol, section,
                    cmp_report, dma_200, dma_50, trigger_price, status,
                    golden_cross, last_5_high, dma_signal, gc_trigger_date,
                    must_buy, source,
                    avg_volume_1m, volume_today, vol_pct,
                    sheet_trigger, sheet_stop_loss, sheet_stop_loss_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                item["report_date"], item["stock_name"], sym,
                item["section"], item["cmp_report"], item["dma_200"],
                dma_50, item["trigger_price"], initial_status,
                int(item.get("golden_cross") or 0),
                float(item.get("last_5_high") or 0.0),
                str(item.get("dma_signal") or ""),
                str(item.get("gc_trigger_date") or ""),
                int(item.get("must_buy") or 0),
                str(item.get("source") or "sheet_main"),
                avg_vol, vol_today, vol_pct,
                sheet_trig, sheet_sl, sheet_sl_raw
            ))
            added += 1

        # Cleanup duplicates: ensure at most 1 entry per symbol
        cursor.execute("""
            DELETE FROM watchlist 
            WHERE id NOT IN (
                SELECT MAX(id) 
                FROM watchlist 
                GROUP BY symbol
            )
            AND status IN ('PENDING', 'REJECTED')
        """)
        conn.commit()
    return added

def expire_unlisted_watchlist_items(active_symbols: List[str], source: Optional[str] = "sheet_main") -> int:
    """Marks any PENDING watchlist items (for the given source) not present in active_symbols as EXPIRED."""
    if not active_symbols:
        return 0
    with get_db() as conn:
        placeholders = ",".join("?" for _ in active_symbols)
        if source:
            cursor = conn.execute(f"""
                UPDATE watchlist 
                SET status = 'EXPIRED' 
                WHERE status = 'PENDING'
                  AND COALESCE(source, 'sheet_main') = ?
                  AND symbol NOT IN ({placeholders})
            """, [source] + list(active_symbols))
        else:
            cursor = conn.execute(f"""
                UPDATE watchlist 
                SET status = 'EXPIRED' 
                WHERE status = 'PENDING' 
                  AND symbol NOT IN ({placeholders})
            """, list(active_symbols))
        conn.commit()
        return cursor.rowcount


def _count_weekdays_between(start_date_str: str, end_date_str: str) -> int:
    """Counts trading weekdays (Mon-Fri) elapsed after start_date_str up to end_date_str."""
    if not start_date_str or not end_date_str:
        return 999
    try:
        from datetime import timedelta
        d1 = datetime.strptime(start_date_str[:10], "%Y-%m-%d").date()
        d2 = datetime.strptime(end_date_str[:10], "%Y-%m-%d").date()
        if d2 <= d1:
            return 0
        count = 0
        cur = d1 + timedelta(days=1)
        while cur <= d2:
            if cur.weekday() < 5:
                count += 1
            cur += timedelta(days=1)
        return count
    except Exception:
        return 999


def get_sheet_universe_signal_map() -> Dict[str, Dict[str, Any]]:
    """Returns existing DMA signal state per symbol in sheet_universe."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT symbol, dma_signal, prev_dma_signal, golden_cross_date, last_5_high FROM sheet_universe"
        ).fetchall()
        return {r["symbol"]: dict(r) for r in rows}


def replace_sheet_universe(items: List[Dict[str, Any]], max_gc_sessions: int = 5) -> List[str]:
    """
    Replaces the master stock universe table with the latest Column A list from Google Sheets
    while preserving DMA signal transition history (Death Cross -> Golden Cross).
    """
    if not items:
        return []
    today_str = datetime.now().strftime("%Y-%m-%d")
    symbols = []
    seen = set()
    with get_db() as conn:
        existing_rows = conn.execute(
            "SELECT symbol, dma_signal, prev_dma_signal, golden_cross_date FROM sheet_universe"
        ).fetchall()
        existing_map = {r["symbol"]: dict(r) for r in existing_rows}

        conn.execute("DELETE FROM sheet_universe")
        for it in items:
            sym = (it.get("symbol") or "").strip().upper()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            symbols.append(sym)

            new_sig = str(it.get("dma_signal") or "").strip().upper()
            last_5_high = float(it.get("last_5_high") or 0.0)
            prev_info = existing_map.get(sym, {})
            old_sig = str(prev_info.get("dma_signal") or "").strip().upper()
            old_prev_sig = str(prev_info.get("prev_dma_signal") or "").strip().upper()
            old_gc_date = str(prev_info.get("golden_cross_date") or "").strip()

            gc_date = ""
            prev_sig_to_store = old_sig or old_prev_sig

            if "GOLDEN" in new_sig:
                if "DEATH" in old_sig:
                    # Fresh flip detected directly from sheet history!
                    gc_date = today_str
                    prev_sig_to_store = old_sig
                elif it.get("golden_cross_date"):
                    # Initial seed detected from yfinance 50/200 SMA crossover check
                    gc_date = str(it.get("golden_cross_date"))
                elif old_gc_date and _count_weekdays_between(old_gc_date, today_str) <= max_gc_sessions:
                    # Keep active within the 5-session watch window
                    gc_date = old_gc_date
            elif "DEATH" in new_sig:
                gc_date = ""
                if old_sig and old_sig != new_sig:
                    prev_sig_to_store = old_sig

            conn.execute("""
                INSERT INTO sheet_universe (
                    symbol, raw_symbol, stock_name, dma_signal, prev_dma_signal,
                    golden_cross_date, last_5_high, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, (
                sym,
                it.get("raw_symbol", ""),
                it.get("stock_name", sym),
                new_sig,
                prev_sig_to_store,
                gc_date,
                last_5_high,
            ))
        conn.commit()
    return symbols


def get_active_gc_crossover_symbols(max_sessions: int = 5) -> Dict[str, Dict[str, Any]]:
    """
    Returns symbols currently in the 5-trading-session watch window after flipping
    from Death Cross to Golden Cross.
    """
    today_str = datetime.now().strftime("%Y-%m-%d")
    active: Dict[str, Dict[str, Any]] = {}
    with get_db() as conn:
        rows = conn.execute("""
            SELECT symbol, dma_signal, prev_dma_signal, golden_cross_date, last_5_high
            FROM sheet_universe
            WHERE golden_cross_date != '' AND golden_cross_date IS NOT NULL
        """).fetchall()
        for r in rows:
            d = dict(r)
            if "GOLDEN" not in str(d.get("dma_signal") or "").upper():
                continue
            elapsed = _count_weekdays_between(d["golden_cross_date"], today_str)
            if elapsed <= max_sessions:
                active[d["symbol"]] = d
    return active


def get_sheet_universe_name_map() -> Dict[str, str]:
    """Returns normalized stock_name -> symbol mapping for all stocks in sheet_universe."""
    def _norm(s: str) -> str:
        return "".join(c for c in s.lower().replace("&", "and") if c.isalnum())

    with get_db() as conn:
        rows = conn.execute("SELECT symbol, raw_symbol, stock_name FROM sheet_universe").fetchall()
        name_map: Dict[str, str] = {}
        for r in rows:
            sym = r["symbol"]
            if r["stock_name"]:
                name_map[_norm(r["stock_name"])] = sym
            if r["raw_symbol"]:
                name_map[_norm(r["raw_symbol"])] = sym
            name_map[_norm(sym.split(".")[0])] = sym
        return name_map


def get_sheet_universe_symbols() -> List[str]:
    """Returns all normalized symbols currently in the Google Sheet Column A master list."""
    with get_db() as conn:
        rows = conn.execute("SELECT symbol FROM sheet_universe ORDER BY rowid ASC").fetchall()
        return [r["symbol"] for r in rows]


def expire_unlisted_p2_watchlist_items(active_symbols: List[str]) -> int:
    """Marks any PENDING Portfolio 2 watchlist items not present in active_symbols as EXPIRED."""
    if not active_symbols:
        return 0
    with get_db() as conn:
        placeholders = ",".join("?" for _ in active_symbols)
        cursor = conn.execute(f"""
            UPDATE p2_watchlist
            SET status = 'EXPIRED'
            WHERE status = 'PENDING'
              AND symbol NOT IN ({placeholders})
        """, list(active_symbols))
        conn.commit()
        return cursor.rowcount

def update_position_stop_loss(position_id: int, stop_loss: float):
    with get_db() as conn:
        conn.execute("UPDATE positions SET stop_loss = ? WHERE id = ?", (round(stop_loss, 2), position_id))
        conn.commit()

def get_sold_today_symbols() -> set:
    """
    Returns set of stock symbols that have been sold today (closed positions).
    Stocks sold today are strictly excluded from re-entry/re-buying for the rest of the day.
    """
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    with get_db() as conn:
        rows = conn.execute("""
            SELECT DISTINCT symbol FROM trades 
            WHERE trade_type = 'SELL' 
              AND (timestamp LIKE ? OR date(timestamp) = date('now', 'localtime') OR date(timestamp) = date('now'))
        """, (f"{today_prefix}%",)).fetchall()
        return {r["symbol"] for r in rows}

def get_pending_watchlist() -> List[Dict[str, Any]]:
    cfg = load_config()
    min_price = cfg.get("min_stock_price", 20.0)
    min_volume = cfg.get("min_1m_avg_volume", 10000.0)
    min_vol_pct = cfg.get("min_volume_pct", 50.0)
    only_above = cfg.get("only_above_200_dma", True)
    max_buffer_pct = cfg.get("max_breakout_buffer_pct", 5.0)
    require_50_dma = cfg.get("require_above_50_dma", True)
    sold_today = get_sold_today_symbols()
    with get_db() as conn:
        section_clause = "AND section = 'above_200_dma'" if only_above else ""
        query = f"""
            SELECT * FROM watchlist 
            WHERE status = 'PENDING' 
              AND symbol NOT IN (SELECT symbol FROM positions WHERE status = 'OPEN')
              {section_clause}
              AND cmp_report > ?
              AND (avg_volume_1m >= ? OR avg_volume_1m = 0)
            ORDER BY id DESC
        """
        rows = conn.execute(query, (min_price, min_volume)).fetchall()
        seen = set()
        unique_rows = []
        for r in rows:
            it = dict(r)
            sym = it["symbol"]
            # Exclude duplicate symbols and stocks already sold today
            if sym in seen or sym in sold_today:
                continue
            seen.add(sym)

            # Strict Filter: Avoid stocks where Volume % < 50% (skip for Bull Run GTT / Must Buy)
            is_bull_run = (it.get("source") == "bull_run") or bool(it.get("must_buy"))
            vol_pct = float(it.get("vol_pct") or 0.0)
            if not is_bull_run and min_vol_pct > 0 and vol_pct > 0 and vol_pct < min_vol_pct:
                continue

            # Option 1 & Option 4 filter (unless custom trigger, Golden Cross 5D high, or Bull Run)
            if not it.get("sheet_trigger") and not it.get("golden_cross") and not is_bull_run:
                cmp = it.get("current_price") or it.get("cmp_report", 0.0)
                dma_200 = float(it.get("dma_200") or 0.0)
                dma_50 = float(it.get("dma_50") or 0.0)
                if require_50_dma and dma_50 > 0 and cmp < dma_50:
                    continue
                if max_buffer_pct > 0 and dma_200 > 0 and cmp > round(dma_200 * (1 + (max_buffer_pct / 100.0)), 2):
                    continue
            unique_rows.append(it)

        # Prioritize Must Buy first, then candidates nearest to trigger price
        unique_rows.sort(key=lambda it: (
            not bool(it.get("must_buy")),
            abs((it.get("current_price") or it.get("cmp_report") or 0.0) - (it.get("trigger_price") or 0.0)) / (it.get("trigger_price") or 1.0)
        ))
        return unique_rows

def get_nearest_breakout_candidates(limit: int = 10, min_price: float = None, min_volume: float = None) -> List[Dict[str, Any]]:
    """
    Returns candidate stocks sorted by proximity to their 200 DMA + 1% breakout trigger.
    Strictly filters out penny stocks (CMP <= min_price) and illiquid stocks (1-month avg volume < min_volume).
    Filters only 'above_200_dma' when only_above_200_dma is active.
    Applies Option 1 (Fresh breakout zone <= 200 DMA + 5%) and Option 4 (CMP >= 50 DMA).
    Excludes stocks sold today.
    """
    cfg = load_config()
    min_price = cfg.get("min_stock_price", 20.0) if min_price is None else min_price
    min_volume = cfg.get("min_1m_avg_volume", 10000.0) if min_volume is None else min_volume
    min_vol_pct = cfg.get("min_volume_pct", 50.0)
    only_above = cfg.get("only_above_200_dma", True)
    max_buffer_pct = cfg.get("max_breakout_buffer_pct", 5.0)
    require_50_dma = cfg.get("require_above_50_dma", True)
    sold_today = get_sold_today_symbols()

    with get_db() as conn:
        section_clause = "AND section = 'above_200_dma'" if only_above else ""
        query = f"""
            SELECT * FROM watchlist 
            WHERE status = 'PENDING' 
              AND symbol NOT IN (SELECT symbol FROM positions WHERE status = 'OPEN')
              {section_clause}
            ORDER BY id DESC
        """
        rows = conn.execute(query).fetchall()
        seen = set()
        candidates = []
        for r in rows:
            item = dict(r)
            sym = item["symbol"]
            if sym in seen or sym in sold_today:
                continue
            seen.add(sym)
            cmp = item.get("current_price") or item.get("cmp_report", 0.0)
            item["current_price"] = cmp
            trig = item.get("trigger_price", 0.0)
            avg_vol = float(item.get("avg_volume_1m") or 0.0)
            vol_pct = float(item.get("vol_pct") or 0.0)
            dma_200 = float(item.get("dma_200") or 0.0)
            dma_50 = float(item.get("dma_50") or 0.0)
            
            # 1. Filter penny stocks & invalid trigger prices
            if cmp <= min_price or trig <= 0:
                continue

            # Strict Filter: Avoid stocks where Volume % < 50%
            if min_vol_pct > 0 and vol_pct > 0 and vol_pct < min_vol_pct:
                continue
                
            # 2. Filter low volume stocks (< 10,000 shares 1-month avg volume)
            if avg_vol > 0 and avg_vol < min_volume:
                continue
            elif avg_vol <= 0:
                # Check simulated/cached market_data table
                sim_vol = None
                try:
                    md_row = conn.execute("SELECT volume FROM market_data WHERE symbol = ?", (item["symbol"],)).fetchone()
                    if md_row and md_row["volume"]:
                        sim_vol = float(md_row["volume"])
                except Exception:
                    pass
                    
                if sim_vol is not None:
                    if sim_vol < min_volume:
                        continue
                    avg_vol = sim_vol
                    item["avg_volume_1m"] = avg_vol
                else:
                    # In live mode without volume data, skip unverified stock
                    continue

            # 3. Unless custom trigger or Golden Cross 5D high signal, apply Option 1 & Option 4
            if not item.get("sheet_trigger") and not item.get("golden_cross"):
                if require_50_dma and dma_50 > 0 and cmp < dma_50:
                    continue
                if max_buffer_pct > 0 and dma_200 > 0 and cmp > round(dma_200 * (1 + (max_buffer_pct / 100.0)), 2):
                    continue
                
            diff_pct = round(((trig - cmp) / trig) * 100, 2)
            abs_dist = round(abs(trig - cmp) / trig * 100, 2)
            prox_pct = round((cmp / trig) * 100, 1)
            is_crossed = cmp >= trig
            
            item["distance_pct"] = diff_pct
            item["abs_distance_pct"] = abs_dist
            item["proximity_pct"] = prox_pct
            item["is_crossed"] = is_crossed
            item["proximity_status"] = f"CROSSING (+{abs(diff_pct):.2f}% Above Trigger)" if is_crossed else f"APPROACHING ({diff_pct:.2f}% to Trigger)"
            candidates.append(item)
            
        # Sort by nearest to breakout trigger (smallest absolute distance)
        candidates.sort(key=lambda x: x["abs_distance_pct"])
        return candidates[:limit]

def get_all_watchlist(limit: int = 50) -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM watchlist ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

def update_watchlist_price(watchlist_id: int, current_price: float):
    with get_db() as conn:
        conn.execute("""
            UPDATE watchlist 
            SET current_price = ?, last_checked = CURRENT_TIMESTAMP 
            WHERE id = ?
        """, (current_price, watchlist_id))
        conn.commit()

def get_open_positions() -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM positions WHERE status = 'OPEN' ORDER BY id DESC").fetchall()
        result = []
        for r in rows:
            pos = dict(r)
            cmp = pos["current_price"] or pos["buy_price"]
            pos["current_pnl"] = round((cmp - pos["buy_price"]) * pos["quantity"], 2)
            pos["current_pnl_pct"] = round(((cmp - pos["buy_price"]) / pos["buy_price"]) * 100, 2)
            pos["current_value"] = round(cmp * pos["quantity"], 2)
            result.append(pos)
        return result

def get_trades(limit: int = 50) -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

def get_logs(limit: int = 60) -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

def update_watchlist_status(watchlist_id: int, status: str) -> bool:
    """Updates the status of a watchlist stock (e.g. 'REJECTED', 'PENDING')."""
    with get_db() as conn:
        row = conn.execute("SELECT symbol, stock_name, status FROM watchlist WHERE id = ?", (watchlist_id,)).fetchone()
        if not row:
            return False
        conn.execute("UPDATE watchlist SET status = ? WHERE id = ?", (status, watchlist_id))
        conn.commit()
        log_event("INFO", f"Watchlist stock {row['symbol']} status changed from {row['status']} to {status}", conn=conn)
        return True

def get_today_trades() -> List[Dict[str, Any]]:
    """Returns trades executed on the current date."""
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    with get_db() as conn:
        rows = conn.execute("""
            SELECT * FROM trades 
            WHERE timestamp LIKE ? OR date(timestamp) = date('now', 'localtime')
            ORDER BY id DESC
        """, (f"{today_prefix}%",)).fetchall()
        return [dict(r) for r in rows]

def get_upcoming_trades(limit: int = 100) -> List[Dict[str, Any]]:
    """
    Returns screened watchlist items that are candidates for upcoming buy triggers.
    Includes both PENDING and REJECTED items so the user can see and toggle their status.
    Calculates proximity percentage and distance to trigger price.
    Strictly deduplicates by symbol, excludes open positions, and excludes stocks sold today.
    Applies Option 1 (Fresh breakout zone <= 200 DMA + 5%) and Option 4 (CMP >= 50 DMA).
    """
    cfg = load_config()
    trade_alloc = cfg.get("trade_allocation", 10000.0)
    min_vol_pct = cfg.get("min_volume_pct", 50.0)
    only_above = cfg.get("only_above_200_dma", True)
    max_buffer_pct = cfg.get("max_breakout_buffer_pct", 5.0)
    require_50_dma = cfg.get("require_above_50_dma", True)
    sold_today = get_sold_today_symbols()
    with get_db() as conn:
        section_clause = "AND section = 'above_200_dma'" if only_above else ""
        query = f"""
            SELECT * FROM watchlist 
            WHERE status IN ('PENDING', 'REJECTED')
              AND symbol NOT IN (SELECT symbol FROM positions WHERE status = 'OPEN')
              {section_clause}
            ORDER BY id DESC
        """
        rows = conn.execute(query).fetchall()
        seen_symbols = set()
        items = []
        for r in rows:
            it = dict(r)
            sym = it["symbol"]
            # Exclude duplicate symbols and stocks already sold today
            if sym in seen_symbols or sym in sold_today:
                continue
            seen_symbols.add(sym)

            # Strict Filter: Avoid stocks where Volume % < 50% (skip for Bull Run GTT / Must Buy)
            is_bull_run = (it.get("source") == "bull_run") or bool(it.get("must_buy"))
            vol_pct = float(it.get("vol_pct") or 0.0)
            if not is_bull_run and min_vol_pct > 0 and vol_pct > 0 and vol_pct < min_vol_pct:
                continue

            cmp = it.get("current_price") or it.get("cmp_report") or 0.0
            trig = it.get("trigger_price") or 0.0
            dma_200 = float(it.get("dma_200") or 0.0)
            dma_50 = float(it.get("dma_50") or 0.0)

            # Option 4 & Option 1 filters (unless custom trigger, Golden Cross 5D high, or Bull Run)
            if not it.get("sheet_trigger") and not it.get("golden_cross") and not is_bull_run:
                if require_50_dma and dma_50 > 0 and cmp < dma_50:
                    continue
                if max_buffer_pct > 0 and dma_200 > 0 and cmp > round(dma_200 * (1 + (max_buffer_pct / 100.0)), 2):
                    continue
            
            diff_pct = round(((trig - cmp) / trig) * 100, 2) if trig > 0 else 0.0
            abs_dist = round(abs(trig - cmp) / trig * 100, 2) if trig > 0 else 0.0
            prox_pct = round((cmp / trig) * 100, 1) if trig > 0 else 0.0
            is_crossed = cmp >= trig if trig > 0 else False
            
            est_qty = int(math.floor(trade_alloc / cmp)) if cmp > 0 else 0
            
            it["distance_pct"] = diff_pct
            it["abs_distance_pct"] = abs_dist
            it["proximity_pct"] = prox_pct
            it["is_crossed"] = is_crossed
            it["est_quantity"] = est_qty
            it["est_allocation"] = trade_alloc
            items.append(it)
            
        # Sort so ready stocks come first, sorted by nearest to breakout trigger
        items.sort(key=lambda x: (x["status"] == "REJECTED", x["abs_distance_pct"]))
        return items[:limit]

def get_portfolio_equity_history(portfolio_id: int = 1) -> List[Dict[str, Any]]:
    """
    Computes daywise portfolio equity history (dates, values, returns) from trade ledger.
    """
    table = "trades" if portfolio_id == 1 else "p2_trades"
    from datetime import datetime
    try:
        import pytz
        ist = pytz.timezone("Asia/Kolkata")
        today_date = datetime.now(ist).strftime("%Y-%m-%d")
    except Exception:
        today_date = datetime.now().strftime("%Y-%m-%d")

    initial_cap = 100000.0

    with get_db() as conn:
        c = conn.cursor()
        c.execute(f"""
            SELECT substr(timestamp, 1, 10) as dt,
                   SUM(CASE WHEN trade_type='SELL' THEN pnl ELSE 0 END) as daily_pnl,
                   COUNT(*) as trade_cnt
            FROM {table}
            GROUP BY dt
            ORDER BY dt ASC
        """)
        rows = c.fetchall()

    if not rows:
        return [{
            "date": today_date,
            "value": initial_cap,
            "daily_pnl": 0.0,
            "cum_pnl": 0.0,
            "return_pct": 0.0
        }]

    first_dt = rows[0]["dt"] if isinstance(rows[0], dict) else rows[0][0]
    history = [{
        "date": first_dt or today_date,
        "value": initial_cap,
        "daily_pnl": 0.0,
        "cum_pnl": 0.0,
        "return_pct": 0.0
    }]
    cum_pnl = 0.0
    for row in rows:
        dt = row["dt"] if isinstance(row, dict) else row[0]
        pnl = row["daily_pnl"] if isinstance(row, dict) else row[1]
        pnl_val = float(pnl or 0.0)
        cum_pnl += pnl_val
        val = round(initial_cap + cum_pnl, 2)
        pct = round((cum_pnl / initial_cap) * 100, 2)
        history.append({
            "date": dt,
            "value": val,
            "daily_pnl": round(pnl_val, 2),
            "cum_pnl": round(cum_pnl, 2),
            "return_pct": pct
        })

    return history


def export_portfolio_snapshot(export_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Exports a comprehensive JSON snapshot of the portfolio state.
    Used for GitHub Pages and static mobile dashboards.
    """
    from pathlib import Path
    from .config import BASE_DIR
    summary = get_portfolio_summary()
    positions = get_open_positions()
    today_trades = get_today_trades()
    all_trades = get_trades(limit=100)
    upcoming = get_upcoming_trades(limit=100)
    
    today_realized_pnl = sum(t.get("pnl", 0.0) for t in today_trades if t.get("trade_type") == "SELL")

    indices_data = {}
    try:
        from .market_data import fetch_indices
        indices_data = fetch_indices()
    except Exception:
        indices_data = {
            "NIFTY_50": {"name": "NIFTY 50", "price": 22620.45, "change": -95.75, "change_pct": -0.42, "status": "DOWN"},
            "SENSEX": {"name": "SENSEX", "price": 72480.29, "change": -48.78, "change_pct": -0.07, "status": "DOWN"}
        }
    
    snapshot = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S IST"),
        "date": datetime.now().strftime("%Y-%m-%d"),
        "indices": indices_data,
        "portfolio": {
            **summary,
            "today_realized_pnl": round(today_realized_pnl, 2),
            "today_trades_count": len(today_trades)
        },
        "equity_history": get_portfolio_equity_history(1),
        "positions": positions,
        "today_trades": today_trades,
        "all_trades": all_trades,
        "upcoming_trades": upcoming
    }

    try:
        snapshot["portfolio2"]       = get_p2_portfolio_summary()
        snapshot["p2_positions"]     = get_p2_open_positions()
        snapshot["p2_trades"]        = get_p2_trades(limit=100)
        snapshot["p2_watchlist"]     = get_p2_watchlist(limit=50)
        snapshot["p2_equity_history"] = get_portfolio_equity_history(2)
    except Exception as err:
        print(f"Warning adding P2 to main snapshot: {err}")

    target_paths = [
        BASE_DIR / "data" / "portfolio_snapshot.json",
        BASE_DIR / "frontend" / "portfolio_snapshot.json",
        BASE_DIR / "portfolio_snapshot.json"
    ]
    if export_path:
        target_paths.append(Path(export_path))
        
    for p in target_paths:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, indent=2)
        except Exception as e:
            print(f"Warning writing snapshot to {p}: {e}")
            
    return snapshot


# ============================================================================
# Portfolio 2 — Wyckoff Swing Delivery helpers
# ============================================================================

def get_p2_portfolio_summary() -> Dict[str, Any]:
    """Returns Portfolio 2 summary (mirrors get_portfolio_summary for id=2)."""
    with get_db() as conn:
        state = conn.execute("SELECT * FROM portfolio_state WHERE id = 2").fetchone()
        if not state:
            return {}
        positions = conn.execute("SELECT * FROM p2_positions WHERE status = 'OPEN'").fetchall()
        total_invested = sum(p["invested_amount"] for p in positions)
        mkt_val = sum((p["current_price"] or p["buy_price"]) * p["quantity"] for p in positions)
        unrealized = sum(((p["current_price"] or p["buy_price"]) - p["buy_price"]) * p["quantity"] for p in positions)
        cash = state["cash_balance"]
        total_val = cash + mkt_val
        realized = state["realized_pnl"]
        conn.execute(
            "UPDATE portfolio_state SET invested_capital = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 2",
            (total_invested,)
        )
        conn.commit()
        return {
            "portfolio_id":         2,
            "strategy":             "Wyckoff Swing Delivery (5–10 Days)",
            "initial_capital":      state["total_capital"],
            "cash_balance":         round(cash, 2),
            "invested_capital":     round(total_invested, 2),
            "positions_market_value": round(mkt_val, 2),
            "total_portfolio_value": round(total_val, 2),
            "realized_pnl":         round(realized, 2),
            "unrealized_pnl":       round(unrealized, 2),
            "total_pnl":            round(realized + unrealized, 2),
            "total_return_pct":     round(((total_val - state["total_capital"]) / state["total_capital"]) * 100, 2),
            "open_positions_count": len(positions),
        }


def get_p2_open_positions() -> List[Dict[str, Any]]:
    """Returns all open Portfolio 2 Wyckoff swing positions with live P&L."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM p2_positions WHERE status = 'OPEN' ORDER BY id DESC").fetchall()
        result = []
        for r in rows:
            pos = dict(r)
            cmp = pos["current_price"] or pos["buy_price"]
            pos["current_pnl"]     = round((cmp - pos["buy_price"]) * pos["quantity"], 2)
            pos["current_pnl_pct"] = round(((cmp - pos["buy_price"]) / pos["buy_price"]) * 100, 2)
            pos["current_value"]   = round(cmp * pos["quantity"], 2)
            # Effective SL: use trailing SL if trailing is active, otherwise original SL
            pos["effective_sl"]    = pos["trailing_sl"] if pos["trailing_active"] else pos["stop_loss"]
            result.append(pos)
        return result


def get_p2_trades(limit: int = 50) -> List[Dict[str, Any]]:
    """Returns Portfolio 2 trade history."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM p2_trades ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def get_p2_today_trades() -> List[Dict[str, Any]]:
    """Returns Portfolio 2 trades executed on the current date."""
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    with get_db() as conn:
        rows = conn.execute("""
            SELECT * FROM p2_trades 
            WHERE timestamp LIKE ? OR date(timestamp) = date('now', 'localtime')
            ORDER BY id DESC
        """, (f"{today_prefix}%",)).fetchall()
        return [dict(r) for r in rows]


def get_p2_watchlist(limit: int = 50) -> List[Dict[str, Any]]:
    """
    Returns active Portfolio 2 Wyckoff watchlist candidates (PENDING/REJECTED, score >= 70,
    excluding already-open positions), sorted nearest-to-breakout first.
    """
    with get_db() as conn:
        rows = conn.execute("""
            SELECT * FROM p2_watchlist
            WHERE status IN ('PENDING', 'REJECTED')
              AND wyckoff_score >= 70
              AND symbol NOT IN (SELECT symbol FROM p2_positions WHERE status = 'OPEN')
            ORDER BY wyckoff_score DESC
            LIMIT ?
        """, (limit,)).fetchall()
        items = [dict(r) for r in rows]
        def _dist(it):
            cmp = float(it.get("current_price") or it.get("cmp_report") or 0.0)
            trig = float(it.get("entry_price") or it.get("resistance") or 0.0)
            if cmp > 0 and trig > 0:
                return abs(trig - cmp) / trig
            return 999.0
        items.sort(key=lambda it: (_dist(it), -float(it.get("wyckoff_score") or 0.0)))
        return items


def upsert_p2_watchlist(items: List[Dict[str, Any]]) -> int:
    """
    Inserts or updates Portfolio 2 Wyckoff watchlist items.
    Matches on symbol; updates the score metrics if the stock is already present.
    Returns number of newly inserted rows.
    """
    added = 0
    with get_db() as conn:
        cursor = conn.cursor()
        for item in items:
            sym = item.get("symbol", "")
            if not sym:
                continue
            existing = cursor.execute(
                "SELECT id FROM p2_watchlist WHERE symbol = ? ORDER BY id DESC LIMIT 1", (sym,)
            ).fetchone()
            if existing:
                cursor.execute("""
                    UPDATE p2_watchlist SET
                        report_date = ?, cmp_report = ?, wyckoff_score = ?, phase_label = ?,
                        support = ?, resistance = ?, range_width_pct = ?,
                        absorption_score = ?, demand_score = ?,
                        spring_detected = ?, spring_low = ?, sos_detected = ?, sos_candle_date = ?,
                        avg_volume_20d = ?, ema_10 = ?,
                        entry_price = ?, suggested_stop_loss = ?, sl_pct = ?,
                        suggested_target = ?, target_pct = ?,
                        status = CASE WHEN status IN ('EXPIRED','TRIGGERED') THEN status ELSE 'PENDING' END
                    WHERE symbol = ?
                """, (
                    item.get("report_date", ""), item.get("cmp", 0.0),
                    item.get("wyckoff_score", 0.0), item.get("phase_label", ""),
                    item.get("support", 0.0), item.get("resistance", 0.0), item.get("range_width_pct", 0.0),
                    item.get("absorption_score", 0.0), item.get("demand_score", 0.0),
                    1 if item.get("spring_detected") else 0, item.get("spring_low", 0.0),
                    1 if item.get("sos_detected") else 0, item.get("sos_candle_date", ""),
                    item.get("avg_volume_20d", 0.0), item.get("ema_10", 0.0),
                    item.get("entry_price", 0.0), item.get("stop_loss", 0.0), item.get("sl_pct", 0.0),
                    item.get("target_price", 0.0), item.get("target_pct", 0.0),
                    sym
                ))
            else:
                cursor.execute("""
                    INSERT INTO p2_watchlist (
                        report_date, stock_name, symbol, cmp_report,
                        wyckoff_score, phase_label, support, resistance, range_width_pct,
                        absorption_score, demand_score,
                        spring_detected, spring_low, sos_detected, sos_candle_date,
                        avg_volume_20d, ema_10,
                        entry_price, suggested_stop_loss, sl_pct, suggested_target, target_pct,
                        status
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING')
                """, (
                    item.get("report_date", ""), item.get("stock_name", sym), sym,
                    item.get("cmp", 0.0),
                    item.get("wyckoff_score", 0.0), item.get("phase_label", ""),
                    item.get("support", 0.0), item.get("resistance", 0.0), item.get("range_width_pct", 0.0),
                    item.get("absorption_score", 0.0), item.get("demand_score", 0.0),
                    1 if item.get("spring_detected") else 0, item.get("spring_low", 0.0),
                    1 if item.get("sos_detected") else 0, item.get("sos_candle_date", ""),
                    item.get("avg_volume_20d", 0.0), item.get("ema_10", 0.0),
                    item.get("entry_price", 0.0), item.get("stop_loss", 0.0), item.get("sl_pct", 0.0),
                    item.get("target_price", 0.0), item.get("target_pct", 0.0),
                ))
                added += 1
        conn.commit()
    return added


def increment_p2_session_counters() -> int:
    """
    Increments sessions_held for all open Portfolio 2 positions by 1.
    Should be called once per trading day (e.g. at market close).
    Returns the count of positions updated.
    """
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE p2_positions SET sessions_held = sessions_held + 1 WHERE status = 'OPEN'"
        )
        conn.commit()
        return cursor.rowcount


def export_p2_snapshot(export_path=None) -> Dict[str, Any]:
    """Exports a combined Portfolio 1 + Portfolio 2 snapshot for the dashboard."""
    from pathlib import Path
    from .config import BASE_DIR
    from datetime import datetime

    p2_summary   = get_p2_portfolio_summary()
    p2_positions = get_p2_open_positions()
    p2_trades    = get_p2_trades(limit=100)
    p2_watchlist = get_p2_watchlist(limit=50)

    indices_data = {}
    try:
        from .market_data import fetch_indices
        indices_data = fetch_indices()
    except Exception:
        indices_data = {
            "NIFTY_50": {"name": "NIFTY 50", "price": 22620.45, "change": -95.75, "change_pct": -0.42, "status": "DOWN"},
            "SENSEX": {"name": "SENSEX", "price": 72480.29, "change": -48.78, "change_pct": -0.07, "status": "DOWN"}
        }

    snapshot = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S IST"),
        "date":         datetime.now().strftime("%Y-%m-%d"),
        "indices":      indices_data,
        "portfolio2": {
            **p2_summary,
        },
        "equity_history": get_portfolio_equity_history(2),
        "p2_positions":  p2_positions,
        "p2_trades":     p2_trades,
        "p2_watchlist":  p2_watchlist,
    }

    target_paths = [
        BASE_DIR / "data" / "p2_snapshot.json",
        BASE_DIR / "p2_snapshot.json",
        BASE_DIR / "frontend" / "p2_snapshot.json",
    ]
    if export_path:
        target_paths.append(Path(export_path))

    # Write dedicated P2 snapshot
    for p in target_paths:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            import json
            with open(p, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, indent=2)
        except Exception as e:
            print(f"Warning writing p2 snapshot to {p}: {e}")

    return snapshot
