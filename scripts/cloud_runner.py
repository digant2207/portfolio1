"""
Cloud Runner CLI for GitHub Actions & Automated Cloud Jobs.
Usage:
  python scripts/cloud_runner.py --task fetch-sheets
  python scripts/cloud_runner.py --task trade-cycle
  python scripts/cloud_runner.py --task daily-report
  python scripts/cloud_runner.py --task evening-watchlist
"""
import sys
import argparse
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if sys.platform.startswith("win"):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

from backend.database import init_db, log_event, export_portfolio_snapshot, export_p2_snapshot
from backend.sheet_reader import fetch_and_process_sheets, fetch_and_process_bull_run_sheet
from backend.trading_engine import run_trading_cycle
from backend.notifier import send_daily_email_report

def main():
    parser = argparse.ArgumentParser(description="Paper Trading Cloud Runner")
    parser.add_argument("--task", choices=["fetch-sheets", "fetch-mail", "bull-run-sync", "trade-cycle", "p2-trade-cycle", "daily-report", "evening-report", "evening-watchlist", "evening-wyckoff", "export-snapshot", "wyckoff-scan"], required=True, help="Task to execute")
    args = parser.parse_args()

    init_db()

    if args.task in ("fetch-sheets", "fetch-mail"):
        # 'fetch-mail' is kept as alias for backward compatibility with existing GitHub Actions
        print("[*] Executing Cloud Task: fetch-sheets (Google Sheets)")
        success, msg, items = fetch_and_process_sheets()
        print(f"Result: {msg}")
        if items:
            print(f"[+] Loaded {len(items)} candidate stocks into watchlist from Google Sheets.")
        export_p2_snapshot()
        export_portfolio_snapshot()
        if not success:
            sys.exit(1)

    elif args.task == "bull-run-sync":
        print("[*] Executing Cloud Task: bull-run-sync (9:30 AM IST Bull Run GTT & Must Buy Sheet)")
        success, msg, items = fetch_and_process_bull_run_sheet()
        print(f"Result: {msg}")
        export_p2_snapshot()
        export_portfolio_snapshot()
        if not success:
            sys.exit(1)

    elif args.task == "trade-cycle":
        print("[*] Executing Cloud Task: trade-cycle (Portfolio 1: 200 DMA + Portfolio 2: Wyckoff Swing)")
        # Every morning at/after 9:30 AM IST (09:25 - 10:15 window), ensure Bull Run GTT sheet is synced once today
        from datetime import datetime
        import pytz
        from backend.database import is_notification_sent, record_notification_sent
        now_ist = datetime.now(pytz.timezone("Asia/Kolkata"))
        today_str = now_ist.strftime("%Y-%m-%d")
        if now_ist.weekday() < 5 and ((now_ist.hour == 9 and now_ist.minute >= 25) or (now_ist.hour == 10 and now_ist.minute <= 15)):
            if not is_notification_sent(today_str, "BULL_RUN_MORNING_930"):
                ok_br, msg_br, _ = fetch_and_process_bull_run_sheet()
                print(f"[+] Morning Bull Run sync: {msg_br}")
                if ok_br:
                    record_notification_sent(today_str, "BULL_RUN_MORNING_930", msg_br)

        from backend.trading_engine import run_trading_cycle, run_p2_trading_cycle
        summary1 = run_trading_cycle(force_market_open=False)
        print(f"Portfolio 1 Result: {len(summary1.get('buys_triggered', []))} buys, {len(summary1.get('targets_hit', []))} targets, {len(summary1.get('stop_losses_hit', []))} stop-losses.")
        summary2 = run_p2_trading_cycle(force_market_open=False)
        print(f"Portfolio 2 Result: {len(summary2.get('buys_triggered', []))} buys, {len(summary2.get('targets_hit', []))} targets, {len(summary2.get('stop_losses_hit', []))} stop-losses.")
        export_p2_snapshot()
        export_portfolio_snapshot()

    elif args.task == "p2-trade-cycle":
        print("[*] Executing Cloud Task: p2-trade-cycle (Portfolio 2: Wyckoff Swing Delivery)")
        from backend.trading_engine import run_p2_trading_cycle
        summary2 = run_p2_trading_cycle(force_market_open=False)
        print(f"Portfolio 2 Result: {len(summary2.get('buys_triggered', []))} buys, {len(summary2.get('targets_hit', []))} targets, {len(summary2.get('stop_losses_hit', []))} stop-losses.")
        export_p2_snapshot()
        export_portfolio_snapshot()

    elif args.task == "export-snapshot":
        print("[*] Executing Cloud Task: export-snapshot")
        snap = export_portfolio_snapshot()
        print(f"Result: Portfolio snapshot exported with {len(snap.get('upcoming_trades', []))} upcoming trades.")

    elif args.task in ("daily-report", "evening-report", "evening-watchlist"):
        print("[*] Executing Cloud Task: daily-report (Separate P1 & P2 6:30 PM Email & Telegram Reports)")
        from backend.database import (
            is_notification_sent, record_notification_sent,
            increment_p2_session_counters
        )
        from datetime import datetime
        import pytz
        now_ist = datetime.now(pytz.timezone("Asia/Kolkata"))
        today_str = now_ist.strftime("%Y-%m-%d")

        # Increment Portfolio 2 holding session count once per weekday after market close (for 7-day Time Stop)
        if now_ist.weekday() < 5 and not is_notification_sent(today_str, "P2_SESSION_INCREMENT"):
            inc_cnt = increment_p2_session_counters()
            record_notification_sent(today_str, "P2_SESSION_INCREMENT", f"Incremented {inc_cnt} P2 positions")
            print(f"[+] Incremented sessions_held on {inc_cnt} open Portfolio 2 positions.")

        try:
            fetch_and_process_sheets()
        except Exception as e:
            print(f"[!] Warning fetching sheets before report: {e}")

        # 1. Send Portfolio 1 Daily Report Email
        from backend.notifier import send_p1_daily_email_report, send_p2_daily_email_report, notify_daily_summary_telegram
        if is_notification_sent(today_str, "DAILY_REPORT_P1_630"):
            print(f"[i] Portfolio 1 daily report for {today_str} already sent today. Skipping duplicate.")
        else:
            s1, m1 = send_p1_daily_email_report()
            print(f"[+] Portfolio 1 email result: {m1}")
            if s1:
                record_notification_sent(today_str, "DAILY_REPORT_P1_630", m1)

        # 2. Send Portfolio 2 Daily Report Email
        if is_notification_sent(today_str, "DAILY_REPORT_P2_630"):
            print(f"[i] Portfolio 2 daily report for {today_str} already sent today. Skipping duplicate.")
        else:
            s2, m2 = send_p2_daily_email_report()
            print(f"[+] Portfolio 2 email result: {m2}")
            if s2:
                record_notification_sent(today_str, "DAILY_REPORT_P2_630", m2)

        # 3. Send Telegram Daily Summary Alert
        try:
            from backend.database import get_portfolio_summary, get_today_trades, get_nearest_breakout_candidates
            summary = get_portfolio_summary()
            breakout_candidates = get_nearest_breakout_candidates(limit=5)
            today_trades = get_today_trades()
            notify_daily_summary_telegram(summary, today_trades, breakout_candidates)
        except Exception as tg_e:
            print(f"[!] Warning sending Telegram daily summary: {tg_e}")

        # 4. Send dedicated Evening Top 10 Wyckoff candidates Telegram digest
        try:
            from backend.notifier import send_evening_p2_wyckoff_top10
            send_evening_p2_wyckoff_top10()
        except Exception as e:
            print(f"[!] Warning sending evening Wyckoff top 10: {e}")

        export_p2_snapshot()
        export_portfolio_snapshot()

    elif args.task == "evening-wyckoff":
        print("[*] Executing Cloud Task: evening-wyckoff (Send Top 10 Wyckoff Candidates to Telegram)")
        from backend.notifier import send_evening_p2_wyckoff_top10
        ok, msg = send_evening_p2_wyckoff_top10(force=True)
        print(f"Result: {msg}")

    elif args.task == "wyckoff-scan":
        print("[*] Executing Cloud Task: wyckoff-scan (Wyckoff + VSA Swing Screener)")
        from backend.wyckoff_analyzer import analyze_stock, result_to_dict, MIN_WYCKOFF_SCORE
        from backend.database import (
            get_all_watchlist, get_sheet_universe_symbols,
            upsert_p2_watchlist, expire_unlisted_p2_watchlist_items
        )
        from datetime import datetime

        # Strictly use the Column A stock list from Google Sheets when available
        symbols = get_sheet_universe_symbols()
        if not symbols:
            wl = get_all_watchlist(limit=500)
            symbols = [w["symbol"] for w in wl if w.get("symbol")]
        if not symbols:
            symbols = [
                "RELIANCE.NS", "TCS.NS", "INFY.NS", "HDFCBANK.NS", "ICICIBANK.NS",
                "SBIN.NS", "BHARTIARTL.NS", "TATAMOTORS.NS", "LT.NS", "ITC.NS"
            ]

        seen = set()
        unique = [s for s in symbols if not (s in seen or seen.add(s))]
        expire_unlisted_p2_watchlist_items(unique)
        print(f"[i] Scanning {len(unique)} candidate symbols from Google Sheet universe...")
        results, passed = [], []
        today = datetime.now().strftime("%Y-%m-%d")

        for sym in unique:
            try:
                r = analyze_stock(sym)
                d = result_to_dict(r)
                d["report_date"] = today
                results.append(d)
                if r.passed:
                    passed.append(d)
                    print(f"  [+] PASSED: {sym} (Score: {d['wyckoff_score']}, Phase: {d['phase_label']})")
            except Exception as e:
                print(f"  [!] Error scanning {sym}: {e}")

        if passed:
            upsert_p2_watchlist(passed)
        export_p2_snapshot()
        export_p2_snapshot()
        export_portfolio_snapshot()
        print(f"Result: Scanned {len(results)} stocks. {len(passed)} passed Wyckoff screening (score >= {MIN_WYCKOFF_SCORE}).")

if __name__ == "__main__":
    main()
