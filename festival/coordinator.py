"""协调台：收团、对完整换乘逐段给出实际承诺、合并各站事实、发放名额，
并登记/发布/更新/清除安全事件封控，按服务保存的事实决定生效顺序与恢复门。

自身持有独立 SQLite（coord.db），可独立重启；
所有“已出发 / 已到站 / 已退出 / 上下车”事实只追加、不修改（依原回执保存）。
安全事件同样只追加事件流水（event_log），当前状态在 events 表更新。
"""
from datetime import datetime

from common import DB, Reject, group_token, j, jl, new_id, occupied, serve
from safety import (coordinator_lock, is_trip_locked, locked_event_ids,
                     required_stations)
from charging import ChargingService, slot_of, slot_ts
from settlement import SettlementService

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
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, cid TEXT UNIQUE, seq INTEGER UNIQUE,
  source TEXT, kind TEXT, severity TEXT, occurred_at TEXT, title TEXT, detail TEXT,
  scope_stations TEXT, scope_trips TEXT, status TEXT,
  created_at TEXT, updated_at TEXT, cleared_at TEXT);
CREATE TABLE IF NOT EXISTS event_log(seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT, action TEXT, at TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS event_acks(event_id TEXT, station TEXT, state TEXT,
  rev INTEGER, ts TEXT, PRIMARY KEY(event_id, station));
CREATE TABLE IF NOT EXISTS station_registry(station TEXT PRIMARY KEY, last_seen TEXT);
CREATE TABLE IF NOT EXISTS safety_receipts(id TEXT PRIMARY KEY, cid TEXT, station TEXT,
  kind TEXT, detail TEXT, operator TEXT, ts TEXT);
"""

FACT_COLS = ["id", "kind", "group_id", "trip_id", "vehicle", "station",
             "members", "seg", "covers", "alloc_version", "ts"]

EVENT_COLS = ["id", "cid", "seq", "source", "kind", "severity", "occurred_at",
              "title", "detail", "scope_stations", "scope_trips", "status",
              "created_at", "updated_at", "cleared_at"]


def wall_now():
    return datetime.now().isoformat(timespec="seconds")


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


def normalize_scope(b):
    """从请求体取作用域，返回 (scope_stations_json, scope_trips_json)。"""
    sc = b.get("scope") if isinstance(b.get("scope"), dict) else {}
    sts = sc.get("stations", b.get("scope_stations", [])) or []
    tps = sc.get("trips", b.get("scope_trips", [])) or []
    if isinstance(sts, str):
        sts = jl(sts) or []
    if isinstance(tps, str):
        tps = jl(tps) or []
    return j(list(sts)), j(list(tps))


class Coordinator:
    def __init__(self, dbpath):
        self.db = DB(dbpath)
        self.db.init(SCHEMA)
        if not self.db.one("SELECT v FROM meta WHERE k='version'"):
            self.db.x("INSERT INTO meta(k,v) VALUES('version','0')")
        self.charging = ChargingService(self.db)
        self.settlement = SettlementService(self.db)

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

    # ---------- 安全事件 ----------
    def _event_by_ref(self, b):
        if b.get("id"):
            return self.db.one("SELECT * FROM events WHERE id=?", (b["id"],))
        if b.get("cid"):
            return self.db.one("SELECT * FROM events WHERE cid=?", (b["cid"],))
        return None

    def _next_event_seq(self, c):
        return c.execute("SELECT COALESCE(MAX(seq),0)+1 AS s FROM events").fetchone()["s"]

    def register_event(self, b):
        """协调台登记并发布封控。cid 幂等：重复发布同一事件返回原行，不新占 seq。"""
        now = b.get("now") or wall_now()
        cid = b.get("cid") or new_id("evc")
        old = self.db.one("SELECT * FROM events WHERE cid=?", (cid,))
        if old:
            return {"ok": True, "duplicate": True, "event": dict(old),
                    "version": int(self.db.one(
                        "SELECT v FROM meta WHERE k='version'")["v"])}
        ss, tt = normalize_scope(b)
        ev_id = new_id("ev")

        def ins(c):
            seq = self._next_event_seq(c)
            c.execute("""INSERT INTO events(%s) VALUES(%s)""" % (
                ",".join(EVENT_COLS), ",".join("?" * len(EVENT_COLS))),
                (ev_id, cid, seq, b.get("source") or "coord",
                 b.get("kind", "safety"), b.get("severity", "warn"),
                 b.get("occurred_at") or now, b.get("title", "安全事件封控"),
                 b.get("detail", ""), ss, tt, "active", now, now, None))
            c.execute("INSERT INTO event_log(event_id,action,at,detail) "
                       "VALUES(?,?,?,?)", (ev_id, "publish", now, b.get("detail", "")))
            return seq

        seq = self.db.run(ins)
        sol = self.solve(now)
        return {"ok": True, "event": self.db.one("SELECT * FROM events WHERE id=?",
                                                (ev_id,)),
                "seq": seq, "version": sol["version"],
                "safety": self.safety_plan(now)}

    def update_event(self, b):
        ev = self._event_by_ref(b)
        if not ev:
            raise Reject("事件不存在：%s" % (b.get("id") or b.get("cid")))
        now = b.get("now") or wall_now()
        fields, args = [], []
        for col, key in (("kind", "kind"), ("severity", "severity"),
                         ("occurred_at", "occurred_at"), ("title", "title"),
                         ("detail", "detail"), ("status", "status")):
            if key in b:
                fields.append("%s=?" % col)
                args.append(b[key])
        if "scope" in b or "scope_stations" in b or "scope_trips" in b:
            ss, tt = normalize_scope(b)
            fields += ["scope_stations=?", "scope_trips=?"]
            args += [ss, tt]
        fields.append("updated_at=?")
        args.append(now)
        args.append(ev["id"])
        self.db.x("UPDATE events SET %s WHERE id=?" % ",".join(fields), tuple(args))
        self.db.x("INSERT INTO event_log(event_id,action,at,detail) VALUES(?,?,?,?)",
                  (ev["id"], "update", now, b.get("detail", "更新事件处置说明/范围")))
        sol = self.solve(now)
        return {"ok": True, "event": self.db.one("SELECT * FROM events WHERE id=?",
                                                (ev["id"],)),
                "version": sol["version"], "safety": self.safety_plan(now)}

    def clear_event(self, b):
        ev = self._event_by_ref(b)
        if not ev:
            raise Reject("事件不存在：%s" % (b.get("id") or b.get("cid")))
        now = b.get("now") or wall_now()
        already = ev["status"] == "cleared"
        if not already:
            self.db.x("UPDATE events SET status='cleared', cleared_at=?, updated_at=? "
                      "WHERE id=?", (now, now, ev["id"]))
            self.db.x("INSERT INTO event_log(event_id,action,at,detail) VALUES(?,?,?,?)",
                      (ev["id"], "clear", now, b.get("note", "清除封控")))
        sol = self.solve(now)
        return {"ok": True, "already_cleared": already,
                "event": self.db.one("SELECT * FROM events WHERE id=?", (ev["id"],)),
                "version": sol["version"], "safety": self.safety_plan(now)}

    def ack_events(self, station, acks, now):
        """站台确认已收到（state=active）或已收到清除（state=cleared）。"""
        now = now or wall_now()
        out = []
        for a in acks or []:
            ev = None
            if a.get("event_id"):
                ev = self.db.one("SELECT * FROM events WHERE id=?", (a["event_id"],))
            elif a.get("cid"):
                ev = self.db.one("SELECT * FROM events WHERE cid=?", (a["cid"],))
            if not ev:
                out.append({"cid": a.get("cid"), "ok": False, "reason": "事件未知"})
                continue
            state = a.get("state") or ev["status"]
            self.db.x("""INSERT INTO event_acks(event_id,station,state,rev,ts)
                         VALUES(?,?,?,?,?)
                         ON CONFLICT(event_id,station) DO UPDATE SET
                           state=excluded.state, rev=excluded.rev, ts=excluded.ts""",
                      (ev["id"], station, state, a.get("seq") or ev["seq"], now))
            out.append({"event_id": ev["id"], "station": station, "state": state,
                        "ok": True})
        self.db.x("INSERT INTO station_registry(station,last_seen) VALUES(?,?) "
                  "ON CONFLICT(station) DO UPDATE SET last_seen=excluded.last_seen",
                  (station, now))
        sol = self.solve(now)
        return {"ok": True, "acks": out, "version": sol["version"],
                "safety": self.safety_plan(now)}

    def event_matrix(self):
        trips = {t["id"]: t for t in self.db.q("SELECT * FROM trips")}
        events = self.db.q("SELECT * FROM events ORDER BY seq")
        acks = self.db.q("SELECT * FROM event_acks")
        stations = [r["station"] for r in self.db.q(
            "SELECT station FROM station_registry ORDER BY station")]
        ack_map = {(a["event_id"], a["station"]): a for a in acks}
        matrix = {}
        for ev in events:
            req = required_stations(ev, trips)
            rows = []
            for s in sorted(set(stations + req)):
                a = ack_map.get((ev["id"], s))
                rows.append({"station": s, "required": s in req,
                             "state": a["state"] if a else None,
                             "seq": a["rev"] if a else None,
                             "ts": a["ts"] if a else None,
                             "confirmed": bool(a) and (
                                 a["state"] == "cleared" if ev["status"] == "cleared"
                                 else a["state"] in ("active", "received"))})
            matrix[ev["id"]] = rows
        return {"events": events, "acks": acks,
                "stations": self.db.q("SELECT * FROM station_registry ORDER BY station"),
                "matrix": matrix, "event_log": self.db.q(
                    "SELECT * FROM event_log ORDER BY seq")}

    # ---------- 求解 ----------
    def solve(self, now):
        """从现场事实重新求能到达的剩余团员安排。

        - 已上车的段被事实钉住（冻结承诺与名额）；
        - 未上车的段整段重解，全团同车优先，容量不足时沿陪同分量拆分；
        - 安全封控（含“已清除但站台未确认”的传播门）过滤候选班次；
        - 任一段无解则整团不签新承诺，并记录最早不能继续的站及班次。
        """
        db = self.db
        trips = {t["id"]: t for t in db.q("SELECT * FROM trips")}
        facts = db.q("SELECT * FROM facts")
        events = db.q("SELECT * FROM events")
        acks = db.q("SELECT * FROM event_acks")
        lock = coordinator_lock(events, acks, trips, gate=True)
        departed = {f["trip_id"] for f in facts if f["kind"] == "vehicle_departure"}
        boarded = {}
        for f in facts:
            if f["kind"] == "boarding":
                boarded.setdefault(f["group_id"], set()).update(jl(f["covers"]))
        gitins = {g["id"]: jl(g["itinerary"]) for g in db.q("SELECT * FROM groups")}
        # 依上车事实订正已上车段的承诺（事实优先于计划）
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
                time_ok = [t for t in cand_all
                           if t["win_end"] >= now and t["id"] not in departed]
                cand = [t for t in time_ok if not is_trip_locked(lock, t)]
                blocked = [t for t in time_ok if is_trip_locked(lock, t)]
                if not cand:
                    if blocked:
                        bt = blocked[0]
                        eids = locked_event_ids(lock, bt)
                        pend = lock["pending_clear"]
                        extra = ""
                        waiting = [s for eid in eids for s in pend.get(eid, [])]
                        if waiting:
                            extra = "；清除待站台确认：%s" % "/".join(sorted(set(waiting)))
                        fail = (k, o, bt["id"],
                                "安全封控：事件 %s 覆盖站%s/班次%s，禁止新上车与后段交接%s"
                                % ("/".join(eids) or "?", o, bt["id"], extra))
                    else:
                        last_hope = cand_all[-1]["id"] if cand_all else None
                        fail = (k, o, last_hope, "时间窗内已无可用班次")
                    break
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

    # ---------- 安全影响分析（不改状态） ----------
    def safety_plan(self, now):
        """从事实出发处理尚未兑现的承诺：受影响团、最早被阻断的站/班次、
        可安全兑现的替代安排或明确无解。"""
        db = self.db
        trips = {t["id"]: t for t in db.q("SELECT * FROM trips")}
        facts = db.q("SELECT * FROM facts")
        events = db.q("SELECT * FROM events ORDER BY seq")
        acks = db.q("SELECT * FROM event_acks")
        lock = coordinator_lock(events, acks, trips, gate=True)
        departed = {f["trip_id"] for f in facts if f["kind"] == "vehicle_departure"}
        boarded = {}
        for f in facts:
            if f["kind"] == "boarding":
                boarded.setdefault(f["group_id"], set()).update(jl(f["covers"]))
        commitments = {(c["group_id"], c["seg"]): c
                       for c in db.q("SELECT * FROM commitments")}
        failure_rows = {f["group_id"]: f for f in db.q("SELECT * FROM failures")}

        groups_out, affected = [], []
        for g in db.q("SELECT * FROM groups ORDER BY id"):
            gid, itin = g["id"], jl(g["itinerary"])
            active_members = [r["name"] for r in db.q(
                "SELECT name FROM members WHERE group_id=? AND status='active'", (gid,))]
            done = boarded.get(gid, set())
            pending = [k for k in range(1, len(itin)) if k not in done]
            base = {"group_id": gid, "name": g["name"], "itinerary": itin,
                    "active_members": active_members, "boarded_segs": sorted(done),
                    "pending_segs": pending}
            if not pending:
                base["status"] = "completed"
                groups_out.append(base)
                continue
            k0 = pending[0]
            o, d = itin[k0 - 1], itin[k0]
            cand_all = sorted((t for t in trips.values()
                               if t["origin"] == o and t["dest"] == d),
                              key=lambda t: (t["win_start"], t["id"]))
            time_ok = [t for t in cand_all
                       if t["win_end"] >= now and t["id"] not in departed]
            blocked = [t for t in time_ok if is_trip_locked(lock, t)]
            free = {tid: t["capacity"] - occupied(facts, trips, tid)
                    for tid, t in trips.items()}
            alternatives = []
            for t in time_ok:
                if not is_trip_locked(lock, t):
                    alternatives.append({
                        "trip_id": t["id"], "vehicle": t["vehicle"],
                        "origin": t["origin"], "dest": t["dest"],
                        "win_start": t["win_start"], "win_end": t["win_end"],
                        "capacity": t["capacity"], "free_seats": free[t["id"]],
                        "fits_whole_group": free[t["id"]] >= len(active_members)})
            cur = commitments.get((gid, k0))
            fr = failure_rows.get(gid)
            if blocked:
                bt = blocked[0]
                eids = locked_event_ids(lock, bt)
                rec = dict(base)
                rec.update({
                    "status": "alternative" if alternatives else "no_solution",
                    "blocked_station": o, "blocked_trip": bt["id"],
                    "blocked_reason": "安全封控：事件 %s" % "/".join(eids),
                    "event_ids": eids,
                    "coordinator_commitment": cur["trip_id"] if cur else None,
                    "recorded_failure": dict(fr) if fr else None,
                    "alternatives": alternatives})
                affected.append(rec)
                groups_out.append(rec)
            else:
                base["status"] = "available" if alternatives else "no_solution"
                base["earliest_station"] = o
                base["earliest_trip"] = (time_ok[0]["id"] if time_ok
                                         else (cand_all[-1]["id"] if cand_all else None))
                base["alternatives"] = alternatives
                if fr:
                    base["recorded_failure"] = dict(fr)
                groups_out.append(base)
        return {"now": now,
                "lock": {"stations": sorted(lock["stations"]),
                         "trips": sorted(lock["trips"]),
                         "effective_event_ids": [e["id"] for e in lock["effective"]],
                         "pending_clear": lock["pending_clear"]},
                "affected": affected, "groups": groups_out,
                "matrix": self.event_matrix()["matrix"]}

    # ---------- 事实合并 ----------
    def merge_station_events(self, station, incoming, now):
        accepted, duplicates = [], []
        for ev in sorted(incoming or [], key=lambda e: (e.get("lseq") or e.get("seq") or 0,
                                                      e.get("created_at") or "")):
            cid = ev.get("cid") or new_id("evc")
            if self.db.one("SELECT id FROM events WHERE cid=?", (cid,)):
                duplicates.append(cid)  # 重复报告：幂等，不新占生效序号
                continue
            ss, tt = normalize_scope(ev)
            ev_id = new_id("ev")

            def ins(c, ev_id=ev_id, cid=cid):
                seq = self._next_event_seq(c)
                c.execute("""INSERT INTO events(%s) VALUES(%s)""" % (
                    ",".join(EVENT_COLS), ",".join("?" * len(EVENT_COLS))),
                    (ev_id, cid, seq, station, ev.get("kind", "safety"),
                     ev.get("severity", "warn"), ev.get("occurred_at") or now,
                     ev.get("title", "站台报告安全事件"), ev.get("detail", ""),
                     ss, tt, ev.get("status", "active"),
                     now, now, ev.get("cleared_at")))
                c.execute("INSERT INTO event_log(event_id,action,at,detail) "
                           "VALUES(?,?,?,?)",
                           (ev_id, "station_report", now,
                            "站台 %s 离线登记后合并：%s" % (station, ev.get("title", ""))))
                return seq

            seq = self.db.run(ins)
            accepted.append({"cid": cid, "event_id": ev_id, "seq": seq})
        return {"accepted": accepted, "duplicates": duplicates}

    def merge_receipts(self, station, incoming, now):
        accepted, duplicates = [], []
        for r in incoming or []:
            rid = r.get("id") or new_id("sr")
            if self.db.one("SELECT id FROM safety_receipts WHERE id=?", (rid,)):
                duplicates.append(rid)
                continue
            self.db.x("INSERT INTO safety_receipts VALUES(?,?,?,?,?,?,?)",
                      (rid, r.get("cid"), station, r.get("kind", "action"),
                       r.get("detail", ""), r.get("operator", ""),
                       r.get("ts") or now))
            accepted.append(rid)
        return {"accepted": accepted, "duplicates": duplicates}

    def sync(self, station, incoming, now, events=None, receipts=None, acks=None):
        self.db.x("INSERT INTO station_registry(station,last_seen) VALUES(?,?) "
                  "ON CONFLICT(station) DO UPDATE SET last_seen=excluded.last_seen",
                  (station, now))
        event_merge = self.merge_station_events(station, events, now)
        receipt_merge = self.merge_receipts(station, receipts, now)
        ack_result = self.ack_events(station, acks or [], now) if acks else {"acks": []}
        accepted, duplicates, rejected = [], [], []
        managed = {t["id"] for t in self.db.q("SELECT id FROM ev_trips")}
        for f in sorted(incoming, key=lambda x: x["ts"]):
            if self.db.one("SELECT id FROM facts WHERE id=?", (f["id"],)):
                duplicates.append(f["id"])  # 断网重试：判重，不产生第二次乘车
                continue
            if (f.get("kind") in ("vehicle_departure", "vehicle_arrival")
                    and f.get("trip_id") in managed):
                # 纳管班次只能经协调台充电回执登记实际发车/返场
                rejected.append({"id": f["id"],
                                 "reason": "纳管班次 %s 的实际%s只能经协调台 "
                                           "/api/charging/depart|return 登记"
                                           % (f["trip_id"],
                                              "发车" if f["kind"] == "vehicle_departure"
                                              else "返场")})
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
                     "rejected": rejected, "event_merge": event_merge,
                     "receipt_merge": receipt_merge, "ack_result": ack_result})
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
                "failures": db.q("SELECT * FROM failures"),
                "events": db.q("SELECT * FROM events ORDER BY seq"),
                "event_acks": db.q("SELECT * FROM event_acks")}

    def state(self):
        s = self.snapshot("")
        s["allocations"] = self.db.q("SELECT * FROM allocations")
        s.update(self.event_matrix())
        return s

    # ---------- 电动接驳车充电 ----------
    def _insert_vehicle_fact(self, kind):
        """生成与现有接驳流程共用的车辆事实（同一条发车事实）。"""
        def insert(c, trip, slot, ts):
            fid = new_id("f")
            c.execute("INSERT INTO facts(%s) VALUES(%s)" % (
                ",".join(FACT_COLS), ",".join("?" * len(FACT_COLS))),
                (fid, kind, None, trip["id"], trip["vehicle"], None,
                 j([]), None, j([]), None, ts))
            return fid
        return insert

    def ev_register_vehicles(self, b):
        return self.charging.register_vehicles(b)

    def ev_register_spots(self, b):
        return self.charging.register_spots(b)

    def ev_register_trips(self, b):
        return self.charging.register_trips(b, trips_table=True)

    def ev_reservation(self, b):
        return self.charging.add_reservation(b)

    def ev_publish(self, b):
        return self.charging.publish(b)

    def ev_plug(self, b):
        return self.charging.plug(b)

    def ev_unplug(self, b):
        return self.charging.unplug(b)

    def ev_depart(self, b):
        return self.charging.depart(
            b, insert_fact=self._insert_vehicle_fact("vehicle_departure"))

    def ev_return(self, b):
        return self.charging.vehicle_return(
            b, insert_fact=self._insert_vehicle_fact("vehicle_arrival"))

    def ev_board(self, b):
        return self.charging.board(b.get("now") or wall_now())


def make_coordinator(port, dbpath):
    coord = Coordinator(dbpath)
    srv = serve(port, {
        ("POST", "/api/trips"): lambda b: coord.add_trips(b),
        ("POST", "/api/groups"): lambda b: coord.add_group(b),
        ("POST", "/api/solve"): lambda b: coord.solve(b["now"]),
        ("POST", "/api/sync"): lambda b: coord.sync(
            b["station"], b.get("facts", []), b["now"],
            events=b.get("events"), receipts=b.get("receipts"), acks=b.get("acks")),
        ("POST", "/api/events/publish"): lambda b: coord.register_event(b),
        ("POST", "/api/events"): lambda b: coord.register_event(b),
        ("POST", "/api/events/update"): lambda b: coord.update_event(b),
        ("POST", "/api/events/clear"): lambda b: coord.clear_event(b),
        ("POST", "/api/events/ack"): lambda b: coord.ack_events(
            b.get("station"), b.get("acks") or [b], b.get("now")),
        ("POST", "/api/event_ack"): lambda b: coord.ack_events(
            b.get("station"), b.get("acks") or [b], b.get("now")),
        ("POST", "/api/safety/plan"): lambda b: coord.safety_plan(b["now"]),
        ("GET", "/api/events"): lambda b: coord.event_matrix(),
        ("GET", "/api/safety"): lambda b: coord.event_matrix(),
        ("GET", "/api/state"): lambda b: coord.state(),
        # 电动接驳车充电协调
        ("POST", "/api/charging/vehicles"): coord.ev_register_vehicles,
        ("POST", "/api/charging/spots"): coord.ev_register_spots,
        ("POST", "/api/charging/trips"): coord.ev_register_trips,
        ("POST", "/api/charging/reservations"): coord.ev_reservation,
        ("POST", "/api/charging/publish"): coord.ev_publish,
        ("POST", "/api/charging/plug"): coord.ev_plug,
        ("POST", "/api/charging/unplug"): coord.ev_unplug,
        ("POST", "/api/charging/depart"): coord.ev_depart,
        ("POST", "/api/charging/return"): coord.ev_return,
        ("GET", "/api/charging/state"): coord.ev_board,
        ("POST", "/api/charging/state"): coord.ev_board,
        # 票款结算：承运方/票价/封顶、结算单、冲销、付款单与实付回执
        ("POST", "/api/settlement/carriers"): coord.settlement.register_carriers,
        ("POST", "/api/settlement/bindings"): coord.settlement.bind_trips,
        ("POST", "/api/settlement/cap"): coord.settlement.set_cap,
        ("POST", "/api/settlement/statement"): coord.settlement.issue_statement,
        ("POST", "/api/settlement/statement/get"): coord.settlement.statement_detail,
        ("GET", "/api/settlement/statements"):
            lambda b: coord.settlement.list_statements(),
        ("POST", "/api/settlement/reversal"): coord.settlement.reverse_passenger,
        ("POST", "/api/settlement/payment"): coord.settlement.open_payment,
        ("POST", "/api/settlement/payment/result"):
            coord.settlement.register_payment_result,
        ("GET", "/api/settlement/payments"):
            lambda b: coord.settlement.list_payments(),
        ("GET", "/api/settlement/overview"):
            lambda b: coord.settlement.overview(b),
        ("GET", "/api/settlement/state"):
            lambda b: coord.settlement.overview(b),
    })
    return coord, srv
