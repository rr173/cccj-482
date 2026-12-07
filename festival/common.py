"""共享基础设施：SQLite 封装、HTTP 服务/客户端、签名、占座模型。

规则核心（占座模型）：
  上车即占座，直到“实际下车”事实出现才释放；
  不能因为计划上该到站就提前释放座位。
"""
import json
import sqlite3
import hmac
import hashlib
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import urlopen, Request
from urllib.error import HTTPError

SECRET = b"arts-festival-shared-secret"  # 演示环境：协调台与各站台约定的共享密钥


class Reject(Exception):
    """业务拒绝：作为 HTTP 400 返回给调用方。"""


def sign(*parts):
    msg = "|".join(str(p) for p in parts).encode()
    return hmac.new(SECRET, msg, hashlib.sha256).hexdigest()[:24]


def group_token(group_id):
    return "glt.%s.%s" % (group_id, sign("token", group_id))


def verify_token(token):
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "glt":
        raise Reject("团签格式无效")
    if parts[2] != sign("token", parts[1]):
        raise Reject("团签伪造：签名校验失败")
    return parts[1]


def handover_credential(gid, seg, frm, to, carry=None):
    """相邻站交接凭据：由上一站签发，到下一站“落地”后才激活旧团签。

    carry：随团携带的上游事实回执（如上车事实），落地站据此独立核算，
    无需联网问中央；carry 一并签名，防途中篡改。
    """
    nonce = new_id("ho")
    carry = carry or []
    digest = hashlib.sha256(
        json.dumps(carry, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return {"g": gid, "seg": seg, "from": frm, "to": to, "nonce": nonce,
            "carry": carry, "sig": sign("ho", gid, seg, frm, to, nonce, digest)}


def verify_handover(cred):
    for k in ("g", "seg", "from", "to", "nonce", "sig"):
        if k not in cred:
            raise Reject("交接凭据缺字段")
    carry = cred.get("carry", [])
    digest = hashlib.sha256(
        json.dumps(carry, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    if cred["sig"] != sign("ho", cred["g"], cred["seg"], cred["from"], cred["to"],
                           cred["nonce"], digest):
        raise Reject("交接凭据伪造：签名校验失败")


def new_id(prefix):
    return "%s-%s" % (prefix, uuid.uuid4().hex[:12])


def j(x):
    return json.dumps(x, ensure_ascii=False)


def jl(s):
    return json.loads(s) if s else None


class DB:
    """每进程一个 SQLite 文件；所有状态落库，进程可随时独立重启。"""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()

    def init(self, schema):
        with self._conn() as c:
            c.executescript(schema)

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def q(self, sql, args=()):
        with self.lock, self._conn() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql, args=()):
        with self.lock, self._conn() as c:
            c.execute(sql, args)

    def run(self, fn):
        with self.lock, self._conn() as c:
            return fn(c)


# ---------------- 占座模型 ----------------

def member_onboard(facts, trips, gid, member, vehicle, seq):
    """member 在 vehicle 的 seq 段上是否占座：已上车且尚无实际下车事实。"""
    boarded = [f for f in facts if f["kind"] == "boarding" and f["group_id"] == gid
               and member in jl(f["members"]) and f["vehicle"] == vehicle
               and trips[f["trip_id"]]["seq"] <= seq]
    if not boarded:
        return False
    last = max(boarded, key=lambda f: trips[f["trip_id"]]["seq"])
    alights = [f for f in facts if f["kind"] == "alighting" and f["group_id"] == gid
               and member in jl(f["members"]) and f["vehicle"] == vehicle
               and trips[f["trip_id"]]["seq"] >= trips[last["trip_id"]]["seq"]]
    if not alights:
        return True
    first = min(alights, key=lambda f: trips[f["trip_id"]]["seq"])
    return trips[first["trip_id"]]["seq"] >= seq


def occupied(facts, trips, trip_id):
    """某班次出发时的实际占座数（只认事实，不认计划）。"""
    t = trips[trip_id]
    people = set()
    for f in facts:
        if f["kind"] == "boarding":
            for m in jl(f["members"]):
                people.add((f["group_id"], m))
    return sum(1 for (g, m) in people
               if member_onboard(facts, trips, g, m, t["vehicle"], t["seq"]))


# ---------------- HTTP ----------------

class _Srv(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve(port, routes):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self._handle()

        def do_POST(self):
            self._handle()

        def _handle(self):
            path = self.path.split("?")[0]
            fn = routes.get((self.command, path))
            if fn is None:
                return self._send(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else {}
                self._send(200, fn(body))
            except Reject as e:
                self._send(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})

        def _send(self, code, obj):
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = _Srv(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def call(port, path, payload=None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = Request("http://127.0.0.1:%d%s" % (port, path), data=data,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    except HTTPError as e:
        try:
            return {"error": json.loads(e.read()).get("error", str(e))}
        except Exception:  # noqa: BLE001
            return {"error": str(e)}
