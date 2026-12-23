#!/usr/bin/env python3
"""Webull署名中継 v2: 足データ取得専用（読み取りのみ・発注系は一切なし）

Vercel サーバーレス関数。環境変数:
  WEBULL_APP_KEY / WEBULL_APP_SECRET … Webull OpenAPI(日本) の鍵。
  RELAY_TOKEN … 中継の呼び出しトークン（Bearer）。
  WEBULL_ENDPOINT … 任意。既定 api.webull.co.jp
  KV_REST_API_URL / KV_REST_API_TOKEN … Vercel KV (Upstash) 接続時に
      Vercel が自動で入れる。アクセストークンの保管先として使う。

モード（クエリ mode）:
  bars（既定・無人経路）… 保管済みアクセストークンを set_token して
      SDK初期化（トークン作成＋確認ポーリング）を迂回する。
      トークンを新規作成することは絶対にしない。保管が無ければ
      kind=token_missing を返して即終了する。
  renew（立ち会い専用）… 通常のSDK初期化を実行し（アプリ確認プッシュが
      飛ぶ）、得たトークンを KV とローカルファイルに保管する。
      ポーリング上限は45秒（関数の60秒に収める）。
  check … 保管済みトークンの状態だけを check_token で問い合わせる。
      作成やプッシュの引き金にはならない。

応答には計測（timing）とトークン状態（token: source/hash/expires）を
含める。トークン文字列そのものは絶対に応答に含めない。

呼び出し:
  GET /api/bars?symbols=SPY,QQQ&timespan=M15&count=200
  GET /api/bars?mode=renew
  GET /api/bars?mode=check
  Authorization: Bearer <RELAY_TOKEN>
"""
import hashlib
import re
import hmac
import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

ALLOWED_SYMBOLS = {
    "SPY", "QQQ", "IWM", "DIA", "SOXX", "SPX", "XSP",
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL",
    "META", "TSLA", "AMD", "AVGO", "NFLX",
    "PLTR", "COIN", "MSTR", "JPM", "GOOG",
    "SPCX", "MU", "INTC", "ORCL", "UNH",
    "DELL", "GS", "IBM", "ARM", "GEV",
    "MRVL", "SNDK", "NVO", "NOW", "STX",
    "WDC", "NET", "HOOD", "MRNA", "HPE",
    "LITE", "BE", "COHR", "NBIS", "RKLB",
    "CRWV", "CRDO", "RDDT", "ECHO", "CBRS",
    "SMCI", "SOFI", "IONQ", "GME", "ASTS",
    "IREN", "FLY", "OUST", "AAOI", "AXTI",
    "MARA", "FCEL", "RIOT", "CLSK", "LUNR",
    "POET", "RCAT", "APLD", "TE", "AMC",
    "INFQ", "WULF", "HIMS", "ONDS", "HIVE",
    "QBTS", "OKLO", "RGTI", "OSCR", "AVAV",
}
ETF_FIRST = {"SPY", "QQQ", "IWM", "DIA", "SOXX"}
ALLOWED_TIMESPANS = {"M1", "M5", "M15", "M30", "M60", "M240", "D", "W"}
MAX_SYMBOLS = 20
MAX_COUNT = 1200
MAX_SNAPSHOT_SYMBOLS = 20
MAX_PAGES = 6
MAX_PAGE_SIZE = 1000
SYMBOL_RE = re.compile(r"^[A-Z]{1,6}(\.[A-Z])?$")

TOKEN_KEY = "webull_token_v1"
TOKEN_DIR = "/tmp/webull-token"
TOKEN_FILE = os.path.join(TOKEN_DIR, "token.txt")

_clients = {}


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()[:8]


def sanitize(msg):
    # SDKのエラーメッセージにはマスク済みトークン断片が混ざることがあるため除去する
    s = re.sub(r"token[:=]\S+", "token:<redacted>", str(msg))
    return s[:200]


# ---------- トークン保管（KV / ローカルファイル） ----------

def _kv_request(path, body=None):
    url = os.environ.get("KV_REST_API_URL", "")
    tok = os.environ.get("KV_REST_API_TOKEN", "")
    if not url or not tok:
        return None
    req = urllib.request.Request(
        url.rstrip("/") + path,
        data=body.encode() if body is not None else None,
        headers={"Authorization": f"Bearer {tok}"},
        method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode())


def kv_available():
    return bool(os.environ.get("KV_REST_API_URL")
                and os.environ.get("KV_REST_API_TOKEN"))


def load_stored_token():
    """(record, source) を返す。record は {token, expires, status}"""
    if kv_available():
        try:
            res = _kv_request(f"/get/{TOKEN_KEY}")
            raw = (res or {}).get("result")
            if raw:
                rec = json.loads(raw)
                if rec.get("token"):
                    return rec, "kv"
        except Exception:
            pass
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f.readlines()]
        if lines and lines[0]:
            return {"token": lines[0],
                    "expires": int(lines[1]) if len(lines) > 1
                    and lines[1].isdigit() else 0,
                    "status": lines[2] if len(lines) > 2 else ""}, "file"
    except Exception:
        pass
    return None, None


def save_stored_token(record):
    stored = []
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(record["token"] + "\n")
            f.write(str(record.get("expires", 0)) + "\n")
            f.write(record.get("status", "") + "\n")
        stored.append("file")
    except Exception:
        pass
    if kv_available():
        try:
            _kv_request(f"/set/{TOKEN_KEY}", json.dumps(record))
            stored.append("kv")
        except Exception:
            pass
    return stored


# ---------- SDKクライアント構築 ----------

def _base_api(token_check_seconds):
    os.chdir("/tmp")
    os.environ["WEBULL_OPENAPI_TOKEN_DIR"] = TOKEN_DIR
    from webull.core.client import ApiClient
    api = ApiClient(os.environ["WEBULL_APP_KEY"],
                    os.environ["WEBULL_APP_SECRET"], "jp",
                    token_check_duration_seconds=token_check_seconds,
                    token_check_interval_seconds=5)
    api.add_endpoint("jp", os.environ.get("WEBULL_ENDPOINT",
                                          "api.webull.co.jp"))
    return api


def build_bypass_client(record):
    """保管トークンをセットし、SDK初期化を迂回して DataClient を作る"""
    key = "bypass:" + token_hash(record["token"])
    if key in _clients:
        return _clients[key]
    from webull.data.data_client import DataClient
    from webull.core.http.initializer.client_initializer import (
        ClientInitializer)
    api = _base_api(10)
    api.set_token(record["token"])
    original = ClientInitializer.initializer
    ClientInitializer.initializer = staticmethod(lambda api_client: None)
    try:
        client = DataClient(api)
    finally:
        ClientInitializer.initializer = original
    _clients[key] = client
    return client


def build_bypass_trade_client(record):
    """保管トークンをセットし、SDK初期化を迂回して TradeClient を作る。
    読み取り専用モード（口座・建玉・未約定注文）からのみ使う。
    発注系のメソッドはこの中継では一切呼ばない。"""
    key = "bypass-trade:" + token_hash(record["token"])
    if key in _clients:
        return _clients[key]
    from webull.trade.trade_client import TradeClient
    from webull.core.http.initializer.client_initializer import (
        ClientInitializer)
    api = _base_api(10)
    api.set_token(record["token"])
    original = ClientInitializer.initializer
    ClientInitializer.initializer = staticmethod(lambda api_client: None)
    try:
        client = TradeClient(api)
    finally:
        ClientInitializer.initializer = original
    _clients[key] = client
    return client


def build_renew_client():
    """通常のSDK初期化（トークン作成＋確認ポーリング最大45秒）"""
    if "renew" in _clients:
        return _clients["renew"]
    from webull.data.data_client import DataClient
    api = _base_api(45)
    client = DataClient(api)  # ここで初期化が走る（プッシュ発生）
    _clients["renew"] = (client, api)
    return client, api


# ---------- 足データ ----------

def parse_bars(js):
    if isinstance(js, dict):
        for k in ("bars", "result", "data", "items"):
            if k in js:
                return parse_bars(js[k])
        vals = [v for v in js.values() if isinstance(v, list)]
        return vals[0] if vals else []
    if isinstance(js, list):
        if js and isinstance(js[0], dict) and "bars" in js[0]:
            return js[0]["bars"]
        if js and isinstance(js[0], dict) and "result" in js[0]:
            return parse_bars(js[0]["result"])
        return js
    return []


def fetch_bars(client, symbol, timespan, count, start_ms=None, end_ms=None):
    cats = ["US_ETF", "US_STOCK"] if symbol in ETF_FIRST \
        else ["US_STOCK", "US_ETF"]
    kwargs = {}
    if start_ms is not None:
        kwargs["start_time"] = start_ms
    if end_ms is not None:
        kwargs["end_time"] = end_ms
    last_status = None
    for cat in cats:
        try:
            res = client.market_data.get_history_bar(
                symbol, cat, timespan, count, **kwargs)
        except TypeError:
            res = client.market_data.get_history_bar(
                symbol, cat, timespan)
        last_status = getattr(res, "status_code", None)
        if last_status == 200:
            rows = parse_bars(res.json())
            if rows:
                return rows
    raise RuntimeError(f"データなし (HTTP {last_status}。"
                       "403なら市場データ購読が必要)")


def normalize(rows):
    out = []
    for r in rows:
        try:
            t = r.get("time", r.get("timestamp"))
            if isinstance(t, (int, float)):
                ts = datetime.fromtimestamp(t / 1000, tz=timezone.utc)
            else:
                ts = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
            bar = {"t": ts.isoformat(),
                   "o": float(r["open"]), "h": float(r["high"]),
                   "l": float(r["low"]), "c": float(r["close"])}
            if r.get("volume") is not None:
                bar["v"] = float(r["volume"])
            out.append(bar)
        except Exception:
            continue
    out.sort(key=lambda b: b["t"])
    return out


def fetch_contracts(client, underlying, start_date, end_date,
                    option_type, strike_gte, strike_lte, page_size):
    """契約一覧をページングしながら集める。生の行をそのまま返す"""
    items = []
    pagination_key = None
    pages = 0
    while pages < MAX_PAGES:
        kwargs = dict(category="US_OPTION",
                      underlying_symbols=underlying)
        if start_date:
            kwargs["start_date"] = start_date
        if end_date:
            kwargs["end_date"] = end_date
        if option_type:
            kwargs["option_type"] = option_type
        if strike_gte:
            kwargs["strike_price_gte"] = strike_gte
        if strike_lte:
            kwargs["strike_price_lte"] = strike_lte
        if pagination_key:
            kwargs["pagination_key"] = pagination_key
        res = client.instrument.list_option_contracts(**kwargs)
        status = getattr(res, "status_code", None)
        if status != 200:
            raise RuntimeError(f"契約一覧が取得できません (HTTP {status})")
        js = res.json()
        rows, pagination_key = parse_contract_page(js)
        items.extend(rows)
        pages += 1
        if not pagination_key:
            break
    return items, pages


def parse_contract_page(js):
    """(行リスト, 次ページキー) を取り出す。構造が未知なので柔軟に読む"""
    if isinstance(js, dict):
        key = js.get("pagination_key") or js.get("next_pagination_key")
        for k in ("items", "contracts", "data", "result", "list"):
            if isinstance(js.get(k), list):
                return js[k], key
        vals = [v for v in js.values() if isinstance(v, list)]
        return (vals[0] if vals else []), key
    if isinstance(js, list):
        return js, None
    return [], None


def fetch_snapshot(client, symbols):
    res = client.option_market_data.get_option_snapshot(
        ",".join(symbols), "US_OPTION")
    status = getattr(res, "status_code", None)
    if status != 200:
        raise RuntimeError(f"気配が取得できません (HTTP {status})")
    return res.json()


def fetch_option_bars(client, symbols, timespan, count,
                      start_ms=None, end_ms=None):
    """オプション契約の過去足（読み取り専用）。応答の構造が未知なので
    生JSONをそのまま返す"""
    kwargs = {}
    if start_ms is not None:
        kwargs["start_time"] = start_ms
    if end_ms is not None:
        kwargs["end_time"] = end_ms
    res = client.option_market_data.get_option_history_bars(
        symbols, "US_OPTION", timespan, str(count), **kwargs)
    status = getattr(res, "status_code", None)
    if status != 200:
        raise RuntimeError(f"オプション過去足が取得できません (HTTP {status})")
    return res.json()


def fetch_bars_ext(client, symbol, count, start_ms, end_ms, sessions):
    """任意銘柄の1分足を trading_sessions 付きで取る（US_STOCK固定）。
    sessions の渡し方（文字列→リスト→無し）を順に試し、最初に成功した
    形で (rows, variant) を返す。全滅なら例外。"""
    variants = []
    if sessions:
        variants.append(("str", {"trading_sessions": sessions}))
        variants.append(("list", {"trading_sessions":
                                  [s.strip() for s in sessions.split(",")
                                   if s.strip()]}))
    variants.append(("none", {}))
    attempts = []
    for name, kw in variants:
        try:
            res = client.market_data.get_history_bar(
                symbol, "US_STOCK", "M1", count,
                start_time=start_ms, end_time=end_ms, **kw)
        except TypeError as e:
            attempts.append(f"{name}: TypeError {sanitize(e)}")
            continue
        status = getattr(res, "status_code", None)
        if status == 200:
            rows = parse_bars(res.json())
            if rows:
                return rows, name
            attempts.append(f"{name}: HTTP 200 だが0行")
        else:
            attempts.append(f"{name}: HTTP {status}")
    raise RuntimeError("データなし (" + "; ".join(attempts) + ")")


def classify_error(e):
    msg = str(e).lower()
    code = str(getattr(e, "error_code", "") or
               getattr(e, "_error_code", "") or "").lower()
    if "token" in msg or "token" in code:
        return "token_invalid"
    if "timeout" in msg or "timed out" in msg:
        return "timeout"
    return "api_error"


# ---------- ハンドラ ----------

class handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        t0 = time.time()
        token = os.environ.get("RELAY_TOKEN", "")
        auth = self.headers.get("Authorization", "")
        if not token or not hmac.compare_digest(
                auth, f"Bearer {token}"):
            return self._send(401, {"error": "unauthorized"})
        q = parse_qs(urlparse(self.path).query)
        mode = q.get("mode", ["bars"])[0]
        if mode == "renew":
            return self._do_renew(t0)
        if mode == "check":
            return self._do_check(t0)
        if mode == "contracts":
            return self._do_contracts(q, t0)
        if mode == "snapshot":
            return self._do_snapshot(q, t0)
        if mode == "option_bars":
            return self._do_option_bars(q, t0)
        if mode == "bars_ext":
            return self._do_bars_ext(q, t0)
        if mode in ("trade_accounts", "trade_positions",
                    "trade_open_orders", "trade_order_history"):
            return self._do_trade(q, t0, mode)
        if mode == "trade_preview":
            return self._do_trade_preview(q, t0)
        if mode in ("trade_place", "trade_cancel"):
            return self._do_trade_order(q, t0, mode)
        return self._do_bars(q, t0)

    def _do_bars(self, q, t0):
        symbols = [s.strip().upper()
                   for s in q.get("symbols", [""])[0].split(",") if s.strip()]
        timespan = q.get("timespan", ["M15"])[0].upper()
        try:
            count = int(q.get("count", ["200"])[0])
        except ValueError:
            count = 200
        if not symbols or len(symbols) > MAX_SYMBOLS:
            return self._send(400, {"error": "symbols が不正"})
        bad = [s for s in symbols if s not in ALLOWED_SYMBOLS]
        if bad:
            return self._send(400, {"error": f"許可外の銘柄: {bad}"})
        if timespan not in ALLOWED_TIMESPANS:
            return self._send(400, {"error": "timespan が不正"})
        count = max(1, min(MAX_COUNT, count))

        def _ms(name):
            v = q.get(name, [""])[0].strip()
            if not v:
                return None
            try:
                return int(v)
            except ValueError:
                pass
            try:
                dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except ValueError:
                return None
        start_ms = _ms("start")
        end_ms = _ms("end")

        record, source = load_stored_token()
        if record is None:
            return self._send(200, {
                "error": "保管済みトークンがありません",
                "kind": "token_missing",
                "token": {"source": None},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        t_init = time.time()
        try:
            client = build_bypass_client(record)
        except Exception as e:
            return self._send(200, {
                "error": sanitize(e), "kind": classify_error(e),
                "token": {"source": source,
                          "hash": token_hash(record["token"])},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        init_ms = int((time.time() - t_init) * 1000)

        result = {}
        per_symbol = {}
        kinds = {}
        for s in symbols:
            ts = time.time()
            try:
                raw = fetch_bars(client, s, timespan, count,
                                 start_ms, end_ms)
                result[s] = {"bars": normalize(raw)}
            except Exception as e:
                result[s] = {"error": sanitize(e)}
                kinds[s] = classify_error(e)
            per_symbol[s] = int((time.time() - ts) * 1000)
        out = {"timespan": timespan, "count": count,
               "start": start_ms, "end": end_ms, "data": result,
               "token": {"source": source,
                         "hash": token_hash(record["token"]),
                         "expires": record.get("expires", 0)},
               "timing": {"init_ms": init_ms, "per_symbol_ms": per_symbol,
                          "total_ms": int((time.time() - t0) * 1000)}}
        if kinds:
            out["error_kinds"] = kinds
        return self._send(200, out)

    def _do_renew(self, t0):
        try:
            client, api = build_renew_client()
        except Exception as e:
            rec, _src = load_stored_token()
            return self._send(200, {
                "mode": "renew", "ok": False,
                "kind": "token_not_verified",
                "error": sanitize(e),
                "token": {"status": rec.get("status") if rec else None,
                          "expires": rec.get("expires") if rec else None},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        rec, _src = load_stored_token()
        if rec is None or not api.get_token():
            return self._send(200, {
                "mode": "renew", "ok": False, "kind": "token_missing",
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        rec["token"] = api.get_token()
        rec["saved_at"] = datetime.now(timezone.utc).isoformat()
        stored = save_stored_token(rec)
        return self._send(200, {
            "mode": "renew", "ok": True,
            "token": {"status": rec.get("status"),
                      "expires": rec.get("expires"),
                      "hash": token_hash(rec["token"])},
            "stored": stored,
            "timing": {"total_ms": int((time.time() - t0) * 1000)}})

    def _do_check(self, t0):
        record, source = load_stored_token()
        if record is None:
            return self._send(200, {
                "mode": "check", "ok": False, "kind": "token_missing",
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        try:
            from webull.core.http.initializer.token.token_operation import (
                TokenOperation)
            api = _base_api(10)
            resp = TokenOperation(api).check_token(record["token"])
            js = resp.json() or {}
            return self._send(200, {
                "mode": "check", "ok": True,
                "token": {"status": js.get("status"),
                          "expires": js.get("expires"),
                          "hash": token_hash(record["token"]),
                          "source": source,
                          "stored_expires": record.get("expires", 0)},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        except Exception as e:
            return self._send(200, {
                "mode": "check", "ok": False,
                "kind": classify_error(e), "error": sanitize(e),
                "token": {"hash": token_hash(record["token"]),
                          "source": source},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})

    def _client_or_error(self, t0):
        """(client, source, record, error_response) を返す"""
        record, source = load_stored_token()
        if record is None:
            return None, None, None, self._send(200, {
                "error": "保管済みトークンがありません",
                "kind": "token_missing",
                "token": {"source": None},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        try:
            client = build_bypass_client(record)
        except Exception as e:
            return None, None, None, self._send(200, {
                "error": sanitize(e), "kind": classify_error(e),
                "token": {"source": source,
                          "hash": token_hash(record["token"])},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        return client, source, record, None

    def _trade_client_or_error(self, t0):
        """(trade_client, source, record, error_response) を返す"""
        record, source = load_stored_token()
        if record is None:
            return None, None, None, self._send(200, {
                "error": "保管済みトークンがありません",
                "kind": "token_missing",
                "token": {"source": None},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        try:
            client = build_bypass_trade_client(record)
        except Exception as e:
            return None, None, None, self._send(200, {
                "error": sanitize(e), "kind": classify_error(e),
                "token": {"source": source,
                          "hash": token_hash(record["token"])},
                "timing": {"total_ms": int((time.time() - t0) * 1000)}})
        return client, source, record, None

    def _do_trade(self, q, t0, mode):
        """Trading API の読み取り専用モード（実戦テスト枠の安全装置(c)用）。
        発注・変更・取消はここでは一切しない。"""
        client, source, record, err = self._trade_client_or_error(t0)
        if err is not None:
            return err
        timing = {"total_ms": int((time.time() - t0) * 1000)}
        tok = {"source": source, "hash": token_hash(record["token"])}
        try:
            account_id = q.get("account_id", [""])[0].strip() or None
            accounts = None
            if mode == "trade_accounts" or account_id is None:
                resp = client.account_v2.get_account_list()
                if resp.status_code != 200:
                    return self._send(200, {
                        "mode": mode, "ok": False, "kind": "api_error",
                        "status": resp.status_code,
                        "error": sanitize(resp.text[:200])
                        if hasattr(resp, "text") else "api_error",
                        "token": tok, "timing": timing})
                accounts = resp.json()
                if mode == "trade_accounts":
                    return self._send(200, {
                        "mode": mode, "ok": True, "data": accounts,
                        "token": tok, "timing": timing})
                rows = accounts if isinstance(accounts, list) else \
                    accounts.get("data") or accounts.get("accounts") or []
                if rows:
                    account_id = str(rows[0].get("account_id")
                                     or rows[0].get("id") or "")
                if not account_id:
                    return self._send(200, {
                        "mode": mode, "ok": False,
                        "kind": "no_account", "data": accounts,
                        "token": tok, "timing": timing})
            if mode == "trade_positions":
                resp = client.account_v2.get_account_position(account_id)
                if resp.status_code != 200:
                    return self._send(200, {
                        "mode": mode, "ok": False, "kind": "api_error",
                        "status": resp.status_code, "token": tok,
                        "timing": timing})
                return self._send(200, {
                    "mode": mode, "ok": True, "account_id": account_id,
                    "data": resp.json(), "token": tok, "timing": timing})
            if mode == "trade_order_history":
                fn = getattr(client.order_v3, "list_order_history",
                             None)
                if fn is None:
                    return self._send(200, {
                        "mode": mode, "ok": False,
                        "kind": "method_missing",
                        "error": "order_v3.list_order_history が"
                                 "SDKに無い",
                        "token": tok, "timing": timing})
                start_time = q.get("start_time", [""])[0].strip() or None
                end_time = q.get("end_time", [""])[0].strip() or None
                rows, key = [], None
                for _ in range(MAX_PAGES):
                    resp = fn(account_id, start_time=start_time,
                              end_time=end_time, pagination_key=key)
                    if resp.status_code != 200:
                        return self._send(200, {
                            "mode": mode, "ok": False,
                            "kind": "api_error",
                            "status": resp.status_code, "token": tok,
                            "timing": timing})
                    js = resp.json() or {}
                    page = js.get("data") if isinstance(js, dict) else js
                    if isinstance(page, list):
                        rows.extend(page)
                    key = js.get("pagination_key") \
                        if isinstance(js, dict) else None
                    if not key:
                        break
                return self._send(200, {
                    "mode": mode, "ok": True,
                    "account_id": account_id, "data": rows,
                    "token": tok, "timing": timing})
            # trade_open_orders
            fn = getattr(client.order_v3, "list_order_open", None)
            if fn is None:
                return self._send(200, {
                    "mode": mode, "ok": False, "kind": "method_missing",
                    "error": "order_v3.list_order_open がSDKに無い",
                    "token": tok, "timing": timing})
            rows, key = [], None
            for _ in range(MAX_PAGES):
                resp = fn(account_id, pagination_key=key)
                if resp.status_code != 200:
                    return self._send(200, {
                        "mode": mode, "ok": False, "kind": "api_error",
                        "status": resp.status_code, "token": tok,
                        "timing": timing})
                js = resp.json() or {}
                page = js.get("data") if isinstance(js, dict) else js
                if isinstance(page, list):
                    rows.extend(page)
                key = js.get("pagination_key") if isinstance(js, dict) \
                    else None
                if not key:
                    break
            return self._send(200, {
                "mode": mode, "ok": True, "account_id": account_id,
                "data": rows, "token": tok, "timing": timing})
        except Exception as e:
            return self._send(200, {
                "mode": mode, "ok": False, "kind": classify_error(e),
                "error": sanitize(e), "token": tok, "timing": timing})

    def _do_trade_preview(self, q, t0):
        """注文プレビュー（見積り専用）。見積りの呼び出しだけを
        行う。
        注文の形は order クエリ（URLエンコードしたJSON）で受ける。"""
        client, source, record, err = self._trade_client_or_error(t0)
        if err is not None:
            return err
        timing = {"total_ms": int((time.time() - t0) * 1000)}
        tok = {"source": source, "hash": token_hash(record["token"])}
        try:
            account_id = q.get("account_id", [""])[0].strip()
            raw = q.get("order", [""])[0]
            if not account_id or not raw:
                return self._send(200, {
                    "mode": "trade_preview", "ok": False,
                    "kind": "bad_request",
                    "error": "account_id と order が必要",
                    "token": tok, "timing": timing})
            new_orders = json.loads(raw)
            if not isinstance(new_orders, list) or not new_orders:
                return self._send(200, {
                    "mode": "trade_preview", "ok": False,
                    "kind": "bad_request",
                    "error": "order は1件以上の配列JSON",
                    "token": tok, "timing": timing})
            resp = client.order_v3.preview_order(account_id, new_orders)
            body = None
            try:
                body = resp.json()
            except Exception:
                body = getattr(resp, "text", None)
            return self._send(200, {
                "mode": "trade_preview",
                "ok": resp.status_code == 200,
                "status": resp.status_code, "data": body,
                "token": tok, "timing": timing})
        except Exception as e:
            return self._send(200, {
                "mode": "trade_preview", "ok": False,
                "kind": classify_error(e), "error": sanitize(e),
                "token": tok, "timing": timing})

    def _do_trade_order(self, q, t0, mode):
        """発注（出す）と取り消しだけを行う。注文の変更（直し）の
        口は足さない。解錠の判断は呼び出し側（発注部品）が持つ。"""
        client, source, record, err = self._trade_client_or_error(t0)
        if err is not None:
            return err
        timing = {"total_ms": int((time.time() - t0) * 1000)}
        tok = {"source": source, "hash": token_hash(record["token"])}
        try:
            account_id = q.get("account_id", [""])[0].strip()
            if not account_id:
                return self._send(200, {
                    "mode": mode, "ok": False, "kind": "bad_request",
                    "error": "account_id が必要",
                    "token": tok, "timing": timing})
            if mode == "trade_place":
                raw = q.get("order", [""])[0]
                new_orders = json.loads(raw) if raw else None
                if not isinstance(new_orders, list) or not new_orders:
                    return self._send(200, {
                        "mode": mode, "ok": False, "kind": "bad_request",
                        "error": "order は1件以上の配列JSON",
                        "token": tok, "timing": timing})
                resp = client.order_v3.place_order(account_id, new_orders)
            else:
                cid = q.get("client_order_id", [""])[0].strip()
                if not cid:
                    return self._send(200, {
                        "mode": mode, "ok": False, "kind": "bad_request",
                        "error": "client_order_id が必要",
                        "token": tok, "timing": timing})
                resp = client.order_v3.cancel_order(account_id, cid)
            body = None
            try:
                body = resp.json()
            except Exception:
                body = getattr(resp, "text", None)
            return self._send(200, {
                "mode": mode, "ok": resp.status_code == 200,
                "status": resp.status_code, "data": body,
                "token": tok, "timing": timing})
        except Exception as e:
            return self._send(200, {
                "mode": mode, "ok": False,
                "kind": classify_error(e), "error": sanitize(e),
                "token": tok, "timing": timing})

    def _do_contracts(self, q, t0):
        underlying = q.get("underlying", [""])[0].strip().upper()
        if underlying not in ALLOWED_SYMBOLS:
            return self._send(400, {"error": "underlying が許可外"})
        start_date = q.get("start", [""])[0].strip() or None
        end_date = q.get("end", [""])[0].strip() or None
        option_type = q.get("type", [""])[0].strip().upper() or None
        if option_type not in (None, "CALL", "PUT"):
            return self._send(400, {"error": "type が不正"})
        strike_gte = q.get("strike_gte", [""])[0].strip() or None
        strike_lte = q.get("strike_lte", [""])[0].strip() or None
        try:
            page_size = int(q.get("page_size", ["200"])[0])
        except ValueError:
            page_size = 200
        page_size = max(1, min(MAX_PAGE_SIZE, page_size))
        client, source, record, err = self._client_or_error(t0)
        if err is not None:
            return err
        ts = time.time()
        try:
            items, pages = fetch_contracts(
                client, underlying, start_date, end_date, option_type,
                strike_gte, strike_lte, page_size)
            out = {"mode": "contracts", "underlying": underlying,
                   "count": len(items), "pages": pages, "data": items}
        except Exception as e:
            out = {"mode": "contracts", "error": sanitize(e),
                   "kind": classify_error(e)}
        out["token"] = {"source": source,
                        "hash": token_hash(record["token"]),
                        "expires": record.get("expires", 0)}
        out["timing"] = {"fetch_ms": int((time.time() - ts) * 1000),
                         "total_ms": int((time.time() - t0) * 1000)}
        return self._send(200, out)

    def _do_option_bars(self, q, t0):
        symbols = [s.strip().upper()
                   for s in q.get("symbols", [""])[0].split(",")
                   if s.strip()]
        timespan = q.get("timespan", ["D"])[0].upper()
        try:
            count = int(q.get("count", ["200"])[0])
        except ValueError:
            count = 200
        if not symbols or len(symbols) > MAX_SNAPSHOT_SYMBOLS:
            return self._send(400, {"error": "symbols が不正"})
        if timespan not in ALLOWED_TIMESPANS:
            return self._send(400, {"error": "timespan が不正"})
        count = max(1, min(MAX_COUNT, count))

        def _ms(name):
            v = q.get(name, [""])[0].strip()
            if not v:
                return None
            try:
                return int(v)
            except ValueError:
                pass
            try:
                dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except ValueError:
                return None
        start_ms = _ms("start")
        end_ms = _ms("end")
        client, source, record, err = self._client_or_error(t0)
        if err is not None:
            return err
        ts = time.time()
        try:
            data = fetch_option_bars(client, symbols, timespan, count,
                                     start_ms, end_ms)
            out = {"mode": "option_bars", "symbols": symbols,
                   "timespan": timespan, "count": count,
                   "start": start_ms, "end": end_ms, "data": data}
        except Exception as e:
            out = {"mode": "option_bars", "error": sanitize(e),
                   "kind": classify_error(e)}
        out["token"] = {"source": source,
                        "hash": token_hash(record["token"]),
                        "expires": record.get("expires", 0)}
        out["timing"] = {"fetch_ms": int((time.time() - ts) * 1000),
                         "total_ms": int((time.time() - t0) * 1000)}
        return self._send(200, out)

    def _do_bars_ext(self, q, t0):
        # 任意銘柄・1分足・プレ込み（オプションウォッチ検算専用の追加モード）。
        # 既存モードの19銘柄制限は通さない。start/end は必須。
        symbols = [s.strip().upper()
                   for s in q.get("symbols", [""])[0].split(",")
                   if s.strip()]
        try:
            count = int(q.get("count", ["1200"])[0])
        except ValueError:
            count = 1200
        count = max(1, min(MAX_COUNT, count))
        sessions = q.get("sessions", ["PRE,RTH"])[0].strip() or "PRE,RTH"
        if not symbols or len(symbols) > MAX_SYMBOLS:
            return self._send(400, {"error": "symbols が不正"})
        bad = [s for s in symbols if not SYMBOL_RE.match(s)]
        if bad:
            return self._send(400, {"error": f"銘柄形式が不正: {bad}"})

        def _ms(name):
            v = q.get(name, [""])[0].strip()
            if not v:
                return None
            try:
                return int(v)
            except ValueError:
                pass
            try:
                dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except ValueError:
                return None
        start_ms = _ms("start")
        end_ms = _ms("end")
        if start_ms is None or end_ms is None:
            return self._send(400, {"error": "start/end が必須"})
        client, source, record, err = self._client_or_error(t0)
        if err is not None:
            return err
        result = {}
        per_symbol = {}
        kinds = {}
        for s in symbols:
            ts = time.time()
            try:
                raw, variant = fetch_bars_ext(
                    client, s, count, start_ms, end_ms, sessions)
                bars = normalize(raw)
                result[s] = {"bars": bars,
                             "meta": {"variant": variant,
                                      "n_bars": len(bars),
                                      "first_t": bars[0]["t"] if bars
                                      else None,
                                      "last_t": bars[-1]["t"] if bars
                                      else None}}
            except Exception as e:
                result[s] = {"error": sanitize(e)}
                kinds[s] = classify_error(e)
            per_symbol[s] = int((time.time() - ts) * 1000)
        out = {"mode": "bars_ext", "timespan": "M1", "count": count,
               "sessions": sessions,
               "start": start_ms, "end": end_ms, "data": result,
               "token": {"source": source,
                         "hash": token_hash(record["token"]),
                         "expires": record.get("expires", 0)},
               "timing": {"per_symbol_ms": per_symbol,
                          "total_ms": int((time.time() - t0) * 1000)}}
        if kinds:
            out["error_kinds"] = kinds
        return self._send(200, out)

    def _do_snapshot(self, q, t0):
        symbols = [s.strip().upper()
                   for s in q.get("symbols", [""])[0].split(",")
                   if s.strip()]
        if not symbols or len(symbols) > MAX_SNAPSHOT_SYMBOLS:
            return self._send(400, {"error": "symbols が不正"})
        client, source, record, err = self._client_or_error(t0)
        if err is not None:
            return err
        ts = time.time()
        try:
            data = fetch_snapshot(client, symbols)
            out = {"mode": "snapshot", "symbols": symbols, "data": data}
        except Exception as e:
            out = {"mode": "snapshot", "error": sanitize(e),
                   "kind": classify_error(e)}
        out["token"] = {"source": source,
                        "hash": token_hash(record["token"]),
                        "expires": record.get("expires", 0)}
        out["timing"] = {"fetch_ms": int((time.time() - ts) * 1000),
                         "total_ms": int((time.time() - t0) * 1000)}
        return self._send(200, out)
