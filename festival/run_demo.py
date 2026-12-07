#!/usr/bin/env python3
"""艺术节接驳本地演示。

场景：
  * S2、S3 两站先后失联（S2 断网中还独立重启一次），恢复后事实合并；
  * Hank、Leo 各退团一次，退团后从现场事实重解剩余团员；
  * V1 的座位只在 Carol 实际下车后才释放给 Dave（不能按计划提前释放）；
  * 迟到团 G6 无解，报告最早不能继续的站及班次；
  * 旧团签 / 旧交接凭据 / 旧名额回执 / 重复同步均不能导致第二次乘车。

运行：python3 run_demo.py
"""
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import call, jl  # noqa: E402
from coordinator import make_coordinator  # noqa: E402
from station import Station  # noqa: E402

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_data")
COORD_PORT = 8900
PORTS = {"S1": 8901, "S2": 8902, "S3": 8903}
DAY = "2026-12-07T"

KIND_CN = {"boarding": "上车", "alighting": "下车", "withdrawal": "退团",
           "arrival": "到达", "vehicle_departure": "车辆出发",
           "vehicle_arrival": "车辆到达"}


def ts(hm):
    return DAY + hm + ":00"


def banner(title):
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


def ok(msg):
    print("  ✔ " + msg)


def must(resp, label):
    if isinstance(resp, dict) and "error" in resp:
        raise AssertionError("%s 不应失败：%s" % (label, resp["error"]))
    return resp


def expect_err(resp, needle, label):
    if isinstance(resp, dict) and "error" in resp and needle in resp["error"]:
        ok("%s → 被拒绝：%s" % (label, resp["error"]))
    else:
        raise AssertionError("%s 应被拒绝（含“%s”），实际：%s" % (label, needle, resp))


def alloc_ver(sid, gid, seg):
    for a in call(PORTS[sid], "/api/state")["allocations"]:
        if a["group_id"] == gid and a["seg"] == seg:
            return a["version"]
    return None


def main():
    shutil.rmtree(BASE, ignore_errors=True)
    os.makedirs(BASE)

    banner("0. 启动协调台与三个站台（各自独立 SQLite，可独立重启）")
    make_coordinator(COORD_PORT, os.path.join(BASE, "coord.db"))
    stations = {sid: Station(sid, port, os.path.join(BASE, sid + ".db"), COORD_PORT)
                for sid, port in PORTS.items()}
    ok("coord.db + S1/S2/S3.db 已启动")

    banner("1. 登记班次（多段接驳：站点、名额、离站窗；同车可连续多站）")
    must(call(COORD_PORT, "/api/trips", {"trips": [
        {"id": "T1", "vehicle": "V1", "seq": 1, "origin": "S1", "dest": "S2",
         "win_start": ts("10:00"), "win_end": ts("10:10"), "capacity": 3},
        {"id": "T2", "vehicle": "V1", "seq": 2, "origin": "S2", "dest": "S3",
         "win_start": ts("10:20"), "win_end": ts("10:30"), "capacity": 3},
        {"id": "T3", "vehicle": "V2", "seq": 1, "origin": "S2", "dest": "S3",
         "win_start": ts("10:25"), "win_end": ts("10:35"), "capacity": 7},
        {"id": "T4", "vehicle": "V3", "seq": 1, "origin": "S2", "dest": "S3",
         "win_start": ts("10:50"), "win_end": ts("11:00"), "capacity": 1},
    ]}), "登记班次")
    ok("T1/T2 同车 V1 连续两站 S1→S2→S3（3 座）；T3=V2(7 座)；T4=V3(1 座)")

    banner("2. 提交步行团（名单、不可分离陪同对子、可中途退出成员）")
    tokens = {}

    def add_group(gid, name, members, pairs, itin):
        r = must(call(COORD_PORT, "/api/groups", {
            "id": gid, "name": name, "members": members, "pairs": pairs,
            "itinerary": itin}), "提交" + gid)
        tokens[gid] = r["token"]
        print("    %s %-6s 成员%-28s 对子%-22s 行程%s"
              % (gid, name, str(members), str(pairs), "→".join(itin)))

    add_group("G1", "晨光团", ["Alice", "Bob"], [["Alice", "Bob"]], ["S1", "S2", "S3"])
    add_group("G2", "独行客", ["Carol"], [], ["S1", "S2"])
    add_group("G3", "单人团", ["Dave"], [], ["S2", "S3"])
    add_group("G4", "三人团", ["Eve", "Frank", "Hank"], [["Eve", "Frank"]], ["S2", "S3"])
    add_group("G5", "双人团", ["Ivy", "Leo"], [["Ivy", "Leo"]], ["S2", "S3"])
    add_group("G6", "迟到团", ["Kate", "Mona"], [["Kate", "Mona"]], ["S2", "S3"])

    banner("3. 初次求解：对有时限的完整换乘给出每段实际承诺")
    must(call(COORD_PORT, "/api/solve", {"now": ts("09:00")}), "初次求解")
    st = call(COORD_PORT, "/api/state")
    for c in st["commitments"]:
        print("    承诺v%s  %s 第%d段 → %s  乘员%s"
              % (c["version"], c["group_id"], c["seg"], c["trip_id"], jl(c["members"])))
    for a in st["allocations"]:
        print("    名额v%s  站%s 获领 %s 第%d段(%s) × %d"
              % (a["version"], a["station"], a["group_id"], a["seg"],
                 a["trip_id"], a["quota"]))

    banner("4. 各站同步名额（09:05）")
    for sid in PORTS:
        r = must(call(PORTS[sid], "/api/sync", {"now": ts("09:05")}), sid + " 同步")
        ok("%s 获领名额（版本 v%s）" % (sid, r["version"]))

    banner("5. S1：G1 与 Carol 上车，签发相邻站交接凭据（回执随团携带）")
    r = must(call(PORTS["S1"], "/api/board", {
        "token": tokens["G1"], "trip_id": "T1", "members": ["Alice", "Bob"],
        "alloc_version": alloc_ver("S1", "G1", 1), "now": ts("10:05")}), "G1 上车")
    hc_g1_1 = r["handover"]
    ok("G1(Alice,Bob) 登上 V1/T1，同车连续段一次登记覆盖段 %s" % r["covers"])
    r = must(call(PORTS["S1"], "/api/board", {
        "token": tokens["G2"], "trip_id": "T1", "members": ["Carol"],
        "alloc_version": alloc_ver("S1", "G2", 1), "now": ts("10:05")}), "Carol 上车")
    hc_g2_1 = r["handover"]
    ok("Carol 登上 V1/T1（她的行程到 S2 为止）")
    for sid in ("S2", "S3"):
        must(call(PORTS[sid], "/api/sync", {"now": ts("10:06")}), sid + " 同步")
    ok("S2/S3 已同步名额；S1 的上车事实暂存本地（S1 稍后才同步）")

    banner("6. S2 失联（断网中还独立重启一次，本地库状态不丢）")
    must(call(PORTS["S2"], "/api/control", {"offline": True}), "S2 断网")
    stations["S2"].stop()
    stations["S2"] = Station("S2", PORTS["S2"], os.path.join(BASE, "S2.db"), COORD_PORT)
    st2 = call(PORTS["S2"], "/api/state")
    ok("S2 从 S2.db 独立重启：本地名额 %d 条、离线=%s"
       % (len(st2["allocations"]), st2["offline"]))
    must(call(PORTS["S1"], "/api/vehicle",
              {"trip_id": "T1", "kind": "vehicle_departure", "now": ts("10:10")}), "T1 出发")
    must(call(PORTS["S1"], "/api/sync", {"now": ts("10:10")}), "S1 同步出发事实")
    st = call(COORD_PORT, "/api/state")
    g3 = next(c for c in st["commitments"] if c["group_id"] == "G3")
    ok("协调台按事实重解：G3 第1段 → %s（Carol 的座位尚未实际释放，"
       "不能按计划把 T2 座位留给 Dave）" % g3["trip_id"])
    for f in st["failures"]:
        print("    （中间态）无解：%s 站%s 班次%s —— %s"
              % (f["group_id"], f["station"], f["trip_id"], f["reason"]))

    banner("7. S2 离线中：落地交接（导入随团回执）、座位只在实际下车后释放、退团")
    must(call(PORTS["S2"], "/api/vehicle",
              {"trip_id": "T1", "kind": "vehicle_arrival", "now": ts("10:15")}), "T1 到 S2")
    r = must(call(PORTS["S2"], "/api/handover",
                  {"credential": hc_g1_1, "now": ts("10:16")}), "G1 落地")
    hc_g1_2 = r["next_handover"]
    ok("G1 凭 S1 签发的凭据在 S2 落地；下段仍同车 V1，S2 续签 S2→S3 凭据")
    must(call(PORTS["S2"], "/api/handover",
              {"credential": hc_g2_1, "now": ts("10:16")}), "Carol 落地")
    ok("落地凭据随团携带的上车回执已导入 S2 本地库（断网也能核算占座）")
    st2 = call(PORTS["S2"], "/api/state")
    print("    [S2 本地] T2 现占 %d/3：Alice,Bob 未到站下车 + Carol 尚未实际下车"
          % st2["occupancy"]["T2"])
    r = call(PORTS["S2"], "/api/board", {
        "token": tokens["G3"], "trip_id": "T2", "members": ["Dave"],
        "alloc_version": alloc_ver("S2", "G3", 1), "now": ts("10:17")})
    expect_err(r, "座位不足", "Dave 在 Carol 实际下车前登车")
    must(call(PORTS["S2"], "/api/alight",
              {"token": tokens["G2"], "from_trip": "T1", "members": ["Carol"],
               "now": ts("10:18")}), "Carol 下车")
    ok("Carol 在 S2 实际下车（事实落本地库）")
    r = must(call(PORTS["S2"], "/api/board", {
        "token": tokens["G3"], "trip_id": "T2", "members": ["Dave"],
        "alloc_version": alloc_ver("S2", "G3", 1), "now": ts("10:19")}), "Dave 再登车")
    hc_dave_1 = r["handover"]
    st2 = call(PORTS["S2"], "/api/state")
    assert st2["occupancy"]["T2"] == 3
    ok("Dave 登上 V1/T2：座位因实际下车事实而释放（T2 现占 3/3）")
    must(call(PORTS["S2"], "/api/vehicle",
              {"trip_id": "T2", "kind": "vehicle_departure", "now": ts("10:20")}), "T2 出发")
    must(call(PORTS["S3"], "/api/control", {"offline": True}), "S3 断网")
    ok("S3 失联（第二个站）")
    must(call(PORTS["S2"], "/api/withdraw",
              {"token": tokens["G4"], "member": "Hank", "now": ts("10:21")}), "Hank 退团")
    ok("Hank 在 S2 退团（离线事实）")
    r = must(call(PORTS["S2"], "/api/board", {
        "token": tokens["G4"], "trip_id": "T3", "members": ["Eve", "Frank"],
        "alloc_version": alloc_ver("S2", "G4", 1), "now": ts("10:22")}), "Eve,Frank 上车")
    hc_g4_1 = r["handover"]
    ok("Eve,Frank（陪同对子不拆）登上 V2/T3，Hank 已退团不计")
    must(call(PORTS["S2"], "/api/withdraw",
              {"token": tokens["G5"], "member": "Leo", "now": ts("10:23")}), "Leo 退团")
    ok("Leo 在 S2 退团（Ivy 将继续独行）")
    r = call(PORTS["S2"], "/api/sync", {"now": ts("10:25")})
    ok("S2 离线中尝试同步：%s（本地已排队 %d 条事实）" % (r["error"], r["queued"]))
    must(call(PORTS["S2"], "/api/vehicle",
              {"trip_id": "T3", "kind": "vehicle_departure", "now": ts("10:30")}), "T3 出发")
    must(call(PORTS["S2"], "/api/arrive",
              {"token": tokens["G6"], "now": ts("10:40")}), "G6 到达")
    ok("G6(Kate,Mona) 10:40 才到 S2 —— T3 已于 10:30 发出")

    banner("8. S3 离线中：落地与下车登记（凭据链兜底，不靠中央估计）")
    must(call(PORTS["S3"], "/api/vehicle",
              {"trip_id": "T2", "kind": "vehicle_arrival", "now": ts("10:31")}), "T2 到 S3")
    must(call(PORTS["S3"], "/api/handover",
              {"credential": hc_g1_2, "now": ts("10:31")}), "G1 落地 S3")
    must(call(PORTS["S3"], "/api/alight",
              {"token": tokens["G1"], "from_trip": "T2", "members": ["Alice", "Bob"],
               "now": ts("10:31")}), "G1 下车")
    ok("G1(Alice,Bob) 在 S3 实际下车")
    must(call(PORTS["S3"], "/api/handover",
              {"credential": hc_dave_1, "now": ts("10:32")}), "Dave 落地 S3")
    must(call(PORTS["S3"], "/api/alight",
              {"token": tokens["G3"], "from_trip": "T2", "members": ["Dave"],
               "now": ts("10:32")}), "Dave 下车")
    ok("Dave 在 S3 下车（S3 断网未拿到 Dave 上车事实，凭交接凭据链登记）")
    must(call(PORTS["S3"], "/api/vehicle",
              {"trip_id": "T3", "kind": "vehicle_arrival", "now": ts("10:36")}), "T3 到 S3")
    must(call(PORTS["S3"], "/api/handover",
              {"credential": hc_g4_1, "now": ts("10:36")}), "G4 落地 S3")
    must(call(PORTS["S3"], "/api/alight",
              {"token": tokens["G4"], "from_trip": "T3", "members": ["Eve", "Frank"],
               "now": ts("10:36")}), "G4 下车")
    ok("Eve,Frank 在 S3 下车")

    banner("9. S2 恢复：事实合并，退团后重解，迟到团报告最早不能继续的站及班次")
    must(call(PORTS["S2"], "/api/control", {"offline": False}), "S2 恢复联网")
    r = must(call(PORTS["S2"], "/api/sync", {"now": ts("10:45")}), "S2 同步")
    ok("S2 推送离线事实：新收 %d 条、判重 %d 条，名额版本升至 v%s"
       % (r["accepted"], r["duplicates"], r["version"]))
    st = call(COORD_PORT, "/api/state")
    g3 = next(c for c in st["commitments"] if c["group_id"] == "G3")
    ok("依实际上车事实订正承诺：G3 第1段 → %s（Dave 断网期间凭获领名额实际乘 T2，"
       "中央的临时估计被事实纠正）" % g3["trip_id"])
    for c in st["commitments"]:
        if c["group_id"] == "G5":
            ok("退团后从现场事实重解：G5 剩余 Ivy 改承诺 %s（v%s）"
               % (c["trip_id"], c["version"]))
    for f in st["failures"]:
        ok("无解报告：%s 最早不能继续于 站%s / 班次%s（%s）"
           % (f["group_id"], f["station"], f["trip_id"], f["reason"]))
    assert any(f["group_id"] == "G6" and f["station"] == "S2" and f["trip_id"] == "T4"
               for f in st["failures"])

    banner("10. S3 恢复同步；Ivy 按新承诺登车走完全程")
    must(call(PORTS["S3"], "/api/control", {"offline": False}), "S3 恢复联网")
    r = must(call(PORTS["S3"], "/api/sync", {"now": ts("10:50")}), "S3 同步")
    ok("S3 推送 %d 条离线事实" % r["accepted"])
    r = must(call(PORTS["S2"], "/api/board", {
        "token": tokens["G5"], "trip_id": "T4", "members": ["Ivy"],
        "alloc_version": alloc_ver("S2", "G5", 1), "now": ts("10:50")}), "Ivy 登 T4")
    hc_g5_1 = r["handover"]
    ok("Ivy 凭 v%s 名额登上 V3/T4" % alloc_ver("S2", "G5", 1))
    must(call(PORTS["S2"], "/api/vehicle",
              {"trip_id": "T4", "kind": "vehicle_departure", "now": ts("10:55")}), "T4 出发")
    must(call(PORTS["S2"], "/api/sync", {"now": ts("10:55")}), "S2 同步")
    must(call(PORTS["S3"], "/api/vehicle",
              {"trip_id": "T4", "kind": "vehicle_arrival", "now": ts("11:00")}), "T4 到 S3")
    must(call(PORTS["S3"], "/api/handover",
              {"credential": hc_g5_1, "now": ts("11:00")}), "Ivy 落地")
    must(call(PORTS["S3"], "/api/alight",
              {"token": tokens["G5"], "from_trip": "T4", "members": ["Ivy"],
               "now": ts("11:00")}), "Ivy 下车")
    must(call(PORTS["S3"], "/api/sync", {"now": ts("11:00")}), "S3 同步")
    ok("Ivy 在 S3 下车，全程完成")

    banner("11. 重放防护：旧团签 / 旧交接凭据 / 旧名额回执 / 重复下车 / 重复同步")
    r = call(PORTS["S1"], "/api/board", {
        "token": tokens["G1"], "trip_id": "T1", "members": ["Alice", "Bob"],
        "alloc_version": 1, "now": ts("11:05")})
    expect_err(r, "第二次乘车", "旧团签在 S1 再次登车")
    r = call(PORTS["S2"], "/api/handover", {"credential": hc_g1_1, "now": ts("11:05")})
    expect_err(r, "已使用", "旧交接凭据重复落地")
    r = call(PORTS["S2"], "/api/board", {
        "token": tokens["G6"], "trip_id": "T3", "members": ["Kate", "Mona"],
        "alloc_version": 1, "now": ts("11:05")})
    expect_err(r, "承诺", "G6 持旧名额回执登 T3")
    r = call(PORTS["S2"], "/api/alight",
             {"token": tokens["G2"], "from_trip": "T1", "members": ["Carol"],
              "now": ts("11:05")})
    expect_err(r, "重复下车", "Carol 重复下车登记")
    old = next(f for f in call(COORD_PORT, "/api/state")["facts"]
               if f["kind"] == "boarding" and f["group_id"] == "G3")
    forged = dict(old)
    forged["id"] = old["id"] + "-replay"
    r = call(COORD_PORT, "/api/sync",
             {"station": "S2", "facts": [forged], "now": ts("11:30")})
    assert r["rejected"] and "第二次乘车" in r["rejected"][0]["reason"], r
    ok("晚到的旧上车回执（改号重推）被协调台拒绝：%s" % r["rejected"][0]["reason"])
    st2 = call(PORTS["S2"], "/api/state")
    sample = [{k: f[k] for k in ("id", "kind", "group_id", "trip_id", "vehicle",
                                 "station", "members", "seg", "covers",
                                 "alloc_version", "ts")}
              for f in st2["facts"][:5]]
    r = call(COORD_PORT, "/api/sync",
             {"station": "S2", "facts": sample, "now": ts("11:30")})
    ok("断网恢复后重试同步：%d 条全部判重，不产生第二次乘车" % len(r["duplicates"]))

    banner("12. 终态：已出发 / 已到站 / 已退出等事实依原回执保存")
    st = call(COORD_PORT, "/api/state")
    for f in sorted(st["facts"], key=lambda x: (x["ts"], x["id"])):
        covers = jl(f["covers"])
        seg_show = covers if covers else (f["seg"] if f["seg"] is not None else "-")
        print("    %s  %-4s %-6s 车%-3s 站%-3s 段%-6s 成员%s"
              % (f["ts"][11:16], KIND_CN.get(f["kind"], f["kind"]),
                 f["group_id"] or "-", f["vehicle"] or "-", f["station"],
                 seg_show, jl(f["members"])))
    print()
    for f in st["failures"]:
        print("    无解：%s 最早不能继续 站%s 班次%s —— %s"
              % (f["group_id"], f["station"], f["trip_id"], f["reason"]))
    print("\n演示完成。")


if __name__ == "__main__":
    main()
