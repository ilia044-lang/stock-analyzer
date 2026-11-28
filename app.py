from flask import Flask, render_template, jsonify, request
import yfinance as yf
import pandas as pd
import numpy as np
import time
import requests
import datetime
import os, json
from concurrent.futures import ThreadPoolExecutor, as_completed

# מונע חסימה של Yahoo Finance על שרתי ענן — curl_cffi מחקה TLS של Chrome
yf.set_tz_cache_location("/tmp/yf_tz")
try:
    from curl_cffi import requests as cffi_requests
    _YF_SESSION = cffi_requests.Session(impersonate="chrome")
except Exception:
    _YF_SESSION = None

# ── Finnhub — fallback כשYahoo חוסם ────────────────────────────────────────
_FINNHUB_KEY = os.environ.get('FINNHUB_KEY', '')

def _fh_candles(ticker, days=100):
    """היסטוריית OHLCV — query2.yahoo endpoint עם iPhone UA (עוקף IP block)"""
    try:
        end   = int(time.time())
        start = end - days * 86400
        url   = (f"https://query2.finance.yahoo.com/v8/finance/chart/{ticker}"
                 f"?interval=1d&period1={start}&period2={end}")
        hdrs  = {
            'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15',
            'Accept': 'application/json',
            'Referer': 'https://finance.yahoo.com/',
        }
        r = requests.get(url, headers=hdrs, timeout=12)
        if r.status_code != 200:
            return None
        result = r.json().get('chart', {}).get('result', [None])[0]
        if not result:
            return None
        ts   = result.get('timestamp', [])
        q    = result.get('indicators', {}).get('quote', [{}])[0]
        adj  = result.get('indicators', {}).get('adjclose', [{}])[0]
        meta = result.get('meta', {})
        if not ts or not q.get('close') or not q.get('open'):
            return None
        opens  = list(q['open']); highs = list(q['high']); lows = list(q['low'])
        closes = list(adj.get('adjclose') or q['close'])
        vols   = list(q.get('volume') or [None] * len(ts))
        # תיקון "נר אחרון חסר": Yahoo מחזיר את יום המסחר האחרון עם close=None,
        # אבל המחיר האמיתי נמצא ב-meta.regularMarketPrice (אחרת מקבלים מחיר של יום אחורה)
        mp = meta.get('regularMarketPrice')
        if closes and closes[-1] is None and mp is not None:
            closes[-1] = mp
            if opens and opens[-1] is None: opens[-1] = meta.get('regularMarketOpen') or mp
            if highs and highs[-1] is None: highs[-1] = meta.get('regularMarketDayHigh') or mp
            if lows  and lows[-1]  is None: lows[-1]  = meta.get('regularMarketDayLow') or mp
            if vols  and vols[-1]  is None: vols[-1]  = meta.get('regularMarketVolume') or 0
        import datetime as _dt
        idx = pd.DatetimeIndex([_dt.datetime.utcfromtimestamp(t) for t in ts])
        df = pd.DataFrame({'Open': opens, 'High': highs, 'Low': lows,
                           'Close': closes, 'Volume': vols}, index=idx)
        return df.dropna(subset=['Close'])
    except Exception:
        return None

def _clean_ohlc(df):
    """הסר שורות עם Close חסר (NaN), ומלא OHLC/Volume חסרים — מונע מחיר/גרף null"""
    if df is None:
        return None
    try:
        df = df.dropna(subset=['Close']).copy()
        for col in ('Open', 'High', 'Low'):
            if col in df.columns:
                df[col] = df[col].fillna(df['Close'])
        if 'Volume' in df.columns:
            df['Volume'] = df['Volume'].fillna(0)
    except Exception:
        return df
    return df

def _price_history(ticker, stock, period='3mo', days=100):
    """היסטוריית מחירים אמינה: yfinance → ניקוי NaN → fallback ל-iPhone UA.
    מחזיר (df_נקי_או_None, used_fallback)."""
    df = None
    yf_stale = False
    try:
        raw = stock.history(period=period)
        # זיהוי "נר אחרון חסר": Yahoo מחזיר את היום האחרון עם close=NaN →
        # yfinance נראה תקין אבל חסר את המחיר העדכני (יום אחורה)
        if raw is not None and not raw.empty and pd.isna(raw['Close'].iloc[-1]):
            yf_stale = True
        df = _clean_ohlc(raw)
        if df is not None and (df.empty or len(df) < 2):
            df = None
    except Exception:
        df = None
    used_fallback = False
    # אם yfinance נכשל או חסר את הנר האחרון — נסה iPhone UA (שממלא מ-meta)
    if df is None or yf_stale:
        fb = _clean_ohlc(_fh_candles(ticker, days=days))
        if fb is not None and not fb.empty and len(fb) >= 2:
            df = fb
            used_fallback = True
    if df is None or df.empty or len(df) < 2:
        return None, used_fallback
    return df, used_fallback

def _fh_quote(ticker):
    """מחיר חי מ-Finnhub"""
    if not _FINNHUB_KEY:
        return {}
    try:
        r = requests.get(
            f"https://finnhub.io/api/v1/quote?symbol={ticker}&token={_FINNHUB_KEY}",
            timeout=8)
        return r.json()
    except Exception:
        return {}

def _fh_profile(ticker):
    """פרופיל חברה מ-Finnhub"""
    if not _FINNHUB_KEY:
        return {}
    try:
        r = requests.get(
            f"https://finnhub.io/api/v1/stock/profile2?symbol={ticker}&token={_FINNHUB_KEY}",
            timeout=8)
        return r.json()
    except Exception:
        return {}

# ── Portfolio storage — Supabase (cloud) + local file fallback ───────────────
_PF_FILE       = os.path.join(os.path.dirname(__file__), 'portfolio_data.json')
_SUPABASE_URL  = os.environ.get('SUPABASE_URL', '').rstrip('/')
_SUPABASE_KEY  = os.environ.get('SUPABASE_KEY', '')
_SB_HEADERS    = lambda: {
    'apikey': _SUPABASE_KEY,
    'Authorization': f'Bearer {_SUPABASE_KEY}',
    'Content-Type': 'application/json',
}

def _pf_load():
    # Supabase first (cloud)
    if _SUPABASE_URL and _SUPABASE_KEY:
        try:
            r = requests.get(
                f'{_SUPABASE_URL}/rest/v1/portfolio?id=eq.main&select=data',
                headers=_SB_HEADERS(), timeout=5)
            if r.ok:
                rows = r.json()
                if rows:
                    return rows[0]['data']
        except Exception:
            pass
    # Fallback — local file
    try:
        if os.path.exists(_PF_FILE):
            with open(_PF_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception:
        pass
    return {'positions': [], 'history': [], 'snapshots': []}

def _pf_save(data):
    ok = False
    # Save to Supabase (cloud)
    if _SUPABASE_URL and _SUPABASE_KEY:
        try:
            r = requests.post(
                f'{_SUPABASE_URL}/rest/v1/portfolio',
                headers={**_SB_HEADERS(), 'Prefer': 'resolution=merge-duplicates'},
                json={'id': 'main', 'data': data,
                      'updated_at': datetime.datetime.utcnow().isoformat()},
                timeout=5)
            ok = r.ok
        except Exception:
            pass
    # Always save locally too (backup)
    try:
        with open(_PF_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return ok

def _ticker(symbol):
    if _YF_SESSION is not None:
        return yf.Ticker(symbol, session=_YF_SESSION)
    return _ticker(symbol)

_trans_cache: dict = {}   # title → translated_title (mem-cache for server lifetime)

def translate_he(text):
    """תרגום לעברית — מנסה כמה ממשקים בזה אחר זה"""
    if not text or not text.strip():
        return text
    if text in _trans_cache:
        return _trans_cache[text]

    # 1. Google Translate (ללא מפתח — endpoint ציבורי)
    try:
        import urllib.parse
        encoded = urllib.parse.quote(text[:500])
        url = (f'https://translate.googleapis.com/translate_a/single'
               f'?client=gtx&sl=en&tl=he&dt=t&q={encoded}')
        r = requests.get(url, timeout=6, headers={'User-Agent': 'Mozilla/5.0'})
        data = r.json()
        parts = [seg[0] for seg in data[0] if seg[0]]
        result = ''.join(parts).strip()
        if result and result != text:
            _trans_cache[text] = result
            return result
    except Exception:
        pass

    # 2. MyMemory (גיבוי — מוגבל יומי)
    try:
        url = 'https://api.mymemory.translated.net/get'
        r = requests.get(url, params={'q': text[:400], 'langpair': 'en|he'}, timeout=5)
        result = r.json().get('responseData', {}).get('translatedText', '')
        if result and result != text and 'MYMEMORY WARNING' not in result:
            _trans_cache[text] = result
            return result
    except Exception:
        pass

    return text


def translate_news_batch(news_list):
    """מתרגם כותרות חדשות במקביל (עד 8 threads)"""
    if not news_list:
        return news_list
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(translate_he, n['title']): i for i, n in enumerate(news_list)}
        for fut in as_completed(futures):
            idx = futures[fut]
            try:
                news_list[idx]['title'] = fut.result()
            except Exception:
                pass
    return news_list
from market_data import (get_vix, get_fear_greed, get_dxy, get_us10y,
                         get_sector_performance, get_upcoming_events,
                         get_market_drivers, get_futures,
                         get_market_status, get_extended_hours)

app = Flask(__name__)

# Replace NaN/Inf with None globally so browser JSON.parse never fails
import math as _math
class _SafeJSONProvider(app.json_provider_class):
    def dumps(self, obj, **kw):
        def _fix(o):
            if isinstance(o, float) and (not _math.isfinite(o)):
                return None
            if isinstance(o, dict):
                return {k: _fix(v) for k, v in o.items()}
            if isinstance(o, list):
                return [_fix(v) for v in o]
            return o
        return super().dumps(_fix(obj), **kw)
app.json_provider_class = _SafeJSONProvider
app.json = _SafeJSONProvider(app)

# ─── Cache ────────────────────────────────────────────────────────────────────
_cache = {}

def cache_get(key, ttl=300):
    entry = _cache.get(key)
    if entry and (time.time() - entry[0]) < ttl:
        return entry[1]
    return None

def cache_set(key, value):
    _cache[key] = (time.time(), value)

# ─── Indicators ───────────────────────────────────────────────────────────────

def calc_ma20(close):
    return close.rolling(window=20).mean()


def calc_cci(high, low, close, period=14):
    tp = (high + low + close) / 3
    sma = tp.rolling(period).mean()
    mad = tp.rolling(period).apply(lambda x: np.mean(np.abs(x - np.mean(x))), raw=True)
    return (tp - sma) / (0.015 * mad)


def calc_atr(high, low, close, period=14):
    # Wilder's RMA — זהה ל-TradingView (לא SMA)
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs()
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1/period, adjust=False).mean()


def calc_rsi(close, period=14):
    # Wilder's Smoothed MA — זהה לשיטת TradingView
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1/period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, float('nan'))
    return 100 - (100 / (1 + rs))


def calc_ma50(close):
    return close.rolling(window=50).mean()


def calc_fibonacci(df_6mo):
    """
    פיבונאצ'י נכון — מזהה swing high ו-swing low אמיתיים ב-6 חודשים אחורה.
    בטרנד עולה: מהשפל הגדול האחרון → לשיא האחרון.
    בטרנד יורד: מהשיא הגדול האחרון → לשפל האחרון.
    """
    high  = df_6mo['High'].values.astype(float)
    low   = df_6mo['Low'].values.astype(float)
    n     = len(high)
    if n < 20:
        return None

    window = 5  # מינימום נרות בכל צד לפיבוט משמעותי

    # מציאת כל פיבוטי השיא והשפל
    pivot_highs = []
    pivot_lows  = []
    for i in range(window, n - window):
        if high[i] == max(high[i - window:i + window + 1]):
            pivot_highs.append((i, high[i]))
        if low[i] == min(low[i - window:i + window + 1]):
            pivot_lows.append((i, low[i]))

    if not pivot_highs or not pivot_lows:
        # fallback: max/min פשוט
        swing_high = float(df_6mo['High'].max())
        swing_low  = float(df_6mo['Low'].min())
        direction  = 'up'
    else:
        last_ph_i, last_ph_v = pivot_highs[-1]   # שיא פיבוט אחרון
        last_pl_i, last_pl_v = pivot_lows[-1]    # שפל פיבוט אחרון

        if last_ph_i > last_pl_i:
            # השיא אחרי השפל → טרנד עולה: שפל → שיא
            direction  = 'up'
            swing_low  = last_pl_v
            swing_high = last_ph_v
        else:
            # השפל אחרי השיא → טרנד יורד: שיא → שפל
            direction  = 'down'
            swing_high = last_ph_v
            swing_low  = last_pl_v

    diff = swing_high - swing_low
    if diff == 0:
        return None

    # רמות פיבו תמיד ביחס ל-swing_high → swing_low (גם בטרנד יורד)
    return {
        'direction': direction,
        'high':  round(swing_high, 2),
        'low':   round(swing_low,  2),
        '236':   round(swing_high - diff * 0.236, 2),
        '382':   round(swing_high - diff * 0.382, 2),
        '500':   round(swing_high - diff * 0.500, 2),
        '618':   round(swing_high - diff * 0.618, 2),
        '786':   round(swing_high - diff * 0.786, 2),
    }


def detect_chart_patterns(df):
    """
    זיהוי תבניות גרף קלאסיות על היסטוריה של עד 3 חודשים.
    מחזיר רשימת תבניות שזוהו, עם תיאור + כיוון + רמות מפתח.
    """
    close  = df['Close'].values.astype(float)
    high   = df['High'].values.astype(float)
    low    = df['Low'].values.astype(float)
    volume = df['Volume'].values.astype(float)
    n = len(close)
    if n < 20:
        return []

    current = close[-1]
    patterns = []

    # ── עזר: מציאת שיאים ושפלים מקומיים ──
    def local_highs(window=5):
        idx = []
        for i in range(window, n - window):
            if high[i] == max(high[i-window:i+window+1]):
                idx.append(i)
        return idx

    def local_lows(window=5):
        idx = []
        for i in range(window, n - window):
            if low[i] == min(low[i-window:i+window+1]):
                idx.append(i)
        return idx

    highs_idx = local_highs()
    lows_idx  = local_lows()

    # ════════════════════════════════════════
    # 1. ספל-וידית (Cup and Handle)
    # ════════════════════════════════════════
    if n >= 40:
        # מחפשים: שיא שמאלי → ירידה לשפל → עלייה חזרה לשיא → ידית (תיקון קטן) → פריצה
        cup_window = min(n - 5, 50)
        cup_high   = max(high[-cup_window:-cup_window//2])
        cup_low    = min(low[-cup_window+5:-5])
        cup_right  = max(high[-cup_window//2:-3])
        handle_low = min(low[-10:])
        depth_pct  = (cup_high - cup_low) / cup_high * 100
        symmetry   = abs(cup_high - cup_right) / cup_high

        if (10 < depth_pct < 35 and                  # עומק ספל 10-35%
                symmetry < 0.08 and                   # שני צדדים סימטריים
                handle_low > cup_low and              # הידית מעל שפל הספל
                (cup_high - handle_low) / cup_high < 0.15 and  # ידית לא יותר מ-15%
                current > cup_right * 0.97):          # מחיר קרוב לשפה הימנית
            breakout_target = round(cup_high * (1 + depth_pct / 100), 2)
            patterns.append({
                'name': 'ספל-וידית (Cup & Handle)',
                'emoji': '☕',
                'signal': 'bullish',
                'strength': 'חזק',
                'description': (
                    f"תבנית ספל-וידית מתגבשת — עומק ספל {depth_pct:.1f}%. "
                    f"'The wider the base the higher to space.' "
                    f"פריצה מעל {round(cup_right,2)} עם ווליום = כניסה."
                ),
                'target': breakout_target,
                'key_level': round(cup_right, 2),
                'what_it_means': 'ירידה ועלייה בצורת U = ספל. תיקון קטן לאחר = ידית. ככל שהספל רחב יותר — הפריצה חזקה יותר.',
            })

    # ════════════════════════════════════════
    # 2. ראש-וכתפיים (Head & Shoulders) — בריש
    # ════════════════════════════════════════
    if len(highs_idx) >= 3:
        for i in range(len(highs_idx) - 2):
            ls, hd, rs = highs_idx[i], highs_idx[i+1], highs_idx[i+2]
            if (high[hd] > high[ls] * 1.02 and    # ראש גבוה משתי הכתפיים
                    high[hd] > high[rs] * 1.02 and
                    abs(high[ls] - high[rs]) / high[hd] < 0.06 and  # כתפיים סימטריות
                    rs > n - 20):                  # תבנית עדכנית
                # קו צוואר — ממוצע השפלים בין הכתפיים
                neckline_lows = [low[j] for j in range(ls, rs+1)]
                neckline = sum(sorted(neckline_lows)[:3]) / 3
                target = round(neckline - (high[hd] - neckline), 2)
                if current < high[hd] * 0.98:     # לא בשיא עצמו
                    patterns.append({
                        'name': 'ראש-וכתפיים (H&S)',
                        'emoji': '👤',
                        'signal': 'bearish',
                        'strength': 'חזק מאוד',
                        'description': (
                            f"ראש-וכתפיים בריש — קו צוואר ב-{round(neckline,2)}. "
                            f"שבירת הצוואר = אות מכירה. יעד: {target}."
                        ),
                        'target': target,
                        'key_level': round(neckline, 2),
                        'what_it_means': 'שלושה שיאים: השני הכי גבוה = ראש. שניים בצדדים = כתפיים. שבירת קו הצוואר = אות מכירה חזק.',
                    })
                    break

    # ════════════════════════════════════════
    # 3. ראש-וכתפיים הפוך — בוליש
    # ════════════════════════════════════════
    if len(lows_idx) >= 3:
        for i in range(len(lows_idx) - 2):
            ls, hd, rs = lows_idx[i], lows_idx[i+1], lows_idx[i+2]
            if (low[hd] < low[ls] * 0.98 and
                    low[hd] < low[rs] * 0.98 and
                    abs(low[ls] - low[rs]) / (low[hd] + 0.001) < 0.06 and
                    rs > n - 20):
                neckline_highs = [high[j] for j in range(ls, rs+1)]
                neckline = sum(sorted(neckline_highs)[-3:]) / 3
                target = round(neckline + (neckline - low[hd]), 2)
                if current > low[hd] * 1.02:
                    patterns.append({
                        'name': 'ראש-וכתפיים הפוך',
                        'emoji': '🔃',
                        'signal': 'bullish',
                        'strength': 'חזק מאוד',
                        'description': (
                            f"ראש-וכתפיים הפוך — בוליש. קו צוואר ב-{round(neckline,2)}. "
                            f"פריצה מעל הצוואר = אות קנייה. יעד: {target}."
                        ),
                        'target': target,
                        'key_level': round(neckline, 2),
                        'what_it_means': 'שלושה שפלים: השני הכי נמוך = ראש. שניים בצדדים = כתפיים. פריצת קו הצוואר למעלה = אות קנייה חזק.',
                    })
                    break

    # ════════════════════════════════════════
    # 4. משולש עולה (Ascending Triangle) — בוליש
    # ════════════════════════════════════════
    if n >= 15:
        recent_highs = [high[i] for i in highs_idx if i > n - 30]
        recent_lows  = [low[i]  for i in lows_idx  if i > n - 30]
        if len(recent_highs) >= 2 and len(recent_lows) >= 2:
            res_flat  = max(recent_highs)
            hi_spread = (max(recent_highs) - min(recent_highs)) / res_flat
            lo_rising = recent_lows[-1] > recent_lows[0] if len(recent_lows) >= 2 else False
            if hi_spread < 0.04 and lo_rising and current > min(recent_lows):
                patterns.append({
                    'name': 'משולש עולה (Ascending Triangle)',
                    'emoji': '📐',
                    'signal': 'bullish',
                    'strength': 'בינוני-חזק',
                    'description': (
                        f"משולש עולה — התנגדות שטוחה ב-{round(res_flat,2)}, שפלים עולים. "
                        f"פריצה עם ווליום = כניסה. יעד: {round(res_flat * 1.08, 2)}."
                    ),
                    'target': round(res_flat * 1.08, 2),
                    'key_level': round(res_flat, 2),
                    'what_it_means': 'התנגדות אופקית קבועה + שפלים עולים = לחץ קנייה מצטבר. ככל שהמחיר מתכווץ — הפריצה קרובה.',
                })

    # ════════════════════════════════════════
    # 5. משולש יורד (Descending Triangle) — בריש
    # ════════════════════════════════════════
    if n >= 15:
        recent_highs = [high[i] for i in highs_idx if i > n - 30]
        recent_lows  = [low[i]  for i in lows_idx  if i > n - 30]
        if len(recent_highs) >= 2 and len(recent_lows) >= 2:
            sup_flat  = min(recent_lows)
            lo_spread = (max(recent_lows) - min(recent_lows)) / (sup_flat + 0.001)
            hi_falling = recent_highs[-1] < recent_highs[0] if len(recent_highs) >= 2 else False
            if lo_spread < 0.04 and hi_falling and current < max(recent_highs):
                patterns.append({
                    'name': 'משולש יורד (Descending Triangle)',
                    'emoji': '📐',
                    'signal': 'bearish',
                    'strength': 'בינוני-חזק',
                    'description': (
                        f"משולש יורד — תמיכה שטוחה ב-{round(sup_flat,2)}, שיאים יורדים. "
                        f"שבירת תמיכה = סיגנל מכירה. יעד: {round(sup_flat * 0.92, 2)}."
                    ),
                    'target': round(sup_flat * 0.92, 2),
                    'key_level': round(sup_flat, 2),
                    'what_it_means': 'תמיכה אופקית קבועה + שיאים יורדים = לחץ מכירה מצטבר. שבירת התמיכה = צניחה.',
                })

    # ════════════════════════════════════════
    # 6. משולש מתכנס (Symmetrical Triangle)
    # ════════════════════════════════════════
    if n >= 15:
        recent_highs = [high[i] for i in highs_idx if i > n - 25]
        recent_lows  = [low[i]  for i in lows_idx  if i > n - 25]
        if len(recent_highs) >= 2 and len(recent_lows) >= 2:
            hi_falling = recent_highs[-1] < recent_highs[0]
            lo_rising  = recent_lows[-1]  > recent_lows[0]
            range_now  = recent_highs[-1] - recent_lows[-1]
            range_then = recent_highs[0]  - recent_lows[0]
            tightening = range_now < range_then * 0.7
            if hi_falling and lo_rising and tightening:
                apex = round((recent_highs[-1] + recent_lows[-1]) / 2, 2)
                patterns.append({
                    'name': 'משולש מתכנס (Symmetrical)',
                    'emoji': '🔺',
                    'signal': 'neutral',
                    'strength': 'בינוני',
                    'description': (
                        f"משולש מתכנס — שיאים יורדים ושפלים עולים. "
                        f"השוק בלחץ — פריצה בקרוב. אפקס סביב {apex}. "
                        "כיוון הפריצה יקבע את הטרייד."
                    ),
                    'target': None,
                    'key_level': apex,
                    'what_it_means': 'שיאים יורדים + שפלים עולים = השוק בלחץ. הפריצה בקרוב — לא ידוע לאיזה כיוון. חכה לאישור.',
                })

    # ════════════════════════════════════════
    # 7. דגל (Flag) — בוליש
    # ════════════════════════════════════════
    if n >= 15:
        pole_start = max(0, n - 20)
        pole_high  = max(high[pole_start:n-5])
        pole_low   = min(low[pole_start:n-10])
        pole_gain  = (pole_high - pole_low) / (pole_low + 0.001) * 100
        flag_range = max(high[-7:]) - min(low[-7:])
        flag_pct   = flag_range / (pole_high + 0.001) * 100
        flag_trending_down = close[-1] < close[-5]  # דגל יורד קצת

        if (pole_gain > 10 and          # עמוד חזק > 10%
                flag_pct < 5 and         # דגל צר
                flag_trending_down and   # דגל יורד
                current > pole_low * 1.05):
            target = round(current + (pole_high - pole_low) * 0.8, 2)
            patterns.append({
                'name': 'דגל בוליש (Bull Flag)',
                'emoji': '🚩',
                'signal': 'bullish',
                'strength': 'חזק',
                'description': (
                    f"דגל בוליש — עמוד עלייה {pole_gain:.1f}%, ואז תיקון צר {flag_pct:.1f}%. "
                    f"פריצה מעל {round(max(high[-7:]),2)} = כניסה. יעד: {target}."
                ),
                'target': target,
                'key_level': round(max(high[-7:]), 2),
                'what_it_means': 'עמוד עלייה חד + תיקון קטן צידי = הפסקה לפני המשך. הדגל תמיד "מוריד" — כניסה בפריצה מעל הדגל.',
            })

    # ════════════════════════════════════════
    # 8. כפל תחתית (Double Bottom) — בוליש
    # ════════════════════════════════════════
    if len(lows_idx) >= 2:
        l1_i, l2_i = lows_idx[-2], lows_idx[-1]
        if (l2_i > l1_i + 5 and                          # מספיק מרחק בין שפלים
                abs(low[l1_i] - low[l2_i]) / low[l1_i] < 0.04 and  # שפלים קרובים
                l2_i > n - 15):                           # שפל שני אחרון
            peak_between = max(high[l1_i:l2_i])
            target = round(peak_between + (peak_between - low[l2_i]), 2)
            patterns.append({
                'name': 'כפל תחתית (Double Bottom)',
                'emoji': 'W',
                'signal': 'bullish',
                'strength': 'חזק',
                'description': (
                    f"כפל תחתית — שני שפלים קרובים ב-{round(low[l1_i],2)} ו-{round(low[l2_i],2)}. "
                    f"פריצה מעל {round(peak_between,2)} = אות כניסה. יעד: {target}."
                ),
                'target': target,
                'key_level': round(peak_between, 2),
                'what_it_means': 'שני שפלים זהים = רמת תמיכה חזקה. השוק ניסה לרדת פעמיים ונכשל. פריצה כלפי מעלה = שינוי מגמה.',
            })

    # ════════════════════════════════════════
    # 9. כפל שיא (Double Top) — בריש
    # ════════════════════════════════════════
    if len(highs_idx) >= 2:
        h1_i, h2_i = highs_idx[-2], highs_idx[-1]
        if (h2_i > h1_i + 5 and
                abs(high[h1_i] - high[h2_i]) / high[h1_i] < 0.04 and
                h2_i > n - 15):
            trough_between = min(low[h1_i:h2_i])
            target = round(trough_between - (high[h2_i] - trough_between), 2)
            patterns.append({
                'name': 'כפל שיא (Double Top)',
                'emoji': 'M',
                'signal': 'bearish',
                'strength': 'חזק',
                'description': (
                    f"כפל שיא — שני שיאים קרובים ב-{round(high[h1_i],2)} ו-{round(high[h2_i],2)}. "
                    f"שבירה מתחת {round(trough_between,2)} = אות מכירה. יעד: {target}."
                ),
                'target': target,
                'key_level': round(trough_between, 2),
                'what_it_means': 'שני שיאים זהים = התנגדות חזקה. השוק ניסה לפרוץ פעמיים ונכשל. שבירה כלפי מטה = ירידה חזקה.',
            })

    # ════════════════════════════════════════
    # 10. תנועת V (V-Recovery) — ריקושט חד
    # ════════════════════════════════════════
    if n >= 10:
        low_10  = min(low[-10:])
        low_idx = list(low[-10:]).index(low_10)
        gain_since_low = (current - low_10) / (low_10 + 0.001) * 100
        if gain_since_low > 8 and low_idx < 7:   # עלייה >8% משפל האחרון
            patterns.append({
                'name': 'ריקושט V חד',
                'emoji': '⚡',
                'signal': 'bullish',
                'strength': 'בינוני',
                'description': (
                    f"ריקושט חד — +{gain_since_low:.1f}% מהשפל ב-{round(low_10,2)}. "
                    "תשאלו: האם זה ריקושט אמיתי עם ווליום, או dead-cat bounce?"
                ),
                'target': None,
                'key_level': round(low_10, 2),
                'what_it_means': 'ירידה חדה ואז עלייה חדה = V. יכול להיות ריקושט אמיתי עם ווליום, או dead-cat bounce. חובה לבדוק ווליום.',
            })

    # ════════════════════════════════════════
    # 11. קונסולידציה (בסיס) — Wide Base
    # ════════════════════════════════════════
    if n >= 20:
        rng_20 = (max(high[-20:]) - min(low[-20:])) / (min(low[-20:]) + 0.001) * 100
        vol_20_avg = sum(volume[-20:]) / 20
        vol_5_avg  = sum(volume[-5:])  / 5
        vol_declining = vol_5_avg < vol_20_avg * 0.8
        if rng_20 < 10 and vol_declining:
            patterns.append({
                'name': 'קונסולידציה / בסיס רחב',
                'emoji': '🏗️',
                'signal': 'neutral',
                'strength': 'בינוני',
                'description': (
                    f"בסיס רחב — תנודתיות {rng_20:.1f}% ב-20 יום עם ווליום יורד. "
                    "'The wider the base the higher to space.' "
                    "לחכות לפריצה עם ווליום."
                ),
                'target': round(max(high[-20:]) * 1.05, 2),
                'key_level': round(max(high[-20:]), 2),
                'what_it_means': 'מחיר תקוע בטווח צר עם ווליום יורד = לחץ מצטבר. ככל שהבסיס רחב יותר — הפריצה חזקה יותר.',
            })

    return patterns


# ─── Analysis Functions ────────────────────────────────────────────────────────

def analyze_trend(close):
    if len(close) < 20:
        return {'monthly': 'neutral', 'weekly': 'neutral', 'monthly_change': 0, 'weekly_change': 0, 'signal': 'neutral', 'description': 'אין מספיק נתונים'}

    monthly_change = (close.iloc[-1] - close.iloc[-20]) / close.iloc[-20] * 100
    weekly_change  = (close.iloc[-1] - close.iloc[-5])  / close.iloc[-5]  * 100

    # Higher highs / higher lows over last 20 days
    highs = close.iloc[-20:]
    lows  = close.iloc[-20:]
    hh = highs.iloc[-1] > highs.iloc[:10].max()
    hl = lows.iloc[-1]  > lows.iloc[:10].min()
    ll = highs.iloc[-1] < highs.iloc[:10].max()
    lw = lows.iloc[-1]  < lows.iloc[:10].min()

    if (hh and hl) or monthly_change > 5:
        monthly = 'bullish'
    elif (ll and lw) or monthly_change < -5:
        monthly = 'bearish'
    else:
        monthly = 'neutral'

    weekly = 'bullish' if weekly_change > 2 else ('bearish' if weekly_change < -2 else 'neutral')

    if monthly == 'bullish' or weekly == 'bullish':
        signal = 'bullish'
        desc = f"טרנד עולה: חודש {monthly_change:+.1f}%, שבוע {weekly_change:+.1f}%"
    elif monthly == 'bearish' or weekly == 'bearish':
        signal = 'bearish'
        desc = f"טרנד יורד: חודש {monthly_change:+.1f}%, שבוע {weekly_change:+.1f}%"
    else:
        signal = 'neutral'
        desc = f"טרנד צידי: חודש {monthly_change:+.1f}%, שבוע {weekly_change:+.1f}%"

    # כלל 5 הימים — אחרי 5 ימים רצופים באותו כיוון, צפה לשינוי
    consecutive = 0
    consecutive_dir = 'none'
    for i in range(-1, -8, -1):
        try:
            if close.iloc[i] > close.iloc[i-1]:
                if consecutive_dir in ('none', 'up'):
                    consecutive_dir = 'up'
                    consecutive += 1
                else:
                    break
            else:
                if consecutive_dir in ('none', 'down'):
                    consecutive_dir = 'down'
                    consecutive += 1
                else:
                    break
        except IndexError:
            break

    five_day_warning = consecutive >= 5

    return {
        'monthly': monthly, 'weekly': weekly,
        'monthly_change': round(monthly_change, 2),
        'weekly_change': round(weekly_change, 2),
        'signal': signal, 'description': desc,
        'consecutive_days': consecutive,
        'consecutive_dir': consecutive_dir,
        'five_day_warning': five_day_warning,
    }


def analyze_candle(o, h, l, c):
    """
    זיהוי תבניות נרות יפניים — כולל תבניות חד-נרי, דו-נרי ותלת-נרי.
    תבניות לפי סדר חשיבות: חזקות יותר דורסות חלשות יותר.
    """
    if len(o) < 2:
        return {'patterns': [], 'signal': 'neutral', 'description': 'אין מספיק נתונים'}

    # נר נוכחי
    o1, h1, l1, c1 = float(o.iloc[-1]), float(h.iloc[-1]), float(l.iloc[-1]), float(c.iloc[-1])
    # נר קודם
    o2, h2, l2, c2 = float(o.iloc[-2]), float(h.iloc[-2]), float(l.iloc[-2]), float(c.iloc[-2])
    # לפני קודם (לתבניות תלת-נרי)
    has3 = len(o) >= 3
    if has3:
        o3, h3, l3, c3 = float(o.iloc[-3]), float(h.iloc[-3]), float(l.iloc[-3]), float(c.iloc[-3])

    range1 = h1 - l1 if h1 != l1 else 0.0001
    body1  = abs(c1 - o1)
    upper1 = h1 - max(o1, c1)
    lower1 = min(o1, c1) - l1
    body_pct1 = body1 / range1

    range2 = h2 - l2 if h2 != l2 else 0.0001
    body2  = abs(c2 - o2)

    bull1 = c1 > o1   # נר נוכחי ירוק
    bear1 = c1 < o1   # נר נוכחי אדום
    bull2 = c2 > o2   # נר קודם ירוק
    bear2 = c2 < o2   # נר קודם אדום

    patterns = []
    # רשימת סיגנלים לפי עוצמה (bull=+1, bear=-1, neutral=0)
    signals = []

    # ══════════════════════════════════════════
    # תבניות חד-נרי
    # ══════════════════════════════════════════

    # ── דוג'ים ──
    is_doji = body_pct1 < 0.08 and range1 > 0

    if is_doji:
        # דוג'י טאבלאית (Dragonfly) — פתיל תחתון ארוך, גוף בראש
        if lower1 > range1 * 0.6 and upper1 < range1 * 0.1:
            patterns.append("דוגי טאבלאית 🐉 — דחיית שפל, רמז בוליש")
            signals.append(1)
        # דוג'י מצבה (Gravestone) — פתיל עליון ארוך, גוף בתחתית
        elif upper1 > range1 * 0.6 and lower1 < range1 * 0.1:
            patterns.append("דוגי מצבה 🪦 — דחיית שיא, רמז בריש")
            signals.append(-1)
        # דוג'י רגיל
        else:
            patterns.append("דוג'י ⚖️ — חוסר החלטיות, מחכים לאישור")
            signals.append(0)

    # ── סביבון (Spinning Top) — גוף קטן, פתילים גדולים ──
    elif body_pct1 < 0.25 and upper1 > body1 * 0.5 and lower1 > body1 * 0.5:
        patterns.append("סביבון 🌀 — חוסר החלטיות, קונים ומוכרים מתמודדים")
        signals.append(0)

    # ── מרבוזו (Marubozu) — גוף מלא, כמעט ללא פתילים ──
    elif body_pct1 > 0.92:
        if bull1:
            patterns.append("מרבוזו בוליש 💪 — כוח קנייה מלא, ללא היסוס")
            signals.append(2)
        else:
            patterns.append("מרבוזו בריש 🔴 — כוח מכירה מלא, ללא היסוס")
            signals.append(-2)

    else:
        # ── פטיש (Hammer) — פתיל תחתון ארוך, גוף למעלה ──
        if lower1 >= 2 * body1 and upper1 <= body1 * 0.5 and range1 > 0:
            if bull1:
                patterns.append("פטיש ירוק 🔨 — דחיית שפל עם סגירה גבוהה, בוליש חזק")
                signals.append(2)
            else:
                patterns.append("פטיש אדום 🔨 — דחיית שפל, בוליש (גוף אדום פחות אידיאלי)")
                signals.append(1)

        # ── פטיש הפוך (Inverted Hammer) — פתיל עליון ארוך, גוף למטה ──
        elif upper1 >= 2 * body1 and lower1 <= body1 * 0.5 and bull1:
            patterns.append("פטיש הפוך 🔄 — ניסיון עלייה, צריך אישור ביום הבא")
            signals.append(1)

        # ── כוכב נופל (Shooting Star) — פתיל עליון ארוך + נר אדום ──
        elif upper1 >= 2 * body1 and lower1 <= body1 * 0.5 and bear1:
            patterns.append("כוכב נופל ⭐ — דחיית שיא, בריש")
            signals.append(-2)

        # ── איש תלוי (Hanging Man) — פטיש בסוף עלייה ──
        elif lower1 >= 2 * body1 and upper1 <= body1 * 0.5 and bear1:
            patterns.append("איש תלוי 🪝 — פטיש אדום בסוף עלייה, אזהרה בריש")
            signals.append(-1)

    # ══════════════════════════════════════════
    # תבניות דו-נרי
    # ══════════════════════════════════════════

    # ── בולען בוליש (Bullish Engulfing) ──
    if bull1 and bear2 and c1 >= o2 and o1 <= c2 and body1 > body2:
        patterns.append("בולען בוליש 🟢 — קונים בלעו את המוכרים לגמרי")
        signals.append(2)

    # ── בולען בריש (Bearish Engulfing) ──
    elif bear1 and bull2 and c1 <= o2 and o1 >= c2 and body1 > body2:
        patterns.append("בולען בריש 🔴 — מוכרים בלעו את הקונים לגמרי")
        signals.append(-2)

    # ── האראמי בוליש (Bullish Harami) — נר פנימי אחרי ירידה ──
    if bull1 and bear2 and c1 < o2 and o1 > c2 and body1 < body2 * 0.6:
        patterns.append("האראמי בוליש 🔵 — נר קטן בתוך נר גדול, עצירת ירידה")
        signals.append(1)

    # ── האראמי בריש (Bearish Harami) ──
    elif bear1 and bull2 and c1 > o2 and o1 < c2 and body1 < body2 * 0.6:
        patterns.append("האראמי בריש 🟠 — נר קטן בתוך נר גדול, עצירת עלייה")
        signals.append(-1)

    # ── נר פנימי (Inside Bar) — הנר נמצא בתוך הנר הקודם ──
    if h1 < h2 and l1 > l2 and not any("האראמי" in p for p in patterns):
        patterns.append("נר פנימי 📦 — התכווצות תנודתיות, לפני תנועה גדולה")
        signals.append(0)

    # ── נר חיצוני (Outside Bar) — הנר בולע את הנר הקודם ──
    if h1 > h2 and l1 < l2:
        if bull1:
            patterns.append("נר חיצוני ירוק 📈 — קונים שלטו בכל הטווח")
            signals.append(1)
        else:
            patterns.append("נר חיצוני אדום 📉 — מוכרים שלטו בכל הטווח")
            signals.append(-1)

    # ── פינצטה תחתית (Tweezer Bottom) — שני שפלים זהים ──
    if abs(l1 - l2) / (max(l1, l2) + 0.0001) < 0.003 and bear2 and bull1:
        patterns.append("פינצטה תחתית 🔧 — דחיית שפל כפולה, בוליש")
        signals.append(2)

    # ── פינצטה עליונה (Tweezer Top) — שני שיאים זהים ──
    if abs(h1 - h2) / (max(h1, h2) + 0.0001) < 0.003 and bull2 and bear1:
        patterns.append("פינצטה עליונה 🔧 — דחיית שיא כפולה, בריש")
        signals.append(-2)

    # ── קו חוצה (Piercing Line) — ירידה חדה ואחריה כיסוי >50% ──
    if bear2 and bull1 and o1 < l2 and c1 > (o2 + c2) / 2 and body2 > range2 * 0.5:
        patterns.append("קו חוצה 💉 — קונים חזרו בחוזקה, בוליש")
        signals.append(2)

    # ── כיסוי עננה כהה (Dark Cloud Cover) ──
    if bull2 and bear1 and o1 > h2 and c1 < (o2 + c2) / 2 and body2 > range2 * 0.5:
        patterns.append("עננה כהה ☁️ — מוכרים חזרו בחוזקה, בריש")
        signals.append(-2)

    # ══════════════════════════════════════════
    # תבניות תלת-נרי
    # ══════════════════════════════════════════

    if has3:
        bull3 = c3 > o3
        bear3 = c3 < o3
        body3 = abs(c3 - o3)

        # ── כוכב בוקר (Morning Star) — ירידה, סביבון/דוגי, עלייה ──
        if (bear3 and body3 > 0 and
                abs(c2 - o2) / (h2 - l2 + 0.0001) < 0.3 and
                bull1 and c1 > (o3 + c3) / 2):
            patterns.append("כוכב בוקר 🌅 — תבנית היפוך בוליש קלאסית (3 נרות)")
            signals.append(3)

        # ── כוכב ערב (Evening Star) — עלייה, סביבון/דוגי, ירידה ──
        elif (bull3 and body3 > 0 and
              abs(c2 - o2) / (h2 - l2 + 0.0001) < 0.3 and
              bear1 and c1 < (o3 + c3) / 2):
            patterns.append("כוכב ערב 🌆 — תבנית היפוך בריש קלאסית (3 נרות)")
            signals.append(-3)

        # ── שלושה חיילים לבנים (Three White Soldiers) ──
        if (bull1 and bull2 and bull3 and
                c1 > c2 > c3 and
                o1 > o2 > o3 and
                body1 > range1 * 0.5 and body2 > range2 * 0.5):
            patterns.append("3 חיילים לבנים 🪖🪖🪖 — עלייה חזקה ומסודרת, בוליש חזק")
            signals.append(3)

        # ── שלושה עורבים שחורים (Three Black Crows) ──
        elif (bear1 and bear2 and bear3 and
              c1 < c2 < c3 and
              o1 < o2 < o3 and
              body1 > range1 * 0.5 and body2 > range2 * 0.5):
            patterns.append("3 עורבים שחורים 🦅🦅🦅 — ירידה חזקה ומסודרת, בריש חזק")
            signals.append(-3)

        # ── קיקר בוליש (Bullish Kicker) — גפ בין נר אדום לנר ירוק ──
        if bear2 and bull1 and o1 >= c2:
            patterns.append("קיקר בוליש ⚡ — גפ חד מנר אדום לנר ירוק, שינוי כיוון מהיר")
            signals.append(3)

        # ── קיקר בריש (Bearish Kicker) ──
        elif bull2 and bear1 and o1 <= c2:
            patterns.append("קיקר בריש ⚡ — גפ חד מנר ירוק לנר אדום, שינוי כיוון מהיר")
            signals.append(-3)

    # ══════════════════════════════════════════
    # קביעת סיגנל סופי
    # ══════════════════════════════════════════

    if not patterns:
        patterns.append("נר רגיל — אין תבנית מיוחדת")
        signals.append(0)

    # ממוצע משוקלל לפי עוצמה
    total = sum(signals)
    if total >= 2:
        signal = 'bullish'
    elif total <= -2:
        signal = 'bearish'
    elif total > 0:
        signal = 'bullish'
    elif total < 0:
        signal = 'bearish'
    else:
        signal = 'neutral'

    desc = ' | '.join(patterns)
    return {
        'patterns': patterns,
        'signal': signal,
        'description': desc,
        'signal_strength': total,   # עוצמת הסיגנל המצטבר
    }


def analyze_volume(volume, close):
    """
    לפי שיטת מיכה סטוקס:
    - ווליום יורד בירידה = בוליש (המוכרים נחלשים — ריקושט בדרך)
    - ווליום עולה בירידה = בריש (מוכרים חזקים)
    - ווליום עולה בעלייה + נר שינוי כיוון = בוליש (קונים נכנסו)
    """
    if len(volume) < 5:
        return {'signal': 'neutral', 'description': 'אין מספיק נתונים', 'ratio': 1}

    avg = volume.iloc[-20:].mean() if len(volume) >= 20 else volume.mean()
    last_vol  = volume.iloc[-1]
    prev_vol  = volume.iloc[-2]
    ratio     = last_vol / avg if avg > 0 else 1
    up_day    = close.iloc[-1] > close.iloc[-2]
    vol_falling = last_vol < prev_vol  # ווליום יורד ביחס לאתמול

    if up_day:
        if ratio > 1.2:
            signal = 'bullish'
            desc   = f"עלייה עם ווליום גבוה ({ratio:.1f}x ממוצע) — קונים נכנסו בכוח"
        else:
            signal = 'neutral'
            desc   = f"עלייה עם ווליום נמוך ({ratio:.1f}x) — עלייה בלי ביטחון"
    else:
        # יום ירידה
        if vol_falling and ratio < 1.0:
            signal = 'bullish'
            desc   = f"ירידה עם ווליום יורד ({ratio:.1f}x) — המוכרים נחלשים, ריקושט מתקרב"
        elif ratio > 1.3:
            signal = 'bearish'
            desc   = f"ירידה עם ווליום גבוה ({ratio:.1f}x) — מוכרים חזקים, זהירות"
        elif vol_falling:
            signal = 'neutral'
            desc   = f"ירידה עם ווליום קצת יורד ({ratio:.1f}x) — עייפות מוכרים"
        else:
            signal = 'neutral'
            desc   = f"ירידה עם ווליום ממוצע ({ratio:.1f}x)"

    return {
        'signal': signal, 'description': desc,
        'ratio': round(ratio, 2),
        'last_volume': int(last_vol),
        'avg_volume': int(avg)
    }


def analyze_ma20(close, weekly_change=0):
    """
    לפי שיטת לייב 20:
    - מחיר מעל MA20 + ממוצע עולה = טרנד בוליש, כניסה עם הטרנד
    - מחיר רחוק מאוד מתחת ל-MA20 (>5%) = הזדמנות ריקושט — מניות חוזרות לממוצע
    - מחיר קצת מתחת ל-MA20 = בריש / ניטרלי
    """
    if len(close) < 21:
        return {'signal': 'neutral', 'description': 'אין מספיק נתונים', 'ma20': 0, 'distance_pct': 0}

    ma = calc_ma20(close)
    curr_price = close.iloc[-1]
    curr_ma    = ma.iloc[-1]
    prev_ma    = ma.iloc[-2]

    above     = curr_price > curr_ma
    ma_rising = curr_ma > prev_ma
    dist      = (curr_price - curr_ma) / curr_ma * 100

    if above and ma_rising:
        signal = 'bullish'
        desc = f"מחיר מעל ממוצע 20 עולה ({dist:+.1f}%) — טרנד בוליש קלאסי"
    elif above and dist > 3 and weekly_change > 2:
        signal = 'bullish'
        desc = f"מחיר {dist:+.1f}% מעל ממוצע 20 עם שבוע חזק — מומנטום בוליש"
    elif above:
        signal = 'neutral'
        desc = f"מחיר מעל ממוצע 20 אבל הממוצע מאט ({dist:+.1f}%)"
    elif dist < -8:
        # רחוק מאוד מתחת = הזדמנות ריקושט לפי לייב 20
        signal = 'bullish'
        desc = f"מחיר {dist:.1f}% מתחת ממוצע 20 — מרחק אדיר, מניות חוזרות לממוצע (לייב 20)"
    elif dist < -4:
        signal = 'neutral'
        desc = f"מחיר {dist:.1f}% מתחת ממוצע 20 — מתקרב לאזור ריקושט"
    else:
        signal = 'bearish'
        desc = f"מחיר {dist:.1f}% מתחת ממוצע 20 — סביבה בריש, לא נכנסים"

    return {
        'signal': signal, 'description': desc,
        'current_price': round(curr_price, 2),
        'ma20': round(curr_ma, 2),
        'distance_pct': round(dist, 2)
    }


def analyze_gaps(open_p, high, low, close, today_open=None):
    gaps_up, gaps_down = [], []
    lookback = min(30, len(open_p) - 1)

    for i in range(len(open_p) - lookback, len(open_p)):
        if i == 0:
            continue
        prev_h = high.iloc[i - 1]
        prev_l = low.iloc[i - 1]
        curr_o = open_p.iloc[i]
        date   = str(open_p.index[i].date())

        if curr_o > prev_h * 1.002:
            future_lows = low.iloc[i:]
            filled = future_lows.min() <= prev_h
            if not filled:
                gaps_up.append({'level': round(prev_h, 2), 'date': date})
        elif curr_o < prev_l * 0.998:
            future_highs = high.iloc[i:]
            filled = future_highs.max() >= prev_l
            if not filled:
                gaps_down.append({'level': round(prev_l, 2), 'date': date})

    # בדוק גאפ של היום — open היום מול high של אתמול
    if today_open is not None:
        last_high = high.iloc[-1]
        last_low  = low.iloc[-1]
        today_date = 'היום'
        if today_open > last_high * 1.002:
            gaps_up.append({'level': round(last_high, 2), 'date': today_date})
        elif today_open < last_low * 0.998:
            gaps_down.append({'level': round(last_low, 2), 'date': today_date})

    if gaps_up and not gaps_down:
        signal = 'bullish'
        desc = f"יש {len(gaps_up)} גאפ פתוח למעלה - מגנט עולה"
    elif gaps_down and not gaps_up:
        signal = 'bearish'
        desc = f"יש {len(gaps_down)} גאפ פתוח למטה - מגנט יורד"
    elif gaps_up and gaps_down:
        signal = 'neutral'
        desc = f"גאפים בשני הכיוונים ({len(gaps_up)} למעלה, {len(gaps_down)} למטה)"
    else:
        signal = 'neutral'
        desc = "אין גאפים פתוחים משמעותיים"

    return {
        'signal': signal, 'description': desc,
        'gaps_up': gaps_up[-3:],
        'gaps_down': gaps_down[-3:]
    }


def analyze_cci(high, low, close):
    """
    לפי שיטת לייב 20 (סדר עדיפות אחרון לפי מיכה):
    הסיגנל הכי חשוב: CCI חוצה את -100 כלפי מעלה = אות כניסה
    - CCI עבר מתחת -100 ועכשיו חוצה למעלה = STRONG BULLISH
    - CCI מתחת -100 ועולה = בוליש (ריקושט)
    - CCI עובר 0 כלפי מטה = בריש
    - CCI מעל +100 = מומנטום, עם טרנד = בוליש
    """
    if len(close) < 15:
        return {'signal': 'neutral', 'description': 'אין מספיק נתונים', 'value': 0}

    cci    = calc_cci(high, low, close, period=14)
    val    = cci.iloc[-1]
    prev   = cci.iloc[-2]
    rising = val > prev

    # כללי CCI לפי מיכה סטוקס (מהסרטון w-NGbxzMcDY):
    # - עובר מעל -100 = איתות קנייה
    # - מעל 0 = 2-4 ימים נוספים של עליות
    # - מעל +100 = אוברבוט (אבל יכול להמשיך)
    # - עובר מתחת 0 = איתות מכירה, 2-4 ימים נוספים של ירידות
    crossed_minus100_up = prev < -100 <= val
    crossed_zero_down   = prev >= 0 > val
    crossed_zero_up     = prev < 0 <= val

    if crossed_minus100_up:
        signal = 'bullish'
        desc = f"CCI(14) = {val:.0f} — חצה את -100 כלפי מעלה! איתות קנייה חזק 🎯"
    elif crossed_zero_down:
        signal = 'bearish'
        desc = f"CCI(14) = {val:.0f} — חצה את קו האפס כלפי מטה — 2-4 ימי ירידות צפויים"
    elif crossed_zero_up:
        signal = 'bullish'
        desc = f"CCI(14) = {val:.0f} — חצה את קו האפס כלפי מעלה — 2-4 ימי עליות צפויים"
    elif val < -100 and rising:
        signal = 'bullish'
        desc = f"CCI(14) = {val:.0f} — אקסטרים אוסלד ועולה, ממתין לחציית -100"
    elif val < -100:
        signal = 'neutral'
        desc = f"CCI(14) = {val:.0f} — אוסלד קיצוני, עדיין יורד. המתן לחציית -100"
    elif val > 100 and rising:
        signal = 'bullish'
        desc = f"CCI(14) = {val:.0f} — אוברבוט ועולה, מומנטום חזק"
    elif val > 100 and not rising:
        signal = 'neutral'
        desc = f"CCI(14) = {val:.0f} — אוברבוט ומאט, שים לב לתיקון"
    elif val > 0:
        signal = 'neutral'
        desc = f"CCI(14) = {val:.0f} — טריטוריה חיובית, ניטרלי"
    else:
        signal = 'neutral'
        desc = f"CCI(14) = {val:.0f} — שלילי, מומנטום חלש"

    return {'signal': signal, 'description': desc, 'value': round(val, 2)}


def self_diagnose(df, trend, candle, volume, ma20, gaps, cci,
                  bullish, bearish, neutral, contradictory,
                  atr_val, current_price, next_earnings):
    """
    בודק את איכות הניתוח ומחזיר דו"ח שיפורים + ציון אמינות.
    """
    issues      = []  # בעיות / אזהרות
    strengths   = []  # חוזקות של הניתוח הנוכחי
    suggestions = []  # המלצות לשיפור
    score       = 100  # מתחיל מ-100 ומורד נקודות

    # ── 1. איכות נתונים ──
    days = len(df)
    if days < 30:
        issues.append({'level': 'error', 'text': f'רק {days} ימי מסחר בהיסטוריה — מינימום 30 לניתוח אמין'})
        suggestions.append('לחכות לצבירת נתונים נוספים לפני כניסה')
        score -= 20
    elif days < 50:
        issues.append({'level': 'warning', 'text': f'{days} ימי מסחר — ניתוח סביר אך לא אופטימלי'})
        score -= 5

    # ── 2. ווליום ──
    vol_ratio = volume.get('ratio', 1)
    avg_vol   = volume.get('avg_volume', 0)
    if avg_vol < 100_000:
        issues.append({'level': 'error', 'text': f'ווליום ממוצע נמוך מאוד ({avg_vol:,}) — מניה לא נזילה, סיכון גבוה'})
        suggestions.append('הימנע ממניות עם ווליום ממוצע מתחת ל-100K — קשה לצאת בזמן')
        score -= 25
    elif avg_vol < 500_000:
        issues.append({'level': 'warning', 'text': f'ווליום ממוצע בינוני ({avg_vol:,}) — היזהר עם גודל פוזיציה'})
        score -= 10

    if vol_ratio < 0.4:
        issues.append({'level': 'warning', 'text': f'ווליום היום נמוך מאוד ({vol_ratio:.1f}x ממוצע) — אין עניין מוסדי'})
        suggestions.append('המתן לעלייה בווליום לפני כניסה — זה מאשש את הכיוון')
        score -= 10
    elif vol_ratio > 2.0:
        strengths.append(f'ווליום גבוה ({vol_ratio:.1f}x ממוצע) — עניין מוסדי ברור, אמינות גבוהה')

    # ── 3. נתונים סותרים ──
    if contradictory:
        issues.append({'level': 'error', 'text': 'נר ווליום סותרים — לפי מיכה: "נתונים סותרים = לא להיכנס"'})
        suggestions.append('המתן עד שהנר והווליום מסמנים אותו כיוון לפני כניסה')
        score -= 20

    # ── 4. ריבוי ניטרלים ──
    if neutral >= 3:
        issues.append({'level': 'warning', 'text': f'{neutral} פרמטרים ניטרליים — תמונה מעורבת, קשה להגיד כיוון'})
        suggestions.append('חכה לירידת ניטרליים — צריך לפחות 4 בוליש ברורים')
        score -= 10

    # ── 5. CCI ──
    cci_val = cci.get('value', 0)
    if -100 <= cci_val <= 100 and cci_val < 0:
        issues.append({'level': 'info', 'text': f'CCI = {cci_val:.0f} — שלילי אבל לא קיצוני. מחכים לחציית -100'})
    elif cci_val < -100:
        strengths.append(f'CCI = {cci_val:.0f} — אוסלד קיצוני, קרוב לאות כניסה (חציית -100)')

    # ── 6. MA20 ──
    dist = ma20.get('distance_pct', 0)
    if -4 < dist < 0:
        issues.append({'level': 'info', 'text': f'מחיר {dist:.1f}% מתחת MA20 — "אזור אפור", קצת רחוק אבל לא מספיק'})
        suggestions.append(f'לפי לייב 20: כניסה עדיפה כש-8%+ מתחת ל-MA20 (כרגע {dist:.1f}%)')
        score -= 5
    elif dist < -8:
        strengths.append(f'מחיר {dist:.1f}% מתחת MA20 — "גומיה מתוחה" — סיכוי ריקושט גבוה')

    # ── 7. ATR / תנודתיות ──
    atr_pct = atr_val / current_price * 100 if current_price > 0 else 0
    if atr_pct > 8:
        issues.append({'level': 'warning', 'text': f'ATR = {atr_pct:.1f}% — תנודתיות גבוהה מאוד, SL רחוק = סיכון גדול'})
        suggestions.append(f'תנודתיות {atr_pct:.1f}% — הקטן גודל פוזיציה בהתאם לניהול סיכון')
        score -= 8
    elif atr_pct < 1:
        issues.append({'level': 'info', 'text': f'ATR = {atr_pct:.1f}% — תנודתיות נמוכה מאוד, קשה לעשות כסף'})
        score -= 5

    # ── 8. דוח קרוב ──
    if next_earnings:
        import datetime
        try:
            days_to_earnings = (datetime.date.fromisoformat(next_earnings) - datetime.date.today()).days
            if 0 < days_to_earnings <= 7:
                issues.append({'level': 'error', 'text': f'דוח רבעוני בעוד {days_to_earnings} ימים! — סיכון גבוה לתנועה חדה'})
                suggestions.append('לא להיכנס לפני דוח — אלא אם כן מאד בטוח. שקול לחכות ליום אחרי הדוח.')
                score -= 20
            elif 0 < days_to_earnings <= 14:
                issues.append({'level': 'warning', 'text': f'דוח רבעוני בעוד {days_to_earnings} ימים — שים לב'})
                suggestions.append(f'עוד {days_to_earnings} ימים לדוח — שים SL הדוק יותר')
                score -= 8
        except Exception:
            pass

    # ── 9. חוזקות נוספות ──
    if bullish >= 5:
        strengths.append('5+ פרמטרים בוליש — סטאפ חזק ביותר, לפי מיכה כניסה מלאה')
    elif bullish >= 4:
        strengths.append('4 פרמטרים בוליש — סטאפ טוב, כניסה חלקית מוצדקת')

    if gaps.get('gaps_up') and len(gaps['gaps_up']) > 0:
        strengths.append(f'גאפ פתוח למעלה ב-{gaps["gaps_up"][0]["level"]} — יעד ברור (80% גאפים נסגרים)')

    if trend.get('five_day_warning'):
        issues.append({'level': 'info', 'text': f'{trend["consecutive_days"]} ימים רצופים — כלל 5 הימים: צפה לשינוי כיוון'})

    # ── ציון סופי ──
    score = max(0, min(100, score))
    if score >= 80:
        score_label = 'ניתוח אמין'
        score_color = 'green'
    elif score >= 60:
        score_label = 'ניתוח סביר'
        score_color = 'yellow'
    elif score >= 40:
        score_label = 'ניתוח חלש'
        score_color = 'orange'
    else:
        score_label = 'ניתוח לא אמין'
        score_color = 'red'

    return {
        'score': score,
        'score_label': score_label,
        'score_color': score_color,
        'issues': issues,
        'strengths': strengths,
        'suggestions': suggestions,
    }


def generate_narrative(ticker, company_name, current_price, currency,
                        trend, candle, volume, ma20, gaps, cci,
                        bullish, bearish, neutral, rec_key):
    """
    ניתוח בסגנון מיכה סטוק — לייב 20.
    עובר על הצ'קליסט לפי הסדר: טרנד → נר → ווליום → MA20 → גאפים → CCI
    ואז נותן סיכום + תוכנית מסחר.
    """
    lines = []
    consec     = trend.get('consecutive_days', 0)
    consec_dir = trend.get('consecutive_dir', 'none')
    dist       = ma20['distance_pct']
    cci_val    = cci['value']
    ma20_val   = ma20['ma20']

    # ══ פתיח ══
    monthly_ch = trend['monthly_change']
    weekly_ch  = trend['weekly_change']
    dir_he = 'ירוקים' if consec_dir == 'up' else 'אדומים' if consec_dir == 'down' else ''

    lines.append(
        f"בוא נעבור על הצ'קליסט של {ticker} ({current_price} {currency}). "
        f"חודש אחרון: {monthly_ch:+.1f}%, שבוע: {weekly_ch:+.1f}%."
    )

    # ══ שאלה 1: ימים רצופים ══
    if consec >= 7 and consec_dir == 'up':
        lines.append(
            f"📌 ימים רצופים — בואו נספור: {consec} ימים {dir_he} רצופים. "
            f"תשאלו את עצמכם: האם הגיוני {consec} ימים ירוקים? לא. "
            "זה לא הזמן להיכנס."
        )
    elif consec >= 5 and consec_dir == 'up':
        lines.append(
            f"📌 ימים רצופים — {consec} ימים {dir_he}. "
            "לפי כלל 5 הימים — צפו לשינוי כיוון בקרוב. לא מוחלט, אבל שמו לב."
        )
    elif consec >= 5 and consec_dir == 'down':
        lines.append(
            f"📌 ימים רצופים — {consec} ימים {dir_he}. "
            "המוכרים עייפים — מתקרבים לנקודה שמעניינת אותנו."
        )
    elif consec >= 3:
        lines.append(
            f"📌 ימים רצופים — {consec} ימים {dir_he}. עדיין לא קיצוני."
        )
    else:
        lines.append(f"📌 ימים רצופים — {consec} יום. ניטרלי.")

    # ══ שאלה 2: מרחק ממוצע 20 ══
    if dist > 12:
        lines.append(
            f"📌 ממוצע 20 — מרחק {dist:+.1f}%. "
            f"האם הגיוני מרחק כזה גדול מממוצע 20? לא. "
            f"הממוצע ב-{ma20_val} הוא המגנט — שם הוא הולך לחזור."
        )
    elif dist > 6:
        lines.append(
            f"📌 ממוצע 20 — מניה {dist:+.1f}% מעל הממוצע. "
            "מרחק שמתחיל להיות לא נוח. ממוצע 20 משמש כמגנט."
        )
    elif 0 < dist <= 6:
        lines.append(
            f"📌 ממוצע 20 — מניה {dist:+.1f}% מעל הממוצע עולה. סביבה בוליש, מרחק סביר."
        )
    elif -4 <= dist <= 0:
        lines.append(
            f"📌 ממוצע 20 — מניה {abs(dist):.1f}% מתחת לממוצע. "
            "האזור הכי לא נוח — קצת מתחת אבל לא מספיק לריקושט."
        )
    elif dist < -8:
        lines.append(
            f"📌 ממוצע 20 — מניה {abs(dist):.1f}% מתחת לממוצע. "
            f"מרחק גדול — הגומיה מתוחה. יעד: חזרה לממוצע ב-{ma20_val}."
        )
    else:
        lines.append(
            f"📌 ממוצע 20 — מניה {abs(dist):.1f}% מתחת לממוצע. "
            f"מתקרבת לאזור שמעניין אותנו."
        )

    # ══ נר (סוג + פתיחה/סגירה) ══
    candle_sig = candle['signal']
    candle_desc = candle['description']
    if candle_sig == 'bullish':
        lines.append(
            f"📌 נר — {candle_desc}. "
            "קונים נכנסו — זה מה שאנחנו רוצים לראות."
        )
    elif candle_sig == 'bearish':
        lines.append(
            f"📌 נר — {candle_desc}. "
            "המוכרים השתלטו. מדליק נורה אדומה."
        )
    else:
        lines.append(
            f"📌 נר — {candle_desc}. "
            "אין החלטה ברורה — מחכים לאישור."
        )

    # ══ ווליום ══
    vol_ratio = volume.get('ratio', 1)
    vol_sig   = volume['signal']
    if vol_sig == 'bullish':
        lines.append(
            f"📌 ווליום — {volume['description']}. "
            "כשהווליום מגיב ככה זה מה שאוהב לראות — קונים אמיתיים נכנסים."
        )
    elif vol_sig == 'bearish':
        lines.append(
            f"📌 ווליום — {volume['description']}. "
            "מוסדיים יוצאים — לא לרוץ להיכנס."
        )
    else:
        # בדוק עלייה עם ירידת ווליום (חולשה)
        if vol_ratio < 0.85:
            lines.append(
                f"📌 ווליום — עלייה עם ירידת ווליום ({vol_ratio:.1f}x ממוצע). "
                "זה לא מאשר את הכיוון. ממתינים לווליום אמיתי."
            )
        else:
            lines.append(
                f"📌 ווליום — {volume['description']}. אין confirmation חזק."
            )

    # ══ גאפים ══
    gaps_up  = gaps.get('gaps_up', [])
    gaps_dn  = gaps.get('gaps_down', [])
    if gaps_dn:
        lvls = ', '.join(str(g['level']) for g in gaps_dn[:2])
        lines.append(
            f"📌 גאפים — יש גפ פתוח מתחת ב-{lvls}. "
            "גפ משמש כמגנט — הוא מושך את המחיר כלפי מטה."
        )
    elif gaps_up:
        lvls = ', '.join(str(g['level']) for g in gaps_up[:2])
        lines.append(
            f"📌 גאפים — יש גפ פתוח למעלה ב-{lvls}. "
            "גפ משמש כמגנט כלפי מעלה."
        )
    else:
        lines.append("📌 גאפים — אין גפים פתוחים משמעותיים קרובים.")

    # ══ שאלה 3: CCI ══
    if cci_val > 150:
        lines.append(
            f"📌 CCI — עומד על {cci_val:.0f}. האם מצביע לקנות? לא. "
            "זה אוברבוט. CCI אומר לנו שהמומנטום חם מדי."
        )
    elif cci_val > 100:
        lines.append(
            f"📌 CCI — {cci_val:.0f}. מעל 100, מומנטום חיובי. "
            "עם טרנד עולה — מאשר."
        )
    elif 0 <= cci_val <= 100:
        lines.append(
            f"📌 CCI — {cci_val:.0f}. בטריטוריה חיובית, "
            "עוד 2-4 ימי עליות צפויים לפי הסטטיסטיקה."
        )
    elif -100 <= cci_val < 0:
        lines.append(
            f"📌 CCI — {cci_val:.0f}. שלילי, מומנטום חלש. "
            "ממתינים לחציית האפס כלפי מעלה."
        )
    elif cci_val < -100:
        lines.append(
            f"📌 CCI — {cci_val:.0f}. אוסלד קיצוני. "
            "האות שאנחנו מחכים לו — חציית -100 כלפי מעלה."
        )

    # ══ סיכום בסגנון מיכה ══
    lines.append("")  # שורה ריקה לפני הסיכום

    if rec_key == 'strong-buy':
        pct = 100
        lines.append(
            f"סיכום — {bullish}/6 בוליש. כל הצ'קליסט עובר. "
            f"מה הייתי עושה? נכנס ב-{pct}% מהפוזיציה, SL מתחת לממוצע 20 ({ma20_val}). "
            "ממשיכים לנטר."
        )
    elif rec_key == 'buy':
        pct = 50
        lines.append(
            f"סיכום — {bullish}/6 בוליש. תמונה טובה, לא מושלמת. "
            f"כניסה חלקית — {pct}%. "
            f"אם תאשר עם ווליום — להשלים. SL מתחת לממוצע 20 ({ma20_val})."
        )
    elif rec_key in ('sell', 'strong-sell'):
        pct = 0
        lines.append(
            f"סיכום — {bearish}/6 בריש. "
            "אנחנו לא נכנסים פה. אחוז כניסה: 0. "
            "ממשיכים לנטר — תמיד יש מניות."
        )
    else:
        pct = 25
        lines.append(
            f"סיכום — תמונה מעורבת: {bullish} בוליש, {bearish} בריש, {neutral} ניטרלי. "
            "אין פה כרגע טרייד ברור. "
            "תמיד יש מניות — ממשיכים הלאה."
        )

    return {
        'text': '\n'.join(lines),
        'position_pct': pct if rec_key in ('strong-buy', 'buy', 'neutral') else 0
    }


def generate_chart_analysis(df, ticker, info, current_price, trend, candle, volume, ma20, cci, bullish, bearish, gaps=None):
    """ניתוח גרף לפי שיטת מיכה סטוק — לייב 20"""

    # ── נר סגירה אחרון ──
    o1 = df['Open'].iloc[-1];  h1 = df['High'].iloc[-1]
    l1 = df['Low'].iloc[-1];   c1 = df['Close'].iloc[-1]
    v1 = df['Volume'].iloc[-1]
    range1   = h1 - l1 if h1 != l1 else 0.0001
    body1    = abs(c1 - o1)
    upper_w  = h1 - max(o1, c1)
    lower_w  = min(o1, c1) - l1
    avg_vol  = df['Volume'].iloc[-20:].mean() if len(df) >= 20 else df['Volume'].mean()
    vol_r    = round(v1 / avg_vol, 2) if avg_vol > 0 else 1

    prev_candle = {
        'open': round(o1, 2), 'high': round(h1, 2),
        'low':  round(l1, 2), 'close': round(c1, 2),
        'volume': int(v1), 'avg_volume': int(avg_vol), 'vol_ratio': vol_r,
        'body_pct':       round(body1  / range1 * 100, 1),
        'upper_wick_pct': round(upper_w / range1 * 100, 1),
        'lower_wick_pct': round(lower_w / range1 * 100, 1),
        'color':  'bullish' if c1 >= o1 else 'bearish',
        'type':   candle['patterns'][0] if candle['patterns'] else 'נר רגיל',
    }

    # ── ממוצעים ──
    ma50_s  = calc_ma50(df['Close'])
    ma20_v  = ma20['ma20']
    ma50_v  = round(ma50_s.iloc[-1], 2) if pd.notna(ma50_s.iloc[-1]) else None
    ma_table = []
    for lbl, val in [('MA20', ma20_v), ('MA50', ma50_v)]:
        if val is None:
            continue
        dist = round((current_price - val) / val * 100, 2)
        ma_table.append({'label': lbl, 'value': val,
                         'above': current_price > val, 'dist_pct': dist,
                         'signal': 'bullish' if current_price > val else 'bearish'})

    # ── RSI ──
    rsi_s   = calc_rsi(df['Close'])
    rsi_val = round(rsi_s.iloc[-1], 1) if pd.notna(rsi_s.iloc[-1]) else None
    if rsi_val is not None:
        if rsi_val < 30:   rsi_sig = 'bullish'; rsi_desc = f'RSI = {rsi_val} — אוסלד, מניה זולה יחסית'
        elif rsi_val > 70: rsi_sig = 'bearish'; rsi_desc = f'RSI = {rsi_val} — אוברבוט, זהירות מתיקון'
        else:              rsi_sig = 'neutral';  rsi_desc = f'RSI = {rsi_val} — טווח ניטרלי'
    else:
        rsi_sig = 'neutral'; rsi_desc = 'RSI לא זמין'

    # ── פריצה ──
    high_5d = df['High'].iloc[-5:].max()
    low_5d  = df['Low'].iloc[-5:].min()
    consolidation_pct = round((high_5d - low_5d) / current_price * 100, 1)

    swing_highs = []
    for i in range(2, len(df) - 2):
        if (df['High'].iloc[i] > df['High'].iloc[i-1] and
            df['High'].iloc[i] > df['High'].iloc[i-2] and
            df['High'].iloc[i] > df['High'].iloc[i+1] and
            df['High'].iloc[i] > df['High'].iloc[i+2]):
            swing_highs.append(df['High'].iloc[i])

    near_resistance = False;  resistance_level = None
    for sh in sorted(swing_highs, reverse=True):
        if sh > current_price and (sh - current_price) / current_price < 0.03:
            near_resistance = True;  resistance_level = round(sh, 2);  break

    vol_trend_up = df['Volume'].iloc[-3:].mean() > df['Volume'].iloc[-10:-3].mean()

    breakout_score = 0;  bo_signals = []
    if consolidation_pct < 5:
        breakout_score += 25;  bo_signals.append('קונסולידציה צרה — הצטברות')
    if vol_trend_up and volume['signal'] == 'bullish':
        breakout_score += 30;  bo_signals.append('ווליום עולה — לחץ קנייה')
    if near_resistance:
        breakout_score += 20;  bo_signals.append(f'קרוב להתנגדות {resistance_level} — פריצה אפשרית')
    if bullish >= 4:
        breakout_score += 25;  bo_signals.append('רוב האינדיקטורים בוליש')

    if breakout_score >= 70:   bo_label = 'סבירות גבוהה לפריצה';  bo_color = 'green'
    elif breakout_score >= 40: bo_label = 'פריצה אפשרית — עקוב';   bo_color = 'yellow'
    else:                      bo_label = 'אין סימני פריצה ברורים'; bo_color = 'red'

    # ── פונדמנטלי ──
    sector    = info.get('sector', 'לא ידוע')
    mcap      = info.get('marketCap', None)
    pe        = info.get('trailingPE', None)
    fpe       = info.get('forwardPE', None)
    eps       = info.get('trailingEps', None)
    w52h      = info.get('fiftyTwoWeekHigh', None)
    w52l      = info.get('fiftyTwoWeekLow', None)
    rating    = info.get('recommendationKey', None)

    if mcap:
        if mcap >= 1e12:   cap_s = f'{mcap/1e12:.1f}T'
        elif mcap >= 1e9:  cap_s = f'{mcap/1e9:.1f}B'
        else:              cap_s = f'{mcap/1e6:.0f}M'
    else: cap_s = None

    w52_pos = None
    if w52h and w52l and w52h != w52l:
        w52_pos = round((current_price - w52l) / (w52h - w52l) * 100, 1)

    fundamental = {
        'sector': sector, 'market_cap': cap_s,
        'pe':     round(pe, 1)  if pe  and pe  > 0 else None,
        'fpe':    round(fpe, 1) if fpe and fpe > 0 else None,
        'eps':    round(eps, 2) if eps else None,
        'week52_high': round(w52h, 2) if w52h else None,
        'week52_low':  round(w52l, 2) if w52l else None,
        'week52_pos':  w52_pos,
        'analyst_rating': rating,
    }

    # ══════════════════════════════════════════════════════════════════
    # ── מח מיכה סטוק — לייב 20 ──
    # שיטת שלוש השאלות:
    #  1. האם מספר ימי העלייה הרצופים הגיוני?
    #  2. האם המרחק לממוצע 20 הגיוני?
    #  3. האם ה-CCI מצביע לקנות?
    # ══════════════════════════════════════════════════════════════════

    ma20_dist   = float(ma20['distance_pct'])   # + = מעל, - = מתחת
    cci_val_raw = float(cci['value'])
    consec_days = trend.get('consecutive_days', 0)
    consec_dir  = trend.get('consecutive_dir', 'none')

    # ── גפים פתוחים כמגנטים ──
    gaps_down_levels = []   # גפים פתוחים מתחת למחיר = יעדי תיקון
    gaps_up_levels   = []   # גפים פתוחים מעל למחיר = יעדי עלייה
    if gaps:
        gaps_down_levels = [g['level'] for g in gaps.get('gaps_down', []) if g['level'] < current_price]
        gaps_up_levels   = [g['level'] for g in gaps.get('gaps_up', [])   if g['level'] > current_price]
    else:
        # מחשב ידנית
        lookback = min(30, len(df) - 1)
        for i in range(len(df) - lookback, len(df)):
            if i <= 0: continue
            prev_h = float(df['High'].iloc[i - 1])
            prev_l = float(df['Low'].iloc[i - 1])
            curr_o = float(df['Open'].iloc[i])
            if curr_o > prev_h * 1.002:
                if float(df['Low'].iloc[i:].min()) > prev_h:
                    if prev_h < current_price:
                        gaps_down_levels.append(round(prev_h, 2))
            elif curr_o < prev_l * 0.998:
                if float(df['High'].iloc[i:].max()) < prev_l:
                    if prev_l > current_price:
                        gaps_up_levels.append(round(prev_l, 2))

    # ── זיהוי: עלייה עם ירידת ווליום (סיגנל חולשה) ──
    rise_weak_vol = (
        c1 > o1 and
        len(df) >= 3 and
        float(df['Volume'].iloc[-1]) < float(df['Volume'].iloc[-2]) and
        float(df['Volume'].iloc[-2]) < float(df['Volume'].iloc[-3])
    )

    # ── הגדרת מצב לפי שיטת מיכה ──

    # מצב A: מורחק מעל ממוצע 20 + ימים ירוקים רבים = "לא נכנסים"
    is_extended_overbought = (
        (consec_days >= 7 and consec_dir == 'up') or
        (consec_days >= 5 and consec_dir == 'up' and ma20_dist > 10) or
        (cci_val_raw > 150 and rsi_val and rsi_val > 70 and ma20_dist > 8)
    )

    # מצב B: ריקושט — מניה ירדה ומתייצבת (כמו CRCL בלייב)
    # קריטריונים: RSI נמוך, CCI לא בקיצון חמור ועולה, ירידה מודרטה
    cci_series_full = calc_cci(df['High'], df['Low'], df['Close'])
    cci_prev  = float(cci_series_full.iloc[-2]) if len(df) > 2 else cci_val_raw
    cci_prev2 = float(cci_series_full.iloc[-3]) if len(df) > 3 else cci_prev
    cci_rising = cci_val_raw > cci_prev  # CCI עולה ביום האחרון
    cci_rising_2d = cci_val_raw > cci_prev2  # CCI עולה ב-2 ימים
    monthly_drop = trend.get('monthly_change', 0)
    is_recovery_setup = (
        not is_extended_overbought and
        rsi_val and rsi_val < 38 and
        ma20_dist < -4 and
        # CCI לא בקיצון חמור מדי — מתחת -150 חייב לעלות כבר
        (cci_val_raw > -150 or (cci_val_raw > -220 and cci_rising_2d)) and
        # לא ירידה חופשית עם מגמה ירדנית קיצונית (כמו PLTR -15%)
        not (monthly_drop < -12 and bearish >= 2 and not cci_rising_2d)
    )

    # מצב C: חזרה לממוצע 20 מלמעלה = "הנקודה המעניינת"
    is_near_ma20 = (
        not is_extended_overbought and
        -4 <= ma20_dist <= 6 and
        trend['signal'] == 'bullish'
    )

    # מצב D: פריצה אפשרית
    is_breakout_candidate = (
        not is_extended_overbought and
        not is_recovery_setup and
        breakout_score >= 50
    )

    # מצב E: מגמה יורדת ברורה
    monthly_drop_abs = abs(trend.get('monthly_change', 0))
    is_downtrend = (
        not is_recovery_setup and
        trend['signal'] == 'bearish' and
        (
            bearish >= 3 or
            (bearish >= 2 and monthly_drop_abs > 10) or   # ירידה חדה עם 2+ bearish
            (bearish >= 2 and ma20_dist < -10)            # מרחק גדול מממוצע 20 עם מגמה יורדת
        )
    )

    # ════════════════════════════════
    # ── דעת מומחה בסגנון מיכה ──
    # ════════════════════════════════
    lines = []

    if is_extended_overbought:
        # מיכה: "תספרו ימים, תבדקו מרחק ממוצע 20, תשאלו האם הגיוני"
        if consec_days >= 7 and consec_dir == 'up':
            lines.append(
                f"בואו נספור — {consec_days} ימים ירוקים רצופים ב-{ticker}. "
                f"תשאלו את עצמכם: האם הגיוני {consec_days} ימים ירוקים? "
                f"שנית — מרחק ממוצע 20: {ma20_dist:+.1f}%. האם הגיוני מרחק כזה גדול? "
                f"שלישית — CCI = {cci_val_raw:.0f}. האם מצביע לקנות? "
                f"כל התשובות — לא. לפי לייב 20, זה לא פעולה חכמה להיכנס פה."
            )
        elif ma20_dist > 10:
            lines.append(
                f"{ticker} נמצאת {ma20_dist:+.1f}% מעל ממוצע 20. "
                f"{consec_days} ימים ירוקים ו-CCI = {cci_val_raw:.0f}. "
                f"שלוש השאלות — לא, לא, לא. "
                f"להיכנס פה זה לרדוף אחרי הרכבת. אין פספוס — תמיד יש מניות."
            )
        else:
            lines.append(
                f"{ticker} — CCI = {cci_val_raw:.0f}, RSI = {rsi_val}, {ma20_dist:+.1f}% ממוצע 20. "
                f"שלושת המדדים בקיצון בוליש בו-זמנית. "
                f"זה לא הזמן לקנות — זה הזמן לחכות לתיקון."
            )

        # יעד לתיקון: גפ פתוח מתחת או ממוצע 20
        if gaps_down_levels:
            nearest_gap = max(gaps_down_levels)
            lines.append(
                f"יש גפ פתוח ב-{nearest_gap} — גפ משמש כמגנט. "
                f"אני מעריך תיקון לפחות לכיוון {nearest_gap}."
            )
        ma20_target = round(ma20_v, 2)
        lines.append(
            f"ממוצע 20 ב-{ma20_target} הוא המגנט הראשי. "
            f"שמו התראה שם ותחכו לנר שינוי כיוון — דוגי, פטיש, בולי שרמי — עם ווליום."
        )
        if rise_weak_vol:
            lines.append("עלייה תוך כדי ירידת ווליום — אין ביטחון אמיתי בעלייה הזו.")

        verdict = f"חכה לתיקון — {consec_days} ימי עלייה, {ma20_dist:+.1f}% ממוצע 20"
        vc = 'red'
        vd = (f"מניה מורחקת מממוצע 20. לפי לייב 20 — לא נכנסים כרגע. "
              f"חכה לתיקון לכיוון {ma20_target} ולנר שינוי כיוון.")

    elif is_recovery_setup:
        # מיכה: "מניה יורדת ומתייצבת — הזדמנות. The wider the base the higher to space."
        lines.append(
            f"{ticker} ירדה חזק — {ma20_dist:.1f}% מתחת לממוצע 20. "
            f"RSI = {rsi_val} — קרוב לאזור אוסלד. CCI = {cci_val_raw:.0f}."
        )
        if consolidation_pct < 8:
            lines.append(
                f"הבסיס מצטמצם — תנודתיות של {consolidation_pct}% ב-5 ימים אחרונים. "
                f"'The wider the base the higher to space' — "
                f"אני רושם אותה."
            )
        else:
            lines.append(f"עדיין לא ייצבה בסיס ברור — תנודתיות {consolidation_pct}% גבוהה. מחכים.")

        if cci_rising and cci_val_raw > -200:
            lines.append(f"CCI מתחיל לעלות — מתקרבים לחציית -100. זה האות שאנחנו מחכים לו.")

        if candle.get('signal') == 'bullish':
            lines.append(
                f"נר חיובי: {candle['description']}. "
                f"קונים מתחילים להיכנס. מעודד."
            )
        elif candle.get('signal') == 'bearish':
            lines.append("נר אדום — עוד לא סיימנו. ממשיכים לחכות לנר שינוי כיוון.")

        ma20_target = round(ma20_v, 2)
        if gaps_up_levels:
            first_target = min(gaps_up_levels)
            lines.append(
                f"יעד ראשון — ממוצע 20 ב-{ma20_target}. "
                f"יעד שני — גפ פתוח ב-{first_target}."
            )
        else:
            lines.append(f"יעד: ממוצע 20 ב-{ma20_target}. סטופ מתחת לשפל האחרון ({round(l1,2)}).")

        verdict = "מסתמן ריקושט — חכה לנר אישור"
        vc = 'yellow'
        vd = (f"מניה ירדה ומתייצבת. RSI = {rsi_val} — אוסלד. "
              f"חכה לנר שינוי כיוון עם ווליום לפני כניסה. יעד: MA20 ב-{ma20_target}.")

    elif is_near_ma20 and not is_extended_overbought:
        # מיכה: "פה זה מעניין — קרוב לממוצע 20"
        lines.append(
            f"{ticker} נמצאת {ma20_dist:+.1f}% מעל ממוצע 20. "
            f"זה האזור המעניין — מניות שחוזרות לבדוק את ממוצע 20 זה בדיוק מה שאנחנו מחפשים."
        )

        if candle.get('signal') == 'bullish':
            lines.append(
                f"נר חיובי ב-{candle['description']} — קונים מגיבים לממוצע 20. מעודד."
            )
        elif candle.get('signal') == 'bearish':
            lines.append(
                f"נר שלילי — לחץ מוכרים בממוצע 20. לא שבר עדיין, אבל שמים עין."
            )

        if volume.get('signal') == 'bullish' and vol_trend_up:
            lines.append("ווליום עולה — קונים מגיעים. אישור לכיוון.")
        elif rise_weak_vol:
            lines.append("עלייה עם ירידת ווליום — לא מאשר. ממתין לווליום.")

        if gaps_down_levels:
            nearest_gap = max(gaps_down_levels)
            lines.append(f"גפ פתוח ב-{nearest_gap} — תמיכה / מגנט אפשרי למטה.")

        if bullish >= 4:
            lines.append(f"{bullish}/6 אינדיקטורים בוליש — תמונה טובה.")
            verdict = "כניסה אפשרית — ליד ממוצע 20"
            vc = 'green'
            vd = (f"מניה חזרה לבדוק ממוצע 20 ({round(ma20_v,2)}). "
                  f"כניסה חלקית עם סטופ מתחת לממוצע ב-{round(ma20_v*0.98,2)}.")
        else:
            verdict = "עקוב — מתקרב לאזור כניסה"
            vc = 'yellow'
            vd = f"מניה בדרך לממוצע 20. חכה לנר חיובי עם ווליום לפני כניסה."

    elif is_breakout_candidate:
        # מיכה: "שימו התראה. אם פורצת עם ווליום — נכנסים. בלי ווליום — לא."
        lines.append(
            f"תסתכלו על הגרף של {ticker} — "
            f"קונסולידציה {consolidation_pct}% ב-5 ימים. "
        )
        if near_resistance:
            lines.append(
                f"קרובה להתנגדות {resistance_level}. "
                f"אם תפרוץ עם ווליום — נכנסים. "
                f"אם פורצת בלי ווליום — אפס. לא נכנסים."
            )
        if bo_signals:
            lines.append(f"סיגנלים: {' | '.join(bo_signals)}.")
        lines.append(
            f"מה אני הייתי עושה? שם התראה בפריצה. "
            f"רואים ווליום? נכנסים עם סטופ הדוק. לא רואים? ממשיכים הלאה."
        )

        verdict = "פריצה אפשרית — שים התראה"
        vc = 'yellow'
        vd = f"סטאפ פריצה מתבשל. פריצה עם ווליום = כניסה. בלי ווליום = לא."

    elif is_downtrend:
        # מיכה: "אין טרייד. ממתינים."
        lines.append(
            f"{ticker} במגמה יורדת — {trend['monthly_change']:+.1f}% בחודש. "
        )
        if cci_val_raw < -100:
            if cci_rising:
                lines.append(
                    f"CCI = {cci_val_raw:.0f} ומתחיל לעלות — מתקרבים לחציית -100. "
                    f"זה האות שאנחנו מחכים לו. עדיין לא הגיע."
                )
            else:
                lines.append(
                    f"CCI = {cci_val_raw:.0f} — אוסלד קיצוני, עדיין יורד. "
                    f"ממתינים לחציית -100 כלפי מעלה."
                )
        if gaps_up_levels:
            lines.append(f"יש גפ פתוח מעל ב-{min(gaps_up_levels)} — יעד לריקושט עתידי.")

        lines.append("כרגע אין טרייד. תמיד יש מניות — ממשיכים הלאה.")

        verdict = "אין כניסה — מגמה יורדת" if bearish >= 4 else "זהירות — מגמה שלילית"
        vc = 'red'
        vd = "מגמה יורדת ברורה. המתן לשינוי כיוון מאושר לפני כל כניסה."

    else:
        # מצב מעורב
        lines.append(
            f"{ticker} — תמונה לא חד-משמעית. "
            f"מרחק ממוצע 20: {ma20_dist:+.1f}%, CCI = {cci_val_raw:.0f}, RSI = {rsi_val if rsi_val else 'N/A'}."
        )
        if ma20_dist > 5:
            lines.append(f"מרחק {ma20_dist:+.1f}% ממוצע 20 — לא בנקודת כניסה מיטבית.")
        elif ma20_dist < -3:
            lines.append(f"מחיר {abs(ma20_dist):.1f}% מתחת לממוצע 20 — הממוצע הוא המגנט.")
        if rise_weak_vol:
            lines.append("עלייה עם ירידת ווליום — לא מאשר את הכיוון.")
        if gaps_down_levels:
            lines.append(f"גפ פתוח מתחת ב-{max(gaps_down_levels)} — מגנט לתיקון.")
        lines.append("אין פה כרגע טרייד ברור. ממשיכים לנטר.")

        verdict = "שקול — אין כיוון ברור"
        vc = 'yellow'
        vd = "תמונה מעורבת. המתן לסיגנל ברור יותר לפי שלוש השאלות."

    # ── פונדמנטלי (קצר) ──
    pe_v = pe if pe else None
    if pe_v and 0 < pe_v < 15:
        lines.append(f"פונדמנטלי: P/E={pe_v:.1f} — זול יחסית. סקטור: {sector}.")
    elif pe_v and pe_v > 50:
        lines.append(f"פונדמנטלי: P/E={pe_v:.1f} — ציפיות גדולות במחיר. סקטור: {sector}.")
    elif cap_s:
        lines.append(f"שווי שוק: {cap_s}. סקטור: {sector}.")

    # ── קביעת situation label ──
    if is_extended_overbought:
        situation = 'extended_overbought'
    elif is_recovery_setup:
        situation = 'recovery_setup'
    elif is_near_ma20:
        situation = 'near_ma20'
    elif is_breakout_candidate:
        situation = 'breakout_candidate'
    elif is_downtrend:
        situation = 'downtrend'
    else:
        situation = 'mixed'

    return {
        'prev_candle': {k: (bool(v) if isinstance(v, (bool, np.bool_)) else v) for k, v in prev_candle.items()},
        'ma_table': [{'label': m['label'], 'value': float(m['value']),
                      'above': bool(m['above']), 'dist_pct': float(m['dist_pct']),
                      'signal': m['signal']} for m in ma_table],
        'rsi': {'value': float(rsi_val) if rsi_val is not None else None, 'signal': rsi_sig, 'description': rsi_desc},
        'breakout': {
            'score': int(breakout_score), 'label': bo_label, 'color': bo_color,
            'signals': bo_signals, 'near_resistance': bool(near_resistance),
            'resistance_level': resistance_level, 'consolidation_pct': float(consolidation_pct),
        },
        'fundamental': fundamental,
        'expert_opinion': ' '.join(lines),
        'verdict': verdict, 'verdict_color': vc, 'verdict_detail': vd,
        'situation': situation,
        'ma20_dist': round(ma20_dist, 1),
        'consecutive_days': int(consec_days),
        'consecutive_dir': consec_dir,
        'gaps_down_targets': sorted(gaps_down_levels, reverse=True)[:3],
        'gaps_up_targets': sorted(gaps_up_levels)[:3],
        'rise_weak_vol': bool(rise_weak_vol),
    }


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/new')
def index_new():
    return render_template('index_new.html')


@app.route('/bento')
def index_bento():
    return render_template('index_bento.html')


@app.route('/apple')
def index_apple():
    return render_template('index_apple.html')


@app.route('/analyze')
def analyze():
    ticker = request.args.get('ticker', '').upper().strip()
    if not ticker:
        return jsonify({'error': 'נא להזין טיקר'}), 400

    style  = request.args.get('style', 'swing')   # day / swing / position
    cached = cache_get(f'analyze_{ticker}_{style}', ttl=900)
    if cached:
        return jsonify(cached)

    try:
        stock = _ticker(ticker)
        # היסטוריית מחירים אמינה: yfinance → ניקוי NaN → fallback iPhone UA
        df, using_finnhub = _price_history(ticker, stock, period='3mo', days=100)

        if df is None or df.empty or len(df) < 2:
            return jsonify({'error': f'לא נמצאו נתונים עבור {ticker}. בדוק שהטיקר נכון.'}), 404

        # נתוני חברה
        info = {}
        if not using_finnhub:
            try:
                info = stock.info or {}
            except Exception:
                pass
        company_name = info.get('longName') or info.get('shortName', '')
        currency     = info.get('currency', 'USD')
        if not company_name:
            fh_p = _fh_profile(ticker)
            company_name = fh_p.get('name', ticker)
            currency     = fh_p.get('currency', 'USD')

        # Run all 6 analyses
        trend   = analyze_trend(df['Close'])
        candle  = analyze_candle(df['Open'], df['High'], df['Low'], df['Close'])
        volume  = analyze_volume(df['Volume'], df['Close'])
        ma20    = analyze_ma20(df['Close'], weekly_change=trend['weekly_change'])

        # גאפ היום: נסה מחיר פתיחה עדכני
        try:
            if using_finnhub:
                fh_q = _fh_quote(ticker)
                today_open = fh_q.get('o') or None
            else:
                fi = stock.fast_info
                today_open = fi['open'] if fi and 'open' in fi else None
        except Exception:
            today_open = None
        gaps    = analyze_gaps(df['Open'], df['High'], df['Low'], df['Close'], today_open=today_open)
        cci     = analyze_cci(df['High'], df['Low'], df['Close'])

        analyses = [trend, candle, volume, ma20, gaps, cci]
        bullish  = sum(1 for a in analyses if a['signal'] == 'bullish')
        bearish  = sum(1 for a in analyses if a['signal'] == 'bearish')
        neutral  = sum(1 for a in analyses if a['signal'] == 'neutral')

        if bullish >= 5:
            rec, rec_key = 'כניסה חזקה! רוב האינדיקטורים בוליש', 'strong-buy'
        elif bullish >= 4:
            rec, rec_key = 'כניסה אפשרית - לנטר מקרוב', 'buy'
        elif bullish >= 3 and bearish == 0:
            rec, rec_key = 'כניסה חלקית — אין בריש, 3 בוליש חזקים', 'buy'
        elif bearish >= 5:
            rec, rec_key = 'המנע! שוק בריש חזק', 'strong-sell'
        elif bearish >= 4:
            rec, rec_key = 'לא להיכנס - רוב האינדיקטורים בריש', 'sell'
        else:
            rec, rec_key = 'המתן - תמונה מעורבת, אין כיוון ברור', 'neutral'

        # ── לונג / שורט לפי שיטת מיכה סטוקס ──
        if bearish >= 4:
            direction     = 'short'
            direction_label = 'שורט'
            direction_reason = (
                f'{bearish} מתוך 6 אינדיקטורים בריש · '
                f'טרנד {"יורד" if trend["signal"]=="bearish" else "ניטרלי"} · '
                f'נר {"בריש" if candle["signal"]=="bearish" else candle["signal"]} · '
                'מתאים לשורט לפי כלל הרוב הבריש'
            )
        elif bullish >= 4:
            direction     = 'long'
            direction_label = 'לונג'
            direction_reason = (
                f'{bullish} מתוך 6 אינדיקטורים בוליש · '
                f'טרנד {"עולה" if trend["signal"]=="bullish" else "ניטרלי"} · '
                f'נר {"בוליש" if candle["signal"]=="bullish" else candle["signal"]} · '
                'מתאים ללונג לפי כלל הרוב הבוליש'
            )
        elif trend['signal'] == 'bearish' and candle['signal'] == 'bearish':
            direction     = 'short'
            direction_label = 'שורט (חלש)'
            direction_reason = 'טרנד ונר שניהם בריש — נטייה לשורט, אך אין אישור מלא'
        elif trend['signal'] == 'bullish' and candle['signal'] == 'bullish':
            direction     = 'long'
            direction_label = 'לונג (חלש)'
            direction_reason = 'טרנד ונר שניהם בוליש — נטייה ללונג, אך אין אישור מלא'
        else:
            direction       = 'neutral'
            direction_label = 'ניטרלי — המתן'
            direction_reason = 'אין כיוון ברור, לא מומלץ ללונג ולא לשורט כרגע'

        current_price = round(float(df['Close'].iloc[-1]), 2)
        prev_close    = round(float(df['Close'].iloc[-2]), 2)
        # הגנה: אם המחיר NaN/0 — נסה מחיר חי מ-Finnhub
        if not (current_price == current_price) or current_price <= 0:
            q = _fh_quote(ticker)
            if q.get('c'):
                current_price = round(float(q['c']), 2)
                prev_close    = round(float(q.get('pc') or current_price), 2)
        change        = round(current_price - prev_close, 2)
        change_pct    = round(change / prev_close * 100, 2) if prev_close else 0

        # ATR (14)
        atr_series = calc_atr(df['High'], df['Low'], df['Close'])
        atr_val    = round(atr_series.iloc[-1], 2)
        atr_pct    = round(atr_val / current_price * 100, 2)

        # פיבונאצ'י — 6 חודשים, פיבוט אמיתי
        try:
            df_6mo = df if using_finnhub else stock.history(period='6mo')
            if df_6mo is None or df_6mo.empty:
                df_6mo = _fh_candles(ticker, days=180) or df
        except Exception:
            df_6mo = df
        fib = calc_fibonacci(df_6mo if not df_6mo.empty else df)
        # כמה % תיקנה המניה מהשיא (לפי מיקום בין high ל-low של הפיבו)
        if fib and fib['high'] != fib['low']:
            fib_retrace = round((fib['high'] - current_price) / (fib['high'] - fib['low']) * 100, 1)
        else:
            fib_retrace = 0

        # ── תוכנית מסחר (כניסה / יציאה / SL) ──
        entry_price = current_price
        last_low    = round(df['Low'].iloc[-1], 2)
        ma20_val    = round(calc_ma20(df['Close']).iloc[-1], 2)

        # SL = שפל נר הכניסה
        sl_price = last_low

        # Target 1 = ממוצע 20 (אפקט גומיה)
        target1 = ma20_val if ma20_val > current_price else round(current_price * 1.08, 2)

        # Target 2 = ההתנגדות הקרובה הבאה / גאפ / 10% מעל
        gap_targets = [g['level'] for g in (gaps.get('gaps_up') or []) if g['level'] > current_price]
        target2 = min(gap_targets) if gap_targets else round(current_price * 1.15, 2)

        # R:R
        risk   = round(current_price - sl_price, 2)
        reward = round(target1 - current_price, 2)
        rr     = round(reward / risk, 2) if risk > 0 else None

        # ── תוכנית מסחר לפי סגנון ──
        if style == 'day':
            sl_price = round(current_price * 0.99, 2)       # SL 1% מתחת
            target1  = round(current_price * 1.02, 2)       # T1: 2%
            target2  = round(current_price * 1.04, 2)       # T2: 4%
            hold_desc = 'מסחר יומי — סגור הכל לפני סוף יום'
        elif style == 'position':
            sl_price = round(min(last_low, current_price * 0.92), 2)  # SL 8%
            target1  = round(current_price * 1.20, 2)       # T1: 20%
            target2  = round(current_price * 1.40, 2)       # T2: 40%
            hold_desc = 'פוזיציה ארוכה — החזקה חודש עד שנה'
        else:  # swing
            hold_desc = 'סווינג — החזקה 3–10 ימי מסחר'

        risk   = round(current_price - sl_price, 2)
        reward = round(target1 - current_price, 2)
        rr     = round(reward / risk, 2) if risk > 0 else None

        trade_plan = {
            'entry': entry_price,
            'sl': sl_price,
            'target1': target1,
            'target2': target2,
            'risk': risk,
            'reward': reward,
            'rr': rr,
            'currency': currency,
            'style': style,
            'hold_desc': hold_desc,
        }

        # ── אזהרות פסיכולוגיות (לפי שיטת מיכה) ──
        psych_warnings = []
        # FOMO — עלייה חדה לפני כניסה
        if trend['weekly_change'] > 8:
            psych_warnings.append('⚠️ FOMO — המניה עלתה {:.0f}% השבוע. אל תרדוף אחרי הרכבת, המתן לתיקון.'.format(trend['weekly_change']))
        # כניסה מוקדמת מדי — אין אישור
        if bullish < 3 and bearish < 3:
            psych_warnings.append('⏳ מוקדם מדי — פחות מ-3 אינדיקטורים מאשרים כיוון. המתן לאישור לפני כניסה.')
        # 5 ימים באותו כיוון — צפה לשינוי
        if trend.get('five_day_warning'):
            dir_he = 'עלייה' if trend['consecutive_dir'] == 'up' else 'ירידה'
            psych_warnings.append(f'🔄 כלל 5 הימים — {trend["consecutive_days"]} ימי {dir_he} רצופים. צפה לשינוי כיוון בקרוב.')
        # R:R גרוע
        if rr is not None and rr < 1.5:
            psych_warnings.append(f'🚨 יחס סיכוי/סיכון נמוך ({rr}) — לפי מיכה, כניסה רק מעל 2:1. שנה את ה-SL או היעד.')
        # פחד מהפסד — CCI שלילי עם נר בוליש
        if cci.get('signal') == 'bearish' and candle.get('signal') == 'bullish':
            psych_warnings.append('🧠 סיגנל מנוגד — נר בוליש אבל CCI שלילי. ייתכן שזה מלכודת שורט. אל תמהר.')
        # נפח נמוך בפריצה
        if gaps.get('signal') == 'bullish' and volume.get('signal') != 'bullish':
            psych_warnings.append('📉 פריצה ללא נפח — פריצה בנפח נמוך היא לרוב מזויפת. המתן לאישור נפח.')

        # אזהרת נתונים סותרים (לפי כלל מיכה)
        contradictory = (candle['signal'] == 'bullish' and volume['signal'] == 'bearish') or \
                        (candle['signal'] == 'bearish' and volume['signal'] == 'bullish')

        # ── חדשות ──
        news_list = []
        try:
            raw_news = stock.news or []
            for item in raw_news[:8]:
                # yfinance new format: nested under 'content'
                content = item.get('content', item)
                title = content.get('title', '') or item.get('title', '')
                provider = content.get('provider', {})
                publisher = provider.get('displayName', '') if isinstance(provider, dict) else item.get('publisher', '')
                canonical = content.get('canonicalUrl', {}) or content.get('clickThroughUrl', {})
                link = canonical.get('url', '') if isinstance(canonical, dict) else item.get('link', '')
                pub_str = content.get('pubDate', '') or content.get('displayTime', '')
                import datetime
                if pub_str:
                    try:
                        pub_date = datetime.datetime.strptime(pub_str[:16], '%Y-%m-%dT%H:%M').strftime('%d/%m %H:%M')
                    except Exception:
                        pub_date = pub_str[:10]
                else:
                    pub_ts = item.get('providerPublishTime', 0)
                    pub_date = datetime.datetime.fromtimestamp(pub_ts).strftime('%d/%m %H:%M') if pub_ts else ''
                # זיהוי חדשות שיכולות להזיז את המחיר
                keywords = ['earnings', 'revenue', 'guidance', 'merger', 'acquisition',
                            'lawsuit', 'sec', 'fda', 'deal', 'contract', 'beat', 'miss',
                            'upgrade', 'downgrade', 'buyback', 'dividend', 'recall',
                            'investigation', 'bankruptcy', 'layoff', 'partnership',
                            'דוח', 'רכישה', 'שותפות', 'הפסד', 'רווח']
                is_mover = any(kw.lower() in title.lower() for kw in keywords)
                title_he = translate_he(title) if title else title
                news_list.append({
                    'title': title_he,
                    'title_en': title,
                    'publisher': publisher,
                    'link': link,
                    'date': pub_date,
                    'is_mover': is_mover
                })
        except Exception:
            pass

        # ── דוחות רבעוניים מורחב — שיטת מיכה סטוק ──
        earnings_data   = []
        next_earnings   = None
        next_earnings_time = None
        eps_next_est    = None
        rev_next_high   = None
        rev_next_low    = None
        expected_move_pct = None

        # 1. quarterly_income_stmt — הכי אמין: revenue + EPS בפועל + net income
        try:
            qe = stock.quarterly_income_stmt
            if qe is not None and not qe.empty:
                for col in qe.columns[:8]:
                    date_key = str(col.date()) if hasattr(col, 'date') else str(col)[:10]
                    rev = qe.loc['Total Revenue', col] if 'Total Revenue' in qe.index else None
                    net = qe.loc['Net Income',    col] if 'Net Income'    in qe.index else None
                    eps_act = None
                    for eps_row in ('Basic EPS', 'Diluted EPS'):
                        if eps_row in qe.index:
                            v = qe.loc[eps_row, col]
                            if v is not None and pd.notna(v):
                                eps_act = round(float(v), 2)
                                break
                    # דלג על שורות ריקות לחלוטין
                    if rev is None and net is None and eps_act is None:
                        continue
                    earnings_data.append({
                        'date':         date_key,
                        'revenue':      int(rev) if rev is not None and pd.notna(rev) else None,
                        'net_income':   int(net) if net is not None and pd.notna(net) else None,
                        'eps_actual':   eps_act,
                        'eps_estimate': None,
                        'surprise_pct': None,
                        'beat':         None,
                    })
        except Exception:
            pass

        # 2. earnings_dates — EPS צפי vs בפועל + beat/miss (דורש lxml)
        try:
            ed_df = stock.earnings_dates
            if ed_df is not None and not ed_df.empty:
                now_utc = pd.Timestamp.now(tz='UTC')
                past_ed = ed_df[ed_df.index <= now_utc].head(8)
                for idx, row in past_ed.iterrows():
                    eps_est  = row.get('EPS Estimate', None)
                    eps_act  = row.get('Reported EPS', None)
                    surprise = row.get('Surprise(%)', None)
                    beat_eps = None
                    if (eps_est is not None and eps_act is not None
                            and pd.notna(eps_est) and pd.notna(eps_act)):
                        beat_eps = float(eps_act) >= float(eps_est)
                    date_key = str(idx.date())
                    # מחפש ערך קיים ב-earnings_data ומעשיר אותו
                    matched = False
                    for item in earnings_data:
                        try:
                            if abs((datetime.date.fromisoformat(item['date']) -
                                    datetime.date.fromisoformat(date_key)).days) < 50:
                                if eps_est is not None and pd.notna(eps_est):
                                    item['eps_estimate'] = round(float(eps_est), 2)
                                if eps_act is not None and pd.notna(eps_act):
                                    item['eps_actual'] = round(float(eps_act), 2)
                                if surprise is not None and pd.notna(surprise):
                                    item['surprise_pct'] = round(float(surprise), 1)
                                item['beat'] = beat_eps
                                matched = True
                                break
                        except Exception:
                            pass
                    if not matched:
                        earnings_data.append({
                            'date':         date_key,
                            'eps_estimate': round(float(eps_est), 2) if eps_est is not None and pd.notna(eps_est) else None,
                            'eps_actual':   round(float(eps_act), 2) if eps_act is not None and pd.notna(eps_act) else None,
                            'surprise_pct': round(float(surprise), 1) if surprise is not None and pd.notna(surprise) else None,
                            'beat':         beat_eps,
                            'revenue':      None,
                            'net_income':   None,
                        })
                # תאריך הדוח הבא
                future_ed = ed_df[ed_df.index > now_utc]
                if not future_ed.empty:
                    next_dt = future_ed.index[-1]
                    next_earnings = str(next_dt.date())
                    try:
                        next_earnings_time = 'לפני פתיחה' if next_dt.hour < 12 else 'אחרי סגירה'
                    except Exception:
                        pass
        except Exception:
            pass

        # 3. calendar — הדוח הבא + תחזיות (Earnings Average = EPS קונסנזוס)
        try:
            cal = stock.calendar
            if cal is not None:
                if isinstance(cal, dict):
                    ed = cal.get('Earnings Date', None)
                    if ed is not None and next_earnings is None:
                        if hasattr(ed, '__iter__') and not isinstance(ed, str):
                            ed = list(ed)
                            next_earnings = str(ed[0])[:10] if ed else None
                        else:
                            next_earnings = str(ed)[:10]
                    # EPS estimate — מנסה כמה שמות אפשריים
                    for k in ('Earnings Average', 'Earnings EPS', 'EPS Estimate', 'EPS Average'):
                        v = cal.get(k)
                        if v is not None:
                            try:
                                if pd.notna(v):
                                    eps_next_est = round(float(v), 2)
                                    break
                            except Exception:
                                pass
                    rh = cal.get('Revenue High')
                    rl = cal.get('Revenue Low')
                    if rh is not None:
                        try:
                            if pd.notna(rh): rev_next_high = int(rh)
                        except Exception:
                            pass
                    if rl is not None:
                        try:
                            if pd.notna(rl): rev_next_low = int(rl)
                        except Exception:
                            pass
                elif hasattr(cal, 'loc'):
                    try:
                        if next_earnings is None:
                            ed = cal.loc['Earnings Date']
                            next_earnings = str(ed.iloc[0])[:10] if hasattr(ed, 'iloc') else str(ed)[:10]
                    except Exception:
                        pass
                    try:
                        for k in ('Earnings Average', 'EPS Estimate'):
                            ep = cal.loc[k]
                            eps_next_est = round(float(ep.iloc[0] if hasattr(ep, 'iloc') else ep), 2)
                            break
                    except Exception:
                        pass
                    try:
                        rh = cal.loc['Revenue High']
                        rev_next_high = int(rh.iloc[0] if hasattr(rh, 'iloc') else rh)
                        rl2 = cal.loc['Revenue Low']
                        rev_next_low  = int(rl2.iloc[0] if hasattr(rl2, 'iloc') else rl2)
                    except Exception:
                        pass
        except Exception:
            pass

        # 4. תנועה צפויה — ממוצע הפתעות עבר + ATR
        try:
            surprises = [abs(e['surprise_pct']) for e in earnings_data
                         if e.get('surprise_pct') is not None and pd.notna(e['surprise_pct'])]
            if surprises:
                avg_surp = sum(surprises) / len(surprises)
                expected_move_pct = round(max(atr_pct * 2, avg_surp * 0.8), 1)
            else:
                expected_move_pct = round(atr_pct * 2.5, 1)
        except Exception:
            pass

        # 5. beat rate
        eps_beats = sum(1 for e in earnings_data if e.get('beat') is True)
        eps_total = sum(1 for e in earnings_data if e.get('beat') is not None)
        beat_rate = round(eps_beats / eps_total * 100) if eps_total > 0 else None

        # ── שורט ──
        short_pct = None
        short_shares = None
        short_ratio = None
        try:
            short_pct    = info.get('shortPercentOfFloat', None)
            short_shares = info.get('sharesShort', None)
            short_ratio  = info.get('shortRatio', None)   # days to cover
        except Exception:
            pass
        # אם Yahoo info חסום (Render) — משוך נתוני שורט דרך crumb quoteSummary
        if short_pct is None and short_shares is None:
            try:
                ks = (_yahoo_quote_summary(ticker, 'defaultKeyStatistics')
                      or {}).get('defaultKeyStatistics', {})
                def _r(k):
                    v = ks.get(k)
                    return v.get('raw') if isinstance(v, dict) else v
                short_pct    = _r('shortPercentOfFloat')
                short_shares = _r('sharesShort')
                short_ratio  = _r('shortRatio')
            except Exception:
                pass
        if short_pct is not None:
            short_pct = round(short_pct * 100, 2)

        # ── דו"ח עצמי ──
        diagnosis = self_diagnose(
            df, trend, candle, volume, ma20, gaps, cci,
            bullish, bearish, neutral, contradictory,
            atr_val, current_price, next_earnings
        )

        # Narrative + position sizing
        narrative = generate_narrative(
            ticker, company_name, current_price, currency,
            trend, candle, volume, ma20, gaps, cci,
            bullish, bearish, neutral, rec_key
        )

        # Chart data — calculate on full history, display last 60 trading days
        ma20_series = calc_ma20(df['Close'])
        ma50_series = calc_ma50(df['Close'])
        cci_series  = calc_cci(df['High'], df['Low'], df['Close'], period=14)
        rsi_series  = calc_rsi(df['Close'])

        # גרף + תבניות — שנה מלאה (ניקוי NaN + fallback iPhone UA)
        df_1y = None
        if not using_finnhub:
            try:
                df_1y = _clean_ohlc(stock.history(period='1y'))
            except Exception:
                df_1y = None
        if df_1y is None or df_1y.empty or len(df_1y) <= len(df):
            df_1y = _clean_ohlc(_fh_candles(ticker, days=365))
        chart_df = df_1y if (df_1y is not None and not df_1y.empty and len(df_1y) > len(df)) else df

        chart_ma20 = calc_ma20(chart_df['Close'])
        chart_ma50 = calc_ma50(chart_df['Close'])
        chart_cci  = calc_cci(chart_df['High'], chart_df['Low'], chart_df['Close'])
        chart_rsi  = calc_rsi(chart_df['Close'])

        chart = {
            'dates':  [str(d.date()) for d in chart_df.index],
            'open':   chart_df['Open'].round(2).tolist(),
            'high':   chart_df['High'].round(2).tolist(),
            'low':    chart_df['Low'].round(2).tolist(),
            'close':  chart_df['Close'].round(2).tolist(),
            'volume': chart_df['Volume'].tolist(),
            'ma20':   [round(x, 2) if pd.notna(x) else None for x in chart_ma20],
            'ma50':   [round(x, 2) if pd.notna(x) else None for x in chart_ma50],
            'cci':    [round(x, 2) if pd.notna(x) else None for x in chart_cci],
            'rsi':    [round(x, 2) if pd.notna(x) else None for x in chart_rsi],
        }

        # ── תבניות גרף קלאסיות ──
        chart_patterns = detect_chart_patterns(chart_df)

        # ── ניתוח גרף מקצועי + פונדמנטלים ──
        chart_analysis = generate_chart_analysis(
            df, ticker, info, current_price, trend, candle, volume, ma20, cci, bullish, bearish, gaps=gaps
        )

        # Support/resistance levels (simple: recent swing highs/lows)
        highs  = df['High'].tolist()
        lows   = df['Low'].tolist()
        levels = []
        for i in range(2, len(highs) - 2):
            if highs[i] > highs[i-1] and highs[i] > highs[i-2] and highs[i] > highs[i+1] and highs[i] > highs[i+2]:
                levels.append({'type': 'resistance', 'price': round(highs[i], 2), 'date': str(df.index[i].date())})
            if lows[i] < lows[i-1] and lows[i] < lows[i-2] and lows[i] < lows[i+1] and lows[i] < lows[i+2]:
                levels.append({'type': 'support', 'price': round(lows[i], 2), 'date': str(df.index[i].date())})

        result = {
            'ticker': ticker,
            'company_name': company_name,
            'currency': currency,
            'current_price': current_price,
            'change': change,
            'change_pct': change_pct,
            'trend': trend,
            'candle': candle,
            'volume': volume,
            'ma20': ma20,
            'gaps': gaps,
            'cci': cci,
            'bullish_count': bullish,
            'bearish_count': bearish,
            'neutral_count': neutral,
            'recommendation': rec,
            'rec_key': rec_key,
            'direction': direction,
            'direction_label': direction_label,
            'direction_reason': direction_reason,
            'narrative': narrative['text'],
            'position_pct': narrative['position_pct'],
            'contradictory': contradictory,
            'consecutive_days': trend['consecutive_days'],
            'consecutive_dir': trend['consecutive_dir'],
            'five_day_warning': trend['five_day_warning'],
            'atr': atr_val,
            'atr_pct': atr_pct,
            'fibonacci': fib,
            'fib_retrace_pct': fib_retrace,
            'chart': chart,
            'levels': levels[-10:],
            'news': news_list,
            'earnings': earnings_data,
            'next_earnings': next_earnings,
            'next_earnings_time': next_earnings_time,
            'eps_next_est': eps_next_est,
            'rev_next_high': rev_next_high,
            'rev_next_low': rev_next_low,
            'expected_move_pct': expected_move_pct,
            'beat_rate': beat_rate,
            'short_pct': short_pct,
            'short_shares': short_shares,
            'short_ratio': short_ratio,
            'trade_plan': trade_plan,
            'diagnosis': diagnosis,
            'psych_warnings': psych_warnings,
            'style': style,
            'chart_analysis': chart_analysis,
            'chart_patterns': chart_patterns,
        }
        cache_set(f'analyze_{ticker}_{style}', result)
        return jsonify(result)

    except Exception as e:
        return jsonify({'error': f'שגיאה בניתוח: {str(e)}'}), 500


@app.route('/price')
def get_price():
    """Lightweight endpoint for live price updates (no heavy analysis)"""
    ticker = request.args.get('ticker', '').upper().strip()
    if not ticker:
        return jsonify({'error': 'no ticker'}), 400

    cached = cache_get(f'price_{ticker}', ttl=60)
    if cached:
        return jsonify(cached)

    try:
        stock = _ticker(ticker)
        # מחיר אמין: yfinance → ניקוי NaN → fallback iPhone UA
        df, _used = _price_history(ticker, stock, period='5d', days=7)
        if df is not None and not df.empty and len(df) >= 2:
            current_price = round(float(df['Close'].iloc[-1]), 2)
            prev_close    = round(float(df['Close'].iloc[-2]), 2)
        else:
            # מוצא אחרון — מחיר חי מ-Finnhub
            q = _fh_quote(ticker)
            if not q.get('c'):
                return jsonify({'error': 'no data'}), 404
            current_price = round(float(q['c']), 2)
            prev_close    = round(float(q.get('pc') or current_price), 2)
        # הגנה אחרונה מפני NaN
        if not (current_price == current_price) or current_price <= 0:
            return jsonify({'error': 'no data'}), 404
        change     = round(current_price - prev_close, 2)
        change_pct = round(change / prev_close * 100, 2) if prev_close else 0
        result = {
            'current_price': current_price,
            'change': change,
            'change_pct': change_pct,
            'currency': 'USD',
        }
        cache_set(f'price_{ticker}', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/sector-leaders')
def sector_leaders():
    """4 המניות הכי עולות בסקטור נתון (ETF) — לטולטיפ בהצבעה על הסקטור."""
    etf = request.args.get('etf', '').upper().strip()
    leaders_map = {
        'XLK': ['AAPL','MSFT','NVDA','AVGO','ORCL','CRM','AMD','ADBE','CSCO','ACN','QCOM','TXN'],
        'XLF': ['BRK-B','JPM','V','MA','BAC','WFC','GS','MS','SPGI','AXP','C','SCHW'],
        'XLE': ['XOM','CVX','COP','WMB','EOG','SLB','MPC','PSX','OXY','KMI','VLO','HES'],
        'XLV': ['LLY','UNH','JNJ','MRK','ABBV','TMO','ABT','ISRG','DHR','PFE','AMGN','BMY'],
        'XLI': ['GE','CAT','RTX','HON','UNP','BA','DE','LMT','UPS','ETN','ADP','GD'],
        'XLY': ['AMZN','TSLA','HD','MCD','BKNG','LOW','NKE','SBUX','TJX','ORLY','CMG','MAR'],
        'XLP': ['COST','WMT','PG','KO','PEP','PM','MO','MDLZ','CL','TGT','KMB','GIS'],
        'XLC': ['META','GOOGL','GOOG','NFLX','DIS','TMUS','CMCSA','T','VZ','CHTR','EA','TTWO'],
        'XLRE': ['PLD','AMT','EQIX','WELL','SPG','PSA','O','CCI','DLR','CBRE','EXR','VICI'],
        'XLB': ['LIN','SHW','FCX','ECL','APD','NEM','DOW','NUE','CTVA','DD','VMC','MLM'],
        'XLU': ['NEE','SO','DUK','CEG','AEP','SRE','D','EXC','XEL','PEG','ED','PCG'],
    }
    tickers = leaders_map.get(etf)
    if not tickers:
        return jsonify({'etf': etf, 'leaders': []})
    cached = cache_get(f'sectorlead_{etf}', ttl=300)
    if cached:
        return jsonify(cached)
    leaders = []
    def _chg(tk):
        try:
            df = _fh_candles(tk, days=6)
            if df is None or 'Close' not in df or len(df) < 2:
                return None
            prev = float(df['Close'].iloc[-2]); curr = float(df['Close'].iloc[-1])
            if prev <= 0:
                return None
            return {'ticker': tk, 'price': round(curr, 2),
                    'change_pct': round((curr - prev) / prev * 100, 2)}
        except Exception:
            return None
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for r in ex.map(_chg, tickers):
                if r:
                    leaders.append(r)
    except Exception:
        pass
    leaders.sort(key=lambda x: x['change_pct'], reverse=True)
    result = {'etf': etf, 'leaders': leaders[:4]}
    if leaders:
        cache_set(f'sectorlead_{etf}', result)
    return jsonify(result)


@app.route('/ict')
def ict_analysis():
    """ניתוח ICT למניה בודדת: Bias, Premium/Discount, FVG, OTE, Killzone, וכניסה/סטופ/יעד."""
    ticker = request.args.get('ticker', '').upper().strip()
    if not ticker:
        return jsonify({'error': 'no ticker'}), 400
    cached = cache_get(f'ict_{ticker}', ttl=180)
    if cached:
        return jsonify(cached)
    try:
        stock = _ticker(ticker)
        df, _ = _price_history(ticker, stock, period='6mo', days=150)
        if df is None or len(df) < 25:
            return jsonify({'error': 'no data'}), 404
        H = [float(x) for x in df['High'].tolist()]
        L = [float(x) for x in df['Low'].tolist()]
        C = [float(x) for x in df['Close'].tolist()]
        n = len(C); price = round(C[-1], 2)

        # swing pivots (fractal, window=2)
        sh, sl = [], []
        for i in range(2, n - 2):
            if H[i] >= H[i-1] and H[i] >= H[i-2] and H[i] >= H[i+1] and H[i] >= H[i+2]:
                sh.append((i, H[i]))
            if L[i] <= L[i-1] and L[i] <= L[i-2] and L[i] <= L[i+1] and L[i] <= L[i+2]:
                sl.append((i, L[i]))

        # Bias from higher-timeframe trend (moving averages) — robust, not short-biased
        ma20 = sum(C[-20:]) / 20.0
        ma50 = sum(C[-50:]) / 50.0 if n >= 50 else sum(C) / float(n)
        if price >= ma50 and ma20 >= ma50:
            bias, bias_en = 'עולה (Bullish)', 'bull'
        elif price <= ma50 and ma20 <= ma50:
            bias, bias_en = 'יורד (Bearish)', 'bear'
        else:
            bias, bias_en = 'ניטרלי (טווח)', 'neutral'

        look = min(40, n)
        rng_h = max(H[-look:]); rng_l = min(L[-look:]); eq = (rng_h + rng_l) / 2.0
        in_discount = price <= eq
        zone = 'Premium (יקר) — אזור מכירה' if price > eq else 'Discount (זול) — אזור קנייה'
        pdh = round(H[-2], 2); pdl = round(L[-2], 2)

        # most recent leg (for OTE / liquidity)
        recent = min(30, n)
        leg_low = min(L[-recent:]); leg_high = max(H[-recent:])
        last_sl, last_sh = leg_low, leg_high
        span = max(leg_high - leg_low, 0.01)

        fvg = None
        for i in range(n - 1, max(2, n - 15), -1):
            if L[i] > H[i-2]:
                fvg = {'type': 'bull', 'top': round(L[i], 2), 'bot': round(H[i-2], 2)}; break
            if H[i] < L[i-2]:
                fvg = {'type': 'bear', 'top': round(L[i-2], 2), 'bot': round(H[i], 2)}; break

        if bias_en == 'bull':
            side = 'long'
            ote_low = round(leg_high - 0.79 * span, 2)
            ote_high = round(leg_high - 0.62 * span, 2)
            cand = fvg['bot'] if (fvg and fvg['type'] == 'bull') else (ote_low + ote_high) / 2.0
            entry = round(max(min(cand, price), leg_low), 2)      # pullback buy at/below price
            stop = round(min(leg_low, entry) * 0.985, 2)
            target = round(max(leg_high, rng_h, price * 1.05), 2)
            valid = price >= ma20
            how = ('מגמה עולה 📈 — קנייה בתיקון. המתן ל-Sweep מתחת ל-$%s ולכניסה Long באזור OTE/FVG '
                   '($%s–$%s), מתחת למחיר הנוכחי. סטופ מתחת לשפל, יעד לנזילות מעל.'
                   % (round(leg_low, 2), ote_low, ote_high))
        elif bias_en == 'bear':
            side = 'short'
            ote_low = round(leg_low + 0.62 * span, 2)
            ote_high = round(leg_low + 0.79 * span, 2)
            cand = fvg['top'] if (fvg and fvg['type'] == 'bear') else (ote_low + ote_high) / 2.0
            entry = round(min(max(cand, price), leg_high), 2)     # rally sell at/above price
            stop = round(max(leg_high, entry) * 1.015, 2)
            target = round(min(leg_low, rng_l, price * 0.95), 2)
            valid = price <= ma20
            how = ('מגמה יורדת 📉 — מכירה בראלי. המתן ל-Sweep מעל $%s ולכניסה Short באזור OTE/FVG '
                   '($%s–$%s), מעל המחיר הנוכחי. סטופ מעל השיא, יעד לנזילות מתחת.'
                   % (round(leg_high, 2), ote_low, ote_high))
        else:
            side = 'range'
            ote_low, ote_high = round(rng_l, 2), round(rng_h, 2)
            entry = round(rng_l * 1.01, 2)
            stop = round(rng_l * 0.975, 2)
            target = round(eq, 2)
            valid = False
            how = ('טווח (Consolidation) — אין מגמה ברורה. שקול קנייה קרוב לתחתית ($%s) ומכירה קרוב לראש ($%s), '
                   'או המתן ל-MSS שיגדיר כיוון.' % (round(rng_l, 2), round(rng_h, 2)))

        risk = abs(entry - stop); reward = abs(target - entry)
        rr = round(reward / risk, 2) if risk > 0 else 0

        try:
            from zoneinfo import ZoneInfo
            now_il = datetime.datetime.now(ZoneInfo('Asia/Jerusalem'))
        except Exception:
            now_il = datetime.datetime.utcnow() + datetime.timedelta(hours=3)
        hm = now_il.hour + now_il.minute / 60.0
        in_ny = 15 <= hm < 18
        if 17 <= hm < 18:
            kz = 'Silver Bullet פעיל עכשיו ⭐ (17:00–18:00) — החלון הכי חד'
        elif in_ny:
            kz = 'NY Open פעיל עכשיו ✅ (15:00–18:00) — ווליום גבוה'
        else:
            kz = 'מחוץ ל-Killzone — המתן ל-15:00–18:00 (שעון ישראל)'

        why = 'Bias %s · %s' % (bias, zone)
        if fvg:
            why += ' · זוהה FVG %s כאזור כניסה' % ('שורי' if fvg['type'] == 'bull' else 'דובי')

        # second target (further liquidity) + staged-exit plan
        if side == 'long':
            target2 = round(max(target * 1.06, leg_high + 0.5 * span), 2)
        elif side == 'short':
            target2 = round(min(target * 0.94, leg_low - 0.5 * span), 2)
        else:
            target2 = round(rng_h, 2)
        breakeven = entry

        if side in ('long', 'short'):
            d_txt = 'Long' if side == 'long' else 'Short'
            swp = ('מתחת ל-$%s' % round(leg_low, 2)) if side == 'long' else ('מעל $%s' % round(leg_high, 2))
            disp = 'ירוק' if side == 'long' else 'אדום'
            entry_steps = [
                'ודא ש-Killzone פעיל — 15:00–18:00 (מיטבי Silver Bullet 17:00–18:00, שעון ישראל).',
                'המתן שהמחיר יגיע לאזור הכניסה ~$%s (תיקון ל-OTE/FVG, %s).' % (entry, zone.split(' —')[0]),
                'חכה ל-Liquidity Sweep %s (איסוף נזילות) ואז ל-MSS — נר Displacement %s חזק.' % (swp, disp),
                'כניסת %s על הריטסט ל-FVG/OTE — לא רודפים אחרי הנר.' % d_txt,
            ]
            exit_steps = [
                'יעד 1 — $%s: קח כ-50%% רווח, והזז את הסטופ לנקודת הכניסה ($%s) = No-Loss.' % (target, breakeven),
                'יעד 2 — $%s: סגור את יתרת הפוזיציה (בריכת הנזילות הרחוקה).' % target2,
                'סטופ — $%s: אם המחיר סוגר מעבר לרמה, יציאה מלאה. בלי רגשות.' % stop,
                'ביטול הסטאפ: סגירה יומית מעבר לסטופ או CHoCH נגד הכיוון → הסטאפ בטל.',
            ]
        else:
            entry_steps = [
                'אין מגמה ברורה — המתן ל-MSS שיגדיר כיוון לפני כניסה.',
                'סקאלפ טווח בלבד: קנייה קרוב ל-$%s, מכירה קרוב ל-$%s.' % (round(rng_l, 2), round(rng_h, 2)),
            ]
            exit_steps = [
                'יעד: אמצע הטווח ($%s) או הקצה הנגדי.' % round(eq, 2),
                'סטופ: מעבר לקצה הטווח שממנו נכנסת.',
            ]

        result = {
            'ticker': ticker, 'price': price, 'bias': bias, 'side': side,
            'zone': zone, 'in_discount': in_discount,
            'entry': entry, 'stop': stop, 'target': target, 'rr': rr,
            'ote_low': ote_low, 'ote_high': ote_high,
            'pdh': pdh, 'pdl': pdl, 'fvg': fvg,
            'killzone': kz, 'in_killzone': in_ny,
            'why': why, 'how': how, 'valid': valid,
            'target2': target2, 'breakeven': breakeven,
            'entry_steps': entry_steps, 'exit_steps': exit_steps,
            'series': [round(x, 2) for x in C[-45:]],
            'range_high': round(rng_h, 2), 'range_low': round(rng_l, 2),
        }
        cache_set(f'ict_{ticker}', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


_ICT_UNIVERSE = [
    'NVDA','AMD','AVGO','MU','ANET','SMCI','QCOM','MRVL','TXN','PLTR','HOOD','COIN',
    'APP','CRWD','PANW','NOW','SNOW','DDOG','NET','SHOP','META','GOOGL','AMZN','MSFT',
    'AAPL','TSLA','NFLX','UBER','ABNB','GEV','VST','CEG','LLY','JPM','V','XOM',
    'ASTS','RKLB','SOFI','MSTR','DKNG','RDDT','CVNA','AMAT','LRCX','KLAC',
]

@app.route('/ict-scan')
def ict_scan():
    """סורק ICT: מניות במגמת עלייה שנמצאות עכשיו באזור כניסה (תיקון לתמיכה)."""
    cached = cache_get('ict_scan', ttl=600)
    if cached:
        return jsonify(cached)

    def scan(tk):
        try:
            df = _fh_candles(tk, days=130)
            if df is None or 'Close' not in df or len(df) < 50:
                return None
            C = [float(x) for x in df['Close'].tolist()]
            H = [float(x) for x in df['High'].tolist()]
            L = [float(x) for x in df['Low'].tolist()]
            n = len(C); price = round(C[-1], 2)
            ma20 = sum(C[-20:]) / 20.0
            ma50 = sum(C[-50:]) / 50.0
            recent = min(30, n)
            leg_low = min(L[-recent:]); leg_high = max(H[-recent:])
            look = min(40, n); rng_h = max(H[-look:]); rng_l = min(L[-look:])
            near = (price - ma20) / ma20 * 100.0
            # LONG: uptrend + pullback to MA20 support (buy the dip)
            if price >= ma50 and ma20 >= ma50 and -4 <= near <= 6:
                entry = round(min(price, ma20 * 1.02), 2)
                stop = round(min(leg_low, ma20) * 0.97, 2)
                target = round(max(leg_high, rng_h, price * 1.06), 2)
                risk = max(entry - stop, 0.01)
                rr = round((target - entry) / risk, 2)
                if rr >= 1.5:
                    return {'ticker': tk, 'side': 'LONG', 'price': price,
                            'entry': entry, 'stop': stop, 'target': target,
                            'rr': rr, 'near': round(near, 2)}
            # SHORT: downtrend + rally to MA20 resistance (sell the rip)
            if price <= ma50 and ma20 <= ma50 and -6 <= near <= 4:
                entry = round(max(price, ma20 * 0.98), 2)
                stop = round(max(leg_high, ma20) * 1.03, 2)
                target = round(min(leg_low, rng_l, price * 0.94), 2)
                risk = max(stop - entry, 0.01)
                rr = round((entry - target) / risk, 2)
                if rr >= 1.5:
                    return {'ticker': tk, 'side': 'SHORT', 'price': price,
                            'entry': entry, 'stop': stop, 'target': target,
                            'rr': rr, 'near': round(near, 2)}
            return None
        except Exception:
            return None

    out = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            for r in ex.map(scan, _ICT_UNIVERSE):
                if r:
                    out.append(r)
    except Exception:
        pass
    out.sort(key=lambda r: (abs(r['near']), -r['rr']))

    try:
        from zoneinfo import ZoneInfo
        now_il = datetime.datetime.now(ZoneInfo('Asia/Jerusalem'))
    except Exception:
        now_il = datetime.datetime.utcnow() + datetime.timedelta(hours=3)
    hm = now_il.hour + now_il.minute / 60.0
    in_ny = 15 <= hm < 18
    if 17 <= hm < 18:
        kz = 'Silver Bullet פעיל ⭐ (17:00–18:00)'
    elif in_ny:
        kz = 'NY Open פעיל ✅ (15:00–18:00)'
    else:
        kz = 'מחוץ ל-Killzone — פעיל 15:00–18:00 (שעון ישראל)'
    result = {'matches': out[:10], 'killzone': kz, 'in_killzone': in_ny,
              'scanned': len(_ICT_UNIVERSE), 'found': len(out),
              'time': now_il.strftime('%H:%M')}
    cache_set('ict_scan', result)
    return jsonify(result)


@app.route('/drivers')
def market_drivers():
    """מזהה מה מניע את השוק עכשיו"""
    cached = cache_get('market_drivers', ttl=300)
    if cached:
        return jsonify(cached)
    try:
        result = {'drivers': get_market_drivers()}
        cache_set('market_drivers', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/market')
def market_overview():
    """נתוני שוק רחבים — VIX, Fear & Greed, DXY, ריבית, סקטורים, אירועים"""
    cached = cache_get('market_overview', ttl=300)
    if cached:
        return jsonify(cached)
    try:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as ex:
            f_vix     = ex.submit(get_vix)
            f_fg      = ex.submit(get_fear_greed)
            f_dxy     = ex.submit(get_dxy)
            f_t10     = ex.submit(get_us10y)
            f_sectors = ex.submit(get_sector_performance)
            f_events  = ex.submit(lambda: get_upcoming_events(60))
            f_futures  = ex.submit(get_futures)
            f_mstatus  = ex.submit(get_market_status)
            f_extended = ex.submit(get_extended_hours)
            vix      = f_vix.result()
            fg       = f_fg.result()
            dxy      = f_dxy.result()
            t10      = f_t10.result()
            sectors  = f_sectors.result()
            events   = f_events.result()
            futures  = f_futures.result()
            mstatus  = f_mstatus.result()
            extended = f_extended.result()

        # המר numpy types לפייתון רגיל
        def clean(obj):
            if obj is None: return None
            return {k: (float(v) if hasattr(v, 'item') else v) for k, v in obj.items()}

        # Fallback: fetch sector ETFs via iPhone UA if market_data returned nothing
        if not sectors:
            _SECTOR_NAMES = {
                'XLK':'טכנולוגיה 💻','XLF':'פיננסים 🏦','XLE':'אנרגיה ⛽',
                'XLV':'בריאות 🏥','XLI':'תעשייה 🏭','XLY':'צרכנות מחזורית 🛍️',
                'XLP':'צרכנות בסיסית 🛒','XLC':'תקשורת 📡','XLRE':'נדל"ן 🏠',
                'XLB':'חומרי גלם 🪨','XLU':'שירותים ⚡',
            }
            def _sector_chg(sym):
                closes = _fh_candles(sym, days=8)
                if closes is None or len(closes) < 2:
                    return None
                prev = float(closes['Close'].iloc[-2])
                curr = float(closes['Close'].iloc[-1])
                if prev == 0:
                    return None
                return round((curr - prev) / prev * 100, 2)
            with concurrent.futures.ThreadPoolExecutor(max_workers=11) as sex:
                futs = {sex.submit(_sector_chg, sym): sym for sym in _SECTOR_NAMES}
                for fut in concurrent.futures.as_completed(futs, timeout=15):
                    sym = futs[fut]
                    try:
                        chg = fut.result()
                        if chg is not None:
                            sectors.append({'ticker': sym, 'name': _SECTOR_NAMES[sym], 'change': chg})
                    except Exception:
                        pass
            sectors.sort(key=lambda x: x['change'], reverse=True)

        result = {
            'vix':     clean(vix),
            'fg':      clean(fg),
            'dxy':     clean(dxy),
            'us10y':   clean(t10),
            'sectors': [{'ticker': s['ticker'], 'name': s['name'],
                         'change': float(s['change'])} for s in sectors],
            'events':  events,
            'market_status': mstatus,
            'extended': extended,
            'futures': [{
                'ticker':     f['ticker'],
                'name':       f['name'],
                'emoji':      f['emoji'],
                'short':      f['short'],
                'price':      float(f['price']),
                'change':     float(f['change']),
                'change_pts': float(f['change_pts']),
                'direction':  f['direction'],
                'color':      f['color'],
                'explain':    f['explain'],
            } for f in futures],
        }
        cache_set('market_overview', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/macro')
def macro_alerts():
    """המלצות סקטור לפי מצב מאקרו — חדשות עולם + VIX + F&G"""
    cached = cache_get('macro_alerts', ttl=300)
    if cached:
        return jsonify(cached)
    try:
        vix  = get_vix()
        fg   = get_fear_greed()
        dxy  = get_dxy()
        t10  = get_us10y()

        alerts = []
        hot_sectors = []

        vix_val = vix['value'] if vix else 20
        fg_score = fg['score'] if fg else 50
        dxy_chg  = dxy['change_pct'] if dxy else 0
        t10_val  = t10['value'] if t10 else 4.0

        # VIX גבוה — שוק בפחד, הזדמנויות קנייה
        if vix_val > 30:
            alerts.append({'type': 'danger', 'text': f'VIX = {vix_val:.1f} — פחד קיצוני בשוק. לפי מיכה: זה הזמן לחפש מניות חזקות שנמכרו יחד עם השוק — הזדמנות.'})
            hot_sectors.append({'sector': 'מניות ערך / דיבידנד', 'reason': 'VIX גבוה = מוכרים כל מה שיש. מניות דיבידנד יציבות נמכרות זול.', 'tickers': 'JNJ, KO, PG, VZ'})
        elif vix_val < 15:
            alerts.append({'type': 'info', 'text': f'VIX = {vix_val:.1f} — שוק רגוע, ביטחון גבוה. הזהר מהתרדמות — לא הזמן לקחת סיכונים גדולים.'})

        # פחד קיצוני — F&G מתחת ל-20
        if fg_score < 20:
            alerts.append({'type': 'opportunity', 'text': f'Fear & Greed = {fg_score:.0f} (פחד קיצוני) — היסטורית, כאשר כולם מפחדים זה הזמן לקנות חזק.'})
            hot_sectors.append({'sector': 'טכנולוגיה / נאסד"ק', 'reason': 'פחד קיצוני מייצר הזדמנות ב-QQQ, NVDA, MSFT שנמכרו יתר על המידה.', 'tickers': 'QQQ, NVDA, MSFT, AAPL'})
        elif fg_score > 80:
            alerts.append({'type': 'warning', 'text': f'Fear & Greed = {fg_score:.0f} (חמדנות קיצונית) — כולם קונים. לפי מיכה: זה הזמן לממש רווחים, לא להיכנס.'})

        # דולר חזק — לחץ על חומרי גלם
        if dxy_chg > 0.5:
            alerts.append({'type': 'warning', 'text': f'דולר חזק (+{dxy_chg:.1f}%) — לחץ על נפט, זהב, וחברות יצוא. סיכון למניות מולטי-נשיונל.'})
            hot_sectors.append({'sector': 'בנקים / פיננסים', 'reason': 'דולר חזק = בנקים מרוויחים יותר על ריבית. XLF מועדף.', 'tickers': 'XLF, JPM, GS, BAC'})
        elif dxy_chg < -0.5:
            alerts.append({'type': 'opportunity', 'text': f'דולר חלש ({dxy_chg:.1f}%) — חיובי לנפט, זהב, וחברות עם הכנסות בינלאומיות.'})
            hot_sectors.append({'sector': 'אנרגיה / זהב', 'reason': 'דולר חלש = נפט וזהב עולים. XLE, GLD מועדפים.', 'tickers': 'XLE, GLD, XOM, CVX'})

        # ריבית גבוהה
        if t10_val > 4.5:
            alerts.append({'type': 'warning', 'text': f'ריבית 10 שנה = {t10_val:.2f}% — גבוהה. לחץ על מניות צמיחה (טק). בנקים נהנים.'})
            hot_sectors.append({'sector': 'בנקים / ביטוח', 'reason': f'ריבית {t10_val:.2f}% — בנקים מרוויחים יותר על הלוואות. KRE, XLF.', 'tickers': 'KRE, XLF, JPM, BRK-B'})

        # המלצות גיאופוליטיות קבועות (לפי מגמות עולמיות)
        macro_themes = [
            {
                'theme': '🛢️ מתח במזרח התיכון / נפט',
                'explanation': 'כל מתח עם איראן, סעודיה, או עיראק מעלה נפט. קנה לפני כולם.',
                'tickers': 'XLE, USO, XOM, CVX, OXY',
                'trigger': 'חדשות על מתח בפרסי, פיגועים, סנקציות על נפט'
            },
            {
                'theme': '🔫 בטחון / ביטחוני',
                'explanation': 'מלחמה או מתח גיאופוליטי = תקציבי ביטחון עולים בכל העולם.',
                'tickers': 'LMT, RTX, NOC, GD, PLTR',
                'trigger': 'מלחמה, צבא, נאט"ו, הגנה'
            },
            {
                'theme': '🤖 AI / בינה מלאכותית',
                'explanation': 'כל חדשה חיובית על AI מעלה את NVDA ואת כל המגזר.',
                'tickers': 'NVDA, MSFT, GOOGL, META, AMD',
                'trigger': 'ChatGPT, Gemini, AI חדש, שיתוף פעולה טכנולוגי'
            },
            {
                'theme': '💊 פארמה / בריאות',
                'explanation': 'אישור FDA, תוצאות ניסוי קליני — מניות פארמה קטנות יכולות להכפיל.',
                'tickers': 'XLV, UNH, LLY, PFE, MRNA',
                'trigger': 'FDA, ניסוי קליני, תרופה חדשה, מגיפה'
            },
            {
                'theme': '⚡ אנרגיה ירוקה',
                'explanation': 'מדיניות ממשלתית על אנרגיה מתחדשת = הזדמנות ב-solar/EV.',
                'tickers': 'ICLN, ENPH, FSLR, NEE, TSLA',
                'trigger': 'הסכם אקלים, כלי רכב חשמלי, מענקי אנרגיה'
            },
        ]

        result = {
            'alerts': alerts,
            'hot_sectors': hot_sectors,
            'macro_themes': macro_themes,
        }
        cache_set('macro_alerts', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/ask')
def ask_assistant():
    """עוזר חכם — שאל שאלה על מניה או שוק"""
    q = request.args.get('q', '').strip()
    ticker = request.args.get('ticker', '').upper().strip()
    if not q:
        return jsonify({'answer': 'שאל אותי שאלה על מניה או שוק...'})

    q_lower = q.lower()
    answer = ''

    # קבל נתוני ניתוח אם יש טיקר
    analysis = cache_get(f'analyze_{ticker}_swing') if ticker else None

    # תשובות חכמות לפי שאלה
    if any(w in q_lower for w in ['כניסה', 'לקנות', 'לקנות', 'לקנות עכשיו', 'לכנס']):
        if analysis:
            bullish = analysis.get('bullish_count', 0)
            bearish = analysis.get('bearish_count', 0)
            rec = analysis.get('recommendation', '')
            direction = analysis.get('direction', 'neutral')
            if bullish >= 4 and direction == 'long':
                answer = f'לפי הניתוח של {ticker}: {bullish}/6 אינדיקטורים בוליש — כן, זה זמן כניסה סביר. {rec}. אבל המתן לנר אישור ובדוק נפח.'
            elif bearish >= 4:
                answer = f'לפי הניתוח של {ticker}: {bearish}/6 אינדיקטורים בריש — לא מומלץ לקנות עכשיו. {rec}.'
            else:
                answer = f'לפי {ticker}: תמונה מעורבת ({bullish} בוליש, {bearish} בריש). לפי מיכה — אם אתה לא בטוח 100%, אל תיכנס. המתן לאישור.'
        else:
            answer = 'חפש קודם מניה ואז שאל אותי. לפי מיכה סטוק: כניסה רק כשרוב האינדיקטורים מכוונים לאותו כיוון.'

    elif any(w in q_lower for w in ['שורט', 'short', 'ירידה', 'למכור']):
        if analysis:
            bearish = analysis.get('bearish_count', 0)
            direction = analysis.get('direction', 'neutral')
            if bearish >= 4 or direction == 'short':
                answer = f'{ticker}: {bearish}/6 אינדיקטורים בריש. מתאים לשורט. SL מעל הגבוה האחרון. יעד: ממוצע 20.'
            else:
                answer = f'{ticker}: אין מספיק אישורים לשורט. {analysis.get("bearish_count",0)}/6 בריש — לפי מיכה, צריך לפחות 4.'
        else:
            answer = 'לפי מיכה: שורט טוב צריך: טרנד יורד + נר בריש + נפח עולה + CCI שלילי. ודא שיש לפחות 4/6 אינדיקטורים.'

    elif any(w in q_lower for w in ['sl', 'סטופ', 'stop', 'stop loss', 'סל']):
        if analysis:
            tp = analysis.get('trade_plan', {})
            answer = f'לפי הניתוח: SL מומלץ ב-{tp.get("sl")} ({analysis.get("currency","USD")}). זה שפל הנר האחרון. אל תזיז SL כלפי מטה — זו טעות קלאסית.'
        else:
            answer = 'לפי מיכה: SL תמיד מתחת לשפל נר הכניסה. לעולם אל תזיז SL כלפי מטה. אם ה-SL נפגע — צא, ובדוק מחדש.'

    elif any(w in q_lower for w in ['יעד', 'target', 'מטרה', 'רווח']):
        if analysis:
            tp = analysis.get('trade_plan', {})
            rr = tp.get('rr')
            answer = f'יעד 1: {tp.get("target1")} | יעד 2: {tp.get("target2")} | יחס סיכוי/סיכון: {rr}. '
            if rr and rr >= 2:
                answer += 'יחס טוב! לפי מיכה — מכור חצי ביעד 1, תן לשאר לרוץ.'
            else:
                answer += 'יחס נמוך. לפי מיכה — כניסה רק כשיחס מעל 2:1. שנה את נקודת הכניסה או ה-SL.'
        else:
            answer = 'לפי מיכה: יעד 1 = ממוצע 20 (אפקט גומיה). יעד 2 = התנגדות קרובה. מכור חצי ביעד 1 ותן לשאר לרוץ.'

    elif any(w in q_lower for w in ['fomo', 'פומו', 'פחד', 'מפחד', 'חרדה']):
        answer = 'לפי מיכה: FOMO הורג חשבונות. אם אתה נכנס כי אתה "מפחד להפסיד" — כבר טעית. הרכבת תמיד יוצאת שוב. המתן לסטיפ-אפ הבא.'

    elif any(w in q_lower for w in ['vix', 'ויקס', 'פחד שוק']):
        try:
            vix = get_vix()
            val = vix['value'] if vix else 'N/A'
            level = vix['level'] if vix else ''
            if val != 'N/A':
                if val > 30:
                    answer = f'VIX עכשיו: {val:.1f} ({level}). פחד קיצוני! לפי מיכה — זה הזמן לחפש הזדמנויות, לא לברוח. המשקיע הטוב קונה כשאחרים מפחדים.'
                elif val > 20:
                    answer = f'VIX עכשיו: {val:.1f} ({level}). אי-ודאות בינונית. סחר בזהירות, קח פוזיציות קטנות יותר.'
                else:
                    answer = f'VIX עכשיו: {val:.1f} ({level}). שוק רגוע. זהר מהתרדמות — לפעמים השקט הכי מסוכן.'
        except Exception:
            answer = 'לא הצלחתי לטעון VIX כרגע.'

    elif any(w in q_lower for w in ['שיטה', 'מיכה', 'ליב 20', 'כלל']):
        answer = ('שיטת מיכה סטוקס (ליב 20):\n'
                  '1. זהה טרנד — בוליש או בריש\n'
                  '2. אשר עם נר יפני + נפח\n'
                  '3. בדוק MA20 — הגומייה\n'
                  '4. כניסה רק כש-4/6 אינדיקטורים באותו כיוון\n'
                  '5. SL תמיד מתחת לשפל הנר\n'
                  '6. יחס סיכוי/סיכון לפחות 2:1\n'
                  '7. 5 ימים רצופים = צפה לשינוי')

    else:
        answer = ('אני עוזר המסחר שלך לפי שיטת מיכה סטוקס. תוכל לשאול:\n'
                  '• "האם לקנות את [מניה]?"\n'
                  '• "מה ה-SL המומלץ?"\n'
                  '• "מה היעדים?"\n'
                  '• "מה ה-VIX עכשיו?"\n'
                  '• "מה שיטת מיכה?"\n'
                  '• "יש לי FOMO, מה לעשות?"')

    return jsonify({'answer': answer, 'ticker': ticker})


@app.route('/world-news')
def world_news():
    """חדשות מאקרו עולמיות + מי מרוויח מכל אירוע"""
    cached = cache_get('world_news', ttl=900)
    if cached:
        return jsonify(cached)
    try:
        # אירועים מאקרו עם מנצחים ומפסידים
        MACRO_EVENTS = [
            {
                'topic': 'מלחמת סחר / מכסים',
                'keywords': ['tariff','trade war','trade deal','customs','import duty','export ban','sanctions','מכס','סנקציות'],
                'winners': [
                    {'ticker': 'LMT', 'name': 'Lockheed Martin', 'reason': 'ביטחון + תעשייה מקומית'},
                    {'ticker': 'RTX',  'name': 'Raytheon',        'reason': 'תעשיית הגנה אמריקאית'},
                    {'ticker': 'CAT',  'name': 'Caterpillar',      'reason': 'ייצור מקומי מוגן ממכסים'},
                    {'ticker': 'DE',   'name': 'John Deere',       'reason': 'מכונות חקלאות אמריקאיות'},
                    {'ticker': 'NEM',  'name': 'Newmont Mining',   'reason': 'זהב עולה בעת אי-ודאות'},
                ],
                'losers': [
                    {'ticker': 'AAPL', 'name': 'Apple',    'reason': 'שרשרת אספקה בסין'},
                    {'ticker': 'NVDA', 'name': 'NVIDIA',   'reason': 'הגבלות יצוא שבבים'},
                    {'ticker': 'WMT',  'name': 'Walmart',  'reason': 'מוצרים מיובאים מסין'},
                    {'ticker': 'NKE',  'name': 'Nike',     'reason': 'ייצור בדרום-מזרח אסיה'},
                ],
                'tip': 'כשיש מכסים — קנה תעשייה מקומית, מכור יצואניות גלובליות',
            },
            {
                'topic': 'עלייה בריבית / פד אגרסיבי',
                'keywords': ['interest rate','fed hike','hawkish','rate rise','fomc','jerome powell','ריבית','פד','העלאת ריבית'],
                'winners': [
                    {'ticker': 'JPM',  'name': 'JP Morgan',       'reason': 'בנקים מרוויחים מריבית גבוהה'},
                    {'ticker': 'BAC',  'name': 'Bank of America',  'reason': 'מרווח ריבית גדל'},
                    {'ticker': 'GS',   'name': 'Goldman Sachs',    'reason': 'בנק השקעות, הכנסות ריבית'},
                    {'ticker': 'BRK-B','name': 'Berkshire',        'reason': 'מזומן עצום מניב ריבית'},
                    {'ticker': 'UNH',  'name': 'UnitedHealth',     'reason': 'שירותי בריאות — לא תלויים בריבית'},
                ],
                'losers': [
                    {'ticker': 'TSLA', 'name': 'Tesla',        'reason': 'מכירות מימון רכב מתייקרות'},
                    {'ticker': 'AMZN', 'name': 'Amazon',       'reason': 'צמיחה נחתכת — מכפילים יורדים'},
                    {'ticker': 'ARKK', 'name': 'ARK Innovation','reason': 'טכנולוגיה ספקולטיבית נפגעת'},
                    {'ticker': 'IYR',  'name': 'Real Estate ETF','reason': 'נדל"ן תלוי ריבית'},
                ],
                'tip': 'ריבית עולה = הטה לבנקים ובריאות, הימנע מצמיחה ונדל"ן',
            },
            {
                'topic': 'מלחמה / קונפליקט גיאופוליטי',
                'keywords': ['war','conflict','military','attack','invasion','geopolitical','nato','מלחמה','קונפליקט','התקפה','צבאי'],
                'winners': [
                    {'ticker': 'LMT', 'name': 'Lockheed Martin', 'reason': 'נשק וביטחון'},
                    {'ticker': 'NOC', 'name': 'Northrop Grumman','reason': 'מערכות הגנה'},
                    {'ticker': 'GD',  'name': 'General Dynamics', 'reason': 'ספינות וכלי רכב צבאיים'},
                    {'ticker': 'XOM', 'name': 'Exxon Mobil',      'reason': 'נפט עולה בקונפליקטים'},
                    {'ticker': 'GLD', 'name': 'Gold ETF',          'reason': 'זהב — מקלט בטוח'},
                ],
                'losers': [
                    {'ticker': 'DAL', 'name': 'Delta Air Lines', 'reason': 'תעופה נפגעת מקונפליקטים'},
                    {'ticker': 'CCL', 'name': 'Carnival Cruise',  'reason': 'תיירות יורדת'},
                    {'ticker': 'BABA','name': 'Alibaba',          'reason': 'ריסק סין עולה'},
                ],
                'tip': 'קונפליקט = קנה ביטחון ואנרגיה, מכור תיירות ותחבורה',
            },
            {
                'topic': 'ירידת ריבית / פד יוני',
                'keywords': ['rate cut','dovish','pivot','fed cut','lower rates','הורדת ריבית','פיבוט','יוני'],
                'winners': [
                    {'ticker': 'TSLA', 'name': 'Tesla',     'reason': 'ריבית נמוכה = מימון זול לרכב חשמלי'},
                    {'ticker': 'AMZN', 'name': 'Amazon',    'reason': 'מכפילים עולים בריבית נמוכה'},
                    {'ticker': 'NVDA', 'name': 'NVIDIA',    'reason': 'טכנולוגיה צומחת נהנית'},
                    {'ticker': 'IYR',  'name': 'Real Estate ETF','reason': 'נדל"ן עולה'},
                    {'ticker': 'ARKK', 'name': 'ARK Innovation','reason': 'ספקולציה חוזרת'},
                ],
                'losers': [
                    {'ticker': 'JPM', 'name': 'JP Morgan',  'reason': 'מרווח ריבית נצמצם'},
                    {'ticker': 'BAC', 'name': 'Bank of America','reason': 'הכנסות ריבית יורדות'},
                ],
                'tip': 'ריבית יורדת = קנה טכנולוגיה ונדל"ן, הקטן בנקים',
            },
            {
                'topic': 'משבר בנקאי / פשיטת רגל',
                'keywords': ['bank crisis','bank failure','bankruptcy','credit crunch','collapse','contagion','משבר','פשיטת רגל','קריסה'],
                'winners': [
                    {'ticker': 'GLD', 'name': 'Gold ETF',    'reason': 'מקלט בטוח קלאסי'},
                    {'ticker': 'TLT', 'name': 'Bonds ETF',   'reason': 'אג"ח ארוך עולה בפחד'},
                    {'ticker': 'V',   'name': 'Visa',         'reason': 'תשלומים — לא נפגע ממשבר בנקאי'},
                    {'ticker': 'UNH', 'name': 'UnitedHealth', 'reason': 'דפנסיבי — אנשים עדיין צריכים ביטוח'},
                ],
                'losers': [
                    {'ticker': 'SIVB','name': 'SVB type',    'reason': 'בנקים קטנים/אזוריים נפגעים'},
                    {'ticker': 'KRE', 'name': 'Regional Banks ETF','reason': 'חשיפה לבנקים אזוריים'},
                ],
                'tip': 'משבר בנקאי = ברח לזהב ואג"ח, הימנע מבנקים אזוריים',
            },
            {
                'topic': 'מחיר נפט גבוה',
                'keywords': ['oil price','crude oil','opec','brent','wti','energy crisis','נפט','אנרגיה','אופ"ק'],
                'winners': [
                    {'ticker': 'XOM',  'name': 'Exxon',      'reason': 'חברת נפט — מרוויחה ישירות'},
                    {'ticker': 'CVX',  'name': 'Chevron',     'reason': 'חברת נפט גדולה'},
                    {'ticker': 'OXY',  'name': 'Occidental',  'reason': 'ייצור נפט אמריקאי'},
                    {'ticker': 'HAL',  'name': 'Halliburton', 'reason': 'שירותי קידוח'},
                    {'ticker': 'XLE',  'name': 'Energy ETF',  'reason': 'אנרגיה כולה'},
                ],
                'losers': [
                    {'ticker': 'DAL', 'name': 'Delta',   'reason': 'עלויות דלק עולות'},
                    {'ticker': 'UPS', 'name': 'UPS',     'reason': 'לוגיסטיקה תלויה בדלק'},
                    {'ticker': 'AMZN','name': 'Amazon',  'reason': 'משלוחים מתייקרים'},
                ],
                'tip': 'נפט עולה = קנה XLE, מכור תעופה ולוגיסטיקה',
            },
            {
                'topic': 'בינה מלאכותית / AI boom',
                'keywords': ['artificial intelligence','ai','machine learning','chatgpt','generative ai','large language','gpu','ai chip','בינה מלאכותית','AI'],
                'winners': [
                    {'ticker': 'NVDA', 'name': 'NVIDIA',   'reason': 'GPU לאימון AI — מלך השוק'},
                    {'ticker': 'MSFT', 'name': 'Microsoft','reason': 'Copilot + Azure AI'},
                    {'ticker': 'GOOG', 'name': 'Google',   'reason': 'Gemini + אינפרה ענן'},
                    {'ticker': 'AMD',  'name': 'AMD',      'reason': 'תחרות עם NVIDIA בשבבי AI'},
                    {'ticker': 'SMCI', 'name': 'Super Micro','reason': 'שרתי AI'},
                ],
                'losers': [
                    {'ticker': 'IBM',  'name': 'IBM',      'reason': 'מחשוב ישן נדחק'},
                    {'ticker': 'ACN',  'name': 'Accenture','reason': 'ייעוץ IT מוחלף ע"י AI'},
                ],
                'tip': 'AI boom = NVDA + MSFT + ענן, הימנע מ-IT ישן',
            },
            {
                'topic': 'אינפלציה גבוהה',
                'keywords': ['inflation','cpi','pce','price index','cost of living','אינפלציה','יוקר מחיה','מדד מחירים'],
                'winners': [
                    {'ticker': 'GLD',  'name': 'Gold ETF',       'reason': 'גידור קלאסי מול אינפלציה'},
                    {'ticker': 'XOM',  'name': 'Exxon',           'reason': 'אנרגיה עולה עם אינפלציה'},
                    {'ticker': 'PG',   'name': 'Procter & Gamble','reason': 'מעביר עליות מחיר לצרכנים'},
                    {'ticker': 'COST', 'name': 'Costco',          'reason': 'מוצרי יסוד בסיטונאות'},
                ],
                'losers': [
                    {'ticker': 'TSLA', 'name': 'Tesla',  'reason': 'מוצר לא הכרחי — ביקוש יורד'},
                    {'ticker': 'AMZN', 'name': 'Amazon', 'reason': 'עלויות לוגיסטיקה ועבודה עולות'},
                    {'ticker': 'DIS',  'name': 'Disney', 'reason': 'בידור — ביקוש יורד ביוקר מחיה'},
                ],
                'tip': 'אינפלציה = זהב + אנרגיה + יסודות, הימנע מבידור ו-discretionary',
            },
        ]

        # שלוף חדשות עולם אמיתיות מ-RSS
        import xml.etree.ElementTree as ET
        rss_feeds = [
            ('https://feeds.bbci.co.uk/news/business/rss.xml', 'BBC Business'),
            ('https://rss.cnn.com/rss/money_news_international.rss', 'CNN Money'),
        ]
        live_news = []
        for feed_url, source in rss_feeds:
            try:
                req = requests.get(feed_url, timeout=5,
                    headers={'User-Agent': 'Mozilla/5.0'})
                root = ET.fromstring(req.content)
                for item in root.findall('.//item')[:5]:
                    title_en = item.findtext('title', '')
                    desc_en  = item.findtext('description', '')
                    link     = item.findtext('link', '')
                    # תרגם כותרת לעברית
                    title_he = translate_he(title_en) if title_en else title_en
                    live_news.append({
                        'title': title_he,
                        'title_en': title_en,
                        'desc': desc_en[:200],
                        'link': link,
                        'source': source,
                    })
            except Exception:
                pass

        # התאם חדשות לאירועי מאקרו (השוואה לפי אנגלית, הצגה בעברית)
        matched = []
        for event in MACRO_EVENTS:
            score = 0
            matched_titles = []
            for news in live_news:
                text = (news['title_en'] + ' ' + news['desc']).lower()
                hits = sum(1 for kw in event['keywords'] if kw.lower() in text)
                if hits > 0:
                    score += hits
                    matched_titles.append(news['title'])   # כבר עברית
            if matched_titles:
                matched.append({
                    'topic': event['topic'],
                    'relevance': score,
                    'news': matched_titles[:3],
                    'winners': event['winners'],
                    'losers': event['losers'],
                    'tip': event['tip'],
                })

        matched.sort(key=lambda x: x['relevance'], reverse=True)

        result = {
            'events': matched[:4],
            'all_events': [{'topic': e['topic'], 'tip': e['tip'], 'winners': e['winners'], 'losers': e['losers']} for e in MACRO_EVENTS],
            'live_news': live_news[:8],
        }
        cache_set('world_news', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/scan')
def scan_watchlist():
    """סריקת מניות לפי שיטת לייב 20 — מחזיר רק buy/strong-buy"""
    cached = cache_get('scan', ttl=600)
    if cached:
        return jsonify(cached)
    try:
        from scanner import run_scan
        results = run_scan(only_qualifying=True)
        import datetime as dt
        result = {
            'stocks': results,
            'scanned_at': dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
            'total': len(results),
        }
        cache_set('scan', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e), 'stocks': []}), 500


@app.route('/day-prediction')
def day_prediction():
    """תחזית יום — ירוק או אדום? לפי 10 גורמים מאקרו"""
    import datetime as dt, xml.etree.ElementTree as ET, urllib.parse as ulp

    cached = cache_get('day_prediction', ttl=300)
    if cached:
        return jsonify(cached)

    score = 50
    factors = []

    def add(icon, label, delta, bull):
        nonlocal score
        score += delta
        factors.append({'icon': icon, 'label': label, 'delta': delta, 'bull': bull})

    # ── 1. חוזים עתידיים + פרה-מרקט (הגורם החזק ביותר) ─────────────────────
    try:
        futures_scores = []
        futures_labels = []
        for sym, name in [('ES=F','S&P'), ('NQ=F','נאסדק'), ('YM=F','דאו')]:
            try:
                h = _ticker(sym).history(period='2d', prepost=True)
                if len(h) >= 2:
                    chg = (h['Close'].iloc[-1] - h['Close'].iloc[-2]) / h['Close'].iloc[-2] * 100
                    futures_scores.append(chg)
                    futures_labels.append(f'{name} {chg:+.1f}%')
            except Exception:
                pass
        if futures_scores:
            avg_chg = sum(futures_scores) / len(futures_scores)
            label = 'חוזים: ' + ' · '.join(futures_labels)
            if avg_chg > 1:     add('🚀', label, +14, True)
            elif avg_chg > 0.5: add('📈', label, +9,  True)
            elif avg_chg > 0.1: add('📈', label, +5,  True)
            elif avg_chg > -0.1:add('➡️', label,  0,  None)
            elif avg_chg > -0.5:add('📉', label, -5,  False)
            elif avg_chg > -1:  add('📉', label, -9,  False)
            else:               add('🔴', label, -14, False)
    except Exception: pass

    # ── 1b. פרה-מרקט SPY/QQQ (נתון מדויק לפני פתיחה) ────────────────────────
    try:
        import datetime as _dt
        now_et = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=4)
        is_premarket = 4 <= now_et.hour < 9 or (now_et.hour == 9 and now_et.minute < 30)
        if is_premarket:
            pm_scores = []
            for sym, name in [('SPY','SPY'), ('QQQ','QQQ')]:
                try:
                    h = _ticker(sym).history(period='1d', interval='1m', prepost=True)
                    if not h.empty:
                        last_pm  = float(h['Close'].iloc[-1])
                        prev_close = float(_ticker(sym).history(period='2d')['Close'].iloc[-2])
                        pm_chg = (last_pm - prev_close) / prev_close * 100
                        pm_scores.append((name, pm_chg))
                except Exception:
                    pass
            if pm_scores:
                parts = ' · '.join(f'{n} {c:+.1f}%' for n, c in pm_scores)
                avg = sum(c for _, c in pm_scores) / len(pm_scores)
                delta = int(avg * 8)
                delta = max(-12, min(12, delta))
                add('⏰', f'פרה-מרקט: {parts}', delta, avg > 0 if abs(avg) > 0.1 else None)
    except Exception: pass

    # ── 2. VIX ──────────────────────────────────────────────────────────────
    try:
        vix_data = get_vix()
        if vix_data:
            v = vix_data['value']
            if v < 15:    add('😌', f'VIX נמוך ({v}) — שוק רגוע', +10, True)
            elif v < 20:  add('🟡', f'VIX בינוני ({v})', +4, True)
            elif v < 25:  add('⚠️', f'VIX מוגבר ({v})', -4, False)
            elif v < 30:  add('😨', f'VIX גבוה ({v}) — חשש', -8, False)
            else:         add('🆘', f'VIX מעל 30 ({v}) — פאניקה!', -14, False)
    except Exception: pass

    # ── 3. Fear & Greed (contrarian) ────────────────────────────────────────
    try:
        fg = get_fear_greed()
        if fg:
            s = float(fg['score'])
            if s <= 15:   add('🛒', f'פחד קיצוני (F&G={s:.0f}) — הזדמנות קנייה', +6, True)
            elif s <= 30: add('😰', f'פחד בשוק (F&G={s:.0f})', +2, True)
            elif s <= 55: add('😐', f'F&G ניטרלי ({s:.0f})', 0, None)
            elif s <= 75: add('😏', f'חמדנות (F&G={s:.0f}) — מומנטום', +3, True)
            else:         add('🤑', f'חמדנות קיצונית (F&G={s:.0f}) — סיכון', -4, False)
    except Exception: pass

    # ── 4. SPY — אתמול + שבוע ───────────────────────────────────────────────
    try:
        spy_h = _ticker('SPY').history(period='10d')
        if len(spy_h) >= 6:
            d1 = (spy_h['Close'].iloc[-1] - spy_h['Close'].iloc[-2]) / spy_h['Close'].iloc[-2] * 100
            d5 = (spy_h['Close'].iloc[-1] - spy_h['Close'].iloc[-6]) / spy_h['Close'].iloc[-6] * 100
            # mean reversion — 3+ ימים אדומים
            reds = sum(1 for i in range(1, min(4, len(spy_h)))
                       if spy_h['Close'].iloc[-i] < spy_h['Close'].iloc[-i-1])
            if d1 > 1:    add('📗', f'S&P500 עלה {d1:.1f}% אתמול', +5, True)
            elif d1 > 0:  add('📗', f'S&P500 עלה {d1:.1f}% אתמול', +2, True)
            elif d1 > -1: add('📕', f'S&P500 ירד {d1:.1f}% אתמול', -2, False)
            else:         add('📕', f'S&P500 ירד חזק {d1:.1f}% אתמול', -5, False)
            if d5 > 3:    add('📈', f'מגמה שבועית חיובית ({d5:.1f}%)', +5, True)
            elif d5 > 0:  add('📈', f'מגמה שבועית קלה ({d5:.1f}%)', +2, True)
            elif d5 > -3: add('📉', f'מגמה שבועית שלילית ({d5:.1f}%)', -2, False)
            else:         add('📉', f'מגמה שבועית חלשה ({d5:.1f}%)', -5, False)
            if reds >= 3:
                add('🔄', f'{reds} ימים אדומים רצופים — ריקושט סטטיסטי', +4, True)
    except Exception: pass

    # ── 5. תשואת אגח 10Y ────────────────────────────────────────────────────
    try:
        us10y = get_us10y()
        if us10y:
            yld = float(us10y['value'])
            chg = float(us10y.get('change', 0))
            if yld > 4.5 and chg > 0.05:  add('📛', f'אגח 10Y עולה ({yld:.2f}%) — לחץ על מניות', -8, False)
            elif yld > 4.5:               add('⚠️', f'אגח 10Y גבוה ({yld:.2f}%)', -4, False)
            elif yld < 4.0:               add('✅', f'אגח 10Y נמוך ({yld:.2f}%) — תומך', +5, True)
            elif chg < -0.05:             add('💚', f'אגח 10Y יורד ({chg:+.2f}%) — חיובי', +4, True)
            else:                         add('🟡', f'אגח 10Y ניטרלי ({yld:.2f}%)', 0, None)
    except Exception: pass

    # ── 6. דולר DXY ──────────────────────────────────────────────────────────
    try:
        dxy = get_dxy()
        if dxy:
            dc = float(dxy.get('change', 0))
            if dc > 0.5:    add('💵', f'דולר מתחזק ({dc:+.1f}%) — לחץ', -5, False)
            elif dc > 0.2:  add('💵', f'דולר עולה קלות ({dc:+.1f}%)', -2, False)
            elif dc < -0.5: add('💚', f'דולר נחלש ({dc:+.1f}%) — תומך', +5, True)
            elif dc < -0.2: add('💚', f'דולר יורד קלות ({dc:+.1f}%)', +2, True)
            else:           add('💵', f'דולר יציב ({dc:+.1f}%)', 0, None)
    except Exception: pass

    # ── 7. נפט גולמי WTI ────────────────────────────────────────────────────
    try:
        oil_h = _ticker('CL=F').history(period='3d')
        if len(oil_h) >= 2:
            oc = (oil_h['Close'].iloc[-1] - oil_h['Close'].iloc[-2]) / oil_h['Close'].iloc[-2] * 100
            if oc > 3:    add('🛢️', f'נפט עולה חזק {oc:.1f}% — לחץ אינפלציה', -5, False)
            elif oc > 1:  add('🛢️', f'נפט עולה {oc:.1f}%', -2, False)
            elif oc < -3: add('✅', f'נפט יורד {oc:.1f}% — הקלה', +4, True)
            elif oc < -1: add('✅', f'נפט יורד {oc:.1f}%', +2, True)
            else:         add('🛢️', f'נפט יציב ({oc:+.1f}%)', 0, None)
    except Exception: pass

    # ── 8. זהב — risk-off ────────────────────────────────────────────────────
    try:
        gold_h = _ticker('GC=F').history(period='3d')
        if len(gold_h) >= 2:
            gc = (gold_h['Close'].iloc[-1] - gold_h['Close'].iloc[-2]) / gold_h['Close'].iloc[-2] * 100
            if gc > 1:    add('🥇', f'זהב עולה {gc:.1f}% — בריחה לבטוח', -4, False)
            elif gc < -1: add('🥇', f'זהב יורד {gc:.1f}% — risk-on', +3, True)
            else:         add('🥇', f'זהב יציב ({gc:+.1f}%)', 0, None)
    except Exception: pass

    # ── 9. אסיה ואירופה ──────────────────────────────────────────────────────
    try:
        asia_sum = 0
        for sym, name in [('^N225','ניקיי'), ('^HSI','הנג-סנג'), ('^GDAXI','DAX')]:
            try:
                h = _ticker(sym).history(period='3d')
                if len(h) >= 2:
                    c = (h['Close'].iloc[-1] - h['Close'].iloc[-2]) / h['Close'].iloc[-2] * 100
                    asia_sum += c
            except Exception: pass
        if asia_sum > 2:    add('🌏', f'שוקי אסיה/אירופה חיוביים', +5, True)
        elif asia_sum > 0.5: add('🌏', f'שוקי אסיה/אירופה קלות חיוביים', +2, True)
        elif asia_sum < -2: add('🌏', f'שוקי אסיה/אירופה שליליים', -5, False)
        elif asia_sum < -0.5: add('🌏', f'שוקי אסיה/אירופה קלות שליליים', -2, False)
        else:               add('🌏', f'שוקי אסיה/אירופה יציבים', 0, None)
    except Exception: pass

    # ── 10. אירועים היום/מחר ────────────────────────────────────────────────
    try:
        for ev in get_upcoming_events(2):
            if ev['days_until'] <= 1:
                t = ev.get('type', '')
                if t == 'fomc':          add('🏛️', f'ישיבת FOMC היום/מחר — תנודתיות', -10, False)
                elif t in ('cpi','ppi'): add('📊', f'{ev["event"][:35]}', -7, False)
                elif t == 'nfp':        add('💼', f'NFP היום/מחר', -6, False)
                elif t in ('gdp','pce'): add('📈', f'{ev["event"][:35]}', -5, False)
                elif t == 'retail':     add('🛒', f'מכירות קמעונאות היום/מחר', -3, False)
                elif t == 'holiday':    add('🏛️', f'שוק סגור — {ev["event"][:25]}', 0, None)
    except Exception: pass

    # ── 11. חדשות שוק + Trump/פוליטיקה + חדשות מתפרצות ─────────────────────
    import email.utils as _eu
    import datetime as _dt2

    bull_kw    = ['rally','surges','gains','rises','beats','higher','record','recovery',
                  'optimism','bullish','breakout','soars','ceasefire','stimulus',
                  'rate cut','trade deal','boom','surge','lifted','jumped','climbed',
                  'strong jobs','beat estimates','buyback','approved','signed']
    bear_kw    = ['crash','plunges','falls','drops','recession','fear','warning','crisis',
                  'sell-off','bearish','slump','tumbles','tariff','default','sanction',
                  'bank failure','layoffs','miss','downgrade','collapse','suspend','ban',
                  'investigation','shutdown','debt ceiling','war','attack','escalate',
                  'threatens','inflation','spike','hike']
    trump_bear = ['tariff','tariffs','trade war','sanction','ban','threatens','escalate',
                  'executive order','china tariff','nato','withdraw','fired','indicted']
    trump_bull = ['deal','trade deal','ceasefire','cut tax','deregulate','approve',
                  'reduce tariff','agreement','invest','friendly','sign']

    total_b, total_s = 0, 0
    market_news  = []   # כל החדשות שנקראו עם קישור

    rss_queries = [
        ('📈 שוק', 'stock market today wall street open'),
        ('🏛️ פד/ריבית', 'federal reserve interest rate economy'),
        ('🇺🇸 Trump', 'Trump economy tariff market trade'),
        ('🔔 חדשות חמות', 'breaking news market economy today'),
        ('🌍 גיאו-פוליטי', 'geopolitics war sanctions economy market'),
    ]
    for cat, raw_q in rss_queries:
        try:
            q = ulp.quote(raw_q)
            rss_url = f'https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en'
            r = requests.get(rss_url, timeout=5, headers={'User-Agent': 'Mozilla/5.0'})
            root = ET.fromstring(r.content)
            for item in root.findall('.//item')[:6]:
                raw_title = (item.findtext('title') or '').strip()
                link      = item.findtext('link') or ''
                pub_str   = item.findtext('pubDate') or ''
                title_lo  = raw_title.lower()
                # גיל הכתבה
                age_h = 999
                pub_fmt = ''
                try:
                    pub_dt  = _dt2.datetime(*_eu.parsedate(pub_str)[:6],
                                            tzinfo=_dt2.timezone.utc)
                    age_h   = (_dt2.datetime.now(_dt2.timezone.utc) - pub_dt).total_seconds() / 3600
                    pub_fmt = pub_dt.strftime('%d/%m %H:%M')
                except Exception:
                    pass
                b_hit = sum(1 for w in bull_kw if w in title_lo)
                s_hit = sum(1 for w in bear_kw if w in title_lo)
                is_trump = 'trump' in title_lo
                if is_trump:
                    b_hit += sum(1 for w in trump_bull if w in title_lo) * 2
                    s_hit += sum(1 for w in trump_bear if w in title_lo) * 2
                total_b += b_hit
                total_s += s_hit
                impact = b_hit - s_hit
                if abs(impact) >= 1 or age_h < 6:   # חדשה עם השפעה או עדכנית
                    market_news.append({
                        'title':   raw_title[:80],
                        'link':    link,
                        'cat':     cat,
                        'pub':     pub_fmt,
                        'age_h':   round(age_h, 1),
                        'bull':    impact > 0,
                        'impact':  impact,
                        'is_trump': is_trump,
                        'fresh':   age_h < 3,
                    })
        except Exception:
            pass

    # מיין: חדשות מתפרצות קודם, אחר כך לפי השפעה
    market_news.sort(key=lambda x: (-x['fresh'], -abs(x['impact']), x['age_h']))
    market_news = market_news[:20]

    # תרגם כותרות לעברית במקביל
    market_news = translate_news_batch(market_news)

    if total_b > total_s + 3:
        add('📰', f'חדשות חיוביות ({total_b} סיגנלים)', +8, True)
    elif total_s > total_b + 3:
        add('📰', f'חדשות שליליות ({total_s} סיגנלים)', -8, False)
    else:
        add('📰', f'חדשות מעורבות (חיובי:{total_b} שלילי:{total_s})', 0, None)

    # חדשות מתפרצות (< 3 שע') עם השפעה חזקה
    for n in [x for x in market_news if x['fresh'] and abs(x['impact']) >= 2][:3]:
        delta = min(7, max(-9, n['impact'] * 3))
        icon  = '🟢' if n['bull'] else '🔴'
        add(icon, f'🔔 {n["title"][:55]}', delta, n['bull'])

    score = max(0, min(100, score))
    if score >= 65:   verdict, color = 'יום ירוק 🟢', '#22c55e'
    elif score >= 55: verdict, color = 'נטיית עלייה 🟡', '#86efac'
    elif score >= 45: verdict, color = 'ניטרלי ⚪', '#f59e0b'
    elif score >= 35: verdict, color = 'נטיית ירידה 🟠', '#fca5a5'
    else:             verdict, color = 'יום אדום 🔴', '#ef4444'

    breaking_count = sum(1 for n in market_news if n['fresh'] and abs(n['impact']) >= 2)
    result = {
        'score': score, 'verdict': verdict, 'color': color,
        'factors': factors,
        'breaking_count': breaking_count,
        'market_news': market_news,
        'sources': 'ES/NQ/YM חוזים · SPY/QQQ פרה-מרקט · VIX · F&G · אגח 10Y · DXY · נפט · זהב · אסיה/אירופה · לוח אירועים · Google News שוק/Trump/פוליטיקה',
        'checked_at': dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    cache_set('day_prediction', result)
    return jsonify(result)


@app.route('/check-outcome')
def check_outcome():
    """בדיקת תוצאת יום מסחר — האם SPY עלה או ירד ב-date מסוים"""
    date_str = request.args.get('date', '')
    if not date_str:
        return jsonify({'status': 'error', 'msg': 'missing date'})
    cache_key = f'outcome_{date_str}'
    cached = cache_get(cache_key, ttl=86400)
    if cached:
        return jsonify(cached)
    try:
        import datetime as _dt2
        start = _dt2.datetime.strptime(date_str, '%Y-%m-%d')
        end   = start + _dt2.timedelta(days=1)
        spy   = _ticker('SPY')
        hist  = spy.history(start=date_str, end=end.strftime('%Y-%m-%d'))
        if hist.empty:
            result = {'status': 'no_data'}
            cache_set(cache_key, result)
            return jsonify(result)
        day = hist.iloc[0]
        pct = round(float((day['Close'] - day['Open']) / day['Open'] * 100), 2)
        direction = 'bull' if pct > 0.3 else ('bear' if pct < -0.3 else 'neutral')
        result = {'status': 'ok', 'pct': pct, 'direction': direction, 'date': date_str}
        cache_set(cache_key, result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'status': 'error', 'msg': str(e)})


@app.route('/portfolio-prices')
def portfolio_prices():
    """מחירים חיים לרשימת טיקרים — עבור דשבורד תיק ההשקעות"""
    tickers_raw = request.args.get('tickers', '')
    ticker_list = [t.strip().upper() for t in tickers_raw.split(',') if t.strip()][:30]
    if not ticker_list:
        return jsonify({})
    force     = request.args.get('force', '0') == '1'
    cache_key = 'pfprices_' + '_'.join(sorted(ticker_list))
    if not force:
        cached = cache_get(cache_key, ttl=120)
        if cached:
            return jsonify(cached)
    result = {}
    try:
        # batch download — בקשה אחת לכל הטיקרים
        tickers_str = ' '.join(ticker_list)
        _dl_kw = {'session': _YF_SESSION} if _YF_SESSION is not None else {}
        raw = yf.download(tickers_str, period='5d', interval='1d',
                          group_by='ticker', auto_adjust=True,
                          progress=False, threads=True, **_dl_kw)
        intra_raw = yf.download(tickers_str, period='1d', interval='5m',
                                group_by='ticker', auto_adjust=True,
                                prepost=True, progress=False, threads=True, **_dl_kw)

        def _get_close(df, tk):
            """מחלץ עמודת Close בין MultiIndex ל-flat — תואם כל גרסת yfinance"""
            try:
                if df is None or df.empty:
                    return None
                if isinstance(df.columns, pd.MultiIndex):
                    lvl0 = df.columns.get_level_values(0)
                    lvl1 = df.columns.get_level_values(1)
                    if tk in lvl1:
                        return df['Close'][tk] if 'Close' in lvl0 else None
                    if tk in lvl0:
                        return df[tk]['Close'] if 'Close' in df[tk].columns else None
                    return None
                else:
                    return df['Close'] if 'Close' in df.columns else None
            except Exception:
                return None

        for ticker in ticker_list:
            try:
                intra_close = _get_close(intra_raw, ticker)
                daily_close = _get_close(raw, ticker)

                intra_vals = intra_close.dropna() if intra_close is not None else None
                daily_vals = daily_close.dropna() if daily_close is not None else None

                price = None
                if intra_vals is not None and len(intra_vals) > 0:
                    price = float(intra_vals.iloc[-1])
                elif daily_vals is not None and len(daily_vals) > 0:
                    price = float(daily_vals.iloc[-1])

                if not price:
                    fi    = _ticker(ticker).fast_info
                    price = float(getattr(fi, 'last_price', None) or
                                  getattr(fi, 'regular_market_price', None) or 0)

                prev = float(daily_vals.iloc[-2]) if (daily_vals is not None and len(daily_vals) >= 2) \
                       else price

                chg = round((price - prev) / prev * 100, 2) if prev else 0
                result[ticker] = {'price': round(price, 2), 'prev_close': round(prev, 2), 'change_pct': chg}
            except Exception as e:
                result[ticker] = {'price': None, 'error': str(e)}
    except Exception as e:
        # fallback — שליפה אחת-אחת
        for ticker in ticker_list:
            try:
                t     = _ticker(ticker)
                fi    = t.fast_info
                price = float(getattr(fi, 'last_price', None) or
                              getattr(fi, 'regular_market_price', None) or 0)
                prev  = float(getattr(fi, 'previous_close', None) or price)
                chg   = round((price - prev) / prev * 100, 2) if prev else 0
                result[ticker] = {'price': round(price, 2), 'prev_close': round(prev, 2), 'change_pct': chg}
            except Exception as e2:
                result[ticker] = {'price': None, 'error': str(e2)}

    cache_set(cache_key, result)
    return jsonify(result)


@app.route('/quick-predict/<ticker>')
def quick_predict(ticker):
    """תחזית מהירה לטיקר — ירוק/אדום/ניטרלי"""
    ticker = ticker.upper().strip()
    cache_key = f'qpred_{ticker}'
    cached = cache_get(cache_key, ttl=600)
    if cached:
        return jsonify(cached)
    try:
        from scanner import quick_analyze
        r = quick_analyze(ticker)
        if not r:
            return jsonify({'error': 'no data'}), 404
        score = 50
        score += r['bullish'] * 7
        score -= r['bearish'] * 7
        if r['rec'] == 'strong-buy':  score += 10
        elif r['rec'] == 'buy':       score += 5
        elif r['rec'] == 'strong-sell': score -= 10
        elif r['rec'] == 'sell':      score -= 5
        score = max(0, min(100, score))
        if score >= 60:   verdict, color = 'ירוק', '#22c55e'
        elif score >= 50: verdict, color = 'נטייה חיובית', '#86efac'
        elif score >= 40: verdict, color = 'ניטרלי', '#f59e0b'
        elif score >= 30: verdict, color = 'נטייה שלילית', '#fca5a5'
        else:             verdict, color = 'אדום', '#ef4444'
        result = {
            'ticker': ticker,
            'score': score,
            'verdict': verdict,
            'color': color,
            'price': r['price'],
            'change_pct': r['change_pct'],
            'bullish': r['bullish'],
            'bearish': r['bearish'],
            'reason': r['reason'],
            'rec': r['rec'],
        }
        cache_set(cache_key, result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/dip-check')
def dip_check():
    """בדיקת 4 כללים לתפיסת הדיפ לפי שיטת מיכה סטוק"""
    cached = cache_get('dip_check', ttl=300)
    if cached:
        return jsonify(cached)
    import datetime as dt

    result = {
        'fg': {'value': None, 'pass': False, 'label': ''},
        'vix': {'value': None, 'pass': False, 'label': ''},
        's5fi': {'value': None, 'pass': False, 'label': ''},
        'spy_red': {'value': 0, 'pass': False, 'label': ''},
        'all_pass': False,
        'checked_at': dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
    }

    # ── 1. Fear & Greed < 10 ──────────────────────────────────────────────────
    try:
        fg_data = get_fear_greed()
        fg_score = fg_data.get('score') if fg_data else None
        if fg_score is not None:
            result['fg']['value'] = round(float(fg_score), 1)
            result['fg']['pass'] = float(fg_score) < 10
            result['fg']['label'] = f'F&G = {result["fg"]["value"]}'
    except Exception:
        pass

    # ── 2. VIX > 30 ────────────────────────────────────────────────────────────
    try:
        vix_data = get_vix()
        if vix_data is not None:
            vix_val = float(vix_data['value'])
            result['vix']['value'] = vix_val
            result['vix']['pass'] = vix_val > 30
            result['vix']['label'] = f'VIX = {vix_val}'
    except Exception:
        pass

    # ── 3. S5FI < 20% — proxy: מספר סקטורים מתחת ל-MA50 ─────────────────────
    # ^S5FI לא זמין ב-Yahoo Finance; משתמשים ב-11 ETF סקטוריאליים כ-proxy
    try:
        sectors = ['XLK','XLF','XLE','XLC','XLI','XLV','XLY','XLP','XLB','XLRE','XLU']
        below_ma = 0
        checked  = 0
        for s in sectors:
            try:
                df_s = _ticker(s).history(period='3mo')
                if len(df_s) >= 50:
                    ma50 = float(df_s['Close'].rolling(50).mean().iloc[-1])
                    price = float(df_s['Close'].iloc[-1])
                    checked += 1
                    if price < ma50:
                        below_ma += 1
            except Exception:
                pass
        if checked > 0:
            pct_below = round(below_ma / checked * 100, 1)
            result['s5fi']['value'] = pct_below
            result['s5fi']['pass'] = pct_below >= 80   # 80%+ סקטורים מתחת ל-MA50 ≈ S5FI < 20%
            result['s5fi']['label'] = f'{below_ma}/{checked} סקטורים מתחת MA50'
    except Exception:
        pass

    # ── 4. 3 ימים אדומים רצופים ב-SPY ──────────────────────────────────────
    try:
        spy = _ticker('SPY')
        spy_hist = spy.history(period='10d')
        if len(spy_hist) >= 3:
            closes = spy_hist['Close'].values
            red_streak = 0
            for i in range(len(closes) - 1, 0, -1):
                if closes[i] < closes[i - 1]:
                    red_streak += 1
                else:
                    break
            result['spy_red']['value'] = red_streak
            result['spy_red']['pass'] = red_streak >= 3
            result['spy_red']['label'] = f'{red_streak} ימים אדומים רצופים'
    except Exception:
        pass

    result['all_pass'] = all([
        result['fg']['pass'],
        result['vix']['pass'],
        result['s5fi']['pass'],
        result['spy_red']['pass'],
    ])

    cache_set('dip_check', result)
    return jsonify(result)


@app.route('/portfolio')
def portfolio():
    return render_template('portfolio.html')


@app.route('/stock-news/<ticker>')
def stock_news(ticker):
    """חדשות עדכניות על מניה — Yahoo Finance + Google News, מתורגמות לעברית"""
    ticker = ticker.upper().strip()
    cache_key = f'stock_news_{ticker}'
    cached = cache_get(cache_key, ttl=300)  # cache 5 דקות
    if cached:
        return jsonify(cached)

    import xml.etree.ElementTree as ET
    import datetime as dt
    import urllib.parse

    news_items = []
    seen_titles = set()

    # ── 1. Google News RSS ─────────────────────────────────────────────────────
    try:
        q = urllib.parse.quote(f'{ticker} stock')
        rss_url = f'https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en'
        resp = requests.get(rss_url, timeout=8, headers={'User-Agent': 'Mozilla/5.0'})
        root = ET.fromstring(resp.content)
        for item in root.findall('.//item')[:12]:
            title_en = (item.findtext('title') or '').split(' - ')[0].strip()
            link     = item.findtext('link') or ''
            pub_str  = item.findtext('pubDate') or ''
            source_el = item.find('{https://news.google.com/rss}source')
            source   = source_el.text if source_el is not None else 'Google News'
            # parse date
            try:
                pub_dt = dt.datetime.strptime(pub_str[:25], '%a, %d %b %Y %H:%M:%S')
                pub_date = pub_dt.strftime('%d/%m %H:%M')
                sort_ts  = pub_dt.timestamp()
            except Exception:
                pub_date = ''
                sort_ts  = 0
            if title_en and title_en not in seen_titles:
                seen_titles.add(title_en)
                news_items.append({
                    'title_en': title_en,
                    'source': source,
                    'link': link,
                    'date': pub_date,
                    'sort_ts': sort_ts,
                    'origin': 'google',
                })
    except Exception:
        pass

    # ── 2. Yahoo Finance (yfinance) ────────────────────────────────────────────
    try:
        stock    = _ticker(ticker)
        raw_news = stock.news or []
        for item in raw_news[:10]:
            content  = item.get('content', item)
            title_en = (content.get('title', '') or item.get('title', '')).strip()
            provider = content.get('provider', {})
            source   = provider.get('displayName', '') if isinstance(provider, dict) else item.get('publisher', '')
            canonical = content.get('canonicalUrl', {}) or content.get('clickThroughUrl', {})
            link     = canonical.get('url', '') if isinstance(canonical, dict) else item.get('link', '')
            pub_str  = content.get('pubDate', '') or content.get('displayTime', '')
            try:
                pub_dt   = dt.datetime.strptime(pub_str[:16], '%Y-%m-%dT%H:%M')
                pub_date = pub_dt.strftime('%d/%m %H:%M')
                sort_ts  = pub_dt.timestamp()
            except Exception:
                pub_ts   = item.get('providerPublishTime', 0)
                if pub_ts:
                    pub_dt   = dt.datetime.fromtimestamp(pub_ts)
                    pub_date = pub_dt.strftime('%d/%m %H:%M')
                    sort_ts  = pub_ts
                else:
                    pub_date = ''
                    sort_ts  = 0
            if title_en and title_en not in seen_titles:
                seen_titles.add(title_en)
                news_items.append({
                    'title_en': title_en,
                    'source': source or 'Yahoo Finance',
                    'link': link,
                    'date': pub_date,
                    'sort_ts': sort_ts,
                    'origin': 'yahoo',
                })
    except Exception:
        pass

    # ── מיון לפי זמן (הכי חדש ראשון) ──────────────────────────────────────────
    news_items.sort(key=lambda x: x['sort_ts'], reverse=True)
    news_items = news_items[:15]

    # ── תרגום לעברית ──────────────────────────────────────────────────────────
    keywords_mover = [
        'earnings', 'revenue', 'guidance', 'merger', 'acquisition', 'lawsuit',
        'sec', 'fda', 'deal', 'contract', 'beat', 'miss', 'upgrade', 'downgrade',
        'buyback', 'dividend', 'recall', 'investigation', 'bankruptcy', 'layoff',
        'partnership', 'ipo', 'split', 'rally', 'crash', 'surge', 'plunge',
    ]
    result_items = []
    for n in news_items:
        title_he = translate_he(n['title_en'])
        is_mover = any(kw in n['title_en'].lower() for kw in keywords_mover)
        result_items.append({
            'title':    title_he,
            'title_en': n['title_en'],
            'source':   n['source'],
            'link':     n['link'],
            'date':     n['date'],
            'is_mover': is_mover,
            'origin':   n['origin'],
        })

    x_query = urllib.parse.quote(f'${ticker}')
    result = {
        'ticker': ticker,
        'items':  result_items,
        'fetched_at': dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
        'x_search_url': f'https://x.com/search?q=%24{ticker}&src=typed_query&f=live',
    }
    cache_set(cache_key, result)
    return jsonify(result)


@app.route('/sparkline/<ticker>')
def sparkline(ticker):
    """נתוני sparkline יומיים — 5 דקות, יום נוכחי"""
    ticker = ticker.upper().strip()
    cache_key = f'spark_{ticker}'
    cached = cache_get(cache_key, ttl=300)
    if cached:
        return jsonify(cached)
    try:
        hist = _ticker(ticker).history(period='1d', interval='5m')
        prices = [round(float(p), 2) for p in hist['Close'].dropna().tolist()]
        if not prices:
            return jsonify({'prices': [], 'is_up': None})
        is_up = prices[-1] >= prices[0]
        result = {'prices': prices, 'is_up': is_up,
                  'open': prices[0], 'last': prices[-1]}
        cache_set(cache_key, result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'prices': [], 'is_up': None, 'error': str(e)})


@app.route('/social-posts/<ticker>')
def social_posts(ticker):
    """פוסטים חברתיים על מניה — StockTwits (מתורגם) + X.com קישור"""
    ticker = ticker.upper().strip()
    cache_key = f'social_{ticker}'
    cached = cache_get(cache_key, ttl=180)
    if cached:
        return jsonify(cached)

    import datetime as _sdt
    import xml.etree.ElementTree as _ET
    import urllib.parse as _ulp

    posts = []

    # ── 1. StockTwits — פוסטים של טריידרים בזמן אמת ──────────────────────────
    try:
        st_url = f'https://api.stocktwits.com/api/2/streams/symbol/{ticker}.json'
        st_resp = requests.get(st_url, timeout=7, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Accept': 'application/json',
        })
        st_data = st_resp.json()
        for msg in (st_data.get('messages') or [])[:10]:
            body = (msg.get('body') or '').strip()
            if not body:
                continue
            user      = msg.get('user', {}).get('username', '')
            created   = msg.get('created_at', '')
            sentiment = (msg.get('entities') or {}).get('sentiment') or {}
            bull      = True if sentiment.get('basic') == 'Bullish' else \
                        (False if sentiment.get('basic') == 'Bearish' else None)
            try:
                dt_obj  = _sdt.datetime.strptime(created, '%Y-%m-%dT%H:%M:%SZ')
                age_h   = (_sdt.datetime.utcnow() - dt_obj).total_seconds() / 3600
                time_str = dt_obj.strftime('%d/%m %H:%M')
            except Exception:
                age_h, time_str = 999, ''

            body_he = translate_he(body[:280]) if body else body
            posts.append({
                'text':    body_he,
                'text_en': body[:200],
                'user':    '@' + user if user else '',
                'time':    time_str,
                'age_h':   round(age_h, 1),
                'bull':    bull,
                'source':  'StockTwits',
                'link':    f'https://stocktwits.com/{user}' if user else f'https://stocktwits.com/symbol/{ticker}',
            })
    except Exception:
        pass

    # ── 2. גיבוי — Google News עם שאילתה חברתית אם StockTwits נכשל ──────────
    if not posts:
        try:
            q = _ulp.quote(f'${ticker} stock social media twitter')
            rss_url = f'https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en'
            resp = requests.get(rss_url, timeout=6, headers={'User-Agent': 'Mozilla/5.0'})
            root = _ET.fromstring(resp.content)
            for item in root.findall('.//item')[:6]:
                title_en = (item.findtext('title') or '').split(' - ')[0].strip()
                link     = item.findtext('link') or ''
                pub_str  = item.findtext('pubDate') or ''
                try:
                    from email import utils as _eu2
                    pub_dt   = _sdt.datetime(*_eu2.parsedate(pub_str)[:6], tzinfo=_sdt.timezone.utc)
                    age_h    = (_sdt.datetime.now(_sdt.timezone.utc) - pub_dt).total_seconds() / 3600
                    time_str = pub_dt.strftime('%d/%m %H:%M')
                except Exception:
                    age_h, time_str = 999, ''
                if title_en:
                    posts.append({
                        'text':    translate_he(title_en),
                        'text_en': title_en,
                        'user':    '',
                        'time':    time_str,
                        'age_h':   round(age_h, 1),
                        'bull':    None,
                        'source':  'Google News',
                        'link':    link,
                    })
        except Exception:
            pass

    result = {
        'ticker':         ticker,
        'posts':          posts,
        'x_url':          f'https://x.com/search?q=%24{ticker}&src=typed_query&f=live',
        'stocktwits_url': f'https://stocktwits.com/symbol/{ticker}',
    }
    cache_set(cache_key, result)
    return jsonify(result)


@app.route('/api/portfolio/load')
def api_portfolio_load():
    """טוען את נתוני התיק מהקובץ המקומי"""
    return jsonify(_pf_load())

@app.route('/api/portfolio/save', methods=['POST'])
def api_portfolio_save():
    """שומר נתוני תיק לקובץ מקומי"""
    try:
        data = request.get_json(force=True)
        ok = _pf_save(data)
        return jsonify({'ok': ok})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/portfolio-intraday')
def portfolio_intraday():
    """נרות 5 דקות לשווי תיק + חדשות לאורך היום"""
    tickers_raw = request.args.get('tickers', '')
    shares_raw  = request.args.get('shares', '')
    ticker_list = [t.strip().upper() for t in tickers_raw.split(',') if t.strip()]
    try:
        shares_list = [float(s) for s in shares_raw.split(',') if s.strip()]
    except Exception:
        return jsonify({'candles': [], 'events': []})
    if not ticker_list or len(ticker_list) != len(shares_list):
        return jsonify({'candles': [], 'events': []})

    cache_key = f'intraday_{"_".join(ticker_list)}'
    cached = cache_get(cache_key, ttl=120)
    if cached:
        return jsonify(cached)

    try:
        import pandas as pd
        import datetime as _idt
        import xml.etree.ElementTree as _ET
        import urllib.parse as _ulp
        from email import utils as _eu

        def _fetch_intra(args):
            ticker, num_shares = args
            try:
                hist = _ticker(ticker).history(period='1d', interval='5m', prepost=False)
                if hist.empty:
                    return None
                return hist['Close'] * num_shares
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(_fetch_intra, zip(ticker_list, shares_list)))

        series_list = [r for r in results if r is not None]
        if not series_list:
            return jsonify({'candles': [], 'events': []})

        import pandas as pd
        combined = pd.concat(series_list, axis=1).sum(axis=1).dropna()
        ohlc = combined.resample('5min').ohlc().dropna()

        candles = []
        for ts, row in ohlc.iterrows():
            # המרה לשעון ישראל (UTC+3)
            try:
                ts_utc = ts.tz_convert('UTC') if ts.tzinfo else ts.tz_localize('UTC')
                ts_il  = ts_utc + _idt.timedelta(hours=3)
            except Exception:
                ts_il = ts
            candles.append({
                'time':  ts_il.strftime('%H:%M'),
                'open':  round(float(row['open']),  2),
                'high':  round(float(row['high']),  2),
                'low':   round(float(row['low']),   2),
                'close': round(float(row['close']), 2),
            })

        # חדשות היום עם חתימת שעה
        now_utc   = _idt.datetime.now(_idt.timezone.utc)
        today_str = now_utc.strftime('%Y-%m-%d')
        events = []
        news_queries = [
            ('🇺🇸 Trump', 'Trump economy tariff market'),
            ('🏛️ Fed',    'Federal Reserve rate decision'),
            ('🌍 גיאו',   'geopolitics war sanctions market'),
            ('⚡ חמות',   'breaking news market economy today'),
        ]
        for cat, q in news_queries:
            try:
                rss = f'https://news.google.com/rss/search?q={_ulp.quote(q)}&hl=en-US&gl=US&ceid=US:en'
                r   = requests.get(rss, timeout=5, headers={'User-Agent': 'Mozilla/5.0'})
                root = _ET.fromstring(r.content)
                for item in root.findall('.//item')[:4]:
                    title   = (item.findtext('title') or '').split(' - ')[0]
                    pub_str = item.findtext('pubDate') or ''
                    try:
                        pub_dt = _idt.datetime(*_eu.parsedate(pub_str)[:6],
                                               tzinfo=_idt.timezone.utc)
                        if pub_dt.strftime('%Y-%m-%d') != today_str:
                            continue
                        pub_il    = pub_dt + _idt.timedelta(hours=3)
                        time_str  = pub_il.strftime('%H:%M')
                        # רק בשעות מסחר ישראל 16:30–23:15
                        h, m = pub_il.hour, pub_il.minute
                        if not (16 <= h <= 23):
                            continue
                        link = item.findtext('link') or ''
                        events.append({
                            'time':  time_str,
                            'title': translate_he(title[:90]),
                            'cat':   cat,
                            'link':  link,
                        })
                    except Exception:
                        pass
            except Exception:
                pass

        result = {'candles': candles, 'events': events}
        cache_set(cache_key, result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'candles': [], 'events': [], 'error': str(e)})


_YF_CRUMB_CACHE = {'crumb': None, 'ts': 0}

_EMPTY_FINANCIALS = {
    'revenue_annual': {}, 'net_income_annual': {}, 'gross_profit_annual': {},
    'op_income_annual': {}, 'fcf_annual': {},
}

def _parse_yf_income_cashflow(income_df, cashflow_df):
    """Convert yfinance DataFrame financials to year-keyed dicts"""
    rev_a = {}; ni_a = {}; gp_a = {}; op_a = {}; fcf_a = {}
    try:
        if income_df is not None and not income_df.empty:
            for col in income_df.columns:
                yr = str(col)[:4]
                def _v(row):
                    try:
                        v = float(income_df.loc[row, col]) if row in income_df.index else None
                        return None if (v is None or v != v) else v  # drop NaN
                    except: return None
                rev_a[yr] = _v('Total Revenue')
                ni_a[yr]  = _v('Net Income')
                gp_a[yr]  = _v('Gross Profit')
                op_a[yr]  = _v('Operating Income')
        if cashflow_df is not None and not cashflow_df.empty:
            for col in cashflow_df.columns:
                yr = str(col)[:4]
                def _cv(row):
                    try:
                        v = float(cashflow_df.loc[row, col]) if row in cashflow_df.index else None
                        return None if (v is None or v != v) else v  # drop NaN
                    except: return None
                op_cf = _cv('Operating Cash Flow')
                capex = _cv('Capital Expenditure')
                if op_cf is not None and capex is not None:
                    fcf_a[yr] = op_cf + capex
                elif op_cf is not None:
                    fcf_a[yr] = op_cf
    except Exception:
        pass
    return rev_a, ni_a, gp_a, op_a, fcf_a


def _clean_fin(d):
    """Remove None and NaN entries from a financial dict"""
    return {k: v for k, v in d.items() if v is not None and v == v}


def _yahoo_financials(ticker):
    """Income statement + cash flow — tries yfinance first, then crumb-based quoteSummary"""
    rev_a = {}; ni_a = {}; gp_a = {}; op_a = {}; fcf_a = {}

    # Attempt 1: yfinance income_stmt / cashflow (uses curl_cffi session)
    try:
        tk = _ticker(ticker)
        income   = tk.income_stmt
        cashflow = tk.cashflow
        rev_a, ni_a, gp_a, op_a, fcf_a = _parse_yf_income_cashflow(income, cashflow)
        if rev_a:
            return {'revenue_annual': _clean_fin(rev_a), 'net_income_annual': _clean_fin(ni_a),
                    'gross_profit_annual': _clean_fin(gp_a), 'op_income_annual': _clean_fin(op_a),
                    'fcf_annual': _clean_fin(fcf_a)}
    except Exception:
        pass

    # Attempt 2: direct quoteSummary with crumb via curl_cffi
    try:
        sess = _YF_SESSION
        if sess is None:
            return dict(_EMPTY_FINANCIALS)

        now = time.time()
        if not (_YF_CRUMB_CACHE['crumb'] and (now - _YF_CRUMB_CACHE['ts']) < 3600):
            sess.get('https://finance.yahoo.com', timeout=10)
            rc = sess.get('https://query2.finance.yahoo.com/v1/test/getcrumb', timeout=8)
            crumb = rc.text.strip()
            if crumb and len(crumb) < 60 and '{' not in crumb:
                _YF_CRUMB_CACHE.update({'crumb': crumb, 'ts': now})

        crumb = _YF_CRUMB_CACHE.get('crumb')
        if crumb:
            url = (f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ticker}"
                   f"?modules=incomeStatementHistory,cashflowStatementHistory&crumb={crumb}")
            r = sess.get(url, timeout=12)
            if r.status_code == 200:
                res = r.json().get('quoteSummary', {}).get('result', [None])[0]
                if res:
                    for stmt in (res.get('incomeStatementHistory', {}).get('incomeStatementHistory') or []):
                        yr = stmt.get('endDate', {}).get('fmt', '')[:4]
                        if not yr: continue
                        rev_a[yr] = (stmt.get('totalRevenue') or {}).get('raw')
                        ni_a[yr]  = (stmt.get('netIncome') or {}).get('raw')
                        gp_a[yr]  = (stmt.get('grossProfit') or {}).get('raw')
                        op_a[yr]  = (stmt.get('ebit') or {}).get('raw')
                    for stmt in (res.get('cashflowStatementHistory', {}).get('cashflowStatements') or []):
                        yr = stmt.get('endDate', {}).get('fmt', '')[:4]
                        if not yr: continue
                        op_cf = (stmt.get('operatingCashflow') or {}).get('raw')
                        capex = (stmt.get('capitalExpenditures') or {}).get('raw')
                        if op_cf is not None and capex is not None:
                            fcf_a[yr] = op_cf + capex
                        elif op_cf is not None:
                            fcf_a[yr] = op_cf
    except Exception:
        pass

    return {'revenue_annual': _clean_fin(rev_a), 'net_income_annual': _clean_fin(ni_a),
            'gross_profit_annual': _clean_fin(gp_a), 'op_income_annual': _clean_fin(op_a),
            'fcf_annual': _clean_fin(fcf_a)}


def _yahoo_get_crumb():
    """מחזיר crumb תקף של Yahoo (cache שעה) דרך curl_cffi. None אם נכשל."""
    sess = _YF_SESSION
    if sess is None:
        return None
    now = time.time()
    if _YF_CRUMB_CACHE.get('crumb') and (now - _YF_CRUMB_CACHE.get('ts', 0)) < 3600:
        return _YF_CRUMB_CACHE['crumb']
    try:
        try:
            sess.get('https://fc.yahoo.com', timeout=8)
        except Exception:
            pass
        sess.get('https://finance.yahoo.com', timeout=10)
        rc = sess.get('https://query2.finance.yahoo.com/v1/test/getcrumb', timeout=8)
        crumb = rc.text.strip()
        if crumb and len(crumb) < 60 and '{' not in crumb:
            _YF_CRUMB_CACHE.update({'crumb': crumb, 'ts': now})
            return crumb
    except Exception:
        pass
    return None


def _yahoo_quote_summary(ticker, modules):
    """quoteSummary דרך curl_cffi + crumb (עוקף IP block). מחזיר dict של המודולים או {}."""
    sess = _YF_SESSION
    if sess is None:
        return {}
    crumb = _yahoo_get_crumb()
    if not crumb:
        return {}
    try:
        url = (f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ticker}"
               f"?modules={modules}&crumb={crumb}")
        r = sess.get(url, timeout=12)
        if r.status_code == 401:                    # crumb פג — רענן פעם אחת
            _YF_CRUMB_CACHE.update({'crumb': None, 'ts': 0})
            crumb = _yahoo_get_crumb()
            if crumb:
                url = (f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ticker}"
                       f"?modules={modules}&crumb={crumb}")
                r = sess.get(url, timeout=12)
        if r.status_code == 200:
            return r.json().get('quoteSummary', {}).get('result', [None])[0] or {}
    except Exception:
        pass
    return {}


def _yahoo_info_via_crumb(ticker):
    """בונה dict בסגנון yfinance .info מ-quoteSummary דרך curl_cffi (עובד גם כשהשרת חסום).
    מאפשר לראוט הקיים להציג מספרי Yahoo אמיתיים במקום Finnhub. {} אם נכשל."""
    res = _yahoo_quote_summary(
        ticker,
        "financialData,defaultKeyStatistics,summaryDetail,price,assetProfile")
    if not res:
        return {}
    fd = res.get('financialData') or {}
    ks = res.get('defaultKeyStatistics') or {}
    sd = res.get('summaryDetail') or {}
    pr = res.get('price') or {}
    ap = res.get('assetProfile') or {}

    def g(d, k):
        v = d.get(k)
        return v.get('raw') if isinstance(v, dict) else v

    name = pr.get('longName') or pr.get('shortName')
    if not name:
        # יש נתוני יחסים אך חסר שם — אל תיפול ל-Finnhub בגלל זה; השתמש בטיקר
        if not (fd or sd or ks):
            return {}
        name = ticker
    return {
        'longName': name, 'shortName': pr.get('shortName'),
        'sector': ap.get('sector', ''), 'industry': ap.get('industry', ''),
        'country': ap.get('country', ''), 'fullTimeEmployees': ap.get('fullTimeEmployees'),
        'longBusinessSummary': ap.get('longBusinessSummary', ''),
        'currency': pr.get('currency') or 'USD',
        'currentPrice': g(fd, 'currentPrice') or g(pr, 'regularMarketPrice'),
        'regularMarketPrice': g(pr, 'regularMarketPrice'),
        'regularMarketChangePercent': g(pr, 'regularMarketChangePercent'),
        'fiftyTwoWeekHigh': g(sd, 'fiftyTwoWeekHigh'), 'fiftyTwoWeekLow': g(sd, 'fiftyTwoWeekLow'),
        'marketCap': g(pr, 'marketCap') or g(sd, 'marketCap'),
        'sharesOutstanding': g(ks, 'sharesOutstanding'),
        'trailingPE': g(sd, 'trailingPE'), 'forwardPE': g(sd, 'forwardPE'),
        'priceToBook': g(ks, 'priceToBook'),
        'priceToSalesTrailing12Months': g(sd, 'priceToSalesTrailing12Months'),
        'enterpriseToEbitda': g(ks, 'enterpriseToEbitda'),
        'enterpriseToRevenue': g(ks, 'enterpriseToRevenue'),
        'trailingEps': g(ks, 'trailingEps'), 'forwardEps': g(ks, 'forwardEps'),
        'grossMargins': g(fd, 'grossMargins'), 'operatingMargins': g(fd, 'operatingMargins'),
        'profitMargins': g(fd, 'profitMargins') or g(ks, 'profitMargins'),
        'returnOnEquity': g(fd, 'returnOnEquity'), 'returnOnAssets': g(fd, 'returnOnAssets'),
        'revenueGrowth': g(fd, 'revenueGrowth'), 'earningsGrowth': g(fd, 'earningsGrowth'),
        'earningsQuarterlyGrowth': g(ks, 'earningsQuarterlyGrowth'),
        'debtToEquity': g(fd, 'debtToEquity'), 'currentRatio': g(fd, 'currentRatio'),
        'quickRatio': g(fd, 'quickRatio'), 'totalCash': g(fd, 'totalCash'),
        'totalDebt': g(fd, 'totalDebt'),
        'dividendYield': g(sd, 'dividendYield'), 'dividendRate': g(sd, 'dividendRate'),
        'payoutRatio': g(sd, 'payoutRatio'), 'beta': g(sd, 'beta'),
        'recommendationKey': g(fd, 'recommendationKey'),
        'numberOfAnalystOpinions': g(fd, 'numberOfAnalystOpinions'),
        'targetMeanPrice': g(fd, 'targetMeanPrice'),
        'targetLowPrice': g(fd, 'targetLowPrice'), 'targetHighPrice': g(fd, 'targetHighPrice'),
    }


def _finnhub_fundamental(ticker):
    """נתונים פונדמנטליים מ-Finnhub כשYahoo חוסם"""
    if not _FINNHUB_KEY:
        return None
    try:
        profile = _fh_profile(ticker)
        quote   = _fh_quote(ticker)
        if not profile or not profile.get('name'):
            return None
        # metrics
        mr = requests.get(
            f"https://finnhub.io/api/v1/stock/metric?symbol={ticker}&metric=all&token={_FINNHUB_KEY}",
            timeout=8).json().get('metric', {})
        # analyst
        rec_list = requests.get(
            f"https://finnhub.io/api/v1/stock/recommendation?symbol={ticker}&token={_FINNHUB_KEY}",
            timeout=8).json()
        rec_key = None
        if rec_list:
            latest = rec_list[0]
            buys  = (latest.get('buy', 0) or 0) + (latest.get('strongBuy', 0) or 0)
            holds = latest.get('hold', 0) or 0
            sells = (latest.get('sell', 0) or 0) + (latest.get('strongSell', 0) or 0)
            total = buys + holds + sells
            if total:
                if buys / total > 0.6:   rec_key = 'buy'
                elif sells / total > 0.5: rec_key = 'sell'
                else:                     rec_key = 'hold'
        tp = requests.get(
            f"https://finnhub.io/api/v1/stock/price-target?symbol={ticker}&token={_FINNHUB_KEY}",
            timeout=8).json()
        return {
            'ticker': ticker,
            'name': profile.get('name', ticker),
            'sector': profile.get('finnhubIndustry', ''),
            'industry': profile.get('finnhubIndustry', ''),
            'country': profile.get('country', ''),
            'employees': profile.get('employeeTotal'),
            'currency': profile.get('currency', 'USD'),
            'price':         quote.get('c'),
            'change_pct':    quote.get('dp'),
            '52w_high':      mr.get('52WeekHigh'),
            '52w_low':       mr.get('52WeekLow'),
            'market_cap':    profile.get('marketCapitalization', 0) * 1e6,
            'shares_outstanding': None,
            'pe_trailing':   mr.get('peNormalizedAnnual') or mr.get('peTTM'),
            'pe_forward':    mr.get('peForward'),
            'pb':            mr.get('pb') or mr.get('pbAnnual'),
            'ps':            mr.get('psAnnual') or mr.get('psTTM'),
            'ev_ebitda':     mr.get('evToEbitda'),
            'ev_revenue':    mr.get('evToRevenue') or mr.get('evToSales'),
            'eps_trailing':  mr.get('epsTTM') or mr.get('epsAnnual'),
            'eps_forward':   mr.get('epsForward'),
            'gross_margin':  (mr.get('grossMarginAnnual') or 0) / 100,
            'op_margin':     (mr.get('operatingMarginAnnual') or mr.get('operatingMarginTTM') or 0) / 100,
            'net_margin':    (mr.get('netProfitMarginAnnual') or 0) / 100,
            'roe':           (mr.get('roeRfy') or mr.get('roeTTM') or 0) / 100,
            'roa':           (mr.get('roaRfy') or mr.get('roaTTM') or 0) / 100,
            'revenue_growth': (mr.get('revenueGrowthQuarterlyYoy') or mr.get('revenueGrowthTTMYoy') or 0) / 100,
            'earnings_growth': None,
            'earnings_qgrowth': None,
            'debt_equity':   mr.get('totalDebt/totalEquityAnnual') or mr.get('longTermDebt/equityAnnual'),
            'current_ratio': mr.get('currentRatioAnnual'),
            'quick_ratio':   mr.get('quickRatioAnnual'),
            'total_cash':    None,
            'total_debt':    None,
            'dividend_yield': mr.get('dividendYieldIndicatedAnnual'),
            'dividend_rate':  None,
            'payout_ratio':   mr.get('payoutRatioAnnual'),
            'beta':           mr.get('beta') or profile.get('beta'),
            'rec_key':        rec_key,
            'num_analysts':   sum([rec_list[0].get(k,0) or 0 for k in ['buy','strongBuy','hold','sell','strongSell']]) if rec_list else None,
            'target_mean':    tp.get('targetMean'),
            'target_low':     tp.get('targetLow'),
            'target_high':    tp.get('targetHigh'),
            'description':    profile.get('description', ''),
            **{**_EMPTY_FINANCIALS, **_yahoo_financials(ticker)},
            'revenue_quarterly': {}, 'net_income_quarterly': {},
        }
    except Exception:
        return None

@app.route('/api/fundamental/<ticker>')
def api_fundamental(ticker):
    try:
        import yfinance as yf
        ticker = ticker.upper().strip()
        tk   = _ticker(ticker)
        # Try Yahoo Finance
        info = {}
        try:
            info = tk.info or {}
        except Exception:
            pass
        # אם yfinance .info חסום — משוך מספרי Yahoo אמיתיים דרך curl_cffi (crumb)
        using_crumb = False
        if not info or not info.get('longName'):
            ci = _yahoo_info_via_crumb(ticker)
            if ci and ci.get('longName'):
                info = ci
                using_crumb = True
        # מוצא אחרון — Finnhub (אם גם Yahoo crumb נכשל)
        if not info or not info.get('longName'):
            fh = _finnhub_fundamental(ticker)
            if fh:
                return jsonify(fh)

        # ── description translation
        raw_desc = info.get('longBusinessSummary', '')
        desc_he = ''
        if raw_desc:
            try:
                sentences = raw_desc.replace('. ', '.|').split('|')
                chunks, cur = [], ''
                for s in sentences:
                    if len(cur) + len(s) < 450:
                        cur += s + ' '
                    else:
                        if cur.strip(): chunks.append(cur.strip())
                        cur = s + ' '
                if cur.strip(): chunks.append(cur.strip())
                desc_he = ' '.join(translate_he(c) for c in chunks)
            except Exception:
                desc_he = raw_desc

        # ── helper: convert DataFrame row to {year_str: value} dict
        def _df_row(df, row_key):
            result = {}
            if df is None or df.empty:
                return result
            for key in row_key if isinstance(row_key, list) else [row_key]:
                if key in df.index:
                    for col in df.columns:
                        try:
                            v = df.loc[key, col]
                            if v is not None and not (isinstance(v, float) and (v != v)):
                                label = str(col)[:7] if hasattr(col, '__str__') else str(col)
                                result[label] = float(v)
                        except Exception:
                            pass
                    break
            return result

        # ── fetch financials
        try:
            fin_a = tk.financials          # annual income statement (rows=metrics, cols=dates)
        except Exception:
            fin_a = None
        try:
            fin_q = tk.quarterly_financials
        except Exception:
            fin_q = None
        try:
            cf_a = tk.cashflow
        except Exception:
            cf_a = None

        rev_annual    = _df_row(fin_a, ['Total Revenue', 'totalRevenue'])
        ni_annual     = _df_row(fin_a, ['Net Income', 'Net Income Common Stockholders', 'netIncome'])
        gp_annual     = _df_row(fin_a, ['Gross Profit', 'grossProfit'])
        op_annual     = _df_row(fin_a, ['Operating Income', 'EBIT', 'operatingIncome'])
        fcf_annual    = _df_row(cf_a,  ['Free Cash Flow', 'freeCashFlow'])
        rev_quarterly = _df_row(fin_q, ['Total Revenue', 'totalRevenue'])
        ni_quarterly  = _df_row(fin_q, ['Net Income', 'Net Income Common Stockholders', 'netIncome'])

        # אם yfinance חסום (crumb path) או שאין נתונים לגרפים — משוך דוחות דרך crumb
        if using_crumb or not rev_annual:
            yf_fin = _yahoo_financials(ticker)
            rev_annual = rev_annual or yf_fin.get('revenue_annual', {})
            ni_annual  = ni_annual  or yf_fin.get('net_income_annual', {})
            gp_annual  = gp_annual  or yf_fin.get('gross_profit_annual', {})
            op_annual  = op_annual  or yf_fin.get('op_income_annual', {})
            fcf_annual = fcf_annual or yf_fin.get('fcf_annual', {})

        # מרווחים מחושבים מהדוחות (שנת הכספים האחרונה) — מדויק ועקבי עם הגרפים,
        # ועוקף שדות מרווח שבורים של Yahoo (למשל profitMargins=0 ל-ASTS)
        def _latest_val(d):
            if not d:
                return None
            try:
                return d[sorted(d.keys())[-1]]
            except Exception:
                return None
        _rev_l = _latest_val(rev_annual)
        if _rev_l and _rev_l > 0:
            _gp_l = _latest_val(gp_annual)
            _op_l = _latest_val(op_annual)
            _ni_l = _latest_val(ni_annual)
            if _gp_l is not None: info['grossMargins']     = _gp_l / _rev_l
            if _op_l is not None: info['operatingMargins'] = _op_l / _rev_l
            if _ni_l is not None: info['profitMargins']    = _ni_l / _rev_l

        return jsonify({
            # identity
            'ticker':            ticker,
            'name':              info.get('longName') or info.get('shortName', ticker),
            'sector':            info.get('sector', ''),
            'industry':          info.get('industry', ''),
            'country':           info.get('country', ''),
            'employees':         info.get('fullTimeEmployees'),
            'currency':          info.get('currency', 'USD'),
            # price
            'price':             info.get('currentPrice') or info.get('regularMarketPrice'),
            'change_pct':        info.get('regularMarketChangePercent'),
            '52w_high':          info.get('fiftyTwoWeekHigh'),
            '52w_low':           info.get('fiftyTwoWeekLow'),
            'market_cap':        info.get('marketCap'),
            'shares_outstanding':info.get('sharesOutstanding'),
            # valuation multiples
            'pe_trailing':       info.get('trailingPE'),
            'pe_forward':        info.get('forwardPE'),
            'pb':                info.get('priceToBook'),
            'ps':                info.get('priceToSalesTrailing12Months'),
            'ev_ebitda':         info.get('enterpriseToEbitda'),
            'ev_revenue':        info.get('enterpriseToRevenue'),
            # EPS
            'eps_trailing':      info.get('trailingEps'),
            'eps_forward':       info.get('forwardEps'),
            # margins (ratios 0–1)
            'gross_margin':      info.get('grossMargins'),
            'op_margin':         info.get('operatingMargins'),
            'net_margin':        info.get('profitMargins'),
            # returns & growth
            'roe':               info.get('returnOnEquity'),
            'roa':               info.get('returnOnAssets'),
            'revenue_growth':    info.get('revenueGrowth'),
            'earnings_growth':   info.get('earningsGrowth'),
            'earnings_qgrowth':  info.get('earningsQuarterlyGrowth'),
            # financial health
            'debt_equity':       info.get('debtToEquity'),
            'current_ratio':     info.get('currentRatio'),
            'quick_ratio':       info.get('quickRatio'),
            'total_cash':        info.get('totalCash'),
            'total_debt':        info.get('totalDebt'),
            # dividend
            'dividend_yield':    info.get('dividendYield'),
            'dividend_rate':     info.get('dividendRate'),
            'payout_ratio':      info.get('payoutRatio'),
            # beta
            'beta':              info.get('beta'),
            # analyst consensus
            'rec_key':           (info.get('recommendationKey') or '').lower() or None,
            'num_analysts':      info.get('numberOfAnalystOpinions'),
            'target_mean':       info.get('targetMeanPrice'),
            'target_low':        info.get('targetLowPrice'),
            'target_high':       info.get('targetHighPrice'),
            # description
            'description':       desc_he,
            # historical data for charts
            'revenue_annual':        rev_annual,
            'net_income_annual':     ni_annual,
            'gross_profit_annual':   gp_annual,
            'op_income_annual':      op_annual,
            'fcf_annual':            fcf_annual,
            'revenue_quarterly':     rev_quarterly,
            'net_income_quarterly':  ni_quarterly,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5001)
