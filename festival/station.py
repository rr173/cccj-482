"""站台：凭获领的一段团名额独立登记实际到达/上车/下车，断网可工作，恢复后同步。

每个站台一个独立 SQLite（如 S2.db）：断网期间的事实、本地安全事件、处置回执
先落本地库排队，恢复后幂等推送协调台；进程独立重启后队列、封控状态与
交接 nonce 仍在。站台只认本地事实与“已收到并持久化”的封控，不靠中央估计。
"""
from common import (DB, Reject, call, handover_credential, j, jl,
                    member_onboard, new_id, occupied, serve,
                    verify_handover, verify_token)
from safety import operation_locked, scope_of

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS trips(id TEXT PRIMARY KEY, vehicle TEXT, seq INTEGER,
  origin TEXT, dest TEXT, win_start TEXT, win_end TEXT, capacity INTEGER);
CREATE TABLE IF NOT EXISTS groups(id TEXT PRIMARY KEY, name TEXT, itinerary TEXT);
CREATE TABLE IF NOT EXISTS members_cache(group_id TEXT, name TEXT, status TEXT,
  PRIMARY KEY(group_id, name));
CREATE TABLE IF NOT EXISTS pairs_cache(group_id TEXT, a TEXT, b TEXT);
CREATE TABLE IF NOT EXISTS commitments(group_id TEXT, seg INTEGER, trip_id TEXT,
  members TEXT, version INTEGER, PRIMARY KEY(group_id, seg, trip_id));
CREATE TABLE IF NOT EXISTS allocations(group_id TEXT, seg INTEGER, trip_id TEXT,
  quota INTEGER, version INTEGER, PRIMARY KEY(group_id, seg, trip_id));
CREATE TABLE IF NOT EXISTS facts(id TEXT PRIMARY KEY, kind TEXT, group_id TEXT,
  trip_id TEXT, vehicle TEXT, station TEXT, members TEXT, seg INTEGER,
  covers TEXT, alloc_version INTEGER, ts TEXT, synced INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS handovers(nonce TEXT PRIMARY KEY, group_id TEXT,
  seg INTEGER, frm TEXT, dst TEXT, credential TEXT);
CREATE TABLE IF NOT EXISTS safety_events(cid TEXT PRIMARY KEY, coord_id TEXT,
  seq INTEGER, lseq INTEGER, source TEXT, kind TEXT, severity TEXT,
  occurred_at TEXT, title TEXT, detail TEXT, scope_stations TEXT, scope_trips TEXT,
  status TEXT, created_at TEXT, updated_at TEXT, cleared_at TEXT,
  origin TEXT, synced INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS safety_receipts(id TEXT PRIMARY KEY, cid TEXT,
  kind TEXT, detail TEXT, operator TEXT, ts TEXT, synced INTEGER DEFAULT 0);
"""

FACT_COLS = ["id", "kind", "group_id", "trip_id", "vehicle", "station",
             "members", "seg", "covers", "alloc_version", "ts"]


class Station:
    def __init__(self, sid, port, dbpath, coord_port):
        self.id, self.port, self.coord_port = sid, port, coord_port
        self.db = DB(dbpath)
        self.db.init(SCHEMA)
        for k, v in (("station", sid), ("offline", "0"), ("version", "0")):
            self.db.x("INSERT OR IGNORE INTO meta(k,v) VALUES(?,?)", (k, v))
        self.srv = serve(port, {
            ("POST", "/api/control"): self.control,
            ("POST", "/api/sync"): self.sync,
            ("POST", "/api/arrive"): self.arrive,
            ("POST", "/api/board"): self.board,
            ("POST", "/api/alight"): self.alight,
            ("POST", "/api/withdraw"): self.withdraw,
            ("POST", "/api/vehicle"): self.vehicle_event,
            ("POST", "/api/handover"): self.land,
            ("POST", "/api/event"): self.record_event,
            ("POST", "/api/safety/receipt"): self.record_receipt,
            ("GET", "/api/state"): self.state,
            ("GET", "/api/events"): self.events_view,
        })

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    # ---------- 工具 ----------
    def offline(self):
        return self.db.one("SELECT v FROM meta WHERE k='offline'")["v"] == "1"

    def trips(self):
        return {t["id"]: t for t in self.db.q("SELECT * FROM trips")}

    def facts(self):
        return self.db.q("SELECT * FROM facts")

    def group(self, gid):
        g = self.db.one("SELECT * FROM groups WHERE id=?", (gid,))
        if not g:
            raise Reject("未知团签：本站无该团档案（请先同步）")
        return g

    def landed(self, gid, seg):
        return self.db.one("SELECT * FROM handovers WHERE group_id=? AND seg=? AND dst=?",
                           (gid, seg, self.id))

    def add_fact(self, kind, gid=None, trip_id=None, vehicle=None, members=None,
                 seg=None, covers=None, alloc_version=None, ts=None):
        fid = new_id("f")
        self.db.x("INSERT INTO facts(%s,synced) VALUES(%s,0)" % (
            ",".join(FACT_COLS), ",".join("?" * len(FACT_COLS))),
            (fid, kind, gid, trip_id, vehicle, self.id,
             j(members or []), seg, j(covers or []), alloc_version, ts))
        return fid

    def group_facts(self, gid):
        """本团已知事实回执（随交接凭据携带给下一站）。"""
        return [{k: f[k] for k in FACT_COLS}
                for f in self.facts() if f["group_id"] == gid]

    def local_events(self):
        return self.db.q(
            "SELECT * FROM safety_events ORDER BY COALESCE(lseq,seq,0), cid")

    # ---------- 控制与同步 ----------
    def control(self, b):
        self.db.x("INSERT OR REPLACE INTO meta(k,v) VALUES('offline',?)",
                  ("1" if b.get("offline") else "0",))
        return {"ok": True, "offline": self.offline()}

    def _queued_counts(self):
        return {
            "facts": self.db.one("SELECT COUNT(*) n FROM facts WHERE synced=0")["n"],
            "events": self.db.one(
                "SELECT COUNT(*) n FROM safety_events WHERE synced=0")["n"],
            "receipts": self.db.one(
                "SELECT COUNT(*) n FROM safety_receipts WHERE synced=0")["n"]}

    def sync(self, b):
        if self.offline():
            q = self._queued_counts()
            return {"error": "offline", "queued": q["facts"], "queued_detail": q}
        now = b["now"]
        unsynced = self.db.q("SELECT %s FROM facts WHERE synced=0 ORDER BY ts"
                             % ",".join(FACT_COLS))
        local_events = self.db.q("SELECT * FROM safety_events WHERE synced=0 "
                                 "ORDER BY COALESCE(lseq,seq,0)")
        local_receipts = self.db.q(
            "SELECT * FROM safety_receipts WHERE synced=0 ORDER BY ts")
        # 顺带把已落库事件的当前确认状态带给协调台（快照应用后的显式回执另发一次）
        acks = [{"event_id": e["coord_id"], "state": e["status"], "seq": e["seq"]}
                for e in self.local_events() if e["coord_id"]]
        resp = call(self.coord_port, "/api/sync",
                    {"station": self.id, "facts": unsynced, "now": now,
                     "events": [dict(e) for e in local_events],
                     "receipts": [dict(r) for r in local_receipts],
                     "acks": acks})
        if "error" in resp:
            return resp
        for fid in resp.get("accepted", []) + resp.get("duplicates", []):
            self.db.x("UPDATE facts SET synced=1 WHERE id=?", (fid,))
        for r in resp.get("rejected", []):
            self.db.x("UPDATE facts SET synced=-1 WHERE id=?", (r["id"],))
        em = resp.get("event_merge", {})
        for item in em.get("accepted", []) + [{"cid": c} for c in em.get("duplicates", [])]:
            self.db.x("UPDATE safety_events SET synced=1 WHERE cid=?", (item["cid"],))
        rm = resp.get("receipt_merge", {})
        for rid in rm.get("accepted", []) + rm.get("duplicates", []):
            self.db.x("UPDATE safety_receipts SET synced=1 WHERE id=?", (rid,))
        self.apply_snapshot(resp)
        acks_reported = self._report_acks(now)
        return {"accepted": len(resp.get("accepted", [])),
                "duplicates": len(resp.get("duplicates", [])),
                "rejected": resp.get("rejected", []),
                "version": resp.get("version"),
                "events_accepted": len(em.get("accepted", [])),
                "events_duplicates": len(em.get("duplicates", [])),
                "receipts_accepted": len(rm.get("accepted", [])),
                "receipts_duplicates": len(rm.get("duplicates", [])),
                "acks_reported": acks_reported}

    def _report_acks(self, now):
        acks = [{"event_id": e["coord_id"], "state": e["status"], "seq": e["seq"]}
                for e in self.local_events() if e["coord_id"]]
        if not acks:
            return 0
        r = call(self.coord_port, "/api/event_ack",
                 {"station": self.id, "now": now, "acks": acks})
        return 0 if "error" in r else len(acks)

    def apply_snapshot(self, snap):
        def apply(c):
            c.execute("DELETE FROM allocations")
            for a in snap["allocations"]:
                c.execute("INSERT INTO allocations VALUES(?,?,?,?,?)",
                          (a["group_id"], a["seg"], a["trip_id"], a["quota"], a["version"]))
            c.execute("DELETE FROM commitments")
            for cm in snap["commitments"]:
                c.execute("INSERT INTO commitments VALUES(?,?,?,?,?)",
                          (cm["group_id"], cm["seg"], cm["trip_id"], cm["members"],
                           cm["version"]))
            c.execute("DELETE FROM trips")
            for t in snap["trips"]:
                c.execute("INSERT INTO trips VALUES(?,?,?,?,?,?,?,?)",
                          (t["id"], t["vehicle"], t["seq"], t["origin"], t["dest"],
                           t["win_start"], t["win_end"], t["capacity"]))
            for g in snap["groups"]:
                c.execute("INSERT OR REPLACE INTO groups VALUES(?,?,?)",
                          (g["id"], g["name"], g["itinerary"]))
                c.execute("DELETE FROM members_cache WHERE group_id=?", (g["id"],))
                for m in g["members"]:
                    c.execute("INSERT INTO members_cache VALUES(?,?,?)",
                              (g["id"], m["name"], m["status"]))
                c.execute("DELETE FROM pairs_cache WHERE group_id=?", (g["id"],))
                for p in g["pairs"]:
                    c.execute("INSERT INTO pairs_cache VALUES(?,?,?)",
                              (g["id"], p[0], p[1]))
            for f in snap["facts"]:
                c.execute("INSERT OR IGNORE INTO facts(%s,synced) VALUES(%s,1)" % (
                    ",".join(FACT_COLS), ",".join("?" * len(FACT_COLS))),
                    tuple(f.get(col) for col in FACT_COLS))
            # 封控事件按 cid upsert：本地未上报事件保留；协调台状态（含清除）为准
            for ev in snap.get("events", []):
                params = (ev.get("cid"), ev.get("id"), ev.get("seq"), ev.get("lseq"),
                           ev.get("source"), ev.get("kind"), ev.get("severity"),
                           ev.get("occurred_at"), ev.get("title"), ev.get("detail"),
                           ev.get("scope_stations"), ev.get("scope_trips"),
                           ev.get("status"), ev.get("created_at"),
                           ev.get("updated_at"), ev.get("cleared_at"))
                c.execute("""INSERT INTO safety_events
                    (cid,coord_id,seq,lseq,source,kind,severity,occurred_at,title,detail,
                     scope_stations,scope_trips,status,created_at,updated_at,cleared_at,
                     origin,synced)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'coord',1)
                    ON CONFLICT(cid) DO UPDATE SET
                      coord_id=excluded.coord_id, seq=excluded.seq,
                      source=excluded.source, kind=excluded.kind,
                      severity=excluded.severity, occurred_at=excluded.occurred_at,
                      title=excluded.title, detail=excluded.detail,
                      scope_stations=excluded.scope_stations,
                      scope_trips=excluded.scope_trips, status=excluded.status,
                      updated_at=excluded.updated_at, cleared_at=excluded.cleared_at,
                      synced=1""", params)
            c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('version',?)",
                      (str(snap["version"]),))
        self.db.run(apply)

    # ---------- 安全事件本地登记 / 处置回执 ----------
    def record_event(self, b):
        """断网也可登记本地新安全事件：立即落库并对本站执法，恢复后按 cid 幂等合并。"""
        now = b["now"]
        cid = b.get("cid") or new_id("evc")
        old = self.db.one("SELECT * FROM safety_events WHERE cid=?", (cid,))
        if old:
            return {"ok": True, "duplicate": True, "event": dict(old),
                    "lock": self.current_lock()}
        sc = b.get("scope") if isinstance(b.get("scope"), dict) else {}
        sts = sc.get("stations", b.get("scope_stations", []) or [])
        tps = sc.get("trips", b.get("scope_trips", []) or [])
        if isinstance(sts, str):
            sts = jl(sts) or []
        if isinstance(tps, str):
            tps = jl(tps) or []
        lseq = self.db.one("SELECT COALESCE(MAX(lseq),0)+1 AS n FROM safety_events")["n"]
        self.db.x("""INSERT INTO safety_events
            (cid,coord_id,seq,lseq,source,kind,severity,occurred_at,title,detail,
             scope_stations,scope_trips,status,created_at,updated_at,cleared_at,
             origin,synced)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                  (cid, None, None, lseq, b.get("source") or self.id,
                   b.get("kind", "safety"), b.get("severity", "warn"),
                   b.get("occurred_at") or now, b.get("title", "站台安全事件"),
                   b.get("detail", ""), j(list(sts)), j(list(tps)),
                   "active", now, now, None, "local"))
        return {"ok": True, "event": self.db.one(
            "SELECT * FROM safety_events WHERE cid=?", (cid,)),
                "lock": self.current_lock()}

    def record_receipt(self, b):
        """记录现场处置结果（回执），恢复后随同步幂等合并。"""
        now = b["now"]
        rid = b.get("id") or new_id("sr")
        if self.db.one("SELECT id FROM safety_receipts WHERE id=?", (rid,)):
            return {"ok": True, "duplicate": True, "receipt_id": rid}
        self.db.x("INSERT INTO safety_receipts VALUES(?,?,?,?,?,?,?)",
                  (rid, b.get("cid"), b.get("kind", "action"),
                   b.get("detail", ""), b.get("operator", ""), now, 0))
        return {"ok": True, "receipt_id": rid}

    def current_lock(self):
        """本站视角当前生效封控（只看本地已持久化事件）。"""
        trips = self.trips()
        hit = None
        for ev in self.local_events():
            if ev.get("status") != "active":
                continue
            sts, tps = scope_of(ev)
            if self.id in sts or any(
                    operation_locked([ev], self.id, tid, trips) for tid in tps):
                hit = ev
                break
        return {"station": self.id, "locked": hit is not None,
                "event_cid": hit["cid"] if hit else None,
                "title": hit["title"] if hit else None}

    def events_view(self, b=None):
        return {"station": self.id, "events": self.local_events(),
                "receipts": self.db.q("SELECT * FROM safety_receipts ORDER BY ts"),
                "lock": self.current_lock(),
                "queued": self._queued_counts()}

    # ---------- 登记业务 ----------
    def arrive(self, b):
        """起点站到达登记（非起点站到达必须走交接凭据落地）。"""
        gid = verify_token(b["token"])
        g = self.group(gid)
        if jl(g["itinerary"])[0] != self.id:
            raise Reject("非起点站到达须凭相邻站交接凭据落地")
        return {"fact_id": self.add_fact("arrival", gid=gid, seg=0, ts=b["now"])}

    def board(self, b):
        gid = verify_token(b["token"])
        g = self.group(gid)
        itin = jl(g["itinerary"])
        members = b["members"]
        roster = {r["name"]: r["status"] for r in self.db.q(
            "SELECT * FROM members_cache WHERE group_id=?", (gid,))}
        facts = self.facts()
        withdrawn = {m for f in facts if f["kind"] == "withdrawal"
                     and f["group_id"] == gid for m in jl(f["members"])}
        for m in members:
            if m not in roster:
                raise Reject("%s 不在团名单中" % m)
            if roster[m] != "active" or m in withdrawn:
                raise Reject("%s 已退团，不能再登记上车" % m)
        trips = self.trips()
        t = trips.get(b["trip_id"])
        if not t:
            raise Reject("未知车次")
        if t["origin"] != self.id:
            raise Reject("该车次不从本站发出")
        # 旧团签不能导致第二次乘车
        done = set()
        for f in facts:
            if f["kind"] == "boarding" and f["group_id"] == gid:
                done.update(jl(f["covers"]))
        start = next((k for k in range(1, len(itin)) if k not in done), None)
        if start is None:
            raise Reject("该团所有段均已上车：旧团签不能导致第二次乘车")
        if itin[start - 1] != self.id:
            raise Reject("该团当前待乘段不从本站出发")
        if start > 1 and not self.landed(gid, start - 1):
            raise Reject("缺少相邻站落地交接凭据，旧团签不能登记后段")
        commits = {c["seg"]: c for c in self.db.q(
            "SELECT * FROM commitments WHERE group_id=?", (gid,))}
        if start not in commits:
            raise Reject("本站无该团当前段的承诺（可能已改期），请先同步")
        # 同车连续段合并为一次乘车
        cover, k = [], start
        while k in commits:
            ct = trips[commits[k]["trip_id"]]
            if ct["vehicle"] != t["vehicle"]:
                break
            if k == start and ct["id"] != t["id"]:
                break
            if cover and ct["origin"] != trips[cover[-1][1]]["dest"]:
                break
            cover.append((k, ct["id"]))
            k += 1
        if not cover:
            raise Reject("承诺车次与所登车辆不符（旧名额回执不能乘车）")
        # 安全封控执法：只依据本站已持久化的事件；合并覆盖的每一段都检查
        # （同车连续段可能在中途站被封，如 S1 登记覆盖 S1→S2→S3）
        for (_seg, tid) in cover:
            hit = operation_locked(self.local_events(), self.id, tid, trips)
            if hit is not None:
                raise Reject("安全封控生效，受影响站点或班次不得接受新上车/后段交接："
                             + self._lock_text(hit))
        # 名额：必须持当前版本回执，且在获领额度内
        for (seg, _tid) in cover:
            rows = self.db.q("SELECT * FROM allocations WHERE group_id=? AND seg=?",
                             (gid, seg))
            if not rows:
                raise Reject("第%d段无获领名额：不能凭空登记" % seg)
            if b.get("alloc_version") != rows[0]["version"]:
                raise Reject("旧名额回执：名额版本已过期，请同步后重试")
            if sum(r["quota"] for r in rows) < len(members):
                raise Reject("超出获领名额")
        if any(f for f in facts
               if f["kind"] == "vehicle_departure" and f["trip_id"] == t["id"]):
            raise Reject("车辆已出发：已出发事实不可回退")
        # 容量：上车占座直到实际下车，不能按计划到达提前释放
        for (seg, tid) in cover:
            occ = occupied(facts, trips, tid)
            cap = trips[tid]["capacity"]
            if occ + len(members) > cap:
                raise Reject("车辆%s座位不足：现占%d/%d，座位只在实际下车后释放"
                             % (trips[tid]["vehicle"], occ, cap))
        fid = self.add_fact("boarding", gid=gid, trip_id=t["id"], vehicle=t["vehicle"],
                            members=members, seg=start, covers=[s for s, _ in cover],
                            alloc_version=b.get("alloc_version"), ts=b["now"])
        cred = handover_credential(gid, start, self.id, itin[start],
                                   carry=self.group_facts(gid))
        return {"fact_id": fid, "covers": [s for s, _ in cover], "handover": cred}

    @staticmethod
    def _lock_text(ev):
        sts, tps = scope_of(ev)
        scope = []
        if sts:
            scope.append("站" + "/".join(sts))
        if tps:
            scope.append("班次" + "/".join(tps))
        return "事件%s（%s %s）覆盖%s" % (
            ev.get("coord_id") or ev["cid"], ev.get("severity") or "",
            ev.get("title") or ev.get("kind") or "", "、".join(scope) or "相关范围")

    def alight(self, b):
        gid = verify_token(b["token"])
        g = self.group(gid)
        itin = jl(g["itinerary"])
        trips = self.trips()
        t = trips.get(b["from_trip"])
        if not t:
            raise Reject("未知车次")
        if t["dest"] != self.id:
            raise Reject("该车次不到本站")
        facts = self.facts()
        members = b["members"]
        for f in facts:  # 防重复下车
            if (f["kind"] == "alighting" and f["group_id"] == gid
                    and f["vehicle"] == t["vehicle"]
                    and set(members) & set(jl(f["members"]))):
                raise Reject("存在重复下车登记")
        segs_here = [k for k in range(1, len(itin)) if itin[k] == self.id]
        seg = next((k for k in segs_here if any(
            f for f in facts if f["kind"] == "boarding" and f["group_id"] == gid
            and k in jl(f["covers"]))), None)
        if seg is None:  # 断网时本站可能未拿到上车事实，凭据链兜底
            seg = next((k for k in segs_here if self.landed(gid, k)), None)
        if seg is None:
            raise Reject("无该团乘车记录，且无落地交接凭据")
        if not self.landed(gid, seg):
            raise Reject("请先落地相邻站交接凭据，再登记下车")
        for m in members:
            if member_onboard(facts, trips, gid, m, t["vehicle"], t["seq"]):
                continue
            if self.landed(gid, seg):
                continue  # 交接凭据链兜底
            raise Reject("%s 不在车上，不能登记下车" % m)
        fid = self.add_fact("alighting", gid=gid, trip_id=t["id"], vehicle=t["vehicle"],
                            members=members, seg=seg, ts=b["now"])
        return {"fact_id": fid}

    def withdraw(self, b):
        gid = verify_token(b["token"])
        self.group(gid)
        roster = {r["name"]: r["status"] for r in self.db.q(
            "SELECT * FROM members_cache WHERE group_id=?", (gid,))}
        m = b["member"]
        if m not in roster:
            raise Reject("%s 不在团名单中" % m)
        if roster[m] != "active" or any(
                f for f in self.facts() if f["kind"] == "withdrawal"
                and f["group_id"] == gid and m in jl(f["members"])):
            raise Reject("%s 已退团" % m)
        return {"fact_id": self.add_fact("withdrawal", gid=gid, members=[m], ts=b["now"])}

    def vehicle_event(self, b):
        trips = self.trips()
        t = trips.get(b["trip_id"])
        if not t:
            raise Reject("未知车次")
        kind = b["kind"]
        if kind == "vehicle_departure" and t["origin"] != self.id:
            raise Reject("该车次不从本站发出")
        if kind == "vehicle_arrival" and t["dest"] != self.id:
            raise Reject("该车次不到本站")
        return {"fact_id": self.add_fact(kind, trip_id=t["id"], vehicle=t["vehicle"],
                                         ts=b["now"])}

    def _has_boarding_evidence(self, cred):
        """该交接凭据对应的团段是否已有上车事实（随团 carry 或本地库）。

        封控站只放行“已在途”的凭据链；没有上车回执的新交接在封控后拒绝。
        """
        g, seg = cred["g"], cred["seg"]
        for f in cred.get("carry", []) or []:
            if f.get("group_id") == g and seg in jl(f.get("covers")):
                return True
        for f in self.facts():
            if (f["kind"] == "boarding" and f["group_id"] == g
                    and seg in jl(f["covers"])):
                return True
        return False

    def land(self, b):
        """相邻站交接凭据落地：核验签名与一次性，登记到达；同车续段则续签下一段凭据。

        封控不阻断已在途人员的凭据落地与下车（事实必须保留、人员须能安全处置）；
        对没有上车回执支撑的“新后段交接”，封控站直接拒绝。
        封控对新上车的拦截统一在 board 登记处按持久化事件执行。
        """
        cred = b["credential"]
        verify_handover(cred)
        if cred["to"] != self.id:
            raise Reject("交接凭据的目的站不是本站")
        if self.db.one("SELECT nonce FROM handovers WHERE nonce=?", (cred["nonce"],)):
            raise Reject("交接凭据已使用：不能重复落地")
        g = self.group(cred["g"])
        itin = jl(g["itinerary"])
        lock_ev = operation_locked(self.local_events(), self.id, None, self.trips())
        if lock_ev is not None and not self._has_boarding_evidence(cred):
            raise Reject("安全封控生效：本站不接受无在途上车回执的新后段交接："
                         + self._lock_text(lock_ev))
        self.db.x("INSERT INTO handovers VALUES(?,?,?,?,?,?)",
                  (cred["nonce"], cred["g"], cred["seg"], cred["from"], cred["to"],
                   j(cred)))
        # 导入随团携带的上游事实回执（断网也能据此核算占座；恢复后随队列上行）
        for f in cred.get("carry", []):
            self.db.x("INSERT OR IGNORE INTO facts(%s,synced) VALUES(%s,0)" % (
                ",".join(FACT_COLS), ",".join("?" * len(FACT_COLS))),
                tuple(f.get(col) for col in FACT_COLS))
        self.add_fact("arrival", gid=cred["g"], seg=cred["seg"], ts=b["now"])
        out = {"ok": True}
        nxt = cred["seg"] + 1
        if nxt < len(itin) and itin[nxt - 1] == self.id:
            commits = {c["seg"]: c for c in self.db.q(
                "SELECT * FROM commitments WHERE group_id=?", (cred["g"],))}
            trips = self.trips()
            if cred["seg"] in commits and nxt in commits:
                t1 = trips[commits[cred["seg"]]["trip_id"]]
                t2 = trips[commits[nxt]["trip_id"]]
                if t1["vehicle"] == t2["vehicle"]:  # 同车过境，不下车续乘
                    out["next_handover"] = handover_credential(
                        cred["g"], nxt, self.id, itin[nxt],
                        carry=self.group_facts(cred["g"]))
        return out

    def state(self, b=None):
        trips = self.trips()
        facts = self.facts()
        return {"station": self.id, "offline": self.offline(),
                "version": self.db.one("SELECT v FROM meta WHERE k='version'")["v"],
                "allocations": self.db.q("SELECT * FROM allocations"),
                "occupancy": {tid: occupied(facts, trips, tid) for tid in trips},
                "queued": self.db.one("SELECT COUNT(*) n FROM facts WHERE synced=0")["n"],
                "queued_detail": self._queued_counts(),
                "facts": facts,
                "handovers": self.db.q("SELECT nonce,group_id,seg,frm,dst FROM handovers"),
                "events": self.local_events(),
                "receipts": self.db.q("SELECT * FROM safety_receipts ORDER BY ts"),
                "lock": self.current_lock()}
