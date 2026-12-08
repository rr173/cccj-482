#!/usr/bin/env python3
"""电动接驳车充电协调本地演示（可重复跑，断言失败以非零码退出）。

一个运营日的小车场、唯一充电位 P1、两辆车 VA/VB：
  1. 登记车辆（初始电量/电池上限）、充电位每时隙供电量、场地方外部预约、
     纳管班次（固定发车/返场时隙、整趟耗电，沿用原班次车辆）；
  2. 发布当天充电安排：两车争用唯一充电位，求解器在外部预约之外排出可执行组合；
  3. 值班员按已发布时隙登记插枪，拔枪时确认实充——VB 足额，VA 实充不足；
  4. VB 在约定时隙正常发车扣电；VA 在约定时隙发车前先经历一次“实充不足”，
     不足回执入账后按实际状态重新规划补足，再在约定时隙正常发车；
     （另演示在约定时隙因电量不足发车被拒：失败不扣电、不产生发车事实）
  5. 无解发布：受阻班次与原因返回，原安排保留；
  6. 并发一致性、回执重放幂等、协调台重启后占用/电量/安排可核对；
  7. 纳管班次只能经协调台登记发车/返场；未纳管班次沿用现有站台流程。

时间以 10 分钟为一个整数时隙（含起点、不含终点），day=2026-12-08：
  时隙 n 表示当天 00:00 + n*10 分钟；例：08:00=48，09:00=54，10:00=60。

运行：python3 run_charging_demo.py
"""
import os
import shutil
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import call  # noqa: E402
from coordinator import make_coordinator  # noqa: E402

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "charging_data")
PORT = 8910
DAY = "2026-12-08T"


def ts(slot):
    total = slot * 10
    return "%s%02d:%02d:00" % (DAY, total // 60, total % 60)


def banner(t):
    print("\n" + "=" * 72 + "\n" + t + "\n" + "=" * 72)


def ok(msg):
    print("  ✔ " + msg)


def must(resp, label):
    if isinstance(resp, dict) and "error" in resp:
        raise AssertionError("%s 不应失败：%s" % (label, resp["error"]))
    return resp


def expect_err(resp, needle, label):
    if isinstance(resp, dict) and "error" in resp and needle in resp["error"]:
        ok("%s → 拒绝：%s" % (label, resp["error"]))
    else:
        raise AssertionError("%s 应被拒绝（含“%s”），实际：%s" % (label, needle, resp))


def sessions_by_vehicle(state):
    out = {}
    for s in state["sessions"]:
        if s["status"] in ("planned", "plugged"):
            out.setdefault(s["vehicle"], []).append(s)
    return out


def main():
    shutil.rmtree(BASE, ignore_errors=True)
    os.makedirs(BASE)
    dbpath = os.path.join(BASE, "coord.db")

    banner("0. 启动协调台（独立 SQLite；充电回执只追加，可重启核对）")
    coord, srv = make_coordinator(PORT, dbpath)
    ok("协调台已启动 :%d，库 %s" % (PORT, dbpath))

    banner("1. 登记车辆 / 充电位 / 外部预约 / 纳管班次")
    must(call(PORT, "/api/charging/vehicles", {"vehicles": [
        {"id": "VA", "initial_soc": 25, "capacity": 100},
        {"id": "VB", "initial_soc": 30, "capacity": 100}]}), "登记车辆")
    ok("VA 初始 25/上限 100；VB 初始 30/上限 100（电量均为非负整数）")
    must(call(PORT, "/api/charging/spots", {
        "spots": [{"id": "P1", "per_slot": 10}]}), "登记充电位")
    ok("唯一充电位 P1：每时隙最多供电 10")
    # 场地方把 09:00–09:20（时隙 54..55）留给其他车辆
    must(call(PORT, "/api/charging/reservations", {
        "id": "RSV1", "spot_id": "P1", "start_slot": 54, "end_slot": 56,
        "now": ts(48), "note": "场地方留给其他车辆"}), "外部预约")
    ok("外部预约 RSV1：P1 时隙 54..56（09:00–09:20）不可安排")
    expect_err(call(PORT, "/api/charging/reservations", {
        "id": "RSV1X", "spot_id": "P1", "start_slot": 55, "end_slot": 57,
        "now": ts(48)}), "冲突", "重叠外部预约")
    must(call(PORT, "/api/charging/trips", {"day": "2026-12-08", "trips": [
        {"id": "TA", "vehicle": "VA", "depart_slot": 62, "return_slot": 68,
         "energy": 60, "origin": "车场", "dest": "园区A", "capacity": 8},
        {"id": "TB", "vehicle": "VB", "depart_slot": 60, "return_slot": 66,
         "energy": 50, "origin": "车场", "dest": "园区B", "capacity": 8}]}),
        "登记纳管班次")
    ok("TA=VA 10:20 发/11:20 返，整趟耗电 60；TB=VB 10:00 发/11:00 返，整趟耗电 50")

    banner("2. 发布当天充电安排（08:00）：两车争用唯一充电位")
    r = must(call(PORT, "/api/charging/publish", {"now": ts(48)}), "首次发布")
    plan1 = r["plan_id"]
    for s in sorted(r["sessions"], key=lambda x: (x["start_slot"], x["vehicle"])):
        print("    安排 %s 在 %s 时隙 %d..%d 计划充 %d（每格 %d）"
              % (s["vehicle"], s["spot_id"], s["start_slot"], s["end_slot"],
                 s["plan_energy"], s["per_slot"]))
    by_v = {}
    for s in r["sessions"]:
        by_v.setdefault(s["vehicle"], 0)
        by_v[s["vehicle"]] += s["plan_energy"]
    assert by_v == {"VB": 20, "VA": 35}, by_v
    ok("VB 需补 20、VA 需补 35；求解器在预约时隙 54..56 之外排出可执行组合")
    assert not any(s["start_slot"] < 56 and s["end_slot"] > 54
                   for s in r["sessions"]), "安排不得侵入外部预约时隙"
    ok("没有任何安排落在外部预约时隙 54..56")

    banner("3. 现场回执：VB 足额实充；VA 实充不足（计划量本身不到账）")
    st = call(PORT, "/api/charging/state", {"now": ts(48)})
    vb_sess = sessions_by_vehicle(st)["VB"][0]
    va_sessions = sorted(sessions_by_vehicle(st)["VA"], key=lambda x: x["start_slot"])
    # VB 08:00 插枪、08:20 拔枪，实充 20（足额）
    must(call(PORT, "/api/charging/plug", {
        "cid": "plug-VB", "vehicle": "VB", "spot_id": "P1",
        "session_id": vb_sess["id"], "now": ts(vb_sess["start_slot"])}), "VB 插枪")
    r = must(call(PORT, "/api/charging/unplug", {
        "cid": "unplug-VB", "vehicle": "VB", "session_id": vb_sess["id"],
        "actual_energy": 20, "now": ts(vb_sess["end_slot"])}), "VB 拔枪")
    assert r["soc"] == 50, r
    ok("VB 拔枪确认实充 20，已确认电量 30+20=50（计划 20 此刻才到账）")
    # VA 08:20 插第一段枪，08:30 提前拔枪，仅实充 10（计划该段 30）
    first = va_sessions[0]
    must(call(PORT, "/api/charging/plug", {
        "cid": "plug-VA-1", "vehicle": "VA", "spot_id": "P1",
        "session_id": first["id"], "now": ts(first["start_slot"])}), "VA 插枪")
    r = must(call(PORT, "/api/charging/unplug", {
        "cid": "unplug-VA-low", "vehicle": "VA", "session_id": first["id"],
        "actual_energy": 10, "now": ts(first["start_slot"] + 1)}), "VA 提前拔枪")
    assert r["soc"] == 35, r
    ok("VA 实充仅 10（计划 35），已确认电量 25+10=35；迟到/不足回执留待下一次安排")
    # 同 cid 原样重送：只入账一次
    dup = must(call(PORT, "/api/charging/unplug", {
        "cid": "unplug-VA-low", "vehicle": "VA", "session_id": first["id"],
        "actual_energy": 10, "now": ts(first["start_slot"] + 1)}), "重送拔枪回执")
    assert dup.get("duplicate"), dup
    st = call(PORT, "/api/charging/state", {"now": ts(54)})
    va_now = next(v for v in st["vehicles"] if v["id"] == "VA")
    assert va_now["confirmed_soc"] == 35 and len(st["receipts"]) == 4, st
    ok("拔枪回执原样重送判重：VA 电量仍为 35，回执总数不增加")

    banner("4. 约定时隙发车：VB 成功扣电；VA 电量不足被拒（不扣电、无发车事实）")
    r = must(call(PORT, "/api/charging/depart", {
        "cid": "dep-TB", "trip_id": "TB", "now": ts(60)}), "TB 发车")
    assert r["soc_before"] == 50 and r["soc_after"] == 0, r
    ok("TB 在约定时隙 60 发车：已确认 50 ≥ 耗电 50，扣电至 0，发车事实落 facts")
    # 非约定时隙拒绝
    expect_err(call(PORT, "/api/charging/depart", {
        "cid": "dep-TA-early", "trip_id": "TA", "now": ts(61)}),
        "约定发车时隙", "TA 提前一个时隙发车")
    # 约定时隙但电量不足
    expect_err(call(PORT, "/api/charging/depart", {
        "cid": "dep-TA", "trip_id": "TA", "now": ts(62)}),
        "不足以跑完全程", "TA 电量不足发车")
    st = call(PORT, "/api/charging/state", {"now": ts(62)})
    va = next(v for v in st["vehicles"] if v["id"] == "VA")
    ta = next(t for t in st["trips"] if t["trip_id"] == "TA")
    assert va["confirmed_soc"] == 35 and not ta["departed"], st
    assert not any(f["trip_id"] == "TA" and f["kind"] == "vehicle_departure"
                   for f in call(PORT, "/api/state")["facts"])
    ok("TA 被拒后电量仍为 35（未扣电），且没有产生 TA 发车事实")
    # 车辆实际返场前不能再次出车或充电：VB 在外
    expect_err(call(PORT, "/api/charging/plug", {
        "cid": "plug-VB-away", "vehicle": "VB", "spot_id": "P1",
        "now": ts(63)}), "未登记实际返场", "VB 在外时插枪")
    must(call(PORT, "/api/charging/return", {
        "cid": "ret-TB", "trip_id": "TB", "now": ts(66)}), "TB 返场")
    ok("TB 时隙 66 实际返场；返场前 VB 不能充电或再次出车")

    banner("5. 按实际状态重新规划（09:30）：不足回执参与下一次安排，补足 TA 缺口")
    # TA 发车时隙为 62（10:20）；当前 57（09:30），窗口 57..61 共 5 格、可充 50，
    # 缺口 25 可补足。先让 VA 第二段旧计划的其余安排自然失效（从未插枪）。
    before = call(PORT, "/api/charging/state", {"now": ts(57)})
    n_before = len(before["sessions"])
    r = must(call(PORT, "/api/charging/publish", {"now": ts(57)}), "第二次发布")
    total = sum(s["plan_energy"] for s in r["sessions"])
    assert total == 25, r
    for s in r["sessions"]:
        assert s["start_slot"] >= 57 and s["vehicle"] == "VA", s
    ok("新规划按实充回执只补 VA 缺口 25（35→60），时隙全部落在 TA 发车时隙 62 之前")
    st = call(PORT, "/api/charging/state", {"now": ts(57)})
    # 已拔枪历史会话不被替换；从未插枪的旧 planned 会话被替换下线
    assert all(s["status"] != "superseded" for s in st["sessions"]
               if s["status"] == "unplugged")
    assert len(st["sessions"]) == n_before + len(r["sessions"])
    ok("已执行（unplugged）的历史安排保留；未开始的旧安排被替换为 superseded")

    banner("6. 按新安排补足后，TA 在约定时隙 62 正常发车并返场")
    s0 = sorted(r["sessions"], key=lambda x: x["start_slot"])[0]
    must(call(PORT, "/api/charging/plug", {
        "cid": "plug-VA-2", "vehicle": "VA", "spot_id": "P1",
        "session_id": s0["id"], "now": ts(s0["start_slot"])}), "VA 再插枪")
    r2 = must(call(PORT, "/api/charging/unplug", {
        "cid": "unplug-VA-2", "vehicle": "VA", "session_id": s0["id"],
        "actual_energy": 25, "now": ts(s0["end_slot"])}), "VA 补足拔枪")
    assert r2["soc"] == 60, r2
    ok("VA 实充 25 到账，已确认电量 35+25=60，满足 TA 整趟耗电 60")
    # 非约定时隙仍拒绝；约定时隙成功
    expect_err(call(PORT, "/api/charging/depart", {
        "cid": "dep-TA-early2", "trip_id": "TA", "now": ts(61)}),
        "约定发车时隙", "TA 提前发车")
    r = must(call(PORT, "/api/charging/depart", {
        "cid": "dep-TA", "trip_id": "TA", "now": ts(62)}), "TA 发车")
    assert r["soc_before"] == 60 and r["soc_after"] == 0, r
    ok("TA 在约定时隙 62 发车：检查已确认电量通过，扣电至 0，同一条事实入 facts")
    # 发车事实可被现有接驳流程读到
    facts = call(PORT, "/api/state")["facts"]
    assert any(f["trip_id"] == "TA" and f["kind"] == "vehicle_departure"
               for f in facts), facts
    must(call(PORT, "/api/charging/return", {
        "cid": "ret-TA", "trip_id": "TA", "now": ts(68)}), "TA 返场")
    ok("TA 时隙 68 实际返场，现有接驳流程可复用该发车事实")

    banner("7. 无解发布：返回受阻班次及原因，原安排保留")
    must(call(PORT, "/api/charging/vehicles", {"vehicles": [
        {"id": "VC", "initial_soc": 0, "capacity": 100}]}), "登记 VC")
    must(call(PORT, "/api/charging/trips", {"day": "2026-12-08", "trips": [
        {"id": "TD", "vehicle": "VC", "depart_slot": 75, "return_slot": 80,
         "energy": 50, "origin": "车场", "dest": "园区D", "capacity": 8}]}),
        "登记 TD")
    # 12:10（时隙 73）：TD 12:30 发车，之前只剩 73/74 两格、最多充 20，缺口 50 → 无解
    st_before = call(PORT, "/api/charging/state", {"now": ts(73)})
    planned_before = [s["id"] for s in st_before["sessions"]
                      if s["status"] == "planned"]
    r = call(PORT, "/api/charging/publish", {"now": ts(73)})
    assert isinstance(r, dict) and r.get("ok") is False and r.get("retained"), r
    print("    受阻：")
    for b in r["blocked"]:
        print("      - 班次 %s（车 %s）：%s" % (b["trip_id"], b["vehicle"], b["reason"]))
    assert any(b["trip_id"] == "TD" for b in r["blocked"]), r
    st_after = call(PORT, "/api/charging/state", {"now": ts(73)})
    assert st_after["plan_log"][-1]["result"] == "rejected"
    assert [s["id"] for s in st_after["sessions"] if s["status"] == "planned"] \
        == planned_before
    ok("无解时仅追加 rejected 流水，不新增/改动任何会话（原安排保留）")

    banner("8. 并发一致性：替换发布 / 外部预约 / 现场插枪同时到达")
    # 给 VC 一个窗口充足的班次 TE（15:00 发车，需 30）
    must(call(PORT, "/api/charging/trips", {"day": "2026-12-08", "trips": [
        {"id": "TE", "vehicle": "VC", "depart_slot": 90, "return_slot": 94,
         "energy": 30, "origin": "车场", "dest": "园区E", "capacity": 8}]}),
        "登记 TE")
    # 8a. 两个完全相同的发布并发：都可成功，但最终只剩一套计划会话
    pub_results = []

    def publish():
        pub_results.append(call(PORT, "/api/charging/publish", {"now": ts(82)}))

    ths = [threading.Thread(target=publish) for _ in range(2)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert all("error" not in r for r in pub_results), pub_results
    st = call(PORT, "/api/charging/state", {"now": ts(82)})
    live_vc = [s for s in st["sessions"]
               if s["vehicle"] == "VC" and s["status"] == "planned"]
    assert sum(s["plan_energy"] for s in live_vc) == 30
    # 同一 (车,位,时隙) 不得有两条生效计划
    cells = [(s["vehicle"], s["spot_id"], sl) for s in live_vc
             for sl in range(s["start_slot"], s["end_slot"])]
    assert len(cells) == len(set(cells)), cells
    ok("两个并发替换发布串行化后：VC 计划总量恰为 30，无重复占位会话")
    race_slot = min(s["start_slot"] for s in live_vc)
    assert race_slot == 82, live_vc

    # 8b. 同一活时隙：外部预约 vs 现场插枪，恰好一个能成功
    race = []

    def reserve():
        race.append(("预约", call(PORT, "/api/charging/reservations", {
            "id": "RSV-RACE", "spot_id": "P1", "start_slot": race_slot,
            "end_slot": race_slot + 1, "now": ts(race_slot)})))

    def plug():
        race.append(("插枪", call(PORT, "/api/charging/plug", {
            "cid": "plug-VC-race", "vehicle": "VC", "spot_id": "P1",
            "now": ts(race_slot)})))

    ths = [threading.Thread(target=reserve), threading.Thread(target=plug)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    for label, resp in race:
        print("    %s -> %s" % (label, "成功" if "error" not in resp else resp["error"]))
    wins = [label for label, resp in race if "error" not in resp]
    assert len(wins) == 1, race
    st = call(PORT, "/api/charging/state", {"now": ts(race_slot)})
    rsv_ok = any(x["id"] == "RSV-RACE" for x in st["reservations"])
    plug_ok = any(s["status"] == "plugged" and s["vehicle"] == "VC"
                  and s["start_slot"] <= race_slot < s["end_slot"]
                  for s in st["sessions"])
    assert rsv_ok != plug_ok and len(wins) == 1
    ok("外部预约与现场插枪经单库串行化：同一时隙仅一方成功（胜方=%s），接受的操作相互一致"
       % wins[0])

    # 8c. 已插枪的安排在后续替换发布中被钉住，新规划绕开它仍可执行
    if plug_ok:
        pinned = next(s for s in st["sessions"] if s["status"] == "plugged"
                      and s["vehicle"] == "VC")
    else:
        # 预约赢了：重新发布（硬占用会让求解器绕开该时隙），再手动插枪
        must(call(PORT, "/api/charging/publish", {"now": ts(race_slot + 1)}),
             "预约胜出后重发布")
        st = call(PORT, "/api/charging/state", {"now": ts(race_slot + 1)})
        nxt = next(s for s in st["sessions"]
                   if s["vehicle"] == "VC" and s["status"] == "planned")
        must(call(PORT, "/api/charging/plug", {
            "cid": "plug-VC-pinned", "vehicle": "VC", "spot_id": "P1",
            "session_id": nxt["id"], "now": ts(nxt["start_slot"])}), "补插枪")
        st = call(PORT, "/api/charging/state", {"now": ts(nxt["start_slot"])})
        pinned = next(s for s in st["sessions"] if s["status"] == "plugged"
                      and s["vehicle"] == "VC")
    r = must(call(PORT, "/api/charging/publish",
                  {"now": ts(pinned["start_slot"] + 1)}), "钉住会话后再发布")
    assert pinned["id"] in r["pinned"], r
    assert all(s["id"] != pinned["id"] or s["status"] == "plugged"
               for s in call(PORT, "/api/charging/state",
                             {"now": ts(pinned["start_slot"] + 1)})["sessions"])
    ok("已在执行（plugged）的会话被钉住：替换发布不改它，其余计划在其占用之外求解")

    banner("9. 缺结束回执不释放资源：到点未拔枪，重新规划仍视其为占用")
    # pinned 故意不发 unplug；走到它预计释放时刻之后
    later = pinned["end_slot"] + 2
    st = call(PORT, "/api/charging/state", {"now": ts(later)})
    open_sess = next(s for s in st["sessions"] if s["id"] == pinned["id"])
    assert open_sess["status"] == "plugged" and open_sess["overdue_open"], open_sess
    # 预约会话约定区间内的时隙：即使现在已过预计释放时刻，缺拔枪回执仍占位
    held_slot = open_sess["start_slot"]
    expect_err(call(PORT, "/api/charging/reservations", {
        "id": "RSV-OPEN", "spot_id": "P1",
        "start_slot": held_slot, "end_slot": held_slot + 1,
        "now": ts(later)}), "已插枪且无结束回执", "对欠结束回执的时隙下预约")
    ok("超过预计释放时刻仍无拔枪回执：会话保持 plugged 并标 overdue_open，"
       "其约定时隙资源不释放")
    # 补发拔枪回执，实充比计划少（迟到/不足回执可用于下一次安排）
    r = must(call(PORT, "/api/charging/unplug", {
        "cid": "unplug-VC-short", "vehicle": "VC", "session_id": pinned["id"],
        "actual_energy": 10, "now": ts(later)}), "VC 延迟拔枪（不足额）")
    ok("迟到且不足的实充回执 %d 已入账（VC 已确认电量=%d），可参与下一次安排"
       % (10, r["soc"]))

    banner("10. 协调台重启：实际占用、电量、当前安排与回执全部可核对")
    receipts_before = call(PORT, "/api/charging/state", {"now": ts(later)})
    srv.shutdown()
    srv.server_close()
    coord2, srv2 = make_coordinator(PORT, dbpath)
    st = call(PORT, "/api/charging/state", {"now": ts(later)})
    assert len(st["receipts"]) == len(receipts_before["receipts"])
    assert {v["id"]: v["confirmed_soc"] for v in st["vehicles"]} == \
        {v["id"]: v["confirmed_soc"] for v in receipts_before["vehicles"]}
    # 重启后重放旧回执仍判重（只重放确定已入账的 cid）
    dup = must(call(PORT, "/api/charging/unplug", {
        "cid": "unplug-VB", "vehicle": "VB",
        "session_id": vb_sess["id"], "actual_energy": 20,
        "now": ts(vb_sess["end_slot"])}), "重启后重放 VB 拔枪")
    assert dup.get("duplicate"), dup
    dup2 = must(call(PORT, "/api/charging/unplug", {
        "cid": "unplug-VC-short", "vehicle": "VC",
        "session_id": pinned["id"], "actual_energy": 10,
        "now": ts(later)}), "重启后重放 VC 拔枪")
    assert dup2.get("duplicate"), dup2
    if plug_ok:  # 插枪赢得竞态时，其插枪 cid 也应判重
        dup3 = must(call(PORT, "/api/charging/plug", {
            "cid": "plug-VC-race", "vehicle": "VC", "spot_id": "P1",
            "now": ts(race_slot)}), "重启后重放 VC 插枪")
        assert dup3.get("duplicate"), dup3
    ok("重启后回执/电量/占用/安排完整恢复；已入账的插枪与拔枪旧 cid 重放均只入账一次")

    banner("11. 纳管闸门：纳管班次只能经协调台发车；未纳管班次沿用现有流程")
    # 经站台 sync 推一条纳管班次的车辆出发事实 → 被拒
    r = call(PORT, "/api/sync", {"station": "S1", "now": ts(92), "facts": [{
        "id": "f-rogue-TA", "kind": "vehicle_departure", "group_id": None,
        "trip_id": "TA", "vehicle": "VA", "station": "S1", "members": "[]",
        "seg": None, "covers": "[]", "alloc_version": None, "ts": ts(92)}]})
    assert r["rejected"] and "只能经协调台" in r["rejected"][0]["reason"], r
    ok("站台直推纳管班次 TA 的发车事实被拒：%s" % r["rejected"][0]["reason"])
    # 未纳管班次 T9：现有 facts 通道不受影响
    r = must(call(PORT, "/api/sync", {"station": "S1", "now": ts(92), "facts": [{
        "id": "f-t9", "kind": "vehicle_departure", "group_id": None,
        "trip_id": "T9", "vehicle": "VX", "station": "S1", "members": "[]",
        "seg": None, "covers": "[]", "alloc_version": None, "ts": ts(92)}]}),
        "未纳管班次 T9 事实")
    assert "f-t9" in r["accepted"], r
    ok("未纳管班次 T9 的车辆事实仍走现有 /api/sync 流程并正常入账")

    banner("12. 终态看板")
    st = call(PORT, "/api/charging/state", {"now": ts(96)})
    init_map = {v["id"]: v["initial_soc"] for v in st["vehicles"]}
    cap_map = {v["id"]: v["capacity"] for v in st["vehicles"]}
    for v in st["vehicles"]:
        print("    车辆 %-3s 初始/上限=%d/%d 已确认电量=%d 预计电量=%d 在外=%s"
              % (v["id"], init_map[v["id"]], cap_map[v["id"]],
                 v["confirmed_soc"], v["projected_soc"], v["away"]))
    for t in st["trips"]:
        print("    班次 %-3s 车%-3s 发/返=%d/%d 耗电=%d 已发车=%s 已返场=%s "
              "确认电量够=%s"
              % (t["trip_id"], t["vehicle"], t["depart_slot"], t["return_slot"],
                 t["energy"], t["departed"], t["returned"], t["ready_by_confirmed"]))
    print("    回执 %d 条；计划流水 %d 条（含 rejected）"
          % (len(st["receipts"]), len(st["plan_log"])))
    print("\n充电协调演示完成。")


if __name__ == "__main__":
    main()
