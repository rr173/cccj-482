"""协调台：收团、对完整换乘逐段给出实际承诺、合并各站事实、发放名额。

自身持有独立 SQLite（coord.db），可独立重启；
所有“已出发 / 已到站 / 已退出 / 上下车”事实只追加、不修改（依原回执保存）。
"""
from common import DB, group_token, j, jl, new_id, occupied, serve

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS trips(id TEXT PRIMARY KEY, vehicle TEXT, seq INTEGER,
  origin TEXT, dest TEXT, win_start TEXT, win_end TEXT, capacity INTEGER);
CREATE TABLE IF NOT EXISTS groups(id TEXT PRIMARY KEY, name TEXT, itinerary TEXT);
CREATE TABLE IF NOT EXISTS members(group_id TEXT, name TEXT, status TEXT,
  PRIMARY KEY(group_id, name));
CREATE TABLE IF NOT EXISTS pairs(group_id TEXT, a TEXT, b TEXT);
CREATE TABLE IF NOT EXISTS commitments(group_id TEXT, seg INTEGER, trip_id TEXT,
  members TEXT, version INTEGER, PRIMARY KEY(group_id, seg, trip_id));
CREATE TABLE IF NOT EXISTS allocations(station TEXT, group_id TEXT, seg INTEGER,
  trip_id TEXT, quota INTEGER, version INTEGER,
  PRIMARY KEY(station, group_id, seg, trip_id));
CREATE TABLE IF NOT EXISTS facts(id TEXT PRIMARY KEY, kind TEXT, group_id TEXT,
  trip_id TEXT, vehicle TEXT, station TEXT, members TEXT, seg INTEGER,
  covers TEXT, alloc_version INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS failures(group_id TEXT PRIMARY KEY, seg INTEGER,
  station TEXT, trip_id TEXT, reason TEXT, ts TEXT);
"""

FACT_COLS = ["id", "kind", "group_id", "trip_id", "vehicle", "station",
             "members", "seg", "covers", "alloc_version", "ts"]


def components(members, pairs):
    """陪同对子的连通分量：拆分只能沿分量边界，需要同一车的对子绝不拆开。"""
    parent = {m: m for m in members}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        if a in parent and b in parent:
            parent[find(a)] = find(b)
    comps = {}
    for m in members:
        comps.setdefault(find(m), []).append(m)
    return list(comps.values())


class Coordinator:
    def __init__(self, dbpath):
        self.db = DB(dbpath)
        self.db.init(SCHEMA)
        if not self.db.one("SELECT v FROM meta WHERE k='version'"):
            self.db.x("INSERT INTO meta(k,v) VALUES('version','0')")

    # ---------- 录入 ----------
    def add_trips(self, b):
        for t in b["trips"]:
            self.db.x("INSERT OR REPLACE INTO trips VALUES(?,?,?,?,?,?,?,?)",
                      (t["id"], t["vehicle"], t["seq"], t["origin"], t["dest"],
                       t["win_start"], t["win_end"], t["capacity"]))
        return {"ok": True}

    def add_group(self, b):
        gid = b.get("id") or new_id("G")
        self.db.x("INSERT INTO groups VALUES(?,?,?)", (gid, b["name"], j(b["itinerary"])))
        for m in b["members"]:
            self.db.x("INSERT INTO members VALUES(?,?, 'active')", (gid, m))
        for a, bb in b.get("pairs", []):
            self.db.x("INSERT INTO pairs VALUES(?,?,?)", (gid, a, bb))
        return {"group_id": gid, "token": group_token(gid)}

    # ---------- 求解 ----------
    def solve(self, now):
        """从现场事实重新求能到达的剩余团员安排。

        - 已上车的段被事实钉住（冻结承诺与名额）；
        - 未上车的段整段重解，全团同车优先，容量不足时沿陪同分量拆分；
        - 任一段无解则整团不签新承诺，并记录最早不能继续的站及班次。
        """
        db = self.db
        trips = {t["id"]: t for t in db.q("SELECT * FROM trips")}
        facts = db.q("SELECT * FROM facts")
        departed = {f["trip_id"] for f in facts if f["kind"] == "vehicle_departure"}
        boarded = {}
        for f in facts:
            if f["kind"] == "boarding":
                boarded.setdefault(f["group_id"], set()).update(jl(f["covers"]))
        gitins = {g["id"]: jl(g["itinerary"]) for g in db.q("SELECT * FROM groups")}
        # 依上车事实订正已上车段的承诺（事实优先于计划：
        # 断网站台凭获领名额作出的实际上车，到达后覆盖中央的临时估计）
        reconciled = []
        for f in facts:
            if f["kind"] != "boarding":
                continue
            itin = gitins.get(f["group_id"])
            if not itin:
                continue
            for k in jl(f["covers"]):
                serving = next((t for t in trips.values()
                                if t["vehicle"] == f["vehicle"]
                                and t["origin"] == itin[k - 1]
                                and t["dest"] == itin[k]), None)
                if serving:
                    reconciled.append((f["group_id"], k, serving["id"],
                                       jl(f["members"])))
        pendings, new_rows, failures = {}, [], {}
        planned = {}

        def room(t):
            return t["capacity"] - occupied(facts, trips, t["id"]) - planned.get(t["id"], 0)

        for g in db.q("SELECT * FROM groups ORDER BY id"):
            gid = g["id"]
            itin = jl(g["itinerary"])
            done = boarded.get(gid, set())
            pending = [k for k in range(1, len(itin)) if k not in done]
            if not pending:
                continue
            pendings[gid] = pending
            members = [r["name"] for r in db.q(
                "SELECT name FROM members WHERE group_id=? AND status='active'", (gid,))]
            if not members:
                failures[gid] = (pending[0], itin[pending[0] - 1], None, "全团均已退出")
                continue
            pairs = [(r["a"], r["b"]) for r in db.q(
                "SELECT a,b FROM pairs WHERE group_id=?", (gid,))]
            comps = components(members, pairs)
            assigns, fail = [], None
            for k in pending:
                o, d = itin[k - 1], itin[k]
                cand_all = [t for t in trips.values()
                            if t["origin"] == o and t["dest"] == d]
                cand_all.sort(key=lambda t: (t["win_start"], t["id"]))
                cand = [t for t in cand_all
                        if t["win_end"] >= now and t["id"] not in departed]
                seg_assign = None
                for t in cand:  # 优先全团同车
                    if room(t) >= len(members):
                        seg_assign = [(t["id"], list(members))]
                        break
                if seg_assign is None:  # 容量不足时按陪同分量拆分（对子不拆）
                    rem = {t["id"]: room(t) for t in cand}
                    seg_assign = []
                    for comp in sorted(comps, key=lambda c: -len(c)):
                        for t in cand:
                            if rem[t["id"]] >= len(comp):
                                seg_assign.append((t["id"], list(comp)))
                                rem[t["id"]] -= len(comp)
                                break
                        else:
                            last_hope = cand[-1]["id"] if cand else (
                                cand_all[-1]["id"] if cand_all else None)
                            fail = (k, o, last_hope,
                                    "容量不足且陪同对子不可拆分" if cand
                                    else "时间窗内已无可用班次")
                            break
                if fail:
                    break
                for tid, ms in seg_assign:
                    planned[tid] = planned.get(tid, 0) + len(ms)
                assigns.append((k, seg_assign))
            if fail:
                failures[gid] = fail
            else:
                for k, seg_assign in assigns:
                    for tid, ms in seg_assign:
                        new_rows.append((gid, k, tid, ms))

        boarded_pairs = {(g, s) for g, ss in boarded.items() for s in ss}

        def apply(c):
            old_rows = []
            for gid, pending in pendings.items():
                qm = ",".join("?" * len(pending))
                old_rows += [dict(r) for r in c.execute(
                    "SELECT * FROM commitments WHERE group_id=? AND seg IN (%s)" % qm,
                    (gid, *pending))]
                c.execute("DELETE FROM commitments WHERE group_id=? AND seg IN (%s)" % qm,
                          (gid, *pending))
                c.execute("DELETE FROM allocations WHERE group_id=? AND seg IN (%s)" % qm,
                          (gid, *pending))

            def norm(rows):
                return sorted((r[0], r[1], r[2], tuple(sorted(r[3]))) for r in rows)

            old_norm = norm([(r["group_id"], r["seg"], r["trip_id"], jl(r["members"]))
                             for r in old_rows])
            old_fails = {r["group_id"]: (r["seg"], r["station"], r["trip_id"], r["reason"])
                         for r in c.execute("SELECT * FROM failures")}
            # 承诺订正：与事实不一致的已上车段
            rec_writes = []
            for (gid, seg, tid, ms) in reconciled:
                old = c.execute("SELECT trip_id, members FROM commitments "
                                "WHERE group_id=? AND seg=?", (gid, seg)).fetchone()
                if not old or old["trip_id"] != tid or old["members"] != j(ms):
                    rec_writes.append((gid, seg, tid, ms))
            changed = (old_norm != norm(new_rows) or bool(rec_writes)
                       or {g: old_fails.get(g) for g in pendings}
                          != {g: failures.get(g) for g in pendings})
            ver = int(c.execute("SELECT v FROM meta WHERE k='version'").fetchone()["v"])
            if changed:
                ver += 1
                c.execute("UPDATE meta SET v=? WHERE k='version'", (str(ver),))
            for (gid, seg, tid, ms) in rec_writes:
                c.execute("DELETE FROM commitments WHERE group_id=? AND seg=?",
                          (gid, seg))
                c.execute("INSERT INTO commitments VALUES(?,?,?,?,?)",
                          (gid, seg, tid, j(ms), ver))
                c.execute("DELETE FROM allocations WHERE group_id=? AND seg=?",
                          (gid, seg))
            for (gid, seg, tid, ms) in new_rows:
                c.execute("INSERT INTO commitments VALUES(?,?,?,?,?)",
                          (gid, seg, tid, j(ms), ver))
            if pendings:
                c.execute("DELETE FROM failures WHERE group_id IN (%s)"
                          % ",".join("?" * len(pendings)), tuple(pendings))
            for gid, (seg, st, tid, why) in failures.items():
                c.execute("INSERT INTO failures VALUES(?,?,?,?,?,?)",
                          (gid, seg, st, tid, why, now))
            # 重建名额：未上车段 + 被事实订正的已上车段；其余已上车段冻结保留
            rebuild = {(g, s) for g, ss in pendings.items() for s in ss}
            rebuild |= {(g, s) for (g, s, _, _) in rec_writes}
            cms = [dict(r) for r in c.execute("SELECT * FROM commitments")]
            by_gs = {(r["group_id"], r["seg"]): r for r in cms}
            for r in cms:
                gid, seg = r["group_id"], r["seg"]
                if (gid, seg) not in rebuild:
                    continue
                itin = gitins[gid]
                k = seg
                # 同车连续段只在该次乘车的起点站获领名额
                while (gid, k - 1) in by_gs and (gid, k - 1) not in boarded_pairs:
                    tp = trips[by_gs[(gid, k - 1)]["trip_id"]]
                    tc = trips[by_gs[(gid, k)]["trip_id"]]
                    if tp["vehicle"] == tc["vehicle"] and tp["dest"] == tc["origin"]:
                        k -= 1
                    else:
                        break
                c.execute("INSERT INTO allocations VALUES(?,?,?,?,?,?)",
                          (itin[k - 1], gid, seg, r["trip_id"],
                           len(jl(r["members"])), ver))
            return changed, ver

        changed, ver = self.db.run(apply)
        return {"changed": changed, "version": ver,
                "failures": self.db.q("SELECT * FROM failures")}

    # ---------- 事实合并 ----------
    def sync(self, station, incoming, now):
        accepted, duplicates, rejected = [], [], []
        for f in sorted(incoming, key=lambda x: x["ts"]):
            if self.db.one("SELECT id FROM facts WHERE id=?", (f["id"],)):
                duplicates.append(f["id"])  # 断网重试：判重，不产生第二次乘车
                continue
            if f["kind"] == "boarding":
                covers = set(jl(f["covers"]))
                clash = any(covers & set(jl(o["covers"])) for o in self.db.q(
                    "SELECT covers FROM facts WHERE kind='boarding' AND group_id=?",
                    (f["group_id"],)))
                if clash:  # 晚到的旧回执：同一段已有上车事实
                    rejected.append({"id": f["id"],
                                     "reason": "拒绝第二次乘车：该团这些段已有上车事实"})
                    continue
            self.db.x("INSERT INTO facts(%s) VALUES(%s)" % (
                ",".join(FACT_COLS), ",".join("?" * len(FACT_COLS))),
                tuple(f.get(col) for col in FACT_COLS))
            if f["kind"] == "withdrawal":
                for m in jl(f["members"]):
                    self.db.x("UPDATE members SET status='withdrawn' "
                              "WHERE group_id=? AND name=?", (f["group_id"], m))
            accepted.append(f["id"])
        self.solve(now)
        snap = self.snapshot(station)
        snap.update({"accepted": accepted, "duplicates": duplicates,
                     "rejected": rejected})
        return snap

    def snapshot(self, station):
        db = self.db
        groups = []
        for g in db.q("SELECT * FROM groups"):
            groups.append({
                "id": g["id"], "name": g["name"], "itinerary": g["itinerary"],
                "members": db.q("SELECT name,status FROM members WHERE group_id=?",
                                (g["id"],)),
                "pairs": [[r["a"], r["b"]] for r in db.q(
                    "SELECT a,b FROM pairs WHERE group_id=?", (g["id"],))]})
        return {"version": int(db.one("SELECT v FROM meta WHERE k='version'")["v"]),
                "allocations": db.q("SELECT * FROM allocations WHERE station=?", (station,)),
                "commitments": db.q("SELECT * FROM commitments"),
                "trips": db.q("SELECT * FROM trips"),
                "groups": groups,
                "facts": db.q("SELECT * FROM facts"),
                "failures": db.q("SELECT * FROM failures")}

    def state(self):
        s = self.snapshot("")
        s["allocations"] = self.db.q("SELECT * FROM allocations")
        return s


def make_coordinator(port, dbpath):
    coord = Coordinator(dbpath)
    srv = serve(port, {
        ("POST", "/api/trips"): lambda b: coord.add_trips(b),
        ("POST", "/api/groups"): lambda b: coord.add_group(b),
        ("POST", "/api/solve"): lambda b: coord.solve(b["now"]),
        ("POST", "/api/sync"): lambda b: coord.sync(b["station"],
                                                    b.get("facts", []), b["now"]),
        ("GET", "/api/state"): lambda b: coord.state(),
    })
    return coord, srv
