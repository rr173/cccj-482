#!/usr/bin/env python3
"""票款结算 HTTP 边界与并发规则测试（独立于主演示，可重复跑）。

覆盖：
  * 封顶排序：同一时刻按上车事实 ID 字典序；迟到早班回执引发跨承运方额度重分配；
    冲销后额度重新释放（可能让后期乘车补回额度、承运方累计反向调整）。
  * 结算单不可变与逐期相抵；同一 req_id 重放返回原单，同标识异内容拒绝。
  * 付款单：正金额、余额−待确认约束、并发开单恰好一方成功、实付区间、
    扣减后仍可登记先前付款单结果、重复结果拒绝。
  * 重启后状态/幂等恢复；出账与冲销并发时每期快照内部一致、差额整期体现。
"""
import os
import shutil
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import call, j  # noqa: E402
from coordinator import make_coordinator  # noqa: E402

DAY = "2026-12-08T"


def hm(clock):
    return DAY + clock + ":00"


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("PASS " + msg)


def must(resp, label):
    if isinstance(resp, dict) and "error" in resp:
        raise AssertionError("%s 不应失败：%s" % (label, resp["error"]))
    return resp


def expect_err(resp, needle, label):
    if isinstance(resp, dict) and "error" in resp and needle in resp["error"]:
        print("PASS %s 被拒：%s" % (label, resp["error"]))
        return
    raise AssertionError("%s 应拒绝（含 %r），实际：%s" % (label, needle, resp))


def boarding(fid, gid, member, trip, vehicle, clock, cover, station="S1"):
    return {"id": fid, "kind": "boarding", "group_id": gid, "trip_id": trip,
            "vehicle": vehicle, "station": station, "members": j([member]),
            "seg": cover, "covers": j([cover]), "alloc_version": None,
            "ts": hm(clock)}


def departure(fid, trip, vehicle, clock, station="S1"):
    return {"id": fid, "kind": "vehicle_departure", "group_id": None,
            "trip_id": trip, "vehicle": vehicle, "station": station,
            "members": "[]", "seg": None, "covers": "[]",
            "alloc_version": None, "ts": hm(clock)}


def setup_world(P, carriers, trips, bindings, cap):
    call(P, "/api/settlement/carriers", {"carriers": carriers})
    call(P, "/api/trips", {"trips": trips})
    call(P, "/api/settlement/bindings", {"bindings": bindings})
    if cap is not None:
        call(P, "/api/settlement/cap", {"cap": cap})


def sync(P, station, facts, now="13:00"):
    return call(P, "/api/sync", {"station": station, "now": hm(now), "facts": facts})


def carrier(ov, cid):
    return next(c for c in ov["carriers"] if c["carrier_id"] == cid)


def scenario_cap_and_reversal(P, base):
    """封顶 tie-break、迟到重分配、冲销释放额度。"""
    setup_world(P,
                [{"id": "CA", "name": "甲承运"}, {"id": "CB", "name": "乙承运"}],
                [{"id": "TE", "vehicle": "VE", "seq": 1, "origin": "S1", "dest": "S2",
                  "win_start": hm("06:50"), "win_end": hm("07:40"), "capacity": 10},
                 {"id": "TL1", "vehicle": "VL1", "seq": 2, "origin": "S2", "dest": "S3",
                  "win_start": hm("08:50"), "win_end": hm("09:20"), "capacity": 10},
                 {"id": "TL2", "vehicle": "VL2", "seq": 3, "origin": "S3", "dest": "S4",
                  "win_start": hm("11:50"), "win_end": hm("12:20"), "capacity": 10},
                 {"id": "TT-A", "vehicle": "VA", "seq": 1, "origin": "X", "dest": "Y",
                  "win_start": hm("07:50"), "win_end": hm("08:20"), "capacity": 10},
                 {"id": "TT-B", "vehicle": "VB", "seq": 2, "origin": "X", "dest": "Y",
                  "win_start": hm("07:50"), "win_end": hm("08:20"), "capacity": 10}],
                [{"trip_id": "TE", "carrier_id": "CA", "price": 60},
                 {"trip_id": "TL1", "carrier_id": "CB", "price": 40},
                 {"trip_id": "TL2", "carrier_id": "CB", "price": 60},
                 {"trip_id": "TT-A", "carrier_id": "CA", "price": 60},
                 {"trip_id": "TT-B", "carrier_id": "CA", "price": 60}],
                cap=100)

    # --- tie-break：同一乘客同一时刻两条事实，f-a 字典序在前先吃额度。
    # 用独立乘客 GT/T，避免与下文 G1/M 的重分配场景共用同一人的日封顶 ---
    r = must(sync(P, "S1", [
        boarding("f-a", "GT", "T", "TT-A", "VA", "08:00", 1),
        boarding("f-b", "GT", "T", "TT-B", "VB", "08:00", 2),
        departure("d-a", "TT-A", "VA", "08:10"),
        departure("d-b", "TT-B", "VB", "08:10")]), "tie-break 事实入账")
    assert "f-a" in r["accepted"] and "f-b" in r["accepted"], r
    s = must(call(P, "/api/settlement/statement",
                  {"req_id": "tie-1", "now": hm("12:00")}), "tie 出账")["statement"]
    orders = {l["fact_id"]: l for l in s["lines"] if l["member"] == "T"}
    check(orders["f-a"]["day_order"] == 1 and orders["f-a"]["charged"] == 60,
          "同一时刻 f-a 字典序优先：票价60 全额计 60（实际 %s）" % orders["f-a"])
    check(orders["f-b"]["day_order"] == 2 and orders["f-b"]["charged"] == 40
          and orders["f-b"]["capped"] == 20,
          "f-b 用剩余额度 40：实计 40、封顶挤掉 20（实际 %s）" % orders["f-b"])
    cm = {c["carrier_id"]: c for c in s["carriers"]}
    check(cm["CA"]["cumulative"] == 100, "tie 场景 CA 累计 100（%s）" % cm["CA"])

    # --- 迟到早班：先只有 TL1/TL2 发车；M 在 CB 两趟吃满 100 ---
    must(sync(P, "S2", [
        boarding("f-e", "G1", "M", "TE", "VE", "07:00", 3),
        boarding("f-l1", "G1", "M", "TL1", "VL1", "09:00", 4),
        boarding("f-l2", "G1", "M", "TL2", "VL2", "12:00", 5),
        departure("d-l1", "TL1", "VL1", "09:10", "S2"),
        departure("d-l2", "TL2", "VL2", "12:10", "S3")]), "早晚班事实入账")
    # 注意：f-e 的发车事实尚未补传
    s1 = must(call(P, "/api/settlement/statement",
                   {"req_id": "redist-1", "now": hm("12:30")}), "重分配首期")["statement"]
    cm1 = {c["carrier_id"]: c for c in s1["carriers"]}
    # CA 仍只有 tie 的 100；CB = TL1 40 + TL2 60 = 100
    check(cm1["CA"]["cumulative"] == 100 and cm1["CB"]["cumulative"] == 100,
          "早班缺发车不计费：CA=100（tie 两趟）、CB=100（%s/%s）"
          % (cm1["CA"]["cumulative"], cm1["CB"]["cumulative"]))

    # 补传早班发车 → 重排：TE 60 先占，TL1 计 40，TL2 计 0
    must(sync(P, "S1", [departure("d-e", "TE", "VE", "07:10")]), "补传早班发车")
    s2 = must(call(P, "/api/settlement/statement",
                   {"req_id": "redist-2", "now": hm("12:40")}), "重分配二期")["statement"]
    cm2 = {c["carrier_id"]: c for c in s2["carriers"]}
    # CA = tie 100 + TE 60 = 160；CB = TL1 40 + TL2 0 = 40
    check(cm2["CA"]["cumulative"] == 160 and cm2["CA"]["period_amount"] == 60,
          "补传后 CA 累计 160、本期 +60（%s）" % cm2["CA"])
    check(cm2["CB"]["cumulative"] == 40 and cm2["CB"]["period_amount"] == -60,
          "补传后 CB 累计 40、本期扣减 -60（%s）" % cm2["CB"])
    lin = {l["fact_id"]: l for l in s2["lines"] if l["member"] == "M"}
    check(lin["f-e"]["charged"] == 60 and lin["f-l1"]["charged"] == 40
          and lin["f-l2"]["charged"] == 0,
          "额度按时间重排 60/40/0（%s/%s/%s）"
          % (lin["f-e"]["charged"], lin["f-l1"]["charged"], lin["f-l2"]["charged"]))

    # --- 冲销早班 TE 的 M：额度释放，TL2 补回 60；CA 扣 60、CB 加 60 ---
    rv = must(call(P, "/api/settlement/reversal", {
        "req_id": "rev-e", "fact_id": "f-e", "member": "M",
        "reason": "测试冲销早班"}), "冲销早班")
    check(rv["current_cumulative"] == {"CA": 100, "CB": 100},
          "冲销后即时重算 CA=100 CB=100（%s）" % rv["current_cumulative"])
    s3 = must(call(P, "/api/settlement/statement",
                   {"req_id": "redist-3", "now": hm("12:50")}), "重分配三期")["statement"]
    cm3 = {c["carrier_id"]: c for c in s3["carriers"]}
    check(cm3["CA"]["cumulative"] == 100 and cm3["CA"]["period_amount"] == -60,
          "三期 CA 累计回 100、本期扣减 -60")
    check(cm3["CB"]["cumulative"] == 100 and cm3["CB"]["period_amount"] == 60,
          "三期 CB 累计回 100、本期增加 +60（额度释放给午班）")
    old = must(call(P, "/api/settlement/statement/get", {"id": s2["id"]}),
               "取二期原单")["statement"]
    old_cb = next(c for c in old["carriers"] if c["carrier_id"] == "CB")
    check(old_cb["cumulative"] == 40, "二期原单仍为 CB=40，未被冲销回写")
    # 原上车事实与同事实其他乘客不受影响：给 f-e 再加一名乘客的场景在主演示覆盖；
    # 这里确认事实仍在
    facts = call(P, "/api/state")["facts"]
    check(any(f["id"] == "f-e" for f in facts), "冲销保留原上车事实 f-e")

    # --- 幂等：同标识同内容重放；异内容拒绝（出账/冲销） ---
    dup = must(call(P, "/api/settlement/statement",
                    {"req_id": "redist-2", "now": hm("12:40")}), "重放出账")
    check(dup.get("duplicate") and dup["statement"]["id"] == s2["id"],
          "出账 req_id 重放返回原结算单")
    expect_err(call(P, "/api/settlement/statement",
                    {"req_id": "redist-2", "now": hm("12:41")}),
               "不同内容", "同出账标识不同内容")
    dupr = must(call(P, "/api/settlement/reversal", {
        "req_id": "rev-e", "fact_id": "f-e", "member": "M",
        "reason": "测试冲销早班"}), "重放冲销")
    check(dupr.get("duplicate") and dupr["reversal"]["id"] == rv["reversal"]["id"],
          "冲销 req_id 重放返回原冲销")
    expect_err(call(P, "/api/settlement/reversal", {
        "req_id": "rev-e", "fact_id": "f-e", "member": "M", "reason": "别的原因"}),
        "不同内容", "同冲销标识不同内容")
    shutil.rmtree(base, ignore_errors=True)


def scenario_payments(P, base):
    """付款单余额约束、并发竞争、实付区间、扣减后登记。"""
    setup_world(P, [{"id": "C1", "name": "独承运"}],
                [{"id": "T1", "vehicle": "V1", "seq": 1, "origin": "A", "dest": "B",
                  "win_start": hm("08:00"), "win_end": hm("09:00"), "capacity": 5}],
                [{"trip_id": "T1", "carrier_id": "C1", "price": 1000}], cap=10000)
    must(sync(P, "S1", [
        boarding("f1", "G1", "P", "T1", "V1", "08:30", 1),
        departure("d1", "T1", "V1", "08:40")]), "乘车与发车")
    s1 = must(call(P, "/api/settlement/statement",
                   {"req_id": "pay-bill-1", "now": hm("09:00")}), "出账")["statement"]
    check(s1["carriers"][0]["cumulative"] == 1000, "C1 首期累计 1000")

    p1 = must(call(P, "/api/settlement/payment", {
        "req_id": "pay-1", "carrier_id": "C1", "amount": 600,
        "now": hm("09:10")}), "开单 600")
    pid1 = p1["payment"]["id"]
    check(p1["carrier"]["available"] == 400 and p1["carrier"]["pending"] == 600,
          "开 600 后可开余额 400")
    expect_err(call(P, "/api/settlement/payment", {
        "req_id": "pay-over", "carrier_id": "C1", "amount": 401}),
        "可开余额 400", "超额开单 401")
    expect_err(call(P, "/api/settlement/payment", {
        "req_id": "pay-zero", "carrier_id": "C1", "amount": 0}),
        "正整数", "零金额开单")

    # 并发竞争剩余 400：两单各 400，恰好一方成功
    race = []

    def race_open(rid):
        race.append((rid, call(P, "/api/settlement/payment", {
            "req_id": rid, "carrier_id": "C1", "amount": 400, "now": hm("09:11")})))

    ths = [threading.Thread(target=race_open, args=(r,))
           for r in ("pay-race-a", "pay-race-b")]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    wins = [r for _, r in race if "error" not in r]
    loses = [r for _, r in race if "error" in r]
    check(len(wins) == 1 and len(loses) == 1, "并发 400 竞争恰好一方成功：%s"
          % [(rid, "ok" if "error" not in r else r["error"][:30]) for rid, r in race])
    race_pid = wins[0]["payment"]["id"]
    ov = call(P, "/api/settlement/overview")
    c1 = carrier(ov, "C1")
    check(c1["pending"] == 1000 and c1["available"] == 0,
          "待确认合计 600+400=1000、可开 0（%s）" % c1)
    expect_err(call(P, "/api/settlement/payment", {
        "req_id": "pay-after-full", "carrier_id": "C1", "amount": 1}),
        "可开余额 0", "额度占满后再开 1 被拒")

    # 结果金额区间校验（订单仍 pending，不改变状态）
    expect_err(call(P, "/api/settlement/payment/result", {
        "req_id": "res-bad-over", "payment_id": pid1, "actual_amount": 601}),
        "超出开单金额", "实付 601 > 开单 600")
    expect_err(call(P, "/api/settlement/payment/result", {
        "req_id": "res-bad-neg", "payment_id": pid1, "actual_amount": -1}),
        "非负整数", "负实付")
    r1 = must(call(P, "/api/settlement/payment/result", {
        "req_id": "res-1", "payment_id": pid1, "actual_amount": 600,
        "now": hm("09:20")}), "p1 足额结果")
    check(r1["carrier"]["paid"] == 600 and r1["carrier"]["pending"] == 400
          and r1["carrier"]["balance"] == 400,
          "p1 入账后 实付600/待确认400/余额400（%s）" % r1["carrier"])
    rr = must(call(P, "/api/settlement/payment/result", {
        "req_id": "res-race", "payment_id": race_pid, "actual_amount": 300,
        "now": hm("09:21")}), "竞争单部分实付 300")
    check(rr["payment"]["status"] == "settled"
          and rr["carrier"]["paid"] == 900 and rr["carrier"]["pending"] == 0
          and rr["carrier"]["balance"] == 100,
          "部分实付 300 入账：实付合计 900、余额 100")
    expect_err(call(P, "/api/settlement/payment/result", {
        "req_id": "res-1-again", "payment_id": pid1, "actual_amount": 600}),
        "已登记最终实付结果", "已结算单重复结果被拒")
    dup = must(call(P, "/api/settlement/payment/result", {
        "req_id": "res-1", "payment_id": pid1, "actual_amount": 600,
        "now": hm("09:20")}), "重放结果")
    check(dup.get("duplicate"), "付款结果 req_id 重放判重")
    expect_err(call(P, "/api/settlement/payment/result", {
        "req_id": "res-1", "payment_id": pid1, "actual_amount": 599,
        "now": hm("09:20")}), "不同内容", "同结果标识异内容拒绝")

    # 余额 100 时再开 100 单；随后冲销唯一乘车 → 结算扣减使余额为负，
    # 先前已开付款单的结果仍必须能登记
    p3 = must(call(P, "/api/settlement/payment", {
        "req_id": "pay-3", "carrier_id": "C1", "amount": 100,
        "now": hm("09:30")}), "余额100时开100单")
    pid3 = p3["payment"]["id"]
    must(call(P, "/api/settlement/reversal", {
        "req_id": "rev-f1", "fact_id": "f1", "member": "P",
        "reason": "测试全额冲销"}), "冲销唯一乘车")
    s2 = must(call(P, "/api/settlement/statement",
                   {"req_id": "pay-bill-2", "now": hm("09:35")}), "扣减出账")["statement"]
    c1row = s2["carriers"][0]
    check(c1row["cumulative"] == 0 and c1row["period_amount"] == -1000,
          "冲销后二期累计 0、本期 -1000（%s）" % c1row)
    r3 = must(call(P, "/api/settlement/payment/result", {
        "req_id": "res-3", "payment_id": pid3, "actual_amount": 100,
        "now": hm("09:40"), "note": "扣减后登记现场结果"}),
        "扣减导致余额不足仍登记付款结果")
    check(r3["payment"]["status"] == "settled", "p3 结果登记成功")
    check(r3["carrier"]["billed"] == 0 and r3["carrier"]["paid"] == 1000
          and r3["carrier"]["balance"] == -1000,
          "负余额口径：已出账 0（两期相抵）− 实付 1000 = -1000，留待后续抵扣（%s）"
          % r3["carrier"])
    shutil.rmtree(base, ignore_errors=True)


def scenario_restart(P, dbpath):
    """重启后状态与幂等恢复。"""
    setup_world(P, [{"id": "C1", "name": "重启承运"}],
                [{"id": "T1", "vehicle": "V1", "seq": 1, "origin": "A", "dest": "B",
                  "win_start": hm("08:00"), "win_end": hm("09:00"), "capacity": 5}],
                [{"trip_id": "T1", "carrier_id": "C1", "price": 500}], cap=500)
    must(sync(P, "S1", [
        boarding("f1", "G1", "P", "T1", "V1", "08:30", 1),
        departure("d1", "T1", "V1", "08:40")]), "事实")
    s1 = must(call(P, "/api/settlement/statement",
                   {"req_id": "restart-bill-1", "now": hm("09:00")}), "一期")["statement"]
    pay = must(call(P, "/api/settlement/payment", {
        "req_id": "restart-pay-1", "carrier_id": "C1", "amount": 300,
        "now": hm("09:05")}), "开单")["payment"]
    must(call(P, "/api/settlement/reversal", {
        "req_id": "restart-rev-1", "fact_id": "f1", "member": "P",
        "reason": "重启前冲销"}), "冲销")
    s2 = must(call(P, "/api/settlement/statement",
                   {"req_id": "restart-bill-2", "now": hm("09:10")}), "二期")["statement"]
    return s1, pay, s2


def scenario_reversal_multi_member(P, base):
    """一条上车事实含多名团员：冲销其中一人，原事实与其他人票款保留。"""
    setup_world(P, [{"id": "CA", "name": "多成员承运"}],
                [{"id": "T1", "vehicle": "V1", "seq": 1, "origin": "A", "dest": "B",
                  "win_start": hm("07:50"), "win_end": hm("08:20"), "capacity": 10}],
                [{"trip_id": "T1", "carrier_id": "CA", "price": 600}], cap=1000)
    # 两人同乘一条上车事实 f2：一条事实按登记班次计一趟/人，共两个乘客趟次
    f2 = {"id": "f2", "kind": "boarding", "group_id": "G1", "trip_id": "T1",
          "vehicle": "V1", "station": "S1", "members": j(["A", "B"]),
          "seg": 1, "covers": j([1]), "alloc_version": None, "ts": hm("08:05")}
    r = sync(P, "S1", [f2, departure("d1", "T1", "V1", "08:10")], now="08:15")
    assert "f2" in r["accepted"] and "d1" in r["accepted"], r
    s1 = must(call(P, "/api/settlement/statement",
                   {"req_id": "mm-bill-1", "now": hm("08:30")}), "多人首期")["statement"]
    # A、B 各自日封顶 1000，票价 600 全额：CA 累计 1200
    check(s1["carriers"][0]["cumulative"] == 1200,
          "两人各计 600，CA 累计 1200（%s）" % s1["carriers"][0]["cumulative"])
    rv = must(call(P, "/api/settlement/reversal", {
        "req_id": "mm-rev-a", "fact_id": "f2", "member": "A",
        "reason": "仅冲销 f2 中的 A"}), "冲销 f2 的 A")
    check(rv["current_cumulative"] == {"CA": 600},
          "冲销 A 后即时累计 600（f2 中 B 的票款保留）：%s"
          % rv["current_cumulative"])
    st = call(P, "/api/state")
    f2_row = next(f for f in st["facts"] if f["id"] == "f2")
    check(f2_row["members"] == j(["A", "B"]),
          "原上车事实 f2 保留且名单仍为 [A,B]（%s）" % f2_row["members"])
    s2 = must(call(P, "/api/settlement/statement",
                   {"req_id": "mm-bill-2", "now": hm("08:40")}), "多人二期")["statement"]
    c2 = s2["carriers"][0]
    check(c2["cumulative"] == 600 and c2["period_amount"] == -600,
          "二期 CA 累计 600、本期扣减 -600（只扣 A 的那一趟）")
    f2_lines = [l for l in s2["lines"] if l["fact_id"] == "f2"]
    check(len(f2_lines) == 1 and f2_lines[0]["member"] == "B"
          and f2_lines[0]["charged"] == 600,
          "f2 仅剩 B 的依据行且仍计 600：%s" % f2_lines)
    expect_err(call(P, "/api/settlement/reversal", {
        "req_id": "mm-rev-a-again", "fact_id": "f2", "member": "A",
        "reason": "重复"}), "已冲销", "f2/A 二次冲销拒绝")
    must(call(P, "/api/settlement/reversal", {
        "req_id": "mm-rev-b", "fact_id": "f2", "member": "B",
        "reason": "再冲销 B"}), "冲销 f2 的 B")
    s3 = must(call(P, "/api/settlement/statement",
                   {"req_id": "mm-bill-3", "now": hm("08:50")}), "多人三期")["statement"]
    check(s3["carriers"][0]["cumulative"] == 0
          and s3["carriers"][0]["period_amount"] == -600,
          "f2 两人均冲销后三期累计 0、再扣 -600")
    shutil.rmtree(base, ignore_errors=True)


def scenario_concurrency(P, base):
    """出账与冲销并发：每期快照自洽、序号链连续、同标识并发重放只生一单。"""
    setup_world(P,
                [{"id": "CA", "name": "甲"}, {"id": "CB", "name": "乙"},
                 {"id": "CC", "name": "丙"}],
                [{"id": "E1", "vehicle": "V1", "seq": 1, "origin": "S1", "dest": "S2",
                  "win_start": hm("07:00"), "win_end": hm("08:00"), "capacity": 50},
                 {"id": "L1", "vehicle": "V2", "seq": 2, "origin": "S2", "dest": "S3",
                  "win_start": hm("09:00"), "win_end": hm("10:00"), "capacity": 50},
                 {"id": "L2", "vehicle": "V3", "seq": 3, "origin": "S3", "dest": "S4",
                  "win_start": hm("11:00"), "win_end": hm("12:00"), "capacity": 50}],
                [{"trip_id": "E1", "carrier_id": "CA", "price": 100},
                 {"trip_id": "L1", "carrier_id": "CB", "price": 200},
                 {"trip_id": "L2", "carrier_id": "CC", "price": 300}],
                cap=100000)
    facts = []
    for i, (g, m) in enumerate([("G1", "A"), ("G2", "B"), ("G3", "C"), ("G4", "D")]):
        facts.append(boarding("f-e-%d" % i, g, m, "E1", "V1", "07:%02d" % (10 + i), 1))
        facts.append(boarding("f-l1-%d" % i, g, m, "L1", "V2", "09:%02d" % (5 + i), 2))
        facts.append(boarding("f-l2-%d" % i, g, m, "L2", "V3", "11:%02d" % (5 + i), 3))
    facts += [departure("d-e", "E1", "V1", "07:50"),
              departure("d-l1", "L1", "V2", "09:50"),
              departure("d-l2", "L2", "V3", "11:50")]
    r = sync(P, "S1", facts, now="12:30")
    assert len(r["accepted"]) == len(facts), r
    s0 = must(call(P, "/api/settlement/statement",
                   {"req_id": "cc-bill-0", "now": hm("12:30")}), "初始期")["statement"]
    check(s0["seq"] == 1 and s0["line_count"] == 12, "初始期 12 个乘客趟次")

    results = []
    lock = threading.Lock()

    def worker(fn):
        resp = fn()
        with lock:
            results.append(resp)

    threads = []
    # 4 个不同标识的出账并发
    for i in range(4):
        threads.append(threading.Thread(
            target=worker, args=(lambda i=i: call(P, "/api/settlement/statement", {
                "req_id": "cc-bill-%d" % (i + 1), "now": hm("12:31")}),)))
    # 2 个冲销并发（不同乘客对）
    threads.append(threading.Thread(
        target=worker, args=(lambda: call(P, "/api/settlement/reversal", {
            "req_id": "cc-rev-1", "fact_id": "f-l2-0", "member": "A",
            "reason": "并发冲销1", "now": hm("12:31")}),)))
    threads.append(threading.Thread(
        target=worker, args=(lambda: call(P, "/api/settlement/reversal", {
            "req_id": "cc-rev-2", "fact_id": "f-l1-3", "member": "D",
            "reason": "并发冲销2", "now": hm("12:31")}),)))
    # 同一标识的两个完全相同出账并发：应只有一单，另一路拿重放
    same_body = {"req_id": "cc-bill-same", "now": hm("12:31")}
    threads.append(threading.Thread(
        target=worker, args=(lambda: call(P, "/api/settlement/statement", same_body),)))
    threads.append(threading.Thread(
        target=worker, args=(lambda: call(P, "/api/settlement/statement", dict(same_body)),)))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    errors = [r for r in results if isinstance(r, dict) and "error" in r]
    check(not errors, "并发 8 个请求全部业务成功（错误：%s）" % errors[:2])

    lst = must(call(P, "/api/settlement/statements"), "并发后列表")["statements"]
    seqs = [s["seq"] for s in lst]
    check(seqs == sorted(seqs) and len(set(seqs)) == len(seqs),
          "结算单序号唯一且连续：%s" % seqs)
    # 共 1（初始）+4（不同标识）+1（同标识只生一单）= 6 期
    check(len(lst) == 6, "同标识并发只产生一期：共 %d 期（期望 6）" % len(lst))
    same_ids = [r["statement"]["id"] for r in results
                if isinstance(r, dict) and r.get("statement")
                and r["statement"].get("req_id") == "cc-bill-same"]
    check(len(set(same_ids)) == 1 and len(same_ids) == 2,
          "同标识并发两路返回同一结算单 %s" % same_ids)

    # 逐期自洽：行金额按承运方汇总 == carrier cumulative；
    # 本期 period == cumulative − 上一期同承运方 cumulative
    by_seq = {s["seq"]: s for s in lst}
    for seq in sorted(by_seq):
        detail = must(call(P, "/api/settlement/statement/get",
                           {"id": by_seq[seq]["id"]}), "取第%d期" % seq)["statement"]
        sums = {}
        for ln in detail["lines"]:
            sums[ln["carrier_id"]] = sums.get(ln["carrier_id"], 0) + ln["charged"]
        for c in detail["carriers"]:
            check(sums.get(c["carrier_id"], 0) == c["cumulative"],
                  "第%d期 %s 行汇总 %d == 累计 %d"
                  % (seq, c["carrier_id"], sums.get(c["carrier_id"], 0),
                     c["cumulative"]))
            if seq > 1:
                prev = next(pc for pc in by_seq[seq - 1]["carriers"]
                            if pc["carrier_id"] == c["carrier_id"])
                check(c["previous_cumulative"] == prev["cumulative"]
                      and c["period_amount"] == c["cumulative"] - prev["cumulative"],
                      "第%d期 %s 相抵链正确（本期累计%d−上期%s累计%d=%d）"
                      % (seq, c["carrier_id"], c["cumulative"],
                         c["carrier_id"], prev["cumulative"], c["period_amount"]))
    # 并发批次结束后再出一期“收尾单”：此时所有冲销均已落库，
    # 看板当前重算必须与该收尾单累计完全一致
    sf = must(call(P, "/api/settlement/statement",
                   {"req_id": "cc-bill-final", "now": hm("12:32")}), "收尾出账")["statement"]
    ov = call(P, "/api/settlement/overview")
    check(ov["current"]["cumulative"]
          == {c["carrier_id"]: c["cumulative"] for c in sf["carriers"]},
          "并发变动全部落库后，当前重算与收尾单累计一致：%s"
          % ov["current"]["cumulative"])
    # 收尾单相对并发期序列的相抵链同样成立
    lst2 = must(call(P, "/api/settlement/statements"), "含收尾的列表")["statements"]
    check(len(lst2) == 7 and [s["seq"] for s in lst2][-1] == 7,
          "收尾单 seq=7，总期数 7（实际 %d）" % len(lst2))
    shutil.rmtree(base, ignore_errors=True)


def main():
    base1 = tempfile.mkdtemp(prefix="settle-rules-1-")
    coord1, srv1 = make_coordinator(8922, os.path.join(base1, "c.db"))
    try:
        scenario_cap_and_reversal(8922, base1)
    finally:
        srv1.shutdown()
        srv1.server_close()

    base2 = tempfile.mkdtemp(prefix="settle-rules-2-")
    coord2, srv2 = make_coordinator(8923, os.path.join(base2, "c.db"))
    try:
        scenario_payments(8923, base2)
    finally:
        srv2.shutdown()
        srv2.server_close()

    base3 = tempfile.mkdtemp(prefix="settle-rules-3-")
    db3 = os.path.join(base3, "c.db")
    coord3, srv3 = make_coordinator(8924, db3)
    try:
        s1, pay, s2 = scenario_restart(8924, db3)
        before = call(8924, "/api/settlement/overview")
        srv3.shutdown()
        srv3.server_close()
        coord3b, srv3b = make_coordinator(8924, db3)
        after = call(8924, "/api/settlement/overview")
        check(after["cap"] == 500, "重启后封顶恢复 500")
        check(len(after["statements"]) == 2 and len(after["reversals"]) == 1
              and len(after["payments"]) == 1, "重启后两期/一冲销/一付款单恢复")
        cb = carrier(after, "C1")
        check(cb["billed"] == s2["carriers"][0]["cumulative"]
              and cb["pending"] == 300 and cb["paid"] == 0,
              "重启后 C1 已出账=%d（二期累计）、待确认 300" % cb["billed"])
        dup_bill = must(call(8924, "/api/settlement/statement", {
            "req_id": "restart-bill-1", "now": hm("09:00")}), "重启重放一期")
        check(dup_bill.get("duplicate") and dup_bill["statement"]["id"] == s1["id"],
              "重启后出账标识重放返回原单")
        dup_pay = must(call(8924, "/api/settlement/payment", {
            "req_id": "restart-pay-1", "carrier_id": "C1", "amount": 300,
            "now": hm("09:05")}), "重启重放开单")
        check(dup_pay.get("duplicate") and dup_pay["payment"]["id"] == pay["id"],
              "重启后开单标识重放返回原付款单、不重复占用")
        # 重启后登记该单结果（扣减后累计为 0，仍允许）
        res = must(call(8924, "/api/settlement/payment/result", {
            "req_id": "restart-res-1", "payment_id": pay["id"],
            "actual_amount": 300, "now": hm("09:15")}), "重启后登记结果")
        check(res["carrier"]["balance"] == -300,
              "重启后结果入账：已出账 0（冲销后二期累计0）− 实付300 = -300")
        srv3b.shutdown()
        srv3b.server_close()
    finally:
        shutil.rmtree(base3, ignore_errors=True)

    base4 = tempfile.mkdtemp(prefix="settle-rules-4-")
    coord4, srv4 = make_coordinator(8925, os.path.join(base4, "c.db"))
    try:
        scenario_concurrency(8925, base4)
    finally:
        srv4.shutdown()
        srv4.server_close()
        shutil.rmtree(base4, ignore_errors=True)

    base5 = tempfile.mkdtemp(prefix="settle-rules-5-")
    coord5, srv5 = make_coordinator(8926, os.path.join(base5, "c.db"))
    try:
        scenario_reversal_multi_member(8926, base5)
    finally:
        srv5.shutdown()
        srv5.server_close()
        shutil.rmtree(base5, ignore_errors=True)

    print("\n票款结算边界与并发规则测试全部通过。")


if __name__ == "__main__":
    main()
