#!/usr/bin/env python3
"""Webull署名中継 拡張エンドポイント: 任意の米国株の1分足を
プレマーケット込みで取得する（読み取りのみ・発注系は一切なし）。

既存の api/bars.py（登録19銘柄・セッション指定なし）には一切変更を
加えず、別ファイルとして追加した取り口。オプションウォッチ検算専用。

呼び出し:
  GET /api/bars_ext?symbols=AXTI,MRNA&start=<ms>&end=<ms>
  GET /api/bars_ext?symbols=NBIS&start=<ms>&end=<ms>&sessions=PRE,RTH
  Authorization: Bearer <RELAY_TOKEN>

環境変数は api/bars.py と同じ（WEBULL_APP_KEY / WEBULL_APP_SECRET /
RELAY_TOKEN / WEBULL_ENDPOINT / KV_REST_API_URL / KV_REST_API_TOKEN）。
保管済みアクセストークンを set_token して使うだけで、新規作成は
絶対にしない。トークン文字列そのものは応答に含めない。
"""
import hashlib
import hmac
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

MAX_SYMBOLS = 20
MAX_COUNT = 1200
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


def fetch_bars_ext(client, symbol, count, start_ms, end_ms, sessions):
    """trading_sessions の渡し方（文字列→リスト→無し）を順に試し、
    最初に成功した形で (rows, variant) を返す。全滅なら例外。"""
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
    code = str(getattr(e, "error_code", "")
               or getattr(e, "_error_code", "") or "").lower()
    if "token" in msg or "token" in code:
        return "token_invalid"
    if "timeout" in msg or "timed out" in msg:
        return "timeout"
    return "api_error"


def _ms_value(v):
    v = (v or "").strip()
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
        symbols = [s.strip().upper()
                   for s in q.get("symbols", [""])[0].split(",") if s.strip()]
        try:
            count = int(q.get("count", ["1200"])[0])
        except ValueError:
            count = 1200
        count = max(1, min(MAX_COUNT, count))
        sessions = q.get("sessions", ["PRE,RTH"])[0].strip() or "PRE,RTH"
        start_ms = _ms_value(q.get("start", [""])[0])
        end_ms = _ms_value(q.get("end", [""])[0])
        if not symbols or len(symbols) > MAX_SYMBOLS:
            return self._send(400, {"error": "symbols が不正"})
        bad = [s for s in symbols if not SYMBOL_RE.match(s)]
        if bad:
            return self._send(400, {"error": f"銘柄形式が不正: {bad}"})
        if start_ms is None or end_ms is None:
            return self._send(400, {"error": "start/end が必須"})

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
               "timing": {"init_ms": init_ms, "per_symbol_ms": per_symbol,
                          "total_ms": int((time.time() - t0) * 1000)}}
        if kinds:
            out["error_kinds"] = kinds
        return self._send(200, out)
