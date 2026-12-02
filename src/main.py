"""
eToro 投資組合追蹤自動化系統 - 主程式入口 (Main Orchestrator)
支援多投資明星批次追蹤與獨立儀表板生成。

調度流程 (針對各投資人):
1. Playwright / SAPI 爬蟲 (抓取持倉、可用餘額與動態留言)
2. 數據比對 (今日 vs 昨日，計算持股權重與現金流動)
3. Gemini 1.5 Flash AI 繁中調倉深度摘要生成
4. 儲存最新狀態至 data/<username>/latest.json 與 history.json
5. 生成/更新專屬靜態網頁 (index.html, jeppekirkbonde.html, cphequities.html 等)
6. 發送多管道推播通知 (LINE / Telegram / Email / Discord) 附帶各專屬頁面連結
"""

import os
import sys
import json
import logging
import argparse
import shutil
from datetime import datetime, timezone, timedelta
from typing import Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dotenv import load_dotenv

# 台灣時區 (UTC+8)
TAIPEI_TZ = timezone(timedelta(hours=8))


def get_taipei_now() -> datetime:
    """取得台灣時區 (UTC+8) 的當前時間"""
    return datetime.now(TAIPEI_TZ)


def get_ny_time(dt: datetime) -> datetime:
    """
    將時間轉換為美東時區 (America/New_York，自動處理 EDT/EST 夏令冬令切換)。
    若系統未安裝 tzdata (例如部分 Windows 環境)，自動降級使用標準美國日光節約規則。
    """
    dt_utc = dt.astimezone(timezone.utc)
    try:
        return dt_utc.astimezone(ZoneInfo("America/New_York"))
    except ZoneInfoNotFoundError:
        year = dt_utc.year
        # 美國夏令時間規則: 3 月第二個週日 02:00 EST (07:00 UTC) ~ 11 月第一個週日 02:00 EDT (06:00 UTC)
        mar_first = datetime(year, 3, 1, tzinfo=timezone.utc)
        days_to_mar_sun = (6 - mar_first.weekday()) % 7
        dst_start = mar_first + timedelta(days=days_to_mar_sun + 7, hours=7)

        nov_first = datetime(year, 11, 1, tzinfo=timezone.utc)
        days_to_nov_sun = (6 - nov_first.weekday()) % 7
        dst_end = nov_first + timedelta(days=days_to_nov_sun, hours=6)

        if dst_start <= dt_utc < dst_end:
            return dt_utc.astimezone(timezone(timedelta(hours=-4), name="EDT"))
        return dt_utc.astimezone(timezone(timedelta(hours=-5), name="EST"))


def check_market_close_window(now_taipei: datetime, buffer_minutes: int = 30) -> Tuple[bool, str]:
    """
    檢查當前時間是否位於允許執行「每日收盤追蹤排程」的安全時間窗內：
    1. 僅允許台灣時間週二至週六 (對應美股週一至週五交易日隔日)。
    2. 必須晚於美股常規盤收盤時間 (美東 16:00) + 結算緩衝時間 (預設 30 分鐘，即美東 16:30)：
       - 美東夏令 (EDT): 台灣時間 04:30 後
       - 美東冬令 (EST): 台灣時間 05:30 後
    防止延遲跨過台灣午夜 00:00 的前一日排程在美股盤中提前抓取並誤發當日通知。
    """
    weekday_names = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]
    tw_wd = now_taipei.weekday()
    if tw_wd not in (1, 2, 3, 4, 5):
        return (
            False,
            f"今日為台灣時間{weekday_names[tw_wd]} ({now_taipei.strftime('%Y-%m-%d %H:%M')})，非美股交易日隔日，排程自動跳過。"
        )

    now_ny = get_ny_time(now_taipei)
    tz_label = now_ny.tzname() or "ET"
    close_ready_total_min = 16 * 60 + buffer_minutes
    close_ready_hour, close_ready_min = divmod(close_ready_total_min, 60)

    # 若美東日期仍落後台灣日期一日，且尚未到達美東 16:00 + buffer_minutes，代表美股尚未收盤或仍在結算緩衝期
    if now_ny.date() < now_taipei.date() and (now_ny.hour, now_ny.minute) < (close_ready_hour, close_ready_min):
        ready_ny = now_ny.replace(hour=close_ready_hour, minute=close_ready_min, second=0, microsecond=0)
        ready_taipei = ready_ny.astimezone(TAIPEI_TZ)
        return (
            False,
            f"目前為台灣時間 {now_taipei.strftime('%Y-%m-%d %H:%M')} (美東 {now_ny.strftime('%Y-%m-%d %H:%M')} {tz_label})，"
            f"美股尚未收盤或尚在結算緩衝期（預計台灣時間 {ready_taipei.strftime('%H:%M')} 後開放排程執行）。"
        )

    return True, "OK"

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

# 確保當前目錄與 src 可被引用
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from src.config import INVESTORS, get_investor
from src.scraper import EToroScraper, get_mock_portfolio_data, get_mock_comment_data, format_relative_time
from src.analyzer import PortfolioAnalyzer
from src.ai_summary import generate_ai_summary
from src.notifier import NotificationDispatcher
from src.build_page import PageBuilder

# 載入 .env
load_dotenv(os.path.join(BASE_DIR, ".env"))

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("eToroTracker")


def load_history_data(history_file: str) -> dict:
    """載入歷史紀錄檔案"""
    if os.path.exists(history_file):
        try:
            with open(history_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"讀取歷史檔案失敗 ({e})，重新初始化字典。")
    return {}


def get_latest_yesterday_portfolio(history: dict, today_str: str) -> list:
    """從歷史紀錄中找出前一個交易日的持股快照"""
    sorted_dates = sorted([d for d in history.keys() if d < today_str], reverse=True)
    if sorted_dates:
        latest_prev_date = sorted_dates[0]
        logger.info(f"找到前次歷史快照日期: {latest_prev_date}")
        return history[latest_prev_date].get("portfolio", [])
    return []


def run_tracker(
    username: str = "miulatw",
    use_mock: bool = False,
    headless: bool = True,
    dry_run: bool = False,
    no_notify: bool = False,
    force_notify: bool = False,
    pages_url: str = None
) -> bool:
    inv_info = get_investor(username)
    display_name = inv_info.get("display_name", username)
    html_filename = inv_info.get("html_file", f"{username}.html")
    output_html_path = os.path.join(BASE_DIR, html_filename)

    logger.info(f"========== 開始執行 eToro 追蹤任務: {display_name} (@{username}) ==========")
    now_taipei = get_taipei_now()
    today_date = now_taipei.strftime("%Y-%m-%d")
    now_time_str = now_taipei.strftime("%Y-%m-%d %H:%M:%S")

    # 建立用戶專屬資料目錄 (例如 data/miulatw/, data/jeppekirkbonde/)
    user_data_dir = os.path.join(BASE_DIR, "data", username)
    os.makedirs(user_data_dir, exist_ok=True)
    history_file = os.path.join(user_data_dir, "history.json")
    latest_file = os.path.join(user_data_dir, "latest.json")

    # 針對 miulatw 執行平滑歷史資料遷移 (若專屬目錄尚無歷史檔，但 root data/ 有，則自動複製遷移)
    if username.lower() == "miulatw":
        legacy_history = os.path.join(BASE_DIR, "data", "history.json")
        legacy_latest = os.path.join(BASE_DIR, "data", "latest.json")
        if not os.path.exists(history_file) and os.path.exists(legacy_history):
            try:
                shutil.copy2(legacy_history, history_file)
                logger.info(f"已自動將歷史資料從 {legacy_history} 遷移至 {history_file}")
            except Exception as e:
                logger.warning(f"遷移歷史檔案失敗: {e}")
        if not os.path.exists(latest_file) and os.path.exists(legacy_latest):
            try:
                shutil.copy2(legacy_latest, latest_file)
                logger.info(f"已自動將最新資料從 {legacy_latest} 遷移至 {latest_file}")
            except Exception as e:
                logger.warning(f"遷移最新檔案失敗: {e}")

    # 1. 載入歷史資料並找出昨日部位、現金與歷史留言
    history = load_history_data(history_file)
    sorted_prev_dates = sorted([d for d in history.keys() if d < today_date], reverse=True)
    yesterday_date_raw = sorted_prev_dates[0] if sorted_prev_dates else None
    yesterday_portfolio = history[yesterday_date_raw].get("portfolio", []) if yesterday_date_raw else []
    yesterday_cash = history[yesterday_date_raw].get("cash_balance") if yesterday_date_raw else None
    prev_comment = history[yesterday_date_raw].get("latest_comment") if yesterday_date_raw else None

    if not yesterday_portfolio and os.path.exists(latest_file):
        try:
            with open(latest_file, "r", encoding="utf-8") as f:
                prev_latest = json.load(f)
                if prev_latest.get("date") != today_date:
                    yesterday_portfolio = prev_latest.get("portfolio", [])
                    yesterday_date_raw = prev_latest.get("date")
                    if not yesterday_cash:
                        yesterday_cash = prev_latest.get("cash_balance")
                    if not prev_comment:
                        prev_comment = prev_latest.get("latest_comment")
        except Exception:
            pass

    # 嚴格校驗 prev_comment 是否屬於該用戶 (清理被歷史污染的跨用戶留言)
    if prev_comment and prev_comment.get("username", "").lower() != username.lower():
        logger.warning(f"偵測到歷史留言用戶名 [{prev_comment.get('username')}] 與目標用戶 [{username}] 不符合，已忽略此污染數據")
        prev_comment = None

    fallback_disc_id = prev_comment.get("id") if (prev_comment and not str(prev_comment.get("id", "")).startswith("mock-") and not str(prev_comment.get("id", "")).startswith("default-")) else None

    # 2. 抓取當前持股資料、餘額與最新動態留言
    if use_mock:
        logger.info(f"採用 Mock 模擬模式 ({username})...")
        today_portfolio = get_mock_portfolio_data()
        cash_balance = {"available_cash_pct": 18.46, "total_invested_pct": 81.54}
        today_comment = get_mock_comment_data(username=username, display_name=display_name, avatar_url=inv_info.get("avatar_url"))
    else:
        scraper = EToroScraper(username=username, headless=headless)
        today_portfolio = scraper.scrape(mock_on_fail=False, fallback_discussion_id=fallback_disc_id)
        cash_balance = scraper.cash_balance
        today_comment = scraper.latest_comment

    if not today_portfolio:
        logger.error(f"用戶 [{username}] 無法取得任何持股資料，程序終止！")
        return False

    logger.info(f"成功取得今日持股 ({username}): 共 {len(today_portfolio)} 檔標的。")

    # 3. 嚴格校驗 today_comment 是否確實屬於該用戶
    if today_comment and today_comment.get("username", "").lower() != username.lower():
        logger.warning(f"動態留言用戶名 [{today_comment.get('username')}] 與當前目標 [{username}] 不符合，已予以捨棄！")
        today_comment = None

    # 若未能從網路取得即時貼文，回退使用前次合法歷史留言並即時刷新相對時間
    if not today_comment and prev_comment:
        today_comment = dict(prev_comment)
        if today_comment.get("created_at"):
            today_comment["relative_time"] = format_relative_time(today_comment["created_at"])
    elif not today_comment:
        today_comment = {
            "id": f"default-{username.lower()}",
            "author_name": display_name,
            "username": username,
            "avatar_url": inv_info.get("avatar_url") or "",
            "country": "全球",
            "created_at_formatted": "",
            "relative_time": "近期",
            "content": f"{display_name} 暫無最新動態留言",
            "likes_count": 0,
            "comments_count": 0,
            "shares_count": 0,
            "post_url": f"https://www.etoro.com/zh-tw/people/{username}",
            "is_new": False
        }

    # 比對動態留言是否有新發布 (ID 是否與前次不同且非 mock/default)
    is_new_comment = False
    if today_comment:
        prev_id = prev_comment.get("id") if prev_comment else None
        cur_id = today_comment.get("id")
        if (prev_id and cur_id and prev_id != cur_id 
                and not str(cur_id).startswith("mock-") 
                and not str(cur_id).startswith("default-")):
            is_new_comment = True
            logger.info(f"🔔 偵測到 {display_name} 發布了新留言 (前次: {prev_id} -> 今日: {cur_id})！")
        today_comment["is_new"] = is_new_comment

    # 計算現金餘額相較昨日之變動量 (Δ%)
    today_avail = float(cash_balance.get("available_cash_pct", 0.0))
    today_invested = float(cash_balance.get("total_invested_pct", 100.0))

    if yesterday_cash:
        yesterday_avail = float(yesterday_cash.get("available_cash_pct", today_avail))
        yesterday_invested = float(yesterday_cash.get("total_invested_pct", today_invested))
        diff_avail = round(today_avail - yesterday_avail, 2)
        diff_invested = round(today_invested - yesterday_invested, 2)
        has_yesterday_cash = True
    else:
        yesterday_avail = today_avail
        yesterday_invested = today_invested
        diff_avail = 0.0
        diff_invested = 0.0
        has_yesterday_cash = False

    enhanced_cash_balance = {
        "available_cash_pct": today_avail,
        "total_invested_pct": today_invested,
        "yesterday_available_cash_pct": yesterday_avail,
        "yesterday_total_invested_pct": yesterday_invested,
        "diff": diff_avail,
        "invested_diff": diff_invested,
        "has_yesterday": has_yesterday_cash
    }

    # 格式化日期為 YYYY/M/D 或 YYYY/MM/DD
    today_date_fmt = now_taipei.strftime("%Y/%m/%d")
    yesterday_date_fmt = datetime.strptime(yesterday_date_raw, "%Y-%m-%d").strftime("%Y/%m/%d") if yesterday_date_raw else None

    # 3. 執行調倉變動比對 (零門檻精確比對)
    analysis_result = PortfolioAnalyzer.analyze(today_portfolio, yesterday_portfolio, threshold=0.0)
    analysis_result["today_date"] = today_date_fmt
    analysis_result["yesterday_date"] = yesterday_date_fmt
    logger.info(f"[{username}] 比對完成: (基準日 {yesterday_date_fmt} vs 今日 {today_date_fmt}) 新開倉 {analysis_result['stats']['new_count']} 檔, 平倉 {analysis_result['stats']['closed_count']} 檔, 加碼 {analysis_result['stats']['increased_count']} 檔, 減碼 {analysis_result['stats']['decreased_count']} 檔 | 可用現金: {today_avail}% ({diff_avail}%)")

    # 4. AI 智能摘要生成
    logger.info(f"[{username}] 生成繁體中文深度調倉總結 (Gemini / 規則引擎)...")
    ai_summary_text = generate_ai_summary(analysis_result, username=username, cash_balance=enhanced_cash_balance)
    logger.info(f"[{username}] AI 摘要:\n{ai_summary_text}")

    # 檢查今日是否已成功發送過通知 (防重複通知機制)
    already_notified_today = False
    if today_date in history and history[today_date].get("notified", False):
        already_notified_today = True
    elif os.path.exists(latest_file):
        try:
            with open(latest_file, "r", encoding="utf-8") as f:
                cur_latest = json.load(f)
                if cur_latest.get("date") == today_date and cur_latest.get("notified", False):
                    already_notified_today = True
        except Exception:
            pass

    # 5. 更新 latest.json 與 history.json (先繼承今日是否已成功通知之狀態)
    latest_payload = {
        "username": username,
        "display_name": display_name,
        "date": today_date,
        "update_time": now_time_str,
        "cash_balance": enhanced_cash_balance,
        "portfolio": today_portfolio,
        "latest_comment": today_comment,
        "ai_summary": ai_summary_text,
        "analysis": analysis_result,
        "notified": already_notified_today
    }

    if not dry_run:
        with open(latest_file, "w", encoding="utf-8") as f:
            json.dump(latest_payload, f, ensure_ascii=False, indent=2)
        logger.info(f"已更新最新數據檔案: {latest_file}")

        # 更新歷史
        history[today_date] = {
            "update_time": now_time_str,
            "cash_balance": enhanced_cash_balance,
            "portfolio": today_portfolio,
            "latest_comment": today_comment,
            "stats": analysis_result["stats"],
            "ai_summary": ai_summary_text,
            "notified": already_notified_today
        }
        with open(history_file, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
        logger.info(f"已更新歷史快照檔案: {history_file}")

        # 向後相容：若為 miulatw，同步維護根目錄 data/latest.json 與 data/history.json
        if username.lower() == "miulatw":
            try:
                root_latest = os.path.join(BASE_DIR, "data", "latest.json")
                root_history = os.path.join(BASE_DIR, "data", "history.json")
                with open(root_latest, "w", encoding="utf-8") as f:
                    json.dump(latest_payload, f, ensure_ascii=False, indent=2)
                with open(root_history, "w", encoding="utf-8") as f:
                    json.dump(history, f, ensure_ascii=False, indent=2)
            except Exception as e:
                logger.warning(f"同步向後相容根目錄資料失敗: {e}")

        # 6. 生成專屬 HTML 頁面
        logger.info(f"渲染產生 GitHub Pages 儀表板 ({html_filename})...")
        builder = PageBuilder(output_path=output_html_path)
        builder.render(
            analysis_result=analysis_result,
            ai_summary=ai_summary_text,
            username=username,
            display_name=display_name,
            update_time=now_time_str,
            cash_balance=enhanced_cash_balance,
            latest_comment=today_comment,
            investors=INVESTORS,
            output_path=output_html_path
        )
    else:
        logger.info(f"[Dry Run] 跳過寫入 JSON 與 {html_filename} 檔案")

    # 7. 發送推播通知 (具備防重複檢查與專屬網址)
    base_pages_url = pages_url or os.getenv("PAGES_URL") or "https://fanchenchun.github.io/etoro/"
    user_page_url = base_pages_url if html_filename == "index.html" else f"{base_pages_url.rstrip('/')}/{html_filename}"

    if no_notify or dry_run:
        logger.info("已指定 --no-notify 或 dry-run，跳過推播發送。")
    elif already_notified_today and not force_notify:
        logger.info(f"⚡ [{username}] 今日 ({today_date}) 已於稍早成功發送過通知，本次排程自動跳過重複發送 (若需強制發送請帶入 --force-notify)。")
    else:
        logger.info(f"[{username}] 正在執行推播分發 (網址: {user_page_url})...")
        dispatcher = NotificationDispatcher(username=username, pages_url=user_page_url, display_name=display_name)
        dispatch_results = dispatcher.dispatch(
            analysis_result,
            ai_summary_text,
            cash_balance=enhanced_cash_balance,
            latest_comment=today_comment
        )
        
        any_success = any(dispatch_results.values())
        if any_success:
            logger.info(f"✅ [{username}] 今日通知已成功分發至至少一個推播管道！")
            if not dry_run:
                latest_payload["notified"] = True
                history[today_date]["notified"] = True
                with open(latest_file, "w", encoding="utf-8") as f:
                    json.dump(latest_payload, f, ensure_ascii=False, indent=2)
                with open(history_file, "w", encoding="utf-8") as f:
                    json.dump(history, f, ensure_ascii=False, indent=2)
        else:
            logger.warning(f"⚠️ [{username}] 未能成功送出至任何推播管道，通知標記保持未發送以供下次重試。")

    logger.info(f"========== eToro 追蹤任務圓滿完成: {display_name} (@{username}) ==========\n")
    return True


def main():
    parser = argparse.ArgumentParser(description="eToro Portfolio Daily Tracker")
    parser.add_argument("--username", default=os.getenv("TARGET_USERNAME"), help="指定追蹤用戶名 (留空或 'all' 則依序追蹤 INVESTORS 清單中所有投資明星)")
    parser.add_argument("--mock", action="store_true", help="使用 Mock 測試數據")
    parser.add_argument("--no-headless", action="store_true", help="顯示瀏覽器視窗")
    parser.add_argument("--dry-run", action="store_true", help="試運行不儲存歷史資料")
    parser.add_argument("--no-notify", action="store_true", help="跳過發送推播通知")
    parser.add_argument("--force-notify", action="store_true", help="強制重新發送推播通知 (忽略今日已通知標記與美股收盤時間檢查)")
    parser.add_argument("--ignore-market-hours", action="store_true", help="忽略美股收盤時間閘門 (手動補跑或測試時使用)")
    parser.add_argument("--pages-url", default=os.getenv("PAGES_URL") or "https://fanchenchun.github.io/etoro/", help="GitHub Pages 網址")

    args = parser.parse_args()

    raw_user = (args.username or "").strip()
    if raw_user and raw_user.lower() != "all":
        targets = [raw_user]
    else:
        targets = [inv["username"] for inv in INVESTORS]

    now_taipei = get_taipei_now()
    today_date = now_taipei.strftime("%Y-%m-%d")

    # 0. 美股收盤時間閘門 (防止延遲跨日的排程在美股尚未收盤前提前執行並誤發當日通知)
    if not args.force_notify and not args.ignore_market_hours and not args.mock:
        allowed, reason = check_market_close_window(now_taipei)
        if not allowed:
            logger.info(f"⏳ [收盤時間閘門] {reason}")
            logger.info("⚡ 本次排程安全退出，避免抓取盤中資料並提前標記今日已通知 (手動執行請加 --ignore-market-hours 或 --force-notify)。")
            return

    # 檢查是否所有目標在今日都已成功發送過通知 (排程快速跳過機制，防重複發信與重試省額度)
    if not args.force_notify and not args.no_notify and not args.dry_run:
        all_notified = True
        for u in targets:
            user_data_dir = os.path.join(BASE_DIR, "data", u)
            latest_file = os.path.join(user_data_dir, "latest.json")
            user_notified = False
            if os.path.exists(latest_file):
                try:
                    with open(latest_file, "r", encoding="utf-8") as f:
                        cur_latest = json.load(f)
                        if cur_latest.get("date") == today_date and cur_latest.get("notified", False):
                            user_notified = True
                except Exception:
                    pass
            if not user_notified:
                all_notified = False
                break
        
        if all_notified:
            logger.info(f"✨ 今日 ({today_date}) 目標投資人 ({targets}) 均已成功完成更新並發送通知！")
            logger.info("⚡ 本次重試排程安全自動跳過，無需重複執行。若需強制重新執行請帶入 --force-notify。")
            return

    logger.info(f"🚀 即將啟動追蹤任務，目標投資明星清單: {targets}")
    success_count = 0
    for u in targets:
        success = run_tracker(
            username=u,
            use_mock=args.mock,
            headless=not args.no_headless,
            dry_run=args.dry_run,
            no_notify=args.no_notify,
            force_notify=args.force_notify,
            pages_url=args.pages_url
        )
        if success:
            success_count += 1

    logger.info(f"🎉 全部追蹤任務完成！成功: {success_count}/{len(targets)}")


if __name__ == "__main__":
    main()
