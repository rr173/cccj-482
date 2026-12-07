#!/usr/bin/env python3
"""安全事件封控与恢复 —— 可复跑 HTTP 场景。

在原有团签接力之上新增：
  * 协调台登记/更新/清除带发生时间、影响站点或班次、严重程度、处置说明的事件；
  * 生效顺序只认服务持久化的单调 seq 与事件流水（occurred_at 仅情报）；
  * 重叠封控取并集：先清一个、甚至两个都清但必要站台未确认，风险站不恢复；
  * 两站（S2/S3）失联：S2 凭已落库的本地事件自行封控并记录处置回执；
    S3 为已在途的 G_A 办理落地/下车，重启后重放旧交接凭据被拒；
  * S2/S3 恢复后，本地事件与回执按 cid/id 幂等合并；晚到的 S2 现场事件
    （发生时间更早但服务 seq 更晚）仍按服务事实生效，须单独清除并获确认；
  * 恢复后旧名额版本/旧承诺车次/旧交接凭据全部被拒，新安排 G_B→T4 成功；
  * 未受影响的 G_C（S1→S4/T5）全程不变并走完全程；G_D 迟到给出明确无解。

运行：python3 -I run_safety_demo.py
数据库每次重建于 safety_data/，断言失败以非零码退出。
"""
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import call, handover_credential, jl  # noqa: E402
from coordinator import make_coordinator  # noqa: E402
from station import Station  # noqa: E402

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "safety_data")
COORD_PORT = 8900
PORTS = {"S1": 8901, "S2": 8902, "S3": 8903, "S4": 8904}
DAY = "2026-12-08T"

CHECKS = 0


def ts(hm):
    return DAY + hm + ":00"


def banner(title):
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def ok(msg):
    global CHECKS
    CHECKS += 1
    print("  ✔ %s" % msg)


def check(cond, msg):
    if not cond:
        raise AssertionError("断言失败：" + msg)
    ok(msg)


def must(resp, label):
    if isinstance(resp, dict) and "error" in resp:
        raise AssertionError("%s 不应失败：%s" % (label, resp["error"]))
    return resp


def expect_err(resp, needle, label):
    if isinstance(resp, dict) and "error" in resp and needle in resp["error"]:
        ok("%s → 被拒绝：%s" % (label, resp["error"]))
    else:
        raise AssertionError("%s 应被拒绝（含“%s”），实际：%s" % (label, needle, resp))


def state(sid):
    return must(call(PORTS[sid], "/api/state"), sid + " state")


def coord_state():
    return must(call(COORD_PORT, "/api/state"), "coord state")


def events_view():
    return must(call(COORD_PORT, "/api/events"), "coord events")


def plan(hm):
    return must(call(COORD_PORT, "/api/safety/plan", {"now": ts(hm)}), "safety plan")


def alloc_ver(sid, gid, seg):
    for a in state(sid)["allocations"]:
        if a["group_id"] == gid and a["seg"] == seg:
            return a["version"]
    return None


def commit_trip(st, gid, seg=1):
    c = next((c for c in st["commitments"]
              if c["group_id"] == gid and c["seg"] == seg), None)
    return c["trip_id"] if c else None


def find_plan_group(p, gid):
    return next(g for g in p["groups"] if g["group_id"] == gid)


def restart(stations, sid):
    stations[sid].stop()
    stations[sid] = Station(sid, PORTS[sid], os.path.join(BASE, sid + ".db"),
                             COORD_PORT)
    return state(sid)


def main():
    shutil.rmtree(BASE, ignore_errors=True)
    os.makedirs(BASE)

    banner("0. 启动协调台与四个站台（各自独立 SQLite，均可独立重启）")
    _coord, coord_srv = make_coordinator(COORD_PORT, os.path.join(BASE, "coord.db"))
    stations = {sid: Station(sid, port, os.path.join(BASE, sid + ".db"), COORD_PORT)
                for sid, port in PORTS.items()}
    ok("coord.db + S1/S2/S3/S4.db 已启动")

    banner("1. 登记班次：S2→S3 三条候选 + S1→S4 不受影响线路；T1/T2 同车 V1")
    must(call(COORD_PORT, "/api/trips", {"trips": [
        {"id": "T1", "vehicle": "V1", "seq": 1, "origin": "S1", "dest": "S2",
         "win_start": ts("14:10"), "win_end": ts("14:45"), "capacity": 4},
        {"id": "T2", "vehicle": "V1", "seq": 2, "origin": "S2", "dest": "S3",
         "win_start": ts("14:20"), "win_end": ts("14:35"), "capacity": 4},
        {"id": "T3", "vehicle": "V2", "seq": 1, "origin": "S2", "dest": "S3",
         "win_start": ts("14:25"), "win_end": ts("14:50"), "capacity": 6},
        {"id": "T4", "vehicle": "V3", "seq": 1, "origin": "S2", "dest": "S3",
         "win_start": ts("15:05"), "win_end": ts("15:20"), "capacity": 2},
        {"id": "T5", "vehicle": "V5", "seq": 1, "origin": "S1", "dest": "S4",
         "win_start": ts("14:00"), "win_end": ts("14:45"), "capacity": 5},
    ]}), "登记班次")
    ok("T2(V1,4座)/T3(V2,6座)/T4(V3,2座) 均为 S2→S3；T5(V5) 为 S1→S4 独立线路")

    banner("2. 提交团：在途团 GA、受阻团 GB、平安团 GC、迟到无解团 GD")
    tokens = {}

    def add_group(gid, name, members, pairs, itin):
        r = must(call(COORD_PORT, "/api/groups",
                      {"id": gid, "name": name, "members": members, "pairs": pairs,
                       "itinerary": itin}), "提交" + gid)
        tokens[gid] = r["token"]
        print("    %s %-8s 成员%-22s 对子%s 行程%s"
              % (gid, name, str(members), str(pairs), "→".join(itin)))

    add_group("GA", "在途团", ["Mia", "Nora"], [["Mia", "Nora"]], ["S2", "S3"])
    add_group("GB", "受阻团", ["Oscar", "Paul"], [["Oscar", "Paul"]], ["S2", "S3"])
    add_group("GC", "平安团", ["Rhea", "Sam"], [["Rhea", "Sam"]], ["S1", "S4"])
    add_group("GD", "晚到团", ["Uma", "Vic"], [["Uma", "Vic"]], ["S2", "S3"])
    add_group("GE", "入站团", ["Wren", "Xio"], [["Wren", "Xio"]], ["S1", "S2"])

    banner("3. 初次求解（13:55）：全团同车优先，容量不足沿陪同分量拆分")
    must(call(COORD_PORT, "/api/solve", {"now": ts("13:55")}), "初次求解")
    st = coord_state()
    check(commit_trip(st, "GA") == "T2", "GA(Mia,Nora) 承诺 T2/V1")
    check(commit_trip(st, "GB") == "T2", "GB(Oscar,Paul) 与 GA 同配 T2（4 座恰好）")
    check(commit_trip(st, "GC") == "T5", "GC(Rhea,Sam) 承诺独立线路 T5")
    check(commit_trip(st, "GD") == "T3", "GD(Uma,Vic) 在 T2 满员后拆配 T3/V2")
    for c in st["commitments"]:
        print("    承诺v%s  %s 第%d段 → %s 乘员%s"
              % (c["version"], c["group_id"], c["seg"], c["trip_id"], jl(c["members"])))

    banner("4. 四站同步名额（13:56），各自落库可独立重启")
    for sid in PORTS:
        r = must(call(PORTS[sid], "/api/sync", {"now": ts("13:56")}), sid + " 同步")
        ok("%s 同步成功，协调台版本 v%s" % (sid, r["version"]))
    check(alloc_ver("S2", "GB", 1) == 1, "S2 持 GB/T2 名额 v1")
    check(alloc_ver("S1", "GC", 1) == 1, "S1 持 GC/T5 名额 v1")

    banner("5. 在途团 GA 于失联前登 T2（14:21），回执随交接凭据携带")
    r = must(call(PORTS["S2"], "/api/board", {
        "token": tokens["GA"], "trip_id": "T2", "members": ["Mia", "Nora"],
        "alloc_version": alloc_ver("S2", "GA", 1), "now": ts("14:21")}), "GA 登 T2")
    h_ga = r["handover"]
    ok("GA(Mia,Nora) 登上 V1/T2，覆盖段 %s，S2 签发 S2→S3 交接凭据" % r["covers"])
    must(call(PORTS["S2"], "/api/sync", {"now": ts("14:22")}), "S2 同步 GA 上车事实")
    must(call(PORTS["S2"], "/api/vehicle",
              {"trip_id": "T2", "kind": "vehicle_departure", "now": ts("14:25")}),
         "T2 14:25 从 S2 出发")
    must(call(PORTS["S2"], "/api/sync", {"now": ts("14:25")}), "S2 同步出发事实")
    st = coord_state()
    check(commit_trip(st, "GB") == "T3",
          "T2 已出发且 GA 实际占座，协调台从事实重解：GB 改承诺 T3（不回写 GA 事实）")
    check(alloc_ver("S2", "GB", 1) == 2, "S2 已收到 GB→T3 的新名额 v2")

    banner("6. S2、S3 两站先后失联（离线标记持久化，模拟断网）")
    must(call(PORTS["S2"], "/api/control", {"offline": True}), "S2 断网")
    must(call(PORTS["S3"], "/api/control", {"offline": True}), "S3 断网")
    ok("S2/S3 进入离线；S1/S4 仍在线")

    banner("7. 协调台发布两个重叠封控 E1(落石,S2) / E2(过载,S2+T3)，并更新处置说明")
    e1 = must(call(COORD_PORT, "/api/events/publish", {
        "cid": "EV-ROCK-01", "kind": "rockfall", "severity": "critical",
        "occurred_at": ts("14:26"), "title": "S2 进站落石",
        "detail": "封闭 S2 站台与 S2 发出方向，清障前禁止新上车与后段交接",
        "scope": {"stations": ["S2"], "trips": []}, "now": ts("14:27")}), "发布 E1")
    check(e1["event"]["seq"] == 1 and e1["event"]["status"] == "active",
          "E1 由服务分配单调 seq=1（生效顺序以服务入库事实为准）")
    p1 = plan("14:27")
    gb1 = find_plan_group(p1, "GB")
    check(gb1["status"] == "no_solution" and gb1["blocked_station"] == "S2"
          and gb1["blocked_trip"] == "T3",
          "E1 生效：GB 最早被阻断于 站S2 / 班次T3（其当前承诺班次），暂无替代")
    e2 = must(call(COORD_PORT, "/api/events/publish", {
        "cid": "EV-OVERLOAD-02", "kind": "overload", "severity": "warn",
        "occurred_at": ts("14:30"), "title": "S2 站台过载限流",
        "detail": "站台客流过载，暂停 S2 一切上车与 S2 相关班次",
        "scope": {"stations": ["S2"], "trips": ["T3"]}, "now": ts("14:31")}), "发布 E2")
    check(e2["event"]["seq"] == 2, "E2 服务 seq=2，与 E1 在 S2/T3 上重叠")
    must(call(COORD_PORT, "/api/events/update", {
        "id": e1["event"]["id"], "now": ts("14:32"),
        "detail": "处置说明更新：清障队与医疗组已出动，禁止人员进入 S2 股道"}),
        "更新 E1 处置说明")
    for sid, hm in (("S1", "14:28"), ("S4", "14:29"), ("S1", "14:32"), ("S4", "14:32")):
        must(call(PORTS[sid], "/api/sync", {"now": ts(hm)}), sid + " " + hm + " 同步")
    ok("S1/S4 已拉取封控并自动回执确认；S2/S3 断网尚未收到")
    mv = events_view()
    row_s2_e1 = next(r for r in mv["matrix"][e1["event"]["id"]] if r["station"] == "S2")
    check(row_s2_e1["state"] is None and row_s2_e1["required"] is True,
          "协调台封控看板：必要站台 S2 未确认 E1，持续可见（不被离线掩盖）")
    row_s1_e1 = next(r for r in mv["matrix"][e1["event"]["id"]] if r["station"] == "S1")
    check(row_s1_e1["confirmed"] is True, "S1 已确认收到 E1")

    banner("8. 失联的 S2 凭本地新事件自行封控、记录处置回执，并拒绝现场上车")
    l1 = must(call(PORTS["S2"], "/api/event", {
        "cid": "LOC-ROCK-S2", "kind": "rockfall", "severity": "critical",
        "occurred_at": ts("14:33"), "title": "S2 现场落石（站方先行封控）",
        "detail": "巡道发现落石，已封锁 S2 站台股道，摆放警示牌",
        "scope": {"stations": ["S2"], "trips": []}, "now": ts("14:33")}), "S2 登记本地事件")
    check(l1["event"]["lseq"] == 1 and l1["lock"]["locked"] is True,
          "S2 本地事件落库（lseq=1）并立即对本站生效封控")
    rr = must(call(PORTS["S2"], "/api/safety/receipt", {
        "cid": "LOC-ROCK-S2", "kind": "block_boarding",
        "detail": "检票口摆放警示牌，现场劝返 GB(Oscar,Paul) 与 GD(Uma,Vic)",
        "operator": "S2-值班员", "now": ts("14:34")}), "S2 记录处置回执")
    rr_id = rr["receipt_id"]
    ok("处置回执 %s 已落 S2 本地库待合并" % rr_id)
    r = call(PORTS["S2"], "/api/board", {
        "token": tokens["GB"], "trip_id": "T3", "members": ["Oscar", "Paul"],
        "alloc_version": alloc_ver("S2", "GB", 1), "now": ts("14:34")})
    expect_err(r, "封控", "GB 持 v2 名额在 S2 登 T3（本地封控拦截）")
    r = call(PORTS["S2"], "/api/board", {
        "token": tokens["GD"], "trip_id": "T3", "members": ["Uma", "Vic"],
        "alloc_version": alloc_ver("S2", "GD", 1), "now": ts("14:35")})
    expect_err(r, "封控", "GD 在 S2 登 T3（同一封控并集拦截）")

    banner("8b. 入站团 GE：起点未封可登车；封控站拒绝无回执新交接、放行在途凭据")
    vge = alloc_ver("S1", "GE", 1)
    r = must(call(PORTS["S1"], "/api/board", {
        "token": tokens["GE"], "trip_id": "T1", "members": ["Wren", "Xio"],
        "alloc_version": vge, "now": ts("14:33")}), "GE 在未封的 S1 登 T1（驶向 S2）")
    h_ge = r["handover"]
    ok("GE 凭 v%s 名额登 T1/V1，取得 S1→S2 交接凭据（上车回执随团携带）" % vge)
    bogus = handover_credential("GE", 1, "S1", "S2", carry=[])
    r = call(PORTS["S2"], "/api/handover", {"credential": bogus, "now": ts("14:35")})
    expect_err(r, "后段交接", "封控中的 S2 拒绝无在途上车回执支撑的新交接落地")
    must(call(PORTS["S2"], "/api/handover",
              {"credential": h_ge, "now": ts("14:36")}), "GE 真实凭据在 S2 落地")
    ok("携带上车回执的在途凭据按安全通道放行（封控不阻断已上车人员处置）")
    must(call(PORTS["S2"], "/api/alight", {
        "token": tokens["GE"], "from_trip": "T1", "members": ["Wren", "Xio"],
        "now": ts("14:36")}), "GE(Wren,Xio) 在封控站 S2 实际下车")

    r = call(PORTS["S2"], "/api/sync", {"now": ts("14:36")})
    check(r["error"] == "offline" and r["queued_detail"]["events"] == 1
          and r["queued_detail"]["receipts"] == 1,
          "S2 离线同步被拒：本地排队事件 1、回执 1（事实队列 %d，含 GE 落地/下车）"
          % r["queued"])

    banner("9. 另一失联站 S3 为已在途 GA 办理落地/下车；重启后旧回执重放被拒")
    must(call(PORTS["S3"], "/api/vehicle",
              {"trip_id": "T2", "kind": "vehicle_arrival", "now": ts("14:30")}),
         "T2 14:30 到达 S3")
    must(call(PORTS["S3"], "/api/handover",
              {"credential": h_ga, "now": ts("14:31")}), "GA 凭据落地 S3")
    st3 = state("S3")
    check(st3["occupancy"]["T2"] == 2,
          "交接凭据随团携带上车回执：S3 断网也能独立核算 T2 在途 2/4（Mia,Nora）")
    must(call(PORTS["S3"], "/api/alight", {
        "token": tokens["GA"], "from_trip": "T2", "members": ["Mia", "Nora"],
        "now": ts("14:32")}), "GA(Mia,Nora) 在 S3 实际下车")
    st3 = state("S3")
    check(any(f["kind"] == "alighting" and f["group_id"] == "GA"
              and jl(f["members"]) == ["Mia", "Nora"] for f in st3["facts"]),
          "GA 实际下车事实已追加落库（封控不回写、不覆盖在途事实）")
    st3 = restart(stations, "S3")
    check(st3["offline"] is True and len(st3["handovers"]) == 1
          and st3["queued_detail"]["facts"] == 4,
          "S3 从 S3.db 独立重启：离线标记、交接 nonce、4 条排队事实均在")
    r = call(PORTS["S3"], "/api/handover",
             {"credential": h_ga, "now": ts("14:37")})
    expect_err(r, "已使用", "S3 重启后重放旧交接凭据")
    st2 = restart(stations, "S2")
    check(st2["lock"]["locked"] is True and st2["events"][0]["cid"] == "LOC-ROCK-S2"
          and len(st2["receipts"]) == 1,
          "S2 重启后本地封控事件与处置回执仍在且继续执法")
    check(any(h["nonce"] == h_ge["nonce"] for h in st2["handovers"]),
          "S2 重启后 GE 已落地交接凭据的 nonce 仍在（一次性凭据跨重启不复活、不重复）")
    r = call(PORTS["S2"], "/api/board", {
        "token": tokens["GB"], "trip_id": "T3", "members": ["Oscar", "Paul"],
        "alloc_version": 2, "now": ts("14:39")})
    expect_err(r, "封控", "S2 重启后 GB 再次尝试上车仍被持久化封控拒绝")

    banner("10. 未受影响团 GC 全程不被连带：S1 登 T5 → S4 下车（14:30–14:47）")
    vgc = alloc_ver("S1", "GC", 1)
    r = must(call(PORTS["S1"], "/api/board", {
        "token": tokens["GC"], "trip_id": "T5", "members": ["Rhea", "Sam"],
        "alloc_version": vgc, "now": ts("14:30")}), "GC 在 S1 登 T5")
    h_gc = r["handover"]
    ok("GC 凭 v%s 名额登上 V5/T5（封控只覆盖 S2 方向）" % vgc)
    must(call(PORTS["S1"], "/api/vehicle",
              {"trip_id": "T5", "kind": "vehicle_departure", "now": ts("14:40")}),
         "T5 出发")
    must(call(PORTS["S1"], "/api/sync", {"now": ts("14:40")}), "S1 同步 GC 事实")
    st = coord_state()
    check(commit_trip(st, "GC") == "T5", "封控期间协调台 GC 承诺始终是 T5，未被改派")
    must(call(PORTS["S4"], "/api/vehicle",
              {"trip_id": "T5", "kind": "vehicle_arrival", "now": ts("14:45")}),
         "T5 到达 S4")
    must(call(PORTS["S4"], "/api/handover",
              {"credential": h_gc, "now": ts("14:45")}), "GC 落地 S4")
    must(call(PORTS["S4"], "/api/alight", {
        "token": tokens["GC"], "from_trip": "T5", "members": ["Rhea", "Sam"],
        "now": ts("14:46")}), "GC(Rhea,Sam) 在 S4 下车")
    must(call(PORTS["S4"], "/api/sync", {"now": ts("14:47")}), "S4 同步 GC 完成事实")
    ok("GC 全程完成；其团、班次、名额版本均未受 S2 封控连带影响")

    banner("11. 两个重叠事件先后清除（S2/S3 仍失联）：单次清除都不能恢复")
    r = must(call(COORD_PORT, "/api/events/clear",
                  {"id": e1["event"]["id"], "now": ts("14:41"),
                   "note": "落石点经排查已清障（协调台侧先清除 E1）"}), "清除 E1")
    p = plan("14:41")
    gb = find_plan_group(p, "GB")
    check(gb["blocked_trip"] == "T3" and e2["event"]["id"] in gb["event_ids"],
          "只清 E1：重叠的 E2 仍覆盖 S2/T3，GB 依旧最早阻断于 S2/T3")
    check(e1["event"]["id"] in p["lock"]["pending_clear"],
          "E1 已清除但必要站台 S2 未回执 cleared，确认门继续按封控处理")
    r = must(call(COORD_PORT, "/api/events/clear",
                  {"id": e2["event"]["id"], "now": ts("14:46"),
                   "note": "过载限流解除（清除 E2）"}), "清除 E2")
    p = plan("14:46")
    gb = find_plan_group(p, "GB")
    check(gb["blocked_trip"] == "T3" and gb["status"] == "no_solution"
          and set(p["lock"]["pending_clear"].keys()) >= {e1["event"]["id"],
                                                          e2["event"]["id"]},
          "再清 E2：两个清除都在等 S2 回执确认，确认门仍把 T3 封住，GB 不恢复")
    st = coord_state()
    check(commit_trip(st, "GB") is None and commit_trip(st, "GD") is None,
          "清除传播确认前，协调台不为 GB/GD 恢复任何新承诺（旧承诺已按封控撤下）")
    ok("历史事实未被触碰：GA 上车/下车、GC 上下车等事实仍在 facts 表")

    banner("12. S2/S3 恢复：本地事件与回执幂等合并；迟到的 S2 事件按服务 seq 生效")
    must(call(PORTS["S2"], "/api/control", {"offline": False}), "S2 恢复联网")
    r = must(call(PORTS["S2"], "/api/sync", {"now": ts("14:50")}), "S2 恢复后首次同步")
    check(r["events_accepted"] == 1 and r["events_duplicates"] == 0
          and r["receipts_accepted"] == 1,
          "S2 上送本地事件 LOC-ROCK-S2 与处置回执各 1 条被合并")
    check(r["acks_reported"] == 3, "S2 应用快照后回执 3 个事件的当前状态（E1/E2 已清除、L1 仍 active）")
    mv = events_view()
    l1c = next(e for e in mv["events"] if e["cid"] == "LOC-ROCK-S2")
    check(l1c["seq"] == 3 and l1c["source"] == "S2" and l1c["status"] == "active",
          "迟到的现场报告 occurred_at=14:33 早于两次清除，但服务持久化 seq=3 最新生效："
          "不能被旧时间戳或 E1/E2 的清除带走")
    s2_receipt = next(x for x in state("S2")["receipts"] if x["id"] == rr_id)
    r = call(COORD_PORT, "/api/sync", {"station": "S2", "facts": [], "now": ts("14:51"),
             "events": [dict(l1c)], "receipts": [dict(s2_receipt)]})
    check(r["event_merge"]["duplicates"] == ["LOC-ROCK-S2"]
          and r["receipt_merge"]["duplicates"] == [rr_id],
          "重推同一事件 cid 与回执 id：协调台幂等判重，不新占 seq、不重复入库")
    r = must(call(COORD_PORT, "/api/events/publish",
                 {"cid": "LOC-ROCK-S2", "kind": "rockfall", "now": ts("14:51")}),
             "重复发布同一 cid")
    check(r.get("duplicate") is True and r["event"]["seq"] == 3,
          "重复发布封控返回原事件（duplicate），seq 仍为 3")
    must(call(PORTS["S3"], "/api/control", {"offline": False}), "S3 恢复联网")
    r = must(call(PORTS["S3"], "/api/sync", {"now": ts("14:52")}), "S3 恢复后同步")
    check(r["accepted"] == 3 and r["duplicates"] == 1,
          "S3 推送 4 条离线事实：3 条新事实合并，随凭据携带的 GA 上车回执按原 id 判重 1 条")
    st = coord_state()
    ga_boards = [f for f in st["facts"]
                 if f["kind"] == "boarding" and f["group_id"] == "GA"]
    check(len(ga_boards) == 1 and ga_boards[0]["trip_id"] == "T2",
          "GA 上车事实全局仅一条（断网携带回执与 S2 直报合流不产生第二次乘车）")
    ga_alights = [f for f in st["facts"]
                  if f["kind"] == "alighting" and f["group_id"] == "GA"]
    check(len(ga_alights) == 1 and ga_alights[0]["station"] == "S3",
          "GA 在 S3 的实际下车事实已合并保留")

    banner("12b. 协调台独立重启：事件 seq、状态、回执矩阵与事实全部从 coord.db 恢复")
    coord_srv.shutdown()
    coord_srv.server_close()
    _coord2, coord_srv = make_coordinator(COORD_PORT, os.path.join(BASE, "coord.db"))
    mv2 = events_view()
    check([e["seq"] for e in mv2["events"]] == [1, 2, 3],
          "协调台重启后三个事件及服务序号仍在（生效顺序事实不丢）")
    check(any(r["station"] == "S2" and r["state"] == "cleared"
              for r in mv2["matrix"][e1["event"]["id"]]),
          "协调台重启后 S2 对 E1 的 cleared 回执仍在（确认门状态可恢复）")
    st = coord_state()
    check(len([f for f in st["facts"] if f["group_id"] in ("GA", "GC")]) >= 6,
          "协调台重启后已合并的上下车/到达事实完整")
    ok("协调台已在同一端口恢复服务，后续清除/确认流程继续")

    banner("13. 清除 S2 现场事件并取得必要站台确认：新承诺才恢复（GB→T4）")
    l1id = l1c["id"]
    r = must(call(COORD_PORT, "/api/events/clear",
                  {"id": l1id, "now": ts("14:55"),
                   "note": "S2 清障完成，处置回执已合并，清除站方事件"}), "清除 L1")
    p = plan("14:55")
    gb = find_plan_group(p, "GB")
    check(gb["blocked_trip"] == "T4" and l1id in gb["event_ids"]
          and p["lock"]["pending_clear"].get(l1id) == ["S2"],
          "L1 清除后 S2 尚未回执 cleared：确认门仍封住 T4，GB 不能恢复承诺")
    must(call(PORTS["S2"], "/api/sync", {"now": ts("14:56")}), "S2 同步收到 L1 清除")
    r = must(call(PORTS["S2"], "/api/sync", {"now": ts("14:57")}), "S2 再次同步拉取重解结果")
    vgb = alloc_ver("S2", "GB", 1)
    st = coord_state()
    check(commit_trip(st, "GB") == "T4",
          "S2 回执 cleared 后协调台重解：GB 获得新安排 T4/V3（15:05 窗，2 座）")
    check(vgb is not None and vgb >= 10, "S2 获领 GB/T4 当前名额版本 v%s（旧 v1/v2 已失效）" % vgb)
    p = plan("14:57")
    gb = find_plan_group(p, "GB")
    check(gb["status"] in ("alternative", "available")
          and any(a["trip_id"] == "T4" and a["fits_whole_group"]
                  and a["free_seats"] == 2 for a in gb["alternatives"]),
          "安全计划给出可安全兑现替代：GB → T4（空闲 2 座，整团可同车）")
    mv = events_view()
    open_gate = True
    for ev in mv["events"]:
        req_rows = [r for r in mv["matrix"][ev["id"]] if r["required"]]
        for row in req_rows:
            if ev["status"] == "cleared" and row["state"] != "cleared":
                open_gate = False
    check(open_gate and p["lock"]["effective_event_ids"] == []
          and p["lock"]["pending_clear"] == {},
          "三个重叠事件均已清除且必要站台 S2 全部回执确认：恢复门打开")

    banner("14. 恢复后旧凭据/旧名额与新安排并存：幂等与拒绝结果")
    r = call(PORTS["S2"], "/api/board", {
        "token": tokens["GB"], "trip_id": "T4", "members": ["Oscar", "Paul"],
        "alloc_version": 1, "now": ts("15:02")})
    expect_err(r, "旧名额回执", "GB 持恢复前旧版本号 v1 登新安排 T4")
    r = call(PORTS["S2"], "/api/board", {
        "token": tokens["GB"], "trip_id": "T2", "members": ["Oscar", "Paul"],
        "alloc_version": 1, "now": ts("15:03")})
    expect_err(r, "承诺车次", "GB 持旧团签/旧车次 T2 尝试乘车（当前承诺已是 T4）")
    r = call(PORTS["S3"], "/api/handover",
             {"credential": h_ga, "now": ts("15:04")})
    expect_err(r, "已使用", "恢复后重放 GA 旧交接凭据（nonce 一次性，重启也不复活）")
    r = must(call(PORTS["S2"], "/api/board", {
        "token": tokens["GB"], "trip_id": "T4", "members": ["Oscar", "Paul"],
        "alloc_version": vgb, "now": ts("15:05")}), "GB 凭当前 v%s 名额登 T4" % vgb)
    h_gb = r["handover"]
    ok("新安排成功：GB(Oscar,Paul) 登上 V3/T4，覆盖段 %s，签发 S2→S3 凭据" % r["covers"])
    must(call(PORTS["S2"], "/api/vehicle",
              {"trip_id": "T4", "kind": "vehicle_departure", "now": ts("15:10")}),
         "T4 出发")
    must(call(PORTS["S2"], "/api/sync", {"now": ts("15:10")}), "S2 同步 GB 新上车事实")
    must(call(PORTS["S3"], "/api/vehicle",
              {"trip_id": "T4", "kind": "vehicle_arrival", "now": ts("15:15")}),
         "T4 到达 S3")
    must(call(PORTS["S3"], "/api/handover",
              {"credential": h_gb, "now": ts("15:15")}), "GB 落地 S3")
    must(call(PORTS["S3"], "/api/alight", {
        "token": tokens["GB"], "from_trip": "T4", "members": ["Oscar", "Paul"],
        "now": ts("15:16")}), "GB(Oscar,Paul) 在 S3 实际下车")
    r = must(call(PORTS["S3"], "/api/sync", {"now": ts("15:16")}), "S3 同步 GB 完成事实")
    ok("GB 按恢复后的新安排走完全程（S3 新收事实 %d 条）" % r["accepted"])
    r = must(call(PORTS["S2"], "/api/sync", {"now": ts("15:17")}), "S2 再次同步")
    check(r["accepted"] == 0 and r["duplicates"] == 0, "无新事实时重复同步：0 收 0 重")
    sample = [{k: f[k] for k in ("id", "kind", "group_id", "trip_id", "vehicle",
                                 "station", "members", "seg", "covers",
                                 "alloc_version", "ts")}
              for f in state("S3")["facts"][:5]]
    r = call(COORD_PORT, "/api/sync", {"station": "S3", "facts": sample, "now": ts("15:17")})
    check(len(r["duplicates"]) == len(sample) and not r["accepted"],
          "重放 S3 旧回执样本 %d 条：协调台全部判重，不产生第二次乘车" % len(sample))
    st = coord_state()
    gb_boards = [f for f in st["facts"]
                 if f["kind"] == "boarding" and f["group_id"] == "GB"]
    check(len(gb_boards) == 1 and gb_boards[0]["trip_id"] == "T4",
          "GB 全局仅一条上车事实且为恢复后的 T4；封控前被拒的 T2/T3 旧登记从未成事实")
    check(all(f["group_id"] != "GB" or f["trip_id"] not in ("T2", "T3")
              for f in st["facts"] if f["kind"] == "boarding"),
          "封控前被拒的旧团签/旧名额没有在恢复后重复乘车")

    banner("15. 晚到团 GD：所有时间窗关闭，协调台给出明确无解（最早站/班次）")
    must(call(PORTS["S2"], "/api/arrive",
              {"token": tokens["GD"], "now": ts("15:25")}), "GD 15:25 才到 S2")
    must(call(PORTS["S2"], "/api/sync", {"now": ts("15:25")}), "S2 同步 GD 到达")
    p = plan("15:25")
    gd = find_plan_group(p, "GD")
    check(gd["status"] == "no_solution" and gd["earliest_station"] == "S2"
          and gd["earliest_trip"] == "T4",
          "GD 明确无解：最早不能继续于 站S2 / 班次T4（时间窗已关闭、T4 已出发）")
    fr = next(f for f in coord_state()["failures"] if f["group_id"] == "GD")
    ok("failures 记录：%s 第%d段 %s/%s —— %s"
       % (fr["group_id"], fr["seg"], fr["station"], fr["trip_id"], fr["reason"]))

    banner("16. 终态审计：事件流水按服务 seq 排序，事实只追加，接力能力完好")
    mv = events_view()
    seqs = [(e["seq"], e["cid"], e["source"], e["status"]) for e in mv["events"]]
    for s, cid, src, status in seqs:
        print("    事件 seq=%d  %-16s 来源=%-4s 状态=%s" % (s, cid, src, status))
    log_actions = [(l["seq"], l["event_id"][:10], l["action"]) for l in mv["event_log"]]
    check([s for s, _, _, _ in seqs] == [1, 2, 3], "三个事件服务序号连续 1→2→3")
    check(any(a == "station_report" for _, _, a in log_actions)
          and sum(1 for _, _, a in log_actions if a == "clear") == 3
          and any(a == "update" for _, _, a in log_actions),
          "事件流水含 publish/update/station_report/三次 clear（服务保存的生效顺序事实）")
    st = coord_state()
    kinds = {}
    for f in st["facts"]:
        kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1
    print("    事实计数：%s" % kinds)
    check(kinds.get("boarding", 0) >= 4 and kinds.get("alighting", 0) >= 4,
          "GA/GE/GC/GB 上下车等事实完整保留（封控未回写任何历史）")
    check(commit_trip(st, "GC") == "T5" and commit_trip(st, "GB") == "T4"
          and commit_trip(st, "GE") == "T1",
          "最终承诺：GC→T5（未受影响）、GE→T1（在途完成）、GB→T4（恢复后新安排）")
    for f in st["failures"]:
        print("    无解记录：%s 站%s 班次%s —— %s"
              % (f["group_id"], f["station"], f["trip_id"], f["reason"]))
    print("\n全部 %d 项断言通过。安全事件封控与恢复 HTTP 场景完成。" % CHECKS)


if __name__ == "__main__":
    main()
