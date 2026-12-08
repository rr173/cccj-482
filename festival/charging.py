"""电动接驳车充电协调（协调台子模块）。

一个运营日、一个小车场：
  * 时间按 10 分钟整数时隙（含起点、不含终点），day 为 "YYYY-MM-DD"，
    时隙 n 表示 day 的 00:00 + n*10 分钟；现场 ISO 时间戳统一换算到时隙。
  * 电量为非负整数；登记车辆初始电量、电池上限；
  * 每个充电位登记每时隙最多可供的电量；
  * 场地方的外部预约占用 (充电位, 时隙)；
  * 纳管班次登记固定发车/返场时隙与整趟耗电量，沿用原班次车辆。

只追加、不回写的现场回执：
  * plug（插枪，可带预计释放时隙）、unplug（拔枪并确认本次实充电量）；
  * departure（实际发车，成功才扣电）、return（实际返场）。
所有状态（当前电量、资源占用、当前安排）都可从这些回执重建，进程可随时重启。

计划与现场的关系：
  * 调度员发布/替换当天安排；发布可改动“尚未开始”的计划充电，
    已在执行（已插枪）的安排与外部预约继续占用资源；
  * 充电位或车辆到了预计释放时刻却没有结束回执，重新规划不假定资源已释放；
  * 规划可以按“尚未开始或仍在约定时段内”的充电预计电量；
  * 计划时隙结束不代表拔枪或电量到账——只认 unplug 回执的实充电量。
"""
from common import Reject, j, jl, new_id

SLOT_MINUTES = 10


# ---------------- 时间与时隙 ----------------

def slot_of(ts):
    """ISO 时间戳 → 当日时隙序号（10 分钟一格，含起点不含终点）。"""
    date_part, clock = ts.split("T")
    hh, mm = clock[:2], clock[3:5]
    return int(hh) * 6 + int(mm) // SLOT_MINUTES


def slot_ts(day, slot):
    total = slot * SLOT_MINUTES
    return "%sT%02d:%02d:00" % (day, total // 60, total % 60)


def _nonneg_int(b, key, label):
    if key not in b:
        raise Reject("缺少字段：%s" % label)
    try:
        v = int(b[key])
    except (TypeError, ValueError):
        raise Reject("%s 必须是非负整数" % label)
    if v < 0:
        raise Reject("%s 必须是非负整数" % label)
    return v


CHARGING_SCHEMA = """
CREATE TABLE IF NOT EXISTS ev_vehicles(
  id TEXT PRIMARY KEY, initial_soc INTEGER, cap INTEGER);
CREATE TABLE IF NOT EXISTS ev_spots(
  id TEXT PRIMARY KEY, per_slot INTEGER);
CREATE TABLE IF NOT EXISTS ev_trips(
  id TEXT PRIMARY KEY, vehicle TEXT, depart_slot INTEGER, return_slot INTEGER,
  energy INTEGER);
CREATE TABLE IF NOT EXISTS ev_reservations(
  id TEXT PRIMARY KEY, spot_id TEXT, start_slot INTEGER, end_slot INTEGER,
  note TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS ev_sessions(
  id TEXT PRIMARY KEY, plan_id TEXT, vehicle TEXT, spot_id TEXT,
  start_slot INTEGER, end_slot INTEGER, plan_energy INTEGER,
  status TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS ev_receipts(
  id TEXT PRIMARY KEY, cid TEXT UNIQUE, kind TEXT, session_id TEXT,
  trip_id TEXT, vehicle TEXT, spot_id TEXT, slot INTEGER, actual_energy INTEGER,
  ts TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS ev_plan_log(
  plan_id TEXT PRIMARY KEY, ts TEXT, result TEXT, blocked TEXT, sessions TEXT);
"""


class ChargingService:
    def __init__(self, db):
        self.db = db
        self.db.init(CHARGING_SCHEMA)

    # ============================================================
    # 登记（基础数据）
    # ============================================================
    def register_vehicles(self, b):
        out = []
        for v in b["vehicles"]:
            vid = v["id"]
            soc = _nonneg_int(v, "initial_soc", "车辆 %s 初始电量" % vid)
            cap = _nonneg_int(v, "capacity", "车辆 %s 电池上限" % vid)
            if cap <= 0:
                raise Reject("车辆 %s 电池上限必须为正整数" % vid)
            if soc > cap:
                raise Reject("车辆 %s 初始电量 %d 超出电池上限 %d" % (vid, soc, cap))
            self.db.x("INSERT OR REPLACE INTO ev_vehicles VALUES(?,?,?)",
                      (vid, soc, cap))
            out.append(vid)
        return {"ok": True, "vehicles": out}

    def register_spots(self, b):
        out = []
        for s in b["spots"]:
            sid = s["id"]
            per = _nonneg_int(s, "per_slot", "充电位 %s 每时隙供电量" % sid)
            self.db.x("INSERT OR REPLACE INTO ev_spots VALUES(?,?)", (sid, per))
            out.append(sid)
        return {"ok": True, "spots": out}

    def register_trips(self, b, trips_table=None):
        """登记纳管班次：固定发车/返场时隙、整趟耗电量，沿用原班次车辆。

        trips_table 给定时（协调台 trips 表），同时 upsert 一条原班次记录，
        供现有接驳流程（承诺/事实/占座）继续使用。
        """
        day = b["day"]
        out = []
        for t in b["trips"]:
            tid = t["id"]
            vid = t["vehicle"]
            if not self.db.one("SELECT id FROM ev_vehicles WHERE id=?", (vid,)):
                raise Reject("纳管班次 %s 的车辆 %s 未登记" % (tid, vid))
            dep = _nonneg_int(t, "depart_slot", "班次 %s 发车时隙" % tid)
            ret = _nonneg_int(t, "return_slot", "班次 %s 返场时隙" % tid)
            energy = _nonneg_int(t, "energy", "班次 %s 整趟耗电量" % tid)
            if ret <= dep:
                raise Reject("班次 %s 返场时隙必须晚于发车时隙（区间含起点不含终点）" % tid)
            self.db.x("INSERT OR REPLACE INTO ev_trips VALUES(?,?,?,?,?)",
                      (tid, vid, dep, ret, energy))
            if trips_table is not None:
                self.db.x(
                    "INSERT OR REPLACE INTO trips(id,vehicle,seq,origin,dest,"
                    "win_start,win_end,capacity) VALUES(?,?,?,?,?,?,?,?)",
                    (tid, vid, t.get("seq", 1), t.get("origin", "车场"),
                     t.get("dest", "场外"), slot_ts(day, dep), slot_ts(day, ret),
                     int(t.get("capacity", 8))))
            out.append(tid)
        return {"ok": True, "trips": out}

    def add_reservation(self, b):
        """场地方外部预约：与已生效的充电占位冲突时拒绝。

        已生效占位 = 外部预约（自己人）+ 已插枪现场会话（即使计划时隙已过，
        缺结束回执也不释放）；尚未开始的计划安排可被替换，不构成硬冲突。
        """
        now_slot = slot_of(b["now"])
        sid = b["spot_id"]
        if not self.db.one("SELECT id FROM ev_spots WHERE id=?", (sid,)):
            raise Reject("未知充电位：%s" % sid)
        start = _nonneg_int(b, "start_slot", "预约起点时隙")
        end = _nonneg_int(b, "end_slot", "预约终点时隙")
        if end <= start:
            raise Reject("预约区间为空：终点时隙必须大于起点时隙")
        clash = self._reservation_clash(sid, start, end, now_slot)
        if clash:
            raise Reject("外部预约与已生效充电占位冲突：%s" % clash)
        rid = b.get("id") or new_id("rsv")
        if self.db.one("SELECT id FROM ev_reservations WHERE id=?", (rid,)):
            return {"ok": True, "duplicate": True, "reservation_id": rid}
        self.db.x("INSERT INTO ev_reservations VALUES(?,?,?,?,?,?)",
                  (rid, sid, start, end, b.get("note", ""), b["now"]))
        return {"ok": True, "reservation_id": rid}

    def _reservation_clash(self, spot, start, end, now_slot):
        for r in self.db.q(
                "SELECT * FROM ev_reservations WHERE spot_id=? "
                "AND start_slot < ? AND end_slot > ?", (spot, end, start)):
            return "外部预约 %s 已占用 %s 时隙 %d..%d" % (
                r["id"], spot, max(start, r["start_slot"]),
                min(end, r["end_slot"]))
        for s in self.db.q(
                "SELECT * FROM ev_sessions WHERE spot_id=? AND status='plugged' "
                "AND start_slot < ? AND end_slot > ?", (spot, end, start)):
            return ("充电会话 %s（车 %s）已插枪且无结束回执，%s 时隙 %d..%d 仍占用"
                    % (s["id"], s["vehicle"], spot,
                       max(start, s["start_slot"]), min(end, s["end_slot"])))
        return None

    # ============================================================
    # 状态装载（全部由回执推导，可跨重启重建）
    # ============================================================
    def _load(self):
        db = self.db
        vehicles = {v["id"]: dict(v) for v in db.q("SELECT * FROM ev_vehicles")}
        spots = {s["id"]: dict(s) for s in db.q("SELECT * FROM ev_spots")}
        trips = {t["id"]: dict(t) for t in db.q("SELECT * FROM ev_trips")}
        reservations = db.q("SELECT * FROM ev_reservations ORDER BY start_slot, id")
        sessions = db.q("SELECT * FROM ev_sessions ORDER BY start_slot, id")
        receipts = db.q("SELECT * FROM ev_receipts ORDER BY slot, id")
        return vehicles, spots, trips, reservations, sessions, receipts

    def _confirmed_charge(self, session, receipts):
        """已确认到账的实充电量（只认 unplug 回执；计划量本身不到账）。"""
        return sum(r["actual_energy"] for r in receipts
                   if r["kind"] == "unplug" and r["session_id"] == session["id"])

    def _planned_charge_before(self, session, slot):
        """在 slot 之前按约定时段比例预计的电量（用于在执行中的会话）。

        会话 plan_energy 均匀落在 [start, end) 的每个时隙；只计 slot 之前的部分，
        避免把尚未发生时隙的计划量提前算入发车电量。
        """
        total = session["end_slot"] - session["start_slot"]
        done = max(0, min(slot, session["end_slot"]) - session["start_slot"])
        if done <= 0:
            return 0
        if done >= total:
            return session["plan_energy"]
        return session["plan_energy"] * done // total

    def _projected_charge(self, session, receipts, now_slot):
        """规划口径的预计电量：

        已拔枪 → 实充回执；仍在约定时段内或已插枪未结束 → 计划电量；
        尚未开始 → 计划电量。
        """
        actual = self._confirmed_charge(session, receipts)
        if actual or session["status"] == "unplugged":
            return actual
        if session["status"] == "plugged" or session["end_slot"] > now_slot:
            return session["plan_energy"]
        # 计划时隙已过且无任何现场回执：安排从未落地，规划不计入
        return 0

    def projected_soc(self, vehicle_id, now_slot, load=None):
        """当前预计电量：初始 + 各会话预计到账 - 已成功发车班次的耗电。"""
        vehicles, spots, trips, reservations, sessions, receipts = load or self._load()
        v = vehicles.get(vehicle_id)
        if not v:
            raise Reject("未知车辆：%s" % vehicle_id)
        soc = v["initial_soc"]
        for s in sessions:
            if s["vehicle"] == vehicle_id and s["status"] != "superseded":
                soc += self._projected_charge(s, receipts, now_slot)
        for r in receipts:
            if r["kind"] == "departure" and r["vehicle"] == vehicle_id:
                soc -= r["actual_energy"]
        return max(0, min(soc, v["cap"]))

    def soc_at_slot(self, vehicle_id, slot, now_slot, load=None):
        """某时隙开始时的预计电量（含该时隙之前的全部充电/发车事件）。"""
        vehicles, spots, trips, reservations, sessions, receipts = load or self._load()
        v = vehicles[vehicle_id]
        soc = v["initial_soc"]
        for s in sessions:
            if s["vehicle"] != vehicle_id or s["status"] == "superseded":
                continue
            if s["start_slot"] >= slot:
                continue
            if s["status"] == "unplugged" or self._confirmed_charge(s, receipts):
                # 已结束会话按整笔实充（其区间必然已在 slot 之前）
                soc += self._confirmed_charge(s, receipts)
            elif s["status"] == "plugged":
                # 在执行中：只按 slot 之前已过去的时隙比例预计
                soc += self._planned_charge_before(s, slot)
            elif s["end_slot"] > now_slot:
                # 尚未开始但仍在约定时段内的安排：规划可按整段预计
                soc += s["plan_energy"]
        for r in receipts:
            if (r["kind"] == "departure" and r["vehicle"] == vehicle_id
                    and r["slot"] < slot):
                soc -= r["actual_energy"]
        return max(0, min(soc, v["cap"]))

    def confirmed_soc_at_slot(self, vehicle_id, slot, load=None):
        """某时隙开始时的“已确认”电量：只认 unplug 实充与 departure 扣电。

        历史会话即使后来被标记 superseded，其 unplug 回执仍是既成事实，照常计入。
        """
        vehicles, spots, trips, reservations, sessions, receipts = load or self._load()
        v = vehicles[vehicle_id]
        soc = v["initial_soc"]
        for r in receipts:
            if r["kind"] == "unplug" and r["vehicle"] == vehicle_id and r["slot"] < slot:
                soc += r["actual_energy"]
            if (r["kind"] == "departure" and r["vehicle"] == vehicle_id
                    and r["slot"] < slot):
                soc -= r["actual_energy"]
        return max(0, min(soc, v["cap"]))

    def _vehicle_busy_intervals(self, receipts, trips):
        """车辆实际在外区间：已发车且尚无返场回执的班次要一直占用到计划返场后，
        已返场的按实际回执区间占用。"""
        intervals = {}
        deps = [r for r in receipts if r["kind"] == "departure"]
        rets = {r["trip_id"]: r for r in receipts if r["kind"] == "return"}
        for d in deps:
            tr = trips[d["trip_id"]]
            end = rets[d["trip_id"]]["slot"] if d["trip_id"] in rets else tr["return_slot"]
            intervals.setdefault(d["vehicle"], []).append((d["slot"], end))
        return intervals

    # ============================================================
    # 求解：为全部“尚未发车且未过发车时刻”的纳管班次排充电
    # ============================================================
    def solve_plan(self, now_slot):
        vehicles, spots, trips, reservations, sessions, receipts = self._load()
        if not vehicles:
            raise Reject("尚未登记任何车辆")
        # 替换发布口径：未插枪的 planned 会话都可被本次发布替换，求解时不视为
        # 既有电量来源也不占位；只保留已插枪（硬占用）与已拔枪（已确认历史）。
        eff_sessions = [s for s in sessions if s["status"] in ("plugged", "unplugged")]
        eff_load = (vehicles, spots, trips, reservations, eff_sessions, receipts)
        departed = {r["trip_id"] for r in receipts if r["kind"] == "departure"}
        eligible, missed = [], []
        for t in sorted(trips.values(), key=lambda x: (x["depart_slot"], x["id"])):
            if t["id"] in departed:
                continue  # 已实际发车：不再纳入新安排
            if t["depart_slot"] <= now_slot:
                missed.append((t, "发车时隙 %d 已过（当前时隙 %d），未登记实际发车"
                               % (t["depart_slot"], now_slot)))
            else:
                eligible.append(t)

        busy = self._vehicle_busy_intervals(receipts, trips)
        # 硬占用：外部预约 + 已在执行（已插枪）会话。缺结束回执的会话按约定
        # 终点持续占住——即使 now 已过终点也不释放（见 plugged 的 end_slot）。
        hard_spot = {sid: set() for sid in spots}
        hard_veh = {vid: set() for vid in vehicles}
        pinned = []
        for r in reservations:
            for sl in range(r["start_slot"], r["end_slot"]):
                hard_spot.setdefault(r["spot_id"], set()).add(sl)
        for s in sessions:
            if s["status"] != "plugged":
                continue
            pinned.append(s)
            for sl in range(s["start_slot"], s["end_slot"]):
                hard_spot.setdefault(s["spot_id"], set()).add(sl)
                hard_veh.setdefault(s["vehicle"], set()).add(sl)
        for vid, ivs in busy.items():
            for a, e in ivs:
                for sl in range(a, e):
                    hard_veh.setdefault(vid, set()).add(sl)

        horizon_hi = max([t["depart_slot"] for t in eligible]
                         + [now_slot + 1] + [s["end_slot"] for s in pinned])
        # 每辆车的需求 = 发车前必须补足的电量（预计电量只含在执行/已确认会话）
        need = {}
        for t in eligible:
            soc = self.soc_at_slot(t["vehicle"], t["depart_slot"], now_slot, eff_load)
            d = max(0, t["energy"] - soc)
            if d:
                need.setdefault(t["vehicle"], []).append((t, d))

        # 已插枪会话的预计到账也计入 soc_at_slot；它们同时是硬占用。
        spot_rate = {sid: s["per_slot"] for sid, s in spots.items()}
        cap = {vid: v["cap"] for vid, v in vehicles.items()}
        initial = {vid: v["initial_soc"] for vid, v in vehicles.items()}

        def feasible(assignment):
            """assignment: {(vehicle, spot, slot): energy}，逐班次发车时刻校验。"""
            for t in eligible:
                soc = self._sim_soc_at(t["vehicle"], t["depart_slot"], assignment,
                                       initial, receipts, eff_sessions, cap)
                if soc < t["energy"] or soc > cap[t["vehicle"]]:
                    return False
            return True

        # 乐观上界（忽略车/位在同一时隙的互斥之外的耦合），用于快速剪枝
        def optimistic_ok():
            for vid, items in need.items():
                room0 = cap[vid] - self.soc_at_slot(vid, horizon_hi, now_slot, eff_load)
                total_need = sum(d for _, d in items)
                free_slots = 0
                for sl in range(now_slot, horizon_hi):
                    if sl in hard_veh.get(vid, set()):
                        continue
                    free_slots += max(
                        (rate for sid, rate in spot_rate.items()
                         if sl not in hard_spot.get(sid, set())), default=0)
                if free_slots < total_need:
                    return False, vid, total_need, free_slots
                if room0 < total_need:
                    return False, vid, total_need, room0
            return True, None, 0, 0

        opt, bad_vid, need_amt, avail_amt = optimistic_ok()
        blocked = []
        if not opt:
            for t, d in need.get(bad_vid, []):
                blocked.append(self._blocked(t, d, now_slot, hard_spot, hard_veh,
                                             spot_rate, horizon_hi, cap, vehicles,
                                             receipts, eff_sessions, reservations,
                                             eff_load=eff_load))
            for t in eligible:
                if t["vehicle"] != bad_vid:
                    blocked.append({"trip_id": t["id"], "vehicle": t["vehicle"],
                                    "reason": "同车场求解失败：车辆 %s 无可行补电路径，"
                                              "整盘不发布" % bad_vid})
            return None, blocked

        # 回溯：逐时隙决定每个 (车, 位) 的充电量；优先服务发车最急的车
        trips_by_vehicle = {}
        for t in eligible:
            trips_by_vehicle.setdefault(t["vehicle"], []).append(t)
        for ts_list in trips_by_vehicle.values():
            ts_list.sort(key=lambda x: x["depart_slot"])

        nodes = [0]
        NODE_LIMIT = 200000

        def urgency_key(vid):
            ts_list = trips_by_vehicle.get(vid)
            return (ts_list[0]["depart_slot"] if ts_list else 10 ** 6, vid)

        def search(slot, assignment, remaining):
            nodes[0] += 1
            if nodes[0] > NODE_LIMIT:
                return None
            # 时隙边界处理：到达发车时隙的班次，此刻电量必须已够（本时隙充电与发车同格，
            # 发车在时隙开始；故只允许在 depart_slot 之前的时隙充电）
            for vid, ts_list in trips_by_vehicle.items():
                for t in ts_list:
                    if t["depart_slot"] == slot:
                        cur = self._sim_soc_at(vid, slot, assignment, initial,
                                               receipts, eff_sessions, cap)
                        if cur < t["energy"]:
                            return None
            if slot >= horizon_hi:
                return dict(assignment) if all(v == 0 for v in remaining.values()) else None
            if all(v == 0 for v in remaining.values()):
                return dict(assignment)
            # 本时隙各 (车, 位) 的候选动作
            vids = [v for v in vehicles if remaining.get(v, 0) > 0]
            vids.sort(key=urgency_key)
            choices = []  # [(vid, sid, max_energy)]
            for vid in vids:
                if slot in hard_veh.get(vid, set()):
                    continue
                cur_soc = self._sim_soc_at(vid, slot, assignment, initial, receipts,
                                           eff_sessions, cap)
                headroom = cap[vid] - cur_soc
                if headroom <= 0:
                    continue
                for sid, rate in sorted(spot_rate.items()):
                    if slot in hard_spot.get(sid, set()):
                        continue
                    e = min(rate, headroom, remaining[vid])
                    if e > 0:
                        choices.append((vid, sid, e))
            # 按“最急车辆、大功率充电位”优先
            choices.sort(key=lambda c: (urgency_key(c[0]), -spot_rate[c[1]], c[1]))
            # 分支：选取一组互不冲突的动作组合；用递归枚举本时隙的匹配
            def branch(idx, local_assign, taken_v, taken_s):
                if idx == len(choices):
                    nxt = dict(assignment)
                    nxt.update(local_assign)
                    nxt_rem = dict(remaining)
                    for key, e in local_assign.items():
                        nxt_rem[key[0]] -= e
                    # 剪枝：剩余时隙的乐观供给是否还够每辆车
                    for vid, r in nxt_rem.items():
                        if r <= 0:
                            continue
                        supply = 0
                        for sl2 in range(slot + 1, horizon_hi):
                            if sl2 in hard_veh.get(vid, set()):
                                continue
                            supply += max(
                                (rate2 for sid2, rate2 in spot_rate.items()
                                 if sl2 not in hard_spot.get(sid2, set())), default=0)
                        if supply < r:
                            return None
                        hs = cap[vid] - self._sim_soc_at(vid, slot + 1, nxt, initial,
                                                         receipts, eff_sessions, cap)
                        if hs < r:
                            return None
                    return search(slot + 1, nxt, nxt_rem)
                vid, sid, e = choices[idx]
                # 选本动作优先（同一车/位本时隙只能参与一次）：
                # 成功解因此倾向“尽早充电”，走不通再回退到不选
                if vid not in taken_v and sid not in taken_s:
                    la = dict(local_assign)
                    la[(vid, sid, slot)] = e
                    res = branch(idx + 1, la, taken_v | {vid}, taken_s | {sid})
                    if res is not None:
                        return res
                # 不选本动作
                return branch(idx + 1, local_assign, taken_v, taken_s)

            return branch(0, {}, set(), set())

        remaining0 = {vid: sum(d for _, d in items) for vid, items in need.items()}
        for vid in vehicles:
            remaining0.setdefault(vid, 0)
        assignment = search(now_slot, {}, remaining0)
        if assignment is None:
            for t in eligible:
                d = dict(need.get(t["vehicle"], [])).get(t, 0)
                blocked.append(self._blocked(t, d, now_slot, hard_spot, hard_veh,
                                             spot_rate, horizon_hi, cap, vehicles,
                                             receipts, eff_sessions, reservations,
                                             eff_load=eff_load))
            return None, blocked
        if not feasible(assignment):
            raise Reject("内部错误：求解结果未通过全程校验")
        new_sessions = self._group_sessions(assignment)
        return {"sessions": new_sessions, "pinned": [s["id"] for s in pinned],
                "eligible": [t["id"] for t in eligible],
                "missed": [{"trip_id": t["id"], "reason": why} for t, why in missed]}, []

    def _sim_soc_at(self, vid, slot, assignment, initial, receipts, sessions, cap):
        """模拟到 slot 时隙开始时的电量：初始 - 已发车耗电 + 既有有效会话
        （在执行的按 slot 前比例折算，已拔枪按实充）+ 本规划在 slot 前的安排。"""
        soc = initial[vid]
        for r in receipts:
            if r["kind"] == "departure" and r["vehicle"] == vid and r["slot"] < slot:
                soc -= r["actual_energy"]
        for s in sessions:
            if s["vehicle"] != vid or s["start_slot"] >= slot:
                continue
            if s["status"] == "plugged":
                soc += self._planned_charge_before(s, slot)
            elif s["status"] == "unplugged":
                soc += self._confirmed_charge(s, receipts)
        for (v, _sid, sl), e in assignment.items():
            if v == vid and sl < slot:
                soc += e
        return max(0, min(soc, cap[vid]))

    def _blocked(self, t, deficit, now_slot, hard_spot, hard_veh, spot_rate,
                 horizon_hi, cap, vehicles, receipts, sessions, reservations,
                 eff_load=None):
        vid = t["vehicle"]
        # 给出最直接的受阻原因（按替换口径预计：未开始旧计划不计入）
        cur = (self.soc_at_slot(vid, t["depart_slot"], now_slot, eff_load)
               if eff_load else self.soc_at_slot(vid, t["depart_slot"], now_slot))
        if cur >= t["energy"]:
            reason = "整盘求解失败：其他车辆无可行补电路径，本盘不发布"
        else:
            gap = t["energy"] - cur
            free = []
            for sl in range(now_slot, t["depart_slot"]):
                if sl in hard_veh.get(vid, set()):
                    continue
                for sid in spot_rate:
                    if sl not in hard_spot.get(sid, set()):
                        free.append(sl)
                        break
            capacity = sum(spot_rate[next(sid for sid in spot_rate
                                          if sl not in hard_spot.get(sid, set()))]
                           for sl in free) if free else 0
            if not free or capacity < gap:
                why = ("车辆 %s 在发车时隙 %d 前空闲且有可用充电位的时隙供电能力仅 %d，"
                       "缺口 %d" % (vid, t["depart_slot"], capacity, gap))
                locked_slots = sorted(
                    sl for sl in range(now_slot, t["depart_slot"])
                    if sl in hard_veh.get(vid, set())
                    or all(sl in hard_spot.get(sid, set()) for sid in spot_rate))
                if locked_slots:
                    why += "；被占时隙 %s（外部预约/在执行充电/车辆在外）" % locked_slots
                reason = why
            else:
                reason = ("车辆 %s 存在理论可行窗口但与其他班次争用后无可行组合，"
                          "发车时隙 %d 缺口 %d" % (vid, t["depart_slot"], gap))
        return {"trip_id": t["id"], "vehicle": vid, "depart_slot": t["depart_slot"],
                "deficit": max(0, deficit), "reason": reason}

    def _group_sessions(self, assignment):
        """把逐时隙 (车, 位, 时隙)→电量 合并为连续会话（同车同位连续时隙）。"""
        cells = {}
        for (vid, sid, sl), e in assignment.items():
            cells[(vid, sid, sl)] = e
        sessions = []
        for (vid, sid), pairs in sorted(
                {(v, s): None for (v, s, _sl) in assignment}.items()):
            slots = sorted(sl for (v, s, sl) in assignment if v == vid and s == sid)
            run = []
            for sl in slots:
                if run and sl == run[-1][0] + 1 and cells[(vid, sid, sl)] == run[-1][1]:
                    run.append((sl, cells[(vid, sid, sl)]))
                else:
                    if run:
                        sessions.append((vid, sid, run[0][0], run[-1][0] + 1,
                                         run[0][1] * len(run), run[0][1]))
                    run = [(sl, cells[(vid, sid, sl)])]
            if run:
                sessions.append((vid, sid, run[0][0], run[-1][0] + 1,
                                 run[0][1] * len(run), run[0][1]))
        sessions.sort(key=lambda x: (x[2], x[0], x[1]))
        return [{"vehicle": v, "spot_id": s, "start_slot": a, "end_slot": b,
                 "plan_energy": e, "per_slot": ps}
                for (v, s, a, b, e, ps) in sessions]

    # ============================================================
    # 发布 / 替换当天安排
    # ============================================================
    def publish(self, b):
        now = b["now"]
        now_slot = slot_of(now)
        plan_id = new_id("plan")

        def tx(c):
            result, blocked = self._solve_in(c, now_slot)
            if result is None:
                c.execute("INSERT INTO ev_plan_log VALUES(?,?,?,?,?)",
                          (plan_id, now, "rejected", j(blocked), None))
                return {"ok": False, "plan_id": plan_id, "blocked": blocked,
                        "retained": True}
            # 替换：未开始（planned）的旧安排全部下线（含时隙已过却从未插枪的
            # 死安排）；已在执行（plugged）的安排与外部预约继续占用资源
            c.execute("UPDATE ev_sessions SET status='superseded' "
                      "WHERE status='planned'")
            rows = []
            for s in result["sessions"]:
                sid = new_id("chg")
                c.execute("INSERT INTO ev_sessions VALUES(?,?,?,?,?,?,?,?,?)",
                          (sid, plan_id, s["vehicle"], s["spot_id"],
                           s["start_slot"], s["end_slot"], s["plan_energy"],
                           "planned", now))
                rows.append(sid)
            c.execute("INSERT INTO ev_plan_log VALUES(?,?,?,?,?)",
                      (plan_id, now, "published", None,
                       j([dict(s, id=sid) for s, sid in zip(result["sessions"], rows)])))
            return {"ok": True, "plan_id": plan_id, "sessions":
                    [dict(s, id=sid) for s, sid in zip(result["sessions"], rows)],
                    "pinned": result["pinned"], "eligible": result["eligible"],
                    "missed": result["missed"]}

        return self.db.run(tx)

    def _solve_in(self, c, now_slot):
        # 在事务连接上复用同一套求解逻辑：临时把 db.q/one 指向事务连接
        orig_q, orig_one = self.db.q, self.db.one
        try:
            self.db.q = lambda sql, args=(): [dict(r) for r in c.execute(sql, args)]
            self.db.one = lambda sql, args=(): (
                lambda rows: rows[0] if rows else None)(
                [dict(r) for r in c.execute(sql, args)])
            return self.solve_plan(now_slot)
        finally:
            self.db.q, self.db.one = orig_q, orig_one

    # ============================================================
    # 现场人工回执（幂等：cid 重送只入账一次）
    # ============================================================
    def _dup_receipt(self, cid):
        old = self.db.one("SELECT * FROM ev_receipts WHERE cid=?", (cid,))
        if old:
            return {"ok": True, "duplicate": True, "receipt": dict(old)}
        return None

    def plug(self, b):
        now_slot = slot_of(b["now"])
        cid = b.get("cid") or new_id("rcpt")
        dup = self._dup_receipt(cid)
        if dup:
            return dup
        vid, sid = b["vehicle"], b["spot_id"]
        if not self.db.one("SELECT id FROM ev_vehicles WHERE id=?", (vid,)):
            raise Reject("未知车辆：%s" % vid)
        if not self.db.one("SELECT id FROM ev_spots WHERE id=?", (sid,)):
            raise Reject("未知充电位：%s" % sid)

        def tx(c):
            self._bind(c)
            try:
                self._guard_vehicle_idle(c, vid, now_slot, "插枪")
                # 同车同位本时隙只能参与一次充电；同车/同位本时隙已有生效充电也拒绝
                self._guard_slot_free(c, vid, sid, now_slot)
                sess = self._pick_session(c, b, vid, sid, now_slot)
                rid = new_id("rcpt")
                c.execute("INSERT INTO ev_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (rid, cid, "plug", sess["id"], None, vid, sid, now_slot,
                           None, b["now"], b.get("detail", "")))
                release = b.get("release_slot") or sess["end_slot"]
                # 预计释放时刻只用于占位边界；缺拔枪回执时不提前释放
                c.execute("UPDATE ev_sessions SET status='plugged', end_slot=? "
                          "WHERE id=?", (max(release, now_slot + 1), sess["id"]))
                return {"ok": True, "receipt_id": rid, "session_id": sess["id"],
                        "planned_start": sess["start_slot"],
                        "planned_end": sess["end_slot"]}
            finally:
                self._unbind()

        return self.db.run(tx)

    def _bind(self, c):
        self._orig = (self.db.q, self.db.one)
        self.db.q = lambda sql, args=(): [dict(r) for r in c.execute(sql, args)]
        self.db.one = lambda sql, args=(): (
            lambda rows: rows[0] if rows else None)(
            [dict(r) for r in c.execute(sql, args)])

    def _unbind(self):
        self.db.q, self.db.one = self._orig

    def _pick_session(self, c, b, vid, sid, now_slot):
        q = ("SELECT * FROM ev_sessions WHERE vehicle=? AND spot_id=? "
             "AND status IN ('planned','plugged') ORDER BY start_slot, id")
        rows = [dict(r) for r in c.execute(q, (vid, sid))]
        if b.get("session_id"):
            hit = next((r for r in rows if r["id"] == b["session_id"]), None)
            if not hit:
                raise Reject("会话 %s 不存在或不可插枪（车 %s/位 %s）"
                             % (b["session_id"], vid, sid))
            sess = hit
        else:
            live = [r for r in rows if r["start_slot"] <= now_slot < r["end_slot"]]
            if not live:
                raise Reject("车 %s 与充电位 %s 在时隙 %d 没有处于约定时段内的已发布充电安排"
                             % (vid, sid, now_slot))
            sess = live[0]
        if sess["status"] == "plugged":
            raise Reject("会话 %s 已插枪，不能重复插枪" % sess["id"])
        if not (sess["start_slot"] <= now_slot < sess["end_slot"]):
            raise Reject("插枪时刻 %d 不在会话 %s 的约定时隙 %d..%d 内"
                         % (now_slot, sess["id"], sess["start_slot"], sess["end_slot"]))
        return sess

    def _guard_vehicle_idle(self, c, vid, now_slot, action):
        # 已发车未返场 → 车不在场
        deps = [dict(r) for r in c.execute(
            "SELECT * FROM ev_receipts WHERE kind='departure' AND vehicle=?", (vid,))]
        rets = {dict(r)["trip_id"] for r in c.execute(
            "SELECT * FROM ev_receipts WHERE kind='return' AND vehicle=?", (vid,))}
        for d in deps:
            if d["trip_id"] not in rets:
                raise Reject("%s被拒：车辆 %s 已随班次 %s 发车且未登记实际返场"
                             % (action, vid, d["trip_id"]))
        # 本时隙已有生效充电会话
        for r in c.execute(
                "SELECT s.* FROM ev_sessions s WHERE s.vehicle=? AND s.status='plugged' "
                "AND s.start_slot <= ? AND s.end_slot > ?", (vid, now_slot, now_slot)):
            raise Reject("%s被拒：车辆 %s 在时隙 %d 已有进行中的充电会话 %s"
                         % (action, vid, now_slot, dict(r)["id"]))

    def _guard_slot_free(self, c, vid, sid, now_slot):
        for r in c.execute(
                "SELECT * FROM ev_reservations WHERE spot_id=? "
                "AND start_slot <= ? AND end_slot > ?", (sid, now_slot, now_slot)):
            raise Reject("充电位 %s 时隙 %d 已被外部预约 %s 占用"
                         % (sid, now_slot, dict(r)["id"]))
        for r in c.execute(
                "SELECT * FROM ev_sessions WHERE spot_id=? AND status='plugged' "
                "AND start_slot <= ? AND end_slot > ?", (sid, now_slot, now_slot)):
            row = dict(r)
            raise Reject("充电位 %s 时隙 %d 已有会话 %s（车 %s）插枪占用"
                         % (sid, now_slot, row["id"], row["vehicle"]))

    def unplug(self, b):
        cid = b.get("cid") or new_id("rcpt")
        dup = self._dup_receipt(cid)
        if dup:
            return dup
        actual = _nonneg_int(b, "actual_energy", "本次实充电量")
        now_slot = slot_of(b["now"])

        def tx(c):
            self._bind(c)
            try:
                sess = self._find_live_session(c, b, now_slot)
                v = dict(next(c.execute("SELECT * FROM ev_vehicles WHERE id=?",
                                        (sess["vehicle"],))))
                # 充电后不得超出电池上限（按已确认电量累计核算）
                soc_now = self._confirmed_soc(c, sess["vehicle"], now_slot)
                if soc_now + actual > v["cap"]:
                    raise Reject("拔枪回执被拒：实充 %d 后电量 %d 超出电池上限 %d"
                                 % (actual, soc_now + actual, v["cap"]))
                rid = new_id("rcpt")
                c.execute("INSERT INTO ev_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (rid, cid, "unplug", sess["id"], None, sess["vehicle"],
                           sess["spot_id"], now_slot, actual, b["now"],
                           b.get("detail", "")))
                c.execute("UPDATE ev_sessions SET status='unplugged' WHERE id=?",
                          (sess["id"],))
                return {"ok": True, "receipt_id": rid, "session_id": sess["id"],
                        "actual_energy": actual,
                        "soc": self._confirmed_soc(c, sess["vehicle"], now_slot)}
            finally:
                self._unbind()

        return self.db.run(tx)

    def _find_live_session(self, c, b, now_slot):
        if b.get("session_id"):
            r = c.execute("SELECT * FROM ev_sessions WHERE id=?",
                          (b["session_id"],)).fetchone()
            if not r:
                raise Reject("未知充电会话：%s" % b["session_id"])
            sess = dict(r)
        else:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM ev_sessions WHERE vehicle=? AND status='plugged' "
                "ORDER BY start_slot, id", (b["vehicle"],))]
            if not rows:
                raise Reject("车辆 %s 没有进行中的插枪会话，无法拔枪" % b["vehicle"])
            sess = rows[0]
        if sess["status"] != "plugged":
            raise Reject("会话 %s 当前状态 %s，无需拔枪" % (sess["id"], sess["status"]))
        if now_slot < sess["start_slot"]:
            raise Reject("拔枪时刻早于插枪时隙")
        return sess

    def _confirmed_soc(self, c, vid, now_slot):
        """只按已确认回执核算的当前电量（unplug 到账、departure 扣电）。"""
        v = dict(next(c.execute("SELECT * FROM ev_vehicles WHERE id=?", (vid,))))
        soc = v["initial_soc"]
        for r in c.execute(
                "SELECT r.* FROM ev_receipts r JOIN ev_sessions s "
                "ON r.session_id=s.id WHERE r.kind='unplug' AND s.vehicle=?", (vid,)):
            soc += dict(r)["actual_energy"]
        for r in c.execute("SELECT * FROM ev_receipts WHERE kind='departure' "
                           "AND vehicle=?", (vid,)):
            soc -= dict(r)["actual_energy"]
        return max(0, min(soc, v["cap"]))

    # ============================================================
    # 纳管班次实际发车 / 返场（只经协调台）
    # ============================================================
    def depart(self, b, insert_fact=None):
        now_slot = slot_of(b["now"])
        cid = b.get("cid") or new_id("rcpt")
        dup = self._dup_receipt(cid)
        if dup:
            return dup
        tid = b["trip_id"]
        trip = self.db.one("SELECT * FROM ev_trips WHERE id=?", (tid,))
        if not trip:
            raise Reject("未知纳管班次：%s（未纳管班次沿用现有站台流程）" % tid)

        def tx(c):
            self._bind(c)
            try:
                old = c.execute(
                    "SELECT * FROM ev_receipts WHERE kind='departure' AND trip_id=?",
                    (tid,)).fetchone()
                if old:
                    raise Reject("班次 %s 已登记实际发车（发车事实不可重复）" % tid)
                if not (trip["depart_slot"] <= now_slot):
                    raise Reject("发车被拒：当前时隙 %d 早于班次 %s 的约定发车时隙 %d"
                                 % (now_slot, tid, trip["depart_slot"]))
                # 发车必须在约定时隙（含起点不含终点的单时隙窗口）
                if now_slot != trip["depart_slot"]:
                    raise Reject(
                        "发车被拒：当前时隙 %d 不是班次 %s 的约定发车时隙 %d"
                        % (now_slot, tid, trip["depart_slot"]))
                self._guard_vehicle_idle(c, trip["vehicle"], now_slot, "发车")
                soc = self._confirmed_soc(c, trip["vehicle"], now_slot)
                if soc < trip["energy"]:
                    raise Reject(
                        "发车被拒：车辆 %s 已确认电量 %d 不足以跑完全程（需 %d，缺口 %d）"
                        % (trip["vehicle"], soc, trip["energy"],
                           trip["energy"] - soc))
                rid = new_id("rcpt")
                c.execute("INSERT INTO ev_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (rid, cid, "departure", None, tid, trip["vehicle"], None,
                           now_slot, trip["energy"], b["now"], b.get("detail", "")))
                # 成功才扣电；同一条发车事实供现有接驳流程使用
                fact_id = None
                if insert_fact is not None:
                    fact_id = insert_fact(c, trip, now_slot, b["now"])
                return {"ok": True, "receipt_id": rid, "fact_id": fact_id,
                        "trip_id": tid, "vehicle": trip["vehicle"],
                        "soc_before": soc, "soc_after": soc - trip["energy"]}
            finally:
                self._unbind()

        return self.db.run(tx)

    def vehicle_return(self, b, insert_fact=None):
        now_slot = slot_of(b["now"])
        cid = b.get("cid") or new_id("rcpt")
        dup = self._dup_receipt(cid)
        if dup:
            return dup
        tid = b["trip_id"]
        trip = self.db.one("SELECT * FROM ev_trips WHERE id=?", (tid,))
        if not trip:
            raise Reject("未知纳管班次：%s" % tid)

        def tx(c):
            self._bind(c)
            try:
                dep = c.execute(
                    "SELECT * FROM ev_receipts WHERE kind='departure' AND trip_id=?",
                    (tid,)).fetchone()
                if not dep:
                    raise Reject("返场被拒：班次 %s 尚未登记实际发车" % tid)
                old = c.execute(
                    "SELECT * FROM ev_receipts WHERE kind='return' AND trip_id=?",
                    (tid,)).fetchone()
                if old:
                    raise Reject("班次 %s 已登记实际返场（回执不可重复）" % tid)
                if now_slot < dict(dep)["slot"]:
                    raise Reject("返场时刻早于发车时刻")
                rid = new_id("rcpt")
                c.execute("INSERT INTO ev_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (rid, cid, "return", None, tid, trip["vehicle"], None,
                           now_slot, None, b["now"], b.get("detail", "")))
                fact_id = None
                if insert_fact is not None:
                    fact_id = insert_fact(c, trip, now_slot, b["now"])
                return {"ok": True, "receipt_id": rid, "fact_id": fact_id,
                        "trip_id": tid, "vehicle": trip["vehicle"]}
            finally:
                self._unbind()

        return self.db.run(tx)

    # ============================================================
    # 看板（重启后仍可核对实际占用、电量与当前安排）
    # ============================================================
    def board(self, now):
        now_slot = slot_of(now)
        vehicles, spots, trips, reservations, sessions, receipts = self._load()
        busy = self._vehicle_busy_intervals(receipts, trips)
        veh_out = []
        for vid, ivs in busy.items():
            for a, e in ivs:
                veh_out.append({"vehicle": vid, "from_slot": a, "to_slot": e})
        trip_view = []
        departed = {r["trip_id"] for r in receipts if r["kind"] == "departure"}
        returned = {r["trip_id"] for r in receipts if r["kind"] == "return"}
        for t in sorted(trips.values(), key=lambda x: (x["depart_slot"], x["id"])):
            proj = self.soc_at_slot(t["vehicle"], t["depart_slot"], now_slot,
                                    (vehicles, spots, trips, reservations,
                                     sessions, receipts))
            confirmed = self.confirmed_soc_at_slot(
                t["vehicle"], t["depart_slot"],
                (vehicles, spots, trips, reservations, sessions, receipts))
            trip_view.append({
                "trip_id": t["id"], "vehicle": t["vehicle"],
                "depart_slot": t["depart_slot"], "return_slot": t["return_slot"],
                "energy": t["energy"],
                "departed": t["id"] in departed, "returned": t["id"] in returned,
                "eligible": t["id"] not in departed and t["depart_slot"] > now_slot,
                "projected_soc_at_depart": proj,
                "confirmed_soc_at_depart": confirmed,
                "ready_by_projection": proj >= t["energy"],
                "ready_by_confirmed": confirmed >= t["energy"]})
        sess_view = []
        for s in sessions:
            actual = self._confirmed_charge(s, receipts)
            sess_view.append({
                "id": s["id"], "plan_id": s["plan_id"], "vehicle": s["vehicle"],
                "spot_id": s["spot_id"], "start_slot": s["start_slot"],
                "end_slot": s["end_slot"], "plan_energy": s["plan_energy"],
                "status": s["status"], "confirmed_energy": actual,
                "occupying_now": (s["status"] == "plugged"
                                  and s["start_slot"] <= now_slot < s["end_slot"]),
                "overdue_open": (s["status"] == "plugged"
                                 and now_slot >= s["end_slot"])})
        return {
            "now": now, "now_slot": now_slot,
            "vehicles": [{"id": vid, "initial_soc": v["initial_soc"],
                          "capacity": v["cap"],
                          "projected_soc": self.projected_soc(
                              vid, now_slot, (vehicles, spots, trips, reservations,
                                              sessions, receipts)),
                          "confirmed_soc": self._confirmed_soc_static(vid),
                          "away": any(i["vehicle"] == vid for i in veh_out)}
                         for vid, v in sorted(vehicles.items())],
            "spots": [{"id": sid, "per_slot": s["per_slot"],
                       "reserved_slots": sorted(
                           sl for r in reservations if r["spot_id"] == sid
                           for sl in range(r["start_slot"], r["end_slot"]))}
                      for sid, s in sorted(spots.items())],
            "trips": trip_view,
            "reservations": reservations,
            "sessions": sess_view,
            "vehicles_away": veh_out,
            "receipts": receipts,
            "plan_log": self.db.q("SELECT * FROM ev_plan_log ORDER BY rowid")}

    def _confirmed_soc_static(self, vid):
        row = self.db.one("SELECT * FROM ev_vehicles WHERE id=?", (vid,))
        if not row:
            return None
        soc = row["initial_soc"]
        for r in self.db.q(
                "SELECT r.actual_energy e FROM ev_receipts r JOIN ev_sessions s "
                "ON r.session_id=s.id WHERE r.kind='unplug' AND s.vehicle=?", (vid,)):
            soc += r["e"]
        for r in self.db.q("SELECT actual_energy e FROM ev_receipts "
                           "WHERE kind='departure' AND vehicle=?", (vid,)):
            soc -= r["e"]
        return max(0, min(soc, row["cap"]))
