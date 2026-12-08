"""票款结算（协调台子模块）：承运方绑定、固定票价、每人每日封顶、
累计结算单（只追加快照）、票务冲销（按剩余有效乘车重算封顶）、
承运方付款单与人工实付回执。

口径要点（与需求逐条对应）：
  * 财务给“已有班次”绑定承运方与固定票价（非负整数分，登记后固定，不可改）；
    为本届艺术节设置每人每日票款上限（同样登记后固定）。
  * 只有“已接受的上车事实”中、其登记班次同时存在实际发车事实且已绑定票价时才计费；
    一条上车事实按其登记班次计一趟，同车多站只计一次；事实内每名团员各计一趟。
  * 乘客身份 = 团 ID + 团名单成员名；按上车本地日期（事实 ts 的日期部分）分别封顶。
  * 同一人同一天的有效乘车按 (上车时间 ts, 上车事实 ID 字典序) 依次使用封顶额度，
    每趟实计 = min(票价, 剩余额度)，实计票款归该趟绑定承运方。
  * 冲销只针对某条上车事实中的一名乘客，原事实与其他乘客票款保留；
    冲销后按剩余有效乘车重新分配封顶（可能把额度让给同人的后续乘车，
    从而改变两家承运方的累计应收——即使该乘客当日总票款不变）。
  * 结算单每期从当前全部已生效事实重算“各承运方截至本期累计应得”，
    与该承运方此前已出账合计（往期结算单 period_amount 之和）相抵，
    单列本期增加/扣减；结算单落库为不可变快照，原单可查询、不回写。
  * 付款单：开单金额为正且 ≤ 余额 − 全部待确认付款单金额；并发开单在单库
    串行事务内校验+占用，不能重复动用同一笔余额。
  * 付款单开出后可登记一次最终实付结果（0 ≤ 实付 ≤ 开单金额）；
    之后即使结算扣减使余额不足也照常登记。
  * 出账/冲销/开单/付款结果均以请求标识 req_id 幂等：同标识同内容原样重送
    只生效一次并返回原结果（重启后仍由 SQLite 去重）；同标识不同内容拒绝。

所有金额单位为人民币分（非负整数）；余额允许为负（已付超过累计已出账），
负余额留待后续结算票款抵扣。
"""
import hashlib
import json
from datetime import datetime

from common import Reject, j, jl, new_id


def wall_now():
    return datetime.now().isoformat(timespec="seconds")


def hash_body(b):
    """请求体规范哈希：键排序、无空白，用于“同一标识不同内容”判定。"""
    return hashlib.sha256(json.dumps(
        b, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8")).hexdigest()


def nonneg_int(b, key, label, positive=False):
    if key not in b:
        raise Reject("缺少字段：%s" % label)
    try:
        v = int(b[key])
    except (TypeError, ValueError):
        raise Reject("%s 必须是整数分" % label)
    if isinstance(b[key], bool):
        raise Reject("%s 必须是整数分" % label)
    if v < 0 or (positive and v <= 0):
        raise Reject("%s 必须是%s整数" % (label, "正" if positive else "非负"))
    return v


SETTLEMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS st_carriers(
  id TEXT PRIMARY KEY, name TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS st_bindings(
  trip_id TEXT PRIMARY KEY, carrier_id TEXT, price INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS st_cap(
  id INTEGER PRIMARY KEY CHECK(id=1), cap INTEGER NOT NULL, created_at TEXT);
CREATE TABLE IF NOT EXISTS st_reversals(
  id TEXT PRIMARY KEY, req_id TEXT UNIQUE,
  fact_id TEXT NOT NULL, group_id TEXT, member TEXT NOT NULL,
  reason TEXT NOT NULL, ts TEXT, created_at TEXT,
  UNIQUE(fact_id, member));
CREATE TABLE IF NOT EXISTS st_statements(
  id TEXT PRIMARY KEY, req_id TEXT UNIQUE, seq INTEGER UNIQUE,
  now TEXT, note TEXT, reversal_ids TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS st_stmt_carriers(
  statement_id TEXT, carrier_id TEXT,
  cumulative INTEGER NOT NULL, previous_cumulative INTEGER NOT NULL,
  period_amount INTEGER NOT NULL,
  PRIMARY KEY(statement_id, carrier_id));
CREATE TABLE IF NOT EXISTS st_stmt_lines(
  id TEXT PRIMARY KEY, statement_id TEXT, carrier_id TEXT,
  group_id TEXT, member TEXT, fact_id TEXT, ride_date TEXT, boarded_at TEXT,
  trip_id TEXT, day_order INTEGER, price INTEGER, charged INTEGER,
  capped INTEGER);
CREATE TABLE IF NOT EXISTS st_payments(
  id TEXT PRIMARY KEY, req_id TEXT UNIQUE, carrier_id TEXT NOT NULL,
  amount INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT, now TEXT, note TEXT,
  result_amount INTEGER, result_req_id TEXT, result_at TEXT, result_note TEXT);
CREATE TABLE IF NOT EXISTS st_idem(
  req_id TEXT PRIMARY KEY, op TEXT NOT NULL, req_hash TEXT NOT NULL,
  resp TEXT, created_at TEXT);
"""


class SettlementService:
    def __init__(self, db):
        self.db = db
        self.db.init(SETTLEMENT_SCHEMA)

    # ============================================================
    # 基础登记：承运方 / 班次绑定票价 / 每人每日封顶（登记后固定）
    # ============================================================
    def register_carriers(self, b):
        out = []
        for c in b.get("carriers") or []:
            cid = c.get("id")
            if not cid:
                raise Reject("承运方缺少 id")
            name = c.get("name") or cid
            self.db.x("INSERT INTO st_carriers(id,name,created_at) VALUES(?,?,?) "
                      "ON CONFLICT(id) DO UPDATE SET name=excluded.name",
                      (cid, name, wall_now()))
            out.append(cid)
        if not out:
            raise Reject("至少登记一个承运方")
        return {"ok": True, "carriers": out}

    def bind_trips(self, b):
        """给已有班次绑定承运方与固定票价。同一班次重复绑定：内容一致判重，
        内容不同一律拒绝（登记后固定）。"""
        now = wall_now()
        bound, duplicates = [], []
        for item in b.get("bindings") or []:
            tid = item.get("trip_id")
            cid = item.get("carrier_id")
            if not tid or not cid:
                raise Reject("绑定缺少 trip_id/carrier_id")
            price = nonneg_int(item, "price", "班次 %s 票价" % tid)
            if not self.db.one("SELECT id FROM trips WHERE id=?", (tid,)):
                raise Reject("班次 %s 不存在：只能给协调台已登记的班次绑定票价" % tid)
            if not self.db.one("SELECT id FROM st_carriers WHERE id=?", (cid,)):
                raise Reject("承运方 %s 未登记，请先 /api/settlement/carriers" % cid)
            old = self.db.one("SELECT * FROM st_bindings WHERE trip_id=?", (tid,))
            if old:
                if old["carrier_id"] == cid and old["price"] == price:
                    duplicates.append(tid)
                    continue
                raise Reject(
                    "班次 %s 的承运方/票价登记后固定：已绑定 %s %d 分，"
                    "不能改绑为 %s %d 分"
                    % (tid, old["carrier_id"], old["price"], cid, price))
            self.db.x("INSERT INTO st_bindings(trip_id,carrier_id,price,created_at) "
                      "VALUES(?,?,?,?)", (tid, cid, price, now))
            bound.append({"trip_id": tid, "carrier_id": cid, "price": price})
        if not bound and not duplicates:
            raise Reject("缺少 bindings")
        return {"ok": True, "bound": bound, "duplicates": duplicates}

    def set_cap(self, b):
        cap = nonneg_int(b, "cap", "每人每日票款上限")
        old = self.db.one("SELECT cap FROM st_cap WHERE id=1")
        if old:
            if old["cap"] == cap:
                return {"ok": True, "duplicate": True, "cap": cap}
            raise Reject("每人每日票款上限登记后固定：已为 %d 分，不能改为 %d 分"
                         % (old["cap"], cap))
        self.db.x("INSERT INTO st_cap(id,cap,created_at) VALUES(1,?,?)",
                  (cap, wall_now()))
        return {"ok": True, "cap": cap}

    # ============================================================
    # 计费引擎：从 facts / 绑定 / 冲销重算（可在事务连接 c 上运行）
    # ============================================================
    def _engine(self, c, require_cap=False):
        cap_row = c.execute("SELECT cap FROM st_cap WHERE id=1").fetchone()
        cap = cap_row["cap"] if cap_row else None
        if cap is None and require_cap:
            raise Reject("尚未设置本届艺术节每人每日票款上限，不能出账")
        carriers = {r["id"]: dict(r)
                    for r in c.execute("SELECT * FROM st_carriers")}
        bindings = {r["trip_id"]: dict(r)
                    for r in c.execute("SELECT * FROM st_bindings")}
        trips = {r["id"]: dict(r)
                 for r in c.execute("SELECT id,vehicle,origin,dest FROM trips")}
        departed = {r["trip_id"] for r in c.execute(
            "SELECT DISTINCT trip_id FROM facts WHERE kind='vehicle_departure'")}
        reversals = {(r["fact_id"], r["member"]): dict(r)
                     for r in c.execute("SELECT * FROM st_reversals")}

        rides = []
        for f in c.execute(
                "SELECT id,kind,group_id,trip_id,vehicle,members,ts "
                "FROM facts WHERE kind='boarding' ORDER BY rowid"):
            f = dict(f)
            binding = bindings.get(f["trip_id"])
            if binding is None:
                continue  # 未绑定票价：不计费
            if f["trip_id"] not in departed:
                continue  # 对应班次尚无实际发车事实：不计费（迟到回执后下期生效）
            for m in jl(f["members"]) or []:
                rev = reversals.get((f["id"], m))
                if rev is not None:
                    continue  # 该乘客此趟已票务冲销
                t = trips.get(f["trip_id"], {})
                rides.append({
                    "fact_id": f["id"],
                    "group_id": f["group_id"],
                    "member": m,
                    "trip_id": f["trip_id"],
                    "vehicle": f["vehicle"] or t.get("vehicle"),
                    "ride_date": (f["ts"] or "")[:10],
                    "boarded_at": f["ts"],
                    "carrier_id": binding["carrier_id"],
                    "price": binding["price"],
                })
        # 同一人同一天按上车时间、事实 ID 字典序排队使用额度
        rides.sort(key=lambda r: (r["group_id"] or "", r["member"],
                                  r["ride_date"], r["boarded_at"] or "",
                                  r["fact_id"]))
        used = {}
        day_order = {}
        for r in rides:
            k = (r["group_id"], r["member"], r["ride_date"])
            order = day_order.get(k, 0) + 1
            day_order[k] = order
            r["day_order"] = order
            u = used.get(k, 0)
            if cap is None:
                charged = r["price"]
            else:
                room = cap - u
                charged = r["price"] if r["price"] <= room else max(0, room)
            r["charged"] = charged
            r["capped"] = r["price"] - charged
            used[k] = u + charged

        cumulative = {cid: 0 for cid in carriers}
        for r in rides:
            cumulative[r["carrier_id"]] = cumulative.get(r["carrier_id"], 0) \
                + r["charged"]
        passenger_day_total = {}
        for r in rides:
            k = (r["group_id"], r["member"], r["ride_date"])
            passenger_day_total[k] = passenger_day_total.get(k, 0) + r["charged"]
        return {"cap": cap, "carriers": carriers, "bindings": bindings,
                "rides": rides, "cumulative": cumulative,
                "passenger_day_total": {
                    "%s|%s|%s" % k: v for k, v in passenger_day_total.items()},
                "reversals": list(reversals.values())}

    # ============================================================
    # 幂等辅助：同一 req_id 同内容返回原响应；不同内容拒绝
    # ============================================================
    def _idem_begin(self, c, req_id, op, body):
        if not req_id:
            raise Reject("必须携带请求标识 req_id（%s 支持原样重送去重）" % op)
        h = hash_body(body)
        row = c.execute("SELECT * FROM st_idem WHERE req_id=?", (req_id,)).fetchone()
        if row is not None:
            if row["req_hash"] != h:
                raise Reject("请求标识 %s 已携带不同内容使用过：同一标识不得对应不同请求"
                             % req_id)
            return {"replay": True, "response": jl(row["resp"])}
        c.execute("INSERT INTO st_idem(req_id,op,req_hash,resp,created_at) "
                  "VALUES(?,?,?,?,?)", (req_id, op, h, "", wall_now()))
        return {"replay": False}

    def _idem_finish(self, c, req_id, resp):
        c.execute("UPDATE st_idem SET resp=? WHERE req_id=?",
                  (j(resp), req_id))

    # ============================================================
    # 出账：一期结算单（不可变快照）
    # ============================================================
    def issue_statement(self, b):
        req_id = (b.get("req_id") or b.get("request_id") or b.get("cid")
                  or new_id("req"))
        now = b.get("now") or wall_now()
        note = b.get("note") or ""

        def tx(c):
            idem = self._idem_begin(c, req_id, "statement", b)
            if idem["replay"]:
                out = dict(idem["response"])
                out["duplicate"] = True
                return out
            eng = self._engine(c, require_cap=True)
            prev = c.execute("SELECT * FROM st_statements ORDER BY seq DESC "
                             "LIMIT 1").fetchone()
            prev_cum = {}
            prev_seq = 0
            prev_id = None
            if prev is not None:
                prev_seq = prev["seq"]
                prev_id = prev["id"]
                for r in c.execute(
                        "SELECT carrier_id,cumulative FROM st_stmt_carriers "
                        "WHERE statement_id=?", (prev_id,)):
                    prev_cum[r["carrier_id"]] = r["cumulative"]
            seq = prev_seq + 1
            sid = new_id("st")
            rev_ids = [r["id"] for r in eng["reversals"]]
            c.execute("""INSERT INTO st_statements(id,req_id,seq,now,note,
                         reversal_ids,created_at) VALUES(?,?,?,?,?,?,?)""",
                      (sid, req_id, seq, now, note, j(rev_ids), wall_now()))
            carriers = sorted(eng["carriers"].values(), key=lambda x: x["id"])
            carrier_rows = []
            for car in carriers:
                cid = car["id"]
                cum = eng["cumulative"].get(cid, 0)
                old = prev_cum.get(cid, 0)
                period = cum - old
                c.execute("""INSERT INTO st_stmt_carriers
                    (statement_id,carrier_id,cumulative,previous_cumulative,
                     period_amount) VALUES(?,?,?,?,?)""",
                          (sid, cid, cum, old, period))
                carrier_rows.append({
                    "carrier_id": cid, "carrier_name": car["name"],
                    "cumulative": cum, "previous_cumulative": old,
                    "period_amount": period})
            for r in eng["rides"]:
                c.execute("""INSERT INTO st_stmt_lines(id,statement_id,carrier_id,
                    group_id,member,fact_id,ride_date,boarded_at,trip_id,day_order,
                    price,charged,capped) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (new_id("sl"), sid, r["carrier_id"], r["group_id"],
                           r["member"], r["fact_id"], r["ride_date"],
                           r["boarded_at"], r["trip_id"], r["day_order"],
                           r["price"], r["charged"], r["capped"]))
            resp = {"ok": True, "duplicate": False,
                    "statement": self._statement_view(c, sid)["statement"]}
            self._idem_finish(c, req_id, resp)
            return resp

        return self.db.run(tx)

    def _statement_view(self, c, sid):
        st = c.execute("SELECT * FROM st_statements WHERE id=?", (sid,)).fetchone()
        if st is None:
            return None
        st = dict(st)
        carriers = [dict(r) for r in c.execute(
            "SELECT sc.*, cc.name AS carrier_name FROM st_stmt_carriers sc "
            "LEFT JOIN st_carriers cc ON cc.id=sc.carrier_id "
            "WHERE sc.statement_id=? ORDER BY sc.carrier_id", (sid,))]
        lines = [dict(r) for r in c.execute(
            "SELECT * FROM st_stmt_lines WHERE statement_id=? "
            "ORDER BY boarded_at, fact_id, member", (sid,))]
        rev_ids = jl(st.get("reversal_ids")) or []
        reversals = [dict(r) for r in c.execute(
            "SELECT * FROM st_reversals WHERE id IN (%s)"
            % ",".join("?" * len(rev_ids)), tuple(rev_ids))] if rev_ids else []
        return {"statement": {
            "id": st["id"], "req_id": st["req_id"], "seq": st["seq"],
            "now": st["now"], "note": st["note"],
            "created_at": st["created_at"],
            "reversal_ids": rev_ids, "reversals": reversals,
            "carriers": carriers, "lines": lines,
            "line_count": len(lines)}}

    def statement_detail(self, b):
        sid = b.get("id") or b.get("statement_id")
        if not sid:
            raise Reject("缺少结算单 id")
        row = self.db.run(lambda c: self._statement_view(c, sid))
        if row is None:
            raise Reject("结算单不存在：%s" % sid)
        return row

    def list_statements(self, b=None):
        rows = self.db.q("SELECT * FROM st_statements ORDER BY seq")
        out = []
        for st in rows:
            carriers = self.db.q(
                "SELECT * FROM st_stmt_carriers WHERE statement_id=? "
                "ORDER BY carrier_id", (st["id"],))
            n_lines = self.db.one(
                "SELECT COUNT(*) n FROM st_stmt_lines WHERE statement_id=?",
                (st["id"],))["n"]
            out.append({"id": st["id"], "req_id": st["req_id"], "seq": st["seq"],
                       "now": st["now"], "note": st["note"],
                       "created_at": st["created_at"],
                       "reversal_ids": jl(st["reversal_ids"]) or [],
                       "carriers": carriers, "line_count": n_lines})
        return {"ok": True, "statements": out}

    # ============================================================
    # 票务冲销：某条上车事实中的一名乘客，保留事实与其他乘客
    # ============================================================
    def reverse_passenger(self, b):
        req_id = (b.get("req_id") or b.get("request_id") or b.get("cid")
                  or new_id("req"))
        fact_id = b.get("fact_id")
        member = b.get("member")
        reason = b.get("reason")
        now = b.get("now") or wall_now()
        if not fact_id or not member:
            raise Reject("冲销缺少 fact_id / member")
        if not reason or not str(reason).strip():
            raise Reject("冲销必须填写原因 reason")

        def tx(c):
            idem = self._idem_begin(c, req_id, "reversal", b)
            if idem["replay"]:
                out = dict(idem["response"])
                out["duplicate"] = True
                return out
            f = c.execute("SELECT * FROM facts WHERE id=? AND kind='boarding'",
                          (fact_id,)).fetchone()
            if f is None:
                raise Reject("上车事实不存在或不是上车事实：%s" % fact_id)
            members = jl(f["members"]) or []
            if member not in members:
                raise Reject("乘客 %s 不在上车事实 %s 的名单 %s 中"
                             % (member, fact_id, members))
            dup = c.execute("SELECT id FROM st_reversals WHERE fact_id=? AND member=?",
                            (fact_id, member)).fetchone()
            if dup is not None:
                raise Reject("上车事实 %s 中乘客 %s 已冲销：同一乘客的冲销只生效一次"
                             % (fact_id, member))
            rid = new_id("rv")
            c.execute("""INSERT INTO st_reversals(id,req_id,fact_id,group_id,member,
                         reason,ts,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                      (rid, req_id, fact_id, f["group_id"], member, reason,
                       now, wall_now()))
            eng = self._engine(c)
            resp = {"ok": True, "duplicate": False,
                    "reversal": dict(c.execute(
                        "SELECT * FROM st_reversals WHERE id=?", (rid,)).fetchone()),
                    "current_cumulative": eng["cumulative"]}
            self._idem_finish(c, req_id, resp)
            return resp

        return self.db.run(tx)

    # ============================================================
    # 付款单：开单（余额约束 + 并发占用）与最终实付回执
    # ============================================================
    def _carrier_money(self, c):
        """各承运方 已出账/实付/待确认/余额/可开。

        已出账 = 各期结算单 period_amount 之和（含扣减负数）；
        实付   = 已登记最终结果的付款单 actual_amount 之和；
        待确认 = 仍 pending 的付款单开单金额之和（开单即占用可开额度）；
        余额   = 已出账 − 实付（可为负，负余额留待后续票款抵扣）；
        可开   = 余额 − 待确认。
        """
        billed = {r["carrier_id"]: r["s"] for r in c.execute(
            "SELECT carrier_id, COALESCE(SUM(period_amount),0) s "
            "FROM st_stmt_carriers GROUP BY carrier_id")}
        paid = {r["carrier_id"]: r["s"] for r in c.execute(
            "SELECT carrier_id, COALESCE(SUM(result_amount),0) s "
            "FROM st_payments WHERE status='settled' GROUP BY carrier_id")}
        pending = {r["carrier_id"]: r["s"] for r in c.execute(
            "SELECT carrier_id, COALESCE(SUM(amount),0) s "
            "FROM st_payments WHERE status='pending' GROUP BY carrier_id")}
        out = []
        for car in c.execute("SELECT * FROM st_carriers ORDER BY id"):
            cid = car["id"]
            b = int(billed.get(cid, 0))
            p = int(paid.get(cid, 0))
            pen = int(pending.get(cid, 0))
            balance = b - p
            out.append({"carrier_id": cid, "carrier_name": car["name"],
                        "billed": b, "paid": p, "pending": pen,
                        "balance": balance, "available": balance - pen})
        return out

    def open_payment(self, b):
        req_id = (b.get("req_id") or b.get("request_id") or b.get("cid")
                  or new_id("req"))
        cid = b.get("carrier_id")
        amount = nonneg_int(b, "amount", "付款单金额", positive=True)
        now = b.get("now") or wall_now()
        if not cid:
            raise Reject("开单缺少 carrier_id")

        def tx(c):
            idem = self._idem_begin(c, req_id, "payment", b)
            if idem["replay"]:
                out = dict(idem["response"])
                out["duplicate"] = True
                return out
            if not c.execute("SELECT id FROM st_carriers WHERE id=?",
                             (cid,)).fetchone():
                raise Reject("未知承运方：%s" % cid)
            money = next((m for m in self._carrier_money(c)
                          if m["carrier_id"] == cid), None)
            if amount > money["available"]:
                raise Reject(
                    "开单被拒：承运方 %s 余额 %d 分（累计已出账 %d − 累计实付 %d），"
                    "待确认付款单已占用 %d 分，当前可开余额 %d 分，申请开单 %d 分"
                    % (cid, money["balance"], money["billed"], money["paid"],
                       money["pending"], money["available"], amount))
            pid = new_id("pay")
            c.execute("""INSERT INTO st_payments(id,req_id,carrier_id,amount,status,
                         created_at,now,note) VALUES(?,?,?,?,'pending',?,?,?)""",
                      (pid, req_id, cid, amount, wall_now(), now,
                       b.get("note") or ""))
            row = dict(c.execute("SELECT * FROM st_payments WHERE id=?",
                                 (pid,)).fetchone())
            resp = {"ok": True, "duplicate": False, "payment": row,
                    "carrier": next(m for m in self._carrier_money(c)
                                    if m["carrier_id"] == cid)}
            self._idem_finish(c, req_id, resp)
            return resp

        return self.db.run(tx)

    def register_payment_result(self, b):
        req_id = (b.get("req_id") or b.get("request_id") or b.get("cid")
                  or new_id("req"))
        pid = b.get("payment_id") or b.get("order_id") or b.get("id")
        actual = nonneg_int(b, "actual_amount", "最终实付金额")
        now = b.get("now") or wall_now()
        if not pid:
            raise Reject("付款结果缺少 payment_id")

        def tx(c):
            idem = self._idem_begin(c, req_id, "payment_result", b)
            if idem["replay"]:
                out = dict(idem["response"])
                out["duplicate"] = True
                return out
            p = c.execute("SELECT * FROM st_payments WHERE id=?", (pid,)).fetchone()
            if p is None:
                raise Reject("付款单不存在：%s" % pid)
            p = dict(p)
            if p["status"] != "pending":
                raise Reject("付款单 %s 已登记最终实付结果（%d 分），不能重复登记"
                             % (pid, p["result_amount"]))
            if actual > p["amount"]:
                raise Reject("实付金额 %d 超出开单金额 %d（实付须介于 0 与开单金额之间）"
                             % (actual, p["amount"]))
            # 刻意不做余额校验：结算扣减导致余额不足时，先前已开付款单的现场结果
            # 仍须能登记（负余额留待后续票款抵扣）。
            c.execute("""UPDATE st_payments SET status='settled',
                         result_amount=?, result_req_id=?, result_at=?, result_note=?
                         WHERE id=?""",
                      (actual, req_id, now, b.get("note") or "", pid))
            row = dict(c.execute("SELECT * FROM st_payments WHERE id=?",
                                 (pid,)).fetchone())
            money = next(m for m in self._carrier_money(c)
                         if m["carrier_id"] == p["carrier_id"])
            resp = {"ok": True, "duplicate": False, "payment": row,
                    "carrier": money}
            self._idem_finish(c, req_id, resp)
            return resp

        return self.db.run(tx)

    def list_payments(self, b=None):
        rows = self.db.q("SELECT * FROM st_payments ORDER BY rowid")
        return {"ok": True, "payments": rows,
                "carriers": self.db.run(lambda c: self._carrier_money(c))}

    # ============================================================
    # 核对看板：每期结算单 / 付款单 / 各承运方四项金额 / 当前重算依据
    # ============================================================
    def overview(self, b=None):
        carriers = self.db.run(lambda c: self._carrier_money(c))
        bindings = self.db.q(
            "SELECT b.*, t.vehicle, t.origin, t.dest FROM st_bindings b "
            "LEFT JOIN trips t ON t.id=b.trip_id ORDER BY b.trip_id")
        cap_row = self.db.one("SELECT cap,created_at FROM st_cap WHERE id=1")
        statements = self.list_statements()["statements"]
        payments = self.db.q("SELECT * FROM st_payments ORDER BY rowid")
        reversals = self.db.q("SELECT * FROM st_reversals ORDER BY created_at,id")
        current = self.db.run(lambda c: self._engine(c))
        return {
            "now": wall_now(),
            "cap": cap_row["cap"] if cap_row else None,
            "cap_registered_at": cap_row["created_at"] if cap_row else None,
            "carriers": carriers,
            "bindings": bindings,
            "statements": statements,
            "payments": payments,
            "reversals": reversals,
            "current": {
                "cumulative": current["cumulative"],
                "passenger_day_total": current["passenger_day_total"],
                "lines": current["rides"]},
        }
