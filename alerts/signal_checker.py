#!/usr/bin/env python3
"""
OTT Signal Checker

Fetches market data, calculates OTT indicator, and sends Telegram alerts
(with an email copy to Muse) when buy/sell signals are detected.

Usage: python3 signal_checker.py
"""

import html
import json
import os
import re
import smtplib
import sys
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.request import urlopen, Request
from urllib.parse import urlencode

import yfinance as yf
import pandas as pd

from indicators import calculate_ott, calculate_sma, calculate_ema, calculate_fib_levels, atr_levels
from fib_score import fib_params

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def load_config():
    config_path = os.path.join(SCRIPT_DIR, "config.json")
    with open(config_path) as f:
        return json.load(f)


def _fmt_date(idx):
    """Format a DataFrame index label (Timestamp) as a short date, e.g. '3 Jun 25'."""
    if hasattr(idx, "strftime"):
        try:
            return idx.strftime("%-d %b %y")
        except ValueError:
            return idx.strftime("%d %b %y")
    return str(idx)


def send_muse_email(message: str):
    """Email a copy of an alert to Muse Mail, so Muse can relay it.

    Uses Gmail SMTP with an app password from the environment
    (SMTP_USER / SMTP_APP_PASSWORD) and sends to MUSE_ALERT_EMAIL. All three
    are Actions secrets; the repo is public, so never hardcode them. Best-effort:
    any failure is logged and swallowed so it can never break the
    Telegram alert or the rest of the run.
    """
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_APP_PASSWORD")
    recipient = os.environ.get("MUSE_ALERT_EMAIL")
    if not user or not password or not recipient:
        print("  Muse email skipped: SMTP_USER/SMTP_APP_PASSWORD/MUSE_ALERT_EMAIL not all set")
        return
    # Strip the Telegram HTML markup for a plain-text email.
    text = html.unescape(re.sub(r"<[^>]+>", "", message)).strip()
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "alert")
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = recipient
    msg["Subject"] = f"[Trading Signal] {first_line[:80]}"
    msg.set_content(text + "\n")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
        print("  Muse email sent")
    except Exception as e:  # noqa: BLE001
        print(f"  Muse email failed: {e}")


def send_telegram(bot_token: str, chat_id: str, message: str):
    """Send a message via Telegram Bot API, with an email copy to Muse."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    data = urlencode({
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
    }).encode()
    req = Request(url, data=data, method="POST")
    try:
        with urlopen(req) as resp:
            return json.loads(resp.read())
    finally:
        send_muse_email(message)


def fetch_daily_data(ticker: str, days: int = 365) -> pd.DataFrame:
    """Fetch daily OHLCV data."""
    t = yf.Ticker(ticker)
    df = t.history(period=f"{days}d", interval="1d")
    # Drop bars with no close (KRX returns today's in-progress session with
    # NaN OHLC but a volume figure), otherwise every indicator ends in NaN.
    return df.dropna(subset=["Close"])


def fetch_weekly_data(ticker: str) -> pd.DataFrame:
    """Fetch weekly OHLCV data (full history)."""
    t = yf.Ticker(ticker)
    return t.history(period="max", interval="1wk").dropna()


def fetch_4h_data(ticker: str) -> pd.DataFrame:
    """Fetch 4h data by resampling 1h candles (yfinance max 730 days for 1h)."""
    t = yf.Ticker(ticker)
    # yfinance allows max 730 days of 1h data
    df = t.history(period="60d", interval="1h")
    if df.empty:
        return df

    # Resample to 4h candles
    df_4h = df.resample("4h").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    }).dropna()

    return df_4h


def check_signals(config: dict) -> list:
    """Check all tickers for OTT signals on all timeframes."""
    ott_period = config["ott"]["period"]
    ott_percent = config["ott"]["percent"]
    ema_period = config["ema_period"]
    timeframes = config.get("alert_timeframes", config["timeframes"])
    zscore_cfg = config.get("zscore_alerts", {})
    zscore_enabled = zscore_cfg.get("enabled", True)
    zscore_levels = zscore_cfg.get("levels", [1.0, 1.5, 2.0, 2.5, 3.0])
    zscore_reset_band = zscore_cfg.get("reset_band", 0.5)
    fib_cfg = config.get("fib_alerts", {})
    fib_enabled = fib_cfg.get("enabled", True)
    fib_categories = fib_cfg.get("categories", ["Stocks"])
    # Categories tracked on the dashboard but never alerted on (e.g. FX, which is
    # held as a conversion reference rather than traded).
    exclude_categories = config.get("alert_exclude_categories", [])
    signals = []

    # Persistent alert state (dedupes z-score level + crypto cycle alerts across runs)
    cycle_state = load_cycle_state()

    # Flatten watchlist, skipping categories excluded from alerting
    all_tickers = {}
    for category, tickers in config["watchlist"].items():
        if category in exclude_categories:
            continue
        for yf_ticker, display_name in tickers.items():
            all_tickers[yf_ticker] = (display_name, category)

    for yf_ticker, (display_name, category) in all_tickers.items():
        for tf in timeframes:
            try:
                if tf == "daily":
                    df = fetch_daily_data(yf_ticker)
                elif tf == "4h":
                    df = fetch_4h_data(yf_ticker)
                else:
                    continue

                if df.empty or len(df) < ott_period + 10:
                    continue

                # OTT uses Open price (matching TradingView settings)
                src = df["Open"]
                ott_df = calculate_ott(src, period=ott_period, percent=ott_percent)
                sma_200 = calculate_sma(df["Close"], period=ema_period)

                price = df["Close"].iloc[-1]
                sma200_val = sma_200.iloc[-1]
                sma200_relation = "above" if price > sma200_val else "below"
                above_200 = price > sma200_val if pd.notna(sma200_val) else False
                date_str = df.index[-1].strftime("%Y-%m-%d %H:%M")

                ott_signal = ott_df["signal"].iloc[-1]
                is_index = category == "Indices"

                if is_index:
                    # ALWAYS-IN strategy for indices: buy back on an OTT buy or on a
                    # 5% dip below the level we last sold at.
                    #
                    # Locate the most recent OTT sell above the 200 SMA, then check
                    # whether an OTT buy has happened since it. If so we're already
                    # back in and the dip reference is spent — without this check the
                    # dip kept firing long after re-entry.
                    last_sell_price = None
                    sell_idx = None
                    for j in range(len(ott_df) - 2, 0, -1):
                        if ott_df["signal"].iloc[j] == -1:
                            sell_p = df["Close"].iloc[j]
                            sell_sma = sma_200.iloc[j]
                            if pd.notna(sell_sma) and sell_p > sell_sma:
                                last_sell_price = sell_p
                                sell_idx = j
                                break
                    if sell_idx is not None and (ott_df["signal"].iloc[sell_idx + 1:] == 1).any():
                        last_sell_price = None

                    if ott_signal == 1:
                        signals.append({
                            "type": "BUY",
                            "ticker": display_name,
                            "category": category,
                            "timeframe": tf,
                            "price": price,
                            "sma_200": sma200_val,
                            "sma_relation": sma200_relation,
                            "date": date_str,
                            "reason": "OTT buy signal",
                        })
                    elif last_sell_price:
                        # Dip buy-back, now deduped (it previously re-fired every day
                        # price sat below the threshold). Fires once per sell reference;
                        # re-arms if price recovers above the threshold, and a new sell
                        # sets a new reference and re-arms too.
                        threshold = last_sell_price * 0.95
                        istate = cycle_state.get(display_name, {})
                        ref = istate.get("index_dip_ref")
                        alerted = istate.get("index_dip_alerted", False)
                        if ref is None or abs(ref - float(last_sell_price)) > 0.01:
                            alerted = False
                        if price > threshold:
                            alerted = False
                        elif not alerted:
                            signals.append({
                                "type": "BUY",
                                "ticker": display_name,
                                "category": category,
                                "timeframe": tf,
                                "price": price,
                                "sma_200": sma200_val,
                                "sma_relation": sma200_relation,
                                "date": date_str,
                                "reason": (f"5% dip from last sell "
                                           f"(sold ${last_sell_price:.2f}, trigger ${threshold:.2f})"),
                            })
                            alerted = True
                        istate["index_dip_ref"] = float(last_sell_price)
                        istate["index_dip_alerted"] = alerted
                        cycle_state[display_name] = istate

                    # SELL: any OTT sell signal
                    if ott_signal == -1:
                        signals.append({
                            "type": "SELL",
                            "ticker": display_name,
                            "category": category,
                            "timeframe": tf,
                            "price": price,
                            "sma_200": sma200_val,
                            "sma_relation": sma200_relation,
                            "date": date_str,
                            "reason": "OTT sell signal",
                        })

                else:
                    # OTT + SMA strategy for stocks/crypto.
                    # BUY: OTT buy signal only. The standalone "crossed above 50 SMA"
                    # buy was removed — 50d distance/direction still feeds the DCA
                    # favorability score, which is the better read on it.
                    if ott_signal == 1:
                        signals.append({
                            "type": "BUY",
                            "ticker": display_name,
                            "category": category,
                            "timeframe": tf,
                            "price": price,
                            "sma_200": sma200_val,
                            "sma_relation": sma200_relation,
                            "date": date_str,
                            "reason": "OTT buy signal",
                        })

                    # SELL: OTT sell signal AND price above 200 SMA
                    if ott_signal == -1 and above_200:
                        signals.append({
                            "type": "SELL",
                            "ticker": display_name,
                            "category": category,
                            "timeframe": tf,
                            "price": price,
                            "sma_200": sma200_val,
                            "sma_relation": sma200_relation,
                            "date": date_str,
                            "reason": "OTT sell signal (above 200 SMA)",
                        })

                # NOTE: the "N% below 200d SMA" stock dip alerts (5/10/15/20/25/30%)
                # were removed — 102 armed thresholds whose signal is already folded
                # into the daily DCA favorability score via the fib retracement and
                # z-score inputs. Distance from the 200d SMA is still shown on the
                # dashboard and in the DCA digest.

                # FIBONACCI retracement buy alerts (weekly-detected swing) for the
                # configured fib categories (e.g. Stocks + Indices). Fire when the
                # current daily close is at/below a fib level while the trend is intact
                # (price above the swing low). The swing is detected on WEEKLY bars with
                # per-category params (indices use a smaller min_gain/reversal). Position-
                # based (fires on initial state), deduped per level; re-arms once price
                # recovers above a level; resets on a new swing high.
                if fib_enabled and category in fib_categories and tf == "daily" and len(df) >= 2:
                    fp = fib_params(fib_cfg, category)
                    try:
                        df_wk = fetch_weekly_data(yf_ticker)
                    except Exception:
                        df_wk = pd.DataFrame()
                    fib = calculate_fib_levels(
                        df_wk["High"], df_wk["Low"],
                        lookback=fp["lookback"], min_gain=fp["min_gain"],
                        reversal=fp["reversal"], ratios=fp["levels"],
                    ) if not df_wk.empty else None
                    if fib is not None and fib["swing_low"] < price < fib["swing_high"]:
                        fstate = cycle_state.get(display_name, {})
                        fib_alerted = fstate.get("fib_alerted", [])
                        prev_swing_high = fstate.get("fib_swing_high")

                        # New swing high => fresh setup, clear prior fired levels
                        if prev_swing_high is None or fib["swing_high"] > prev_swing_high * 1.001:
                            fib_alerted = []

                        lo_date = _fmt_date(fib["swing_low_date"])
                        hi_date = _fmt_date(fib["swing_high_date"])
                        for r in fp["levels"]:
                            level = fib["levels"][r]
                            # Re-arm: drop levels price has climbed back above
                            if price > level and r in fib_alerted:
                                fib_alerted.remove(r)
                            # Fire whenever price sits at/below the level (deduped)
                            if price <= level and r not in fib_alerted:
                                signals.append({
                                    "type": "BUY",
                                    "ticker": display_name,
                                    "category": category,
                                    "timeframe": tf,
                                    "price": price,
                                    "sma_200": sma200_val,
                                    "sma_relation": f"fib {r}",
                                    "date": date_str,
                                    "reason": (
                                        f"Retraced to {r} fib (${level:.2f}) of +{fib['gain'] * 100:.0f}% uptrend "
                                        f"(low ${fib['swing_low']:.2f} {lo_date} → high ${fib['swing_high']:.2f} {hi_date})"
                                    ),
                                })
                                fib_alerted.append(r)

                        fstate["fib_alerted"] = fib_alerted
                        fstate["fib_swing_high"] = fib["swing_high"]
                        cycle_state[display_name] = fstate

                # Z-SCORE buy alerts: how unusual the current distance below the
                # 200d SMA is, in standard deviations. Fires at each 0.5σ step on
                # the downside only (oversold/dip-buy). Buy-only by design — the
                # backtest validated -σ buys but not +σ sells (which fight the trend).
                # Crypto is excluded (it has its own 200w-EMA dip alerts).
                if zscore_enabled and tf == "daily" and category != "Crypto":
                    pct_series = ((df["Close"] - sma_200) / sma_200 * 100).dropna()
                    if len(pct_series) > 1 and pct_series.std() > 0:
                        zscore = (pct_series.iloc[-1] - pct_series.mean()) / pct_series.std()
                        zstate = cycle_state.get(display_name, {})
                        neg_alerted = zstate.get("zscore_neg", [])

                        # Re-arm once price returns within the reset band of the mean
                        if zscore >= -zscore_reset_band:
                            neg_alerted = []

                        for lvl in zscore_levels:
                            if zscore <= -lvl and lvl not in neg_alerted:
                                signals.append({
                                    "type": "BUY",
                                    "ticker": display_name,
                                    "category": category,
                                    "timeframe": tf,
                                    "price": price,
                                    "sma_200": sma200_val,
                                    "sma_relation": f"{zscore:+.1f}σ",
                                    "date": date_str,
                                    "reason": f"Stretched -{lvl:.1f}σ below 200d SMA (now {zscore:+.1f}σ)",
                                })
                                neg_alerted.append(lvl)

                        zstate["zscore_neg"] = neg_alerted
                        cycle_state[display_name] = zstate

            except Exception as e:
                print(f"  Error processing {display_name} ({tf}): {e}")

    # Crypto 4-year cycle alerts
    crypto_tickers = config["watchlist"].get("Crypto", {})
    dip_levels = [-10, -20, -30]  # percent below 200 week EMA
    cycle_config = config.get("crypto_cycle", {})
    sell_date_str = cycle_config.get("sell_date", "2029-11-01")
    alert_months = cycle_config.get("alert_months_before", 1)
    sell_date = datetime.strptime(sell_date_str, "%Y-%m-%d")
    sell_alert_date = sell_date - timedelta(days=alert_months * 30)

    # Build default buy windows
    default_windows = cycle_config.get("buy_windows", [])
    ticker_overrides = cycle_config.get("ticker_overrides", {})
    now_date = datetime.now()

    def build_buy_ranges(windows):
        ranges = []
        for w in windows:
            center = datetime.strptime(w["center"], "%Y-%m-%d")
            half = timedelta(days=w["months"] * 30)
            ranges.append((center - half, center + half))
        return ranges

    for yf_ticker, display_name in crypto_tickers.items():
        try:
            # Use ticker-specific windows if configured, otherwise default
            override = ticker_overrides.get(yf_ticker, {})
            windows = override.get("buy_windows", default_windows)
            buy_ranges = build_buy_ranges(windows)
            in_buy_window = any(start <= now_date <= end for start, end in buy_ranges)

            t = yf.Ticker(yf_ticker)
            df_w = t.history(period="5y", interval="1wk")
            if df_w.empty or len(df_w) < 200:
                continue

            ema_200w = calculate_ema(df_w["Close"], period=200)
            price = df_w["Close"].iloc[-1]
            ema_val = ema_200w.iloc[-1]
            if pd.isna(ema_val):
                continue

            pct_from_ema = (price - ema_val) / ema_val * 100
            ticker_state = cycle_state.get(display_name, {})
            date_str = df_w.index[-1].strftime("%Y-%m-%d")

            # Signal 1: CYCLE TIMING - alert when entering a buy window
            if in_buy_window and not ticker_state.get("window_alerted", False):
                signals.append({
                    "type": "BUY",
                    "ticker": display_name,
                    "category": "Crypto",
                    "timeframe": "weekly",
                    "price": price,
                    "sma_200": ema_val,
                    "sma_relation": f"{pct_from_ema:+.1f}% from 200w EMA",
                    "date": date_str,
                    "reason": "Entering 4-year cycle buy window",
                })
                ticker_state["window_alerted"] = True

            if not in_buy_window:
                ticker_state["window_alerted"] = False

            # Signal 2: EMA DIP LEVELS - alert at -10%, -20%, -30% below 200w EMA
            # For tickers with dip_only_in_window, only fire within buy window
            dip_allowed = in_buy_window if override.get("dip_only_in_window", False) else True
            if pct_from_ema > 0:
                # Above EMA - reset dip alerts
                ticker_state["alerted_levels"] = []
            elif dip_allowed:
                alerted = ticker_state.get("alerted_levels", [])
                for level in dip_levels:
                    if pct_from_ema <= level and level not in alerted:
                        signals.append({
                            "type": "BUY",
                            "ticker": display_name,
                            "category": "Crypto",
                            "timeframe": "weekly",
                            "price": price,
                            "sma_200": ema_val,
                            "sma_relation": f"{pct_from_ema:+.1f}% from 200w EMA",
                            "date": date_str,
                            "reason": f"Price is {level}% below 200 week EMA (${ema_val:.0f})",
                        })
                        alerted.append(level)
                ticker_state["alerted_levels"] = alerted

            # SELL alert: approaching cycle peak date
            if now_date >= sell_alert_date and not ticker_state.get("sell_alerted", False):
                days_to_peak = (sell_date - now_date).days
                signals.append({
                    "type": "SELL",
                    "ticker": display_name,
                    "category": "Crypto",
                    "timeframe": "weekly",
                    "price": price,
                    "sma_200": ema_val,
                    "sma_relation": f"{pct_from_ema:+.1f}% from 200w EMA",
                    "date": date_str,
                    "reason": f"Approaching cycle peak ({sell_date_str}). {days_to_peak} days remaining.",
                })
                ticker_state["sell_alerted"] = True

            cycle_state[display_name] = ticker_state

        except Exception as e:
            print(f"  Error checking crypto cycle {display_name}: {e}")

    # Analyst buy levels (e.g. Jacob @ Invest Answers, loaded weekly)
    signals.extend(check_analyst_levels(config, cycle_state))
    signals.extend(check_ia_levels(config, cycle_state))

    save_cycle_state(cycle_state)

    return signals


def load_analyst_levels():
    """Load analyst-provided buy levels (e.g. Jacob @ Invest Answers).

    Keyed by display name, updated weekly via the /js:invest-answers-jacob command:
        {"NVDA": {"buy_levels": [120, 100], "source": "...", "date": "YYYY-MM-DD"}}
    """
    path = os.path.join(SCRIPT_DIR, "analyst_levels.json")
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def check_analyst_levels(config: dict, cycle_state: dict) -> list:
    """Fire a BUY alert when the daily close reaches an analyst buy level.

    Each level fires once when price first closes at or below it, and re-arms
    once price closes back above the level (mirrors the SMA-dip dedupe logic).
    """
    analyst_levels = load_analyst_levels()
    if not analyst_levels:
        return []

    # Map display name -> (yf ticker, category)
    name_to_yf = {}
    for category, tickers in config["watchlist"].items():
        for yf_ticker, display_name in tickers.items():
            name_to_yf[display_name] = (yf_ticker, category)

    signals = []
    for display_name, info in analyst_levels.items():
        levels = info.get("buy_levels", [])
        if not levels:
            continue
        if display_name not in name_to_yf:
            print(f"  Analyst level for unknown ticker '{display_name}' - skipping")
            continue

        yf_ticker, category = name_to_yf[display_name]
        source = info.get("source", "Analyst")
        level_date = info.get("date", "")

        try:
            df = fetch_daily_data(yf_ticker)
            if df.empty or len(df) < 2:
                continue

            price = df["Close"].iloc[-1]
            date_str = df.index[-1].strftime("%Y-%m-%d %H:%M")

            state = cycle_state.get(display_name, {})
            alerted = state.get("analyst_alerted", [])
            still_below = []

            for lvl in levels:
                lvl = float(lvl)
                if price > lvl:
                    # Re-armed: price is back above this level
                    continue
                if lvl not in alerted:
                    when = f", set {level_date}" if level_date else ""
                    signals.append({
                        "type": "BUY",
                        "ticker": display_name,
                        "category": category,
                        "timeframe": "daily",
                        "price": price,
                        "sma_200": None,
                        "sma_relation": "analyst buy level",
                        "date": date_str,
                        "reason": f"Reached {source} buy level (${lvl:g}{when})",
                    })
                still_below.append(lvl)

            state["analyst_alerted"] = still_below
            cycle_state[display_name] = state

        except Exception as e:
            print(f"  Error checking analyst level {display_name}: {e}")

    return signals


def check_ia_levels(config: dict, cycle_state: dict) -> list:
    """Fire a BUY alert when the daily close reaches an IA level (the reverse-
    engineered Invest Answers accumulation bands: Level_k = trailing high x
    (1 - fib%)). Watches the configured levels (default L5/L4 = accumulation) for
    the tickers Jacob flags. Levels are recomputed live each run (they trail the
    high), and dedupe is keyed by level NUMBER so it survives that drift: each
    level fires once when price first closes at/below it, re-arming above it."""
    cfg = config.get("ia_level_alerts", {})
    if not cfg.get("enabled", False):
        return []
    watch = cfg.get("levels", [5, 4, 3])
    categories = cfg.get("categories", ["Stocks"])
    # Depth/conviction tag by level (backtest: deeper touches had bigger forward edge)
    depth = {5: "mild dip", 4: "moderate dip", 3: "deep dip — higher conviction",
             2: "very deep", 1: "extreme"}

    watch_tickers = []
    for category in categories:
        for yf_ticker, display_name in config["watchlist"].get(category, {}).items():
            watch_tickers.append((display_name, yf_ticker, category))

    signals = []
    for display_name, yf_ticker, category in watch_tickers:
        try:
            df = fetch_daily_data(yf_ticker)
            if df.empty or len(df) < 2:
                continue
            levels = atr_levels(df["High"])
            if not levels:
                continue
            price = df["Close"].iloc[-1]
            high = levels[6]
            date_str = df.index[-1].strftime("%Y-%m-%d %H:%M")

            state = cycle_state.get(display_name, {})
            alerted = state.get("ia_alerted", [])
            still_below = []
            for lvl in watch:
                level_price = levels.get(lvl)
                if level_price is None or price > level_price:
                    continue  # not reached / re-armed above the level
                if lvl not in alerted:
                    pct_off = (high - level_price) / high * 100 if high else 0
                    signals.append({
                        "type": "BUY",
                        "ticker": display_name,
                        "category": category,
                        "timeframe": "daily",
                        "price": price,
                        "sma_200": None,
                        "sma_relation": f"IA Level {lvl}",
                        "date": date_str,
                        "reason": (f"Reached IA Level {lvl} — {depth.get(lvl, '')} "
                                   f"(${level_price:.2f}, -{pct_off:.0f}% from high)"),
                    })
                still_below.append(lvl)

            state["ia_alerted"] = still_below
            cycle_state[display_name] = state
        except Exception as e:
            print(f"  Error checking IA level {display_name}: {e}")

    return signals


def load_cycle_state():
    """Load crypto cycle alert state (which levels have been alerted)."""
    state_path = os.path.join(SCRIPT_DIR, "cycle_state.json")
    if os.path.exists(state_path):
        with open(state_path) as f:
            return json.load(f)
    return {}


def save_cycle_state(state):
    """Save crypto cycle alert state."""
    state_path = os.path.join(SCRIPT_DIR, "cycle_state.json")
    with open(state_path, "w") as f:
        json.dump(state, f, indent=2)


def format_signal(sig: dict) -> str:
    """Format a signal as a Telegram message."""
    emoji = "\U0001f7e2" if sig["type"] == "BUY" else "\U0001f534"
    tf_map = {"daily": "Daily", "4h": "4H", "weekly": "Weekly"}
    tf_label = tf_map.get(sig["timeframe"], sig["timeframe"])
    lines = [
        f"{emoji} <b>{sig['type']} Signal: {sig['ticker']}</b> ({tf_label})",
        sig["reason"],
    ]
    if sig.get("sma_200") is not None:
        lines.append(
            f"Price: ${sig['price']:.2f} | 200 SMA: ${sig['sma_200']:.2f} ({sig['sma_relation']})"
        )
    else:
        lines.append(f"Price: ${sig['price']:.2f}")
    lines.append(f"{sig['category']} | {sig['date']}")
    return "\n".join(lines)


# A retracement this deep is the golden pocket — worth surfacing even when the
# z-score says the name isn't statistically cheap yet.
GOLDEN_POCKET = 0.5


def in_digest(row) -> bool:
    """Whether a ranked row earns a slot in the daily digest.

    Favoured only (cheap z-score + golden-pocket retrace + intact trend), by
    John's request on 2026-09-26: the digest is the buy-now list, and the
    cheap_shallow / golden-pocket-not-cheap tiers were noise against that. Those
    tiers are still visible on the dashboard's DCA table. If nothing is
    favoured the digest says so rather than padding with lesser tiers.
    """
    return row["tier"] == "favoured"


def check_treasury_premiums(config, state):
    """mNAV band alerts for crypto treasury stocks. Fires once when the EV
    multiple crosses a band (cheap / derisk / sell), re-arms once it has moved
    10% back the other way. State lives in cycle_state under the ticker as
    'mnav_alerted'. Returns (alerts, summaries): alerts are Telegram messages,
    summaries are 'MSTR 0.95x (fair)' strings for the digest."""
    cfg = config.get("treasury_companies", {})
    if not cfg.get("enabled", False):
        return [], []
    import treasury
    alerts, summaries = [], []
    for tk, e in cfg.items():
        if not isinstance(e, dict) or tk.startswith("_"):
            continue
        try:
            m = treasury.compute_mnav(tk, e)
        except Exception as ex:  # noqa: BLE001
            print(f"mNAV check skipped for {tk}: {ex}")
            continue
        if not m or m.get("mnav_ev") is None:
            continue
        x = m["mnav_ev"]; st = treasury.status(m)
        summaries.append(f"{tk} {x:.2f}× ({st})")
        ts = state.setdefault(tk, {})
        fired = set(ts.get("mnav_alerted", []))
        # re-arm: cheap re-arms once 10% above the cheap line; derisk/sell once 10% below their line
        if "cheap" in fired and x > m["cheap_below"] * 1.1:
            fired.discard("cheap")
        for band, line in (("derisk", m["derisk_above"]), ("sell", m["sell_above"])):
            if band in fired and x < line * 0.9:
                fired.discard(band)
        def msg(title, body):
            return (f"\U0001f3e6 <b>{title}: {tk}</b> ({m['name']})\n{body}\n"
                    f"Price ${m['price']:,.2f} · {m['holdings']:,.0f} {m['asset_label']} · NAV ${m['nav_per_share']:,.2f}/sh\n"
                    f"mNAV basic {m['mnav_basic']:.2f}× · EV {x:.2f}× · bands cheap ≤{m['cheap_below']:.1f} / derisk {m['derisk_above']:.1f} / sell {m['sell_above']:.1f}")
        if x >= m["sell_above"] and "sell" not in fired:
            alerts.append(msg("Treasury premium SELL", f"EV mNAV {x:.2f}× is at mania levels. Sell or switch into {m['alt'] or 'the coin'}."))
            fired.add("sell")
        elif x >= m["derisk_above"] and "derisk" not in fired:
            alerts.append(msg("Treasury premium DERISK", f"EV mNAV {x:.2f}× is rich. Move some into {m['alt'] or 'the coin'}; keep the exposure, drop the premium risk."))
            fired.add("derisk")
        elif x <= m["cheap_below"] and "cheap" not in fired:
            alerts.append(msg("Treasury at or below NAV", f"EV mNAV {x:.2f}×: the shares are worth less than the coin they hold. Accumulation zone."))
            fired.add("cheap")
        ts["mnav_alerted"] = sorted(fired)
    return alerts, summaries


def check_leap_positions(config, state, rows=None):
    """Status of held LEAPs (alerts/leap_positions.py). Returns (alerts, digest_lines).
    An exit-rule alert fires once per (position, rule) and is remembered in
    cycle_state under '_leap_positions' -> {id: [rules]}; it re-arms when the rule
    stops being true. Tier comes from the DCA ranking rows when supplied."""
    import leap_positions as lp
    positions = lp.load_positions()
    if not positions:
        return [], []
    by_name = {r["name"]: r for r in (rows or [])}
    statuses = lp.evaluate(positions, config, tier_lookup=lambda tk: by_name.get(tk))
    mem = state.setdefault("_leap_positions", {})
    alerts = []
    for s in statuses:
        if "error" in s:
            continue
        fired = set(mem.get(s["id"], []))
        now = set(s["flags"])
        for f in sorted(now - fired):
            alerts.append(lp.format_alert(s, f))
        mem[s["id"]] = sorted(now)          # re-arm anything no longer true
    return alerts, lp.format_digest_lines(statuses)


def leap_strong_setups(rows, config):
    """Strong LEAP setups among the favoured picks: favoured DCA tier AND premium
    not rich AND liquid contract (leaps.leap_flag == 'strong'). Only favoured
    names hit the options chain, so this is a handful of extra requests at most.
    Returns [(row, snapshot)] in digest order."""
    cfg = config.get("leaps", {})
    if not cfg.get("enabled", False) or not cfg.get("digest", True):
        return []
    import leaps  # lazy: only needed on digest runs
    cats = cfg.get("categories", [])
    out = []
    for r in rows:
        if r.get("tier") != "favoured" or r.get("category") not in cats or not r.get("yf_ticker"):
            continue
        try:
            close = fetch_daily_data(r["yf_ticker"], 200)["Close"]
            snap = leaps.fetch_leap_snapshot(
                r["yf_ticker"], float(r["price"]), close_series=close,
                target_delta=cfg.get("target_delta", leaps.TARGET_DELTA),
                min_months=cfg.get("min_months", leaps.MIN_MONTHS),
            )
            if snap and leaps.leap_flag("favoured", snap) == "strong":
                out.append((r, snap))
        except Exception as e:  # noqa: BLE001 — a chain hiccup must not sink the digest
            print(f"LEAP check skipped for {r['name']}: {e}")
    return out


def format_leap_lines(setups) -> list:
    """Digest lines for strong LEAP setups. One line per name: the contract,
    what one contract costs, and the premium-cost reads."""
    if not setups:
        return []
    lines = ["\U0001f3af <b>LEAP strong setups</b> (favoured + fair premium + liquid)"]
    for r, s in setups:
        exp = datetime.strptime(s["expiry"], "%Y-%m-%d").strftime("%b %y")
        proxy = f" via {s['symbol']}" if s["symbol"] != r["yf_ticker"] else ""
        ivrv = f"IV {s['atm_iv']*100:.0f}%/RV {s['rv90']*100:.0f}% = {s['iv_ratio']:.2f}×" if s.get("iv_ratio") else f"IV {s['atm_iv']*100:.0f}%"
        be = (s["breakeven"] / s["spot"] - 1) * 100
        lines.append(
            f"• {r['name']}{proxy} — ${s['strike']:g}C {exp} · Δ{s['delta']:.2f} · "
            f"mid ${s['mid']:,.2f} (${s['mid']*100:,.0f}/contract) · {ivrv} · "
            f"extrinsic {s['extrinsic_pct']:.1f}% · b/e {be:+.0f}% · OI {s['oi']:,}"
        )
    lines.append("")
    return lines


def format_dca_digest(rows, leap_setups=None, treasury_lines=None, position_lines=None) -> str:
    """DCA digest: the favoured picks per asset class (see in_digest). `rows` is
    the ranked output of dca_rank.analyse(), already ordered tier-then-score."""
    TIER_DOT = {"favoured": "\U0001f7e2", "cheap_shallow": "\U0001f7e1",
                "quality_not_cheap": "\U0001f535"}

    lines = ["\U0001f4ca <b>Daily DCA Picks</b>",
             datetime.now().strftime("%Y-%m-%d"),
             "\U0001f7e2 favoured: cheap (z ≤ -0.75) · golden-pocket retrace · trend intact",
             ""]

    cats = []
    for r in rows:
        if r["category"] not in cats:
            cats.append(r["category"])

    any_shown = False
    for cat in cats:
        picks = [r for r in rows if in_digest(r) and r["category"] == cat]
        if not picks:
            continue
        any_shown = True
        lines.append(f"<b>{cat}</b>")
        for r in picks:
            sector = f" [{r['sector']}]" if r.get("sector") else ""
            w200 = f" · +{r['above_200w_pct']}% vs 200w" if r.get("above_200w_pct") is not None else ""
            z = f" · {r['z']:+.1f}σ" if r.get("z") is not None else ""
            buy_as = f" · buy {r['buy_as']}" if r.get("buy_as") else ""
            lines.append(
                f"{TIER_DOT[r['tier']]} {r['name']}{sector} — {r['level']} fib · "
                f"{r['retrace_pct']}% retrace{z}{w200}{buy_as}"
            )
        lines.append("")

    if not any_shown:
        lines.append("No favoured setups today — nothing on the buy-now list.")
        lines.append("")

    lines.extend(format_leap_lines(leap_setups))
    if position_lines:
        lines.extend(position_lines)
    if treasury_lines:
        lines.append("\U0001f3e6 Treasury premiums (EV mNAV): " + " · ".join(treasury_lines))

    return "\n".join(lines).strip()


def send_dca_digest(bot_token, chat_id, config=None, treasury_lines=None):
    """Compute the DCA ranking and send the 'favoured now' digest, with a LEAP
    section appended whenever a favoured name is also a strong LEAP setup."""
    from dca_rank import analyse  # lazy import (pulls dashboard/yfinance)
    rows = analyse()
    leap_setups = leap_strong_setups(rows, config or {})
    position_lines = []
    try:
        state = load_cycle_state()
        p_alerts, position_lines = check_leap_positions(config or {}, state, rows)
        for m in p_alerts:
            print("  LEAP position alert"); send_telegram(bot_token, chat_id, m)
        if p_alerts:
            save_cycle_state(state)
    except Exception as e:  # noqa: BLE001
        print(f"LEAP positions check error: {e}")
    msg = format_dca_digest(rows, leap_setups, treasury_lines, position_lines)
    print("Sending DCA digest...")
    send_telegram(bot_token, chat_id, msg)


def main():
    config = load_config()

    # Load .env file if present (for local runs)
    env_path = os.path.join(SCRIPT_DIR, ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    key, val = line.split("=", 1)
                    os.environ.setdefault(key, val)

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") or config["telegram"]["bot_token"]
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or config["telegram"]["chat_id"]

    print(f"OTT Signal Checker - {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"Checking {sum(len(t) for t in config['watchlist'].values())} tickers...")
    print()

    signals = check_signals(config)

    # Crypto treasury mNAV bands (derisk / sell / cheap) — deduped in cycle_state.
    treasury_lines = []
    try:
        state = load_cycle_state()
        t_alerts, treasury_lines = check_treasury_premiums(config, state)
        for msg in t_alerts:
            print("  mNAV alert"); send_telegram(bot_token, chat_id, msg)
        if t_alerts:
            save_cycle_state(state)
    except Exception as e:  # noqa: BLE001
        print(f"Treasury premium check error: {e}")

    if signals:
        print(f"Found {len(signals)} signal(s):\n")
        for sig in signals:
            msg = format_signal(sig)
            print(f"  {sig['type']} {sig['ticker']} ({sig['timeframe']})")
            send_telegram(bot_token, chat_id, msg)
        print(f"\nSent {len(signals)} alert(s) to Telegram.")
    else:
        # No Telegram heartbeat on quiet days — the daily DCA digest below already
        # confirms the run happened.
        print("No signals today.")

    # DCA digest (favoured-now picks) — runs in the same run as the daily alerts.
    # If "daily" is true it fires every run; otherwise only on the configured
    # weekday (default Monday).
    dca_cfg = config.get("dca_summary", {})
    dca_due = dca_cfg.get("daily", False) or datetime.now().weekday() == dca_cfg.get("weekday", 0)
    if dca_cfg.get("enabled", True) and dca_due:
        try:
            send_dca_digest(bot_token, chat_id, config, treasury_lines)
        except Exception as e:
            print(f"DCA digest error: {e}")


if __name__ == "__main__":
    main()
