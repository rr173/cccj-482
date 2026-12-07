"""站台：凭获领的一段团名额独立登记实际到达/上车/下车，断网可工作，恢复后同步。

每个站台一个独立 SQLite（如 S2.db）：断网期间的事实先落本地库排队，
恢复后推送协调台；进程独立重启后未同步队列与离线标记仍在。
站台只认本地事实与获领名额，不靠中央估计伪造登记。
"""
from common import (DB, Reject, call, handover_credential, j, jl,
                    member_onboard, new_id, occupied, serve,
                    verify_handover, verify_token)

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
            ("GET", "/api/state"): self.state,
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

    # ---------- 控制与同步 ----------
    def control(self, b):
        self.db.x("INSERT OR REPLACE INTO meta(k,v) VALUES('offline',?)",
                  ("1" if b.get("offline") else "0",))
        return {"ok": True, "offline": self.offline()}

    def sync(self, b):
        if self.offline():
            n = self.db.one("SELECT COUNT(*) n FROM facts WHERE synced=0")["n"]
            return {"error": "offline", "queued": n}
        unsynced = self.db.q("SELECT %s FROM facts WHERE synced=0 ORDER BY ts"
                             % ",".join(FACT_COLS))
        resp = call(self.coord_port, "/api/sync",
                    {"station": self.id, "facts": unsynced, "now": b["now"]})
        if "error" in resp:
            return resp
        for fid in resp.get("accepted", []) + resp.get("duplicates", []):
            self.db.x("UPDATE facts SET synced=1 WHERE id=?", (fid,))
        for r in resp.get("rejected", []):
            self.db.x("UPDATE facts SET synced=-1 WHERE id=?", (r["id"],))
        self.apply_snapshot(resp)
        return {"accepted": len(resp.get("accepted", [])),
                "duplicates": len(resp.get("duplicates", [])),
                "rejected": resp.get("rejected", []),
                "version": resp.get("version")}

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
            c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('version',?)",
                      (str(snap["version"]),))
        self.db.run(apply)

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

    def land(self, b):
        """相邻站交接凭据落地：核验签名与一次性，登记到达；同车续段则续签下一段凭据。"""
        cred = b["credential"]
        verify_handover(cred)
        if cred["to"] != self.id:
            raise Reject("交接凭据的目的站不是本站")
        if self.db.one("SELECT nonce FROM handovers WHERE nonce=?", (cred["nonce"],)):
            raise Reject("交接凭据已使用：不能重复落地")
        g = self.group(cred["g"])
        itin = jl(g["itinerary"])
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
                "facts": facts,
                "handovers": self.db.q("SELECT nonce,group_id,seg,frm,dst FROM handovers")}
