#!/usr/bin/env python3
"""票款结算本地 HTTP 演示（可重复跑，断言失败以非零码退出）。

场景（2026-12-08 艺术节运营日，金额一律为非负整数“分”）：
  1. 财务登记两家承运方 CA 北辰早运 / CB 南岭接驳；给协调台已有班次绑定
     固定票价：早班 T-EARLY→CA 600，上午班 T-LATE1→CB 400，午班 T-LATE2→CB 600；
     设置每人每日票款上限 1000 分（登记后固定）。
  2. 各站台已合并当天上车事实与晚班发车回执；唯独早班 T-EARLY 的实际发车回执
     还在断网站台队列里（本演示先不推送 d-te-01）。
  3. 第一期结算单：早班乘车因无发车事实不计费；Lin/Zhou 当天两趟 CB 乘车
     按时间顺序吃满 1000 分封顶 → CB 累计应得 2000，CA 为 0。
  4. 财务凭第一期给 CB 开出 1500 分付款单（先前已发出的付款单）；超额开单被拒；
     并发开单竞争同一笔 CA 余额时恰好一方成功。
  5. 断网站台补传早班发车回执 d-te-01：早班两名单乘客（Lin/Chen）的 CA 票价
     开始计费；Lin 同一天三趟按时间重排封顶额度——早班 600 先占额度，
     上午班只计 400、午班计 0；Lin 当日合计仍是 1000（总票款没变），
     但 CA 累计 1200、CB 累计 1400，第二期 CB 本期扣减 600、CA 本期增加 1200。
  6. 财务对 Zhou 午班那条上车事实中的 Zhou 本人作票务冲销（保留事实与他人票款），
     第三期 CB 再扣 600（累计 800）；结算单全部为不可变快照。
  7. 先前开给 CB 的 1500 分付款单登记人工最终实付 1500：此刻 CB 累计已出账只有
     800（扣减后），结果登记不做余额闸门 → 入账后 CB 余额 = 800−1500 = −700，
     负余额留待后续票款抵扣。
  8. 协调台重启：结算单/冲销/付款单/幂等标识全部恢复，旧 req_id 重放只返回原结果；
     重启后第四期零差额也正常出账。
  9. 团签 / 安全 / 充电既有 HTTP 路由继续可用。

运行：python3 run_settlement_demo.py
"""
import os
import shutil
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import call, j  # noqa: E402
from coordinator import make_coordinator  # noqa: E402

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settlement_data")
PORT = 8912
DAY = "2026-12-08T"


def hm(clock):
    return DAY + clock + ":00"


def banner(t):
    print("\n" + "=" * 78 + "\n" + t + "\n" + "=" * 78)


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


def boarding(fid, gid, members, trip, vehicle, clock, station, cover):
    return {"id": fid, "kind": "boarding", "group_id": gid, "trip_id": trip,
            "vehicle": vehicle, "station": station, "members": j(members),
            "seg": cover, "covers": j([cover]), "alloc_version": None,
            "ts": hm(clock)}


def departure(fid, trip, vehicle, clock, station):
    return {"id": fid, "kind": "vehicle_departure", "group_id": None,
            "trip_id": trip, "vehicle": vehicle, "station": station,
            "members": "[]", "seg": None, "covers": "[]",
            "alloc_version": None, "ts": hm(clock)}


def carrier_map(ov):
    return {c["carrier_id"]: c for c in ov["carriers"]}


def stmt_by_req(ov, req_id):
    return next(s for s in ov["statements"] if s["req_id"] == req_id)


def main():
    shutil.rmtree(BASE, ignore_errors=True)
    os.makedirs(BASE)
    dbpath = os.path.join(BASE, "coord.db")

    banner("0. 启动协调台（: %d，独立 SQLite；结算状态全部落库可重启）" % PORT)
    coord, srv = make_coordinator(PORT, dbpath)
    ok("协调台已启动，票款结算路由挂载在 /api/settlement/*")

    banner("1. 登记承运方、已有班次、固定票价与每人每日封顶（非负整数分，登记后固定）")
    must(call(PORT, "/api/settlement/carriers", {"carriers": [
        {"id": "C-A", "name": "北辰早运"},
        {"id": "C-B", "name": "南岭接驳"}]}), "登记两家承运方")
    must(call(PORT, "/api/trips", {"trips": [
        {"id": "T-EARLY", "vehicle": "VE1", "seq": 1, "origin": "S1", "dest": "S2",
         "win_start": hm("07:20"), "win_end": hm("07:40"), "capacity": 20},
        {"id": "T-LATE1", "vehicle": "VL1", "seq": 2, "origin": "S2", "dest": "S3",
         "win_start": hm("08:50"), "win_end": hm("09:10"), "capacity": 20},
        {"id": "T-LATE2", "vehicle": "VL2", "seq": 3, "origin": "S3", "dest": "S4",
         "win_start": hm("11:50"), "win_end": hm("12:10"), "capacity": 20}]}),
        "登记三个已有班次")
    r = must(call(PORT, "/api/settlement/bindings", {"bindings": [
        {"trip_id": "T-EARLY", "carrier_id": "C-A", "price": 600},
        {"trip_id": "T-LATE1", "carrier_id": "C-B", "price": 400},
        {"trip_id": "T-LATE2", "carrier_id": "C-B", "price": 600}]}), "绑定票价")
    assert len(r["bound"]) == 3
    ok("T-EARLY 早班 → C-A 600 分；T-LATE1 上午班 → C-B 400；T-LATE2 午班 → C-B 600")
    # 固定性：同内容重绑判重；不同内容拒绝
    r = must(call(PORT, "/api/settlement/bindings", {"bindings": [
        {"trip_id": "T-EARLY", "carrier_id": "C-A", "price": 600}]}), "同内容重绑")
    assert r["duplicates"] == ["T-EARLY"], r
    expect_err(call(PORT, "/api/settlement/bindings", {"bindings": [
        {"trip_id": "T-EARLY", "carrier_id": "C-B", "price": 999}]}),
        "登记后固定", "改绑早班票价/承运方")
    expect_err(call(PORT, "/api/settlement/bindings", {"bindings": [
        {"trip_id": "T-NOPE", "carrier_id": "C-A", "price": 100}]}),
        "不存在", "给未知班次绑定")
    must(call(PORT, "/api/settlement/cap", {"cap": 1000}), "设置日封顶 1000 分")
    must(call(PORT, "/api/settlement/cap", {"cap": 1000}), "同值重设封顶")
    expect_err(call(PORT, "/api/settlement/cap", {"cap": 1200}),
               "登记后固定", "更改封顶额")
    expect_err(call(PORT, "/api/settlement/cap", {"cap": -1}),
               "非负整数", "负封顶")
    ok("每人每日票款上限 1000 分（=10 元），重复同值判重、改值/负值拒绝")

    # 团名单：乘客身份 = 团 ID + 名单成员
    must(call(PORT, "/api/groups", {
        "id": "G1", "name": "晨光团", "members": ["Lin", "Chen"],
        "pairs": [], "itinerary": ["S1", "S2", "S3", "S4"]}), "登记 G1 名单")
    must(call(PORT, "/api/groups", {
        "id": "G2", "name": "山风团", "members": ["Zhou"],
        "pairs": [], "itinerary": ["S1", "S2", "S3", "S4"]}), "登记 G2 名单")

    banner("2. 合并已接受的上车事实与晚班发车回执（早班发车回执仍在断网站台队列）")
    # 早班 07:25 的上车事实已由 S1 合并（两名乘客同乘一条事实，只算一趟/人）
    r = must(call(PORT, "/api/sync", {"station": "S1", "now": hm("07:30"), "facts": [
        boarding("f-b-early", "G1", ["Lin", "Chen"], "T-EARLY", "VE1",
                  "07:25", "S1", 1)]}), "S1 合并早班上车事实")
    assert r["accepted"] == ["f-b-early"], r
    # S2/S3 的四趟后续上车 + 上午/午班实际发车回执正常合并
    r = must(call(PORT, "/api/sync", {"station": "S2", "now": hm("12:40"), "facts": [
        boarding("f-b-l1-lin", "G1", ["Lin"], "T-LATE1", "VL1",
                 "09:05", "S2", 2),
        boarding("f-b-l1-zhou", "G2", ["Zhou"], "T-LATE1", "VL1",
                 "09:06", "S2", 2),
        departure("d-tl1", "T-LATE1", "VL1", "09:10", "S2")]}),
        "S2 合并上午班事实与发车回执")
    assert set(r["accepted"]) == {"f-b-l1-lin", "f-b-l1-zhou", "d-tl1"}, r
    r = must(call(PORT, "/api/sync", {"station": "S3", "now": hm("12:40"), "facts": [
        boarding("f-b-l2-lin", "G1", ["Lin"], "T-LATE2", "VL2",
                 "12:05", "S3", 3),
        boarding("f-b-l2-zhou", "G2", ["Zhou"], "T-LATE2", "VL2",
                 "12:06", "S3", 3),
        departure("d-tl2", "T-LATE2", "VL2", "12:10", "S3")]}),
        "S3 合并午班事实与发车回执")
    assert set(r["accepted"]) == {"f-b-l2-lin", "f-b-l2-zhou", "d-tl2"}, r
    ov = call(PORT, "/api/settlement/overview")
    assert ov["cap"] == 1000
    ok("5 条上车事实（6 个乘客趟次）与 T-LATE1/T-LATE2 发车事实已入账；"
       "T-EARLY 仅有上车事实、缺实际发车事实 → 暂不计费")

    banner("3. 第一期结算单（12:40 出账）：早班不计费，CB 两乘客各吃满封顶")
    s1_body = {"req_id": "bill-20261208-1", "now": hm("12:40"),
               "note": "首期：早班发车回执未补传"}
    s1 = must(call(PORT, "/api/settlement/statement", s1_body), "出第一期结算单")
    st1 = s1["statement"]
    assert st1["seq"] == 1
    cm1 = {c["carrier_id"]: c for c in st1["carriers"]}
    assert cm1["C-A"]["cumulative"] == 0 and cm1["C-A"]["period_amount"] == 0, cm1
    assert cm1["C-B"]["cumulative"] == 2000 and cm1["C-B"]["period_amount"] == 2000, cm1
    assert st1["line_count"] == 4, st1["line_count"]  # 只有 4 条后续乘客趟次
    pt = call(PORT, "/api/settlement/overview")["current"]["passenger_day_total"]
    assert pt["G1|Lin|2026-12-08"] == 1000, pt
    assert pt["G2|Zhou|2026-12-08"] == 1000, pt
    ok("第一期累计应得：C-A=0（早班缺发车事实）；C-B=2000（Lin 400+600 封顶到 1000，"
       "Zhou 同），本期增加 +2000")
    for ln in sorted(st1["lines"], key=lambda x: (x["member"], x["boarded_at"])):
        print("    依据 %s %s %s 票价%4d 计%4d 封顶扣减%4d（当日第%d趟）"
              % (ln["member"], ln["fact_id"], ln["trip_id"], ln["price"],
                 ln["charged"], ln["capped"], ln["day_order"]))

    banner("4. 财务凭第一期给 C-B 开出 1500 分付款单；余额约束与幂等")
    pay1 = must(call(PORT, "/api/settlement/payment", {
        "req_id": "pay-cb-1", "carrier_id": "C-B", "amount": 1500,
        "now": hm("12:45"), "note": "首期结算后预付"}), "开 C-B 付款单 1500")
    p1_id = pay1["payment"]["id"]
    assert pay1["carrier"]["billed"] == 2000 and pay1["carrier"]["paid"] == 0
    assert pay1["carrier"]["pending"] == 1500
    assert pay1["carrier"]["balance"] == 2000 and pay1["carrier"]["available"] == 500
    ok("付款单 %s 已开出待确认：C-B 已出账 2000、实付 0、待确认 1500、"
       "余额 2000、可再开 500" % p1_id)
    expect_err(call(PORT, "/api/settlement/payment", {
        "req_id": "pay-cb-over", "carrier_id": "C-B", "amount": 600,
        "now": hm("12:46")}), "可开余额 500", "超额开单 600")
    expect_err(call(PORT, "/api/settlement/payment", {
        "req_id": "pay-cb-zero", "carrier_id": "C-B", "amount": 0}),
        "正整数", "零金额开单")
    expect_err(call(PORT, "/api/settlement/payment", {
        "req_id": "pay-cb-x", "carrier_id": "C-X", "amount": 100}),
        "未知承运方", "给未知承运方开单")
    # 开单请求原样重送：只生效一次，返回同一付款单
    dup = must(call(PORT, "/api/settlement/payment", {
        "req_id": "pay-cb-1", "carrier_id": "C-B", "amount": 1500,
        "now": hm("12:45"), "note": "首期结算后预付"}), "重送开单")
    assert dup.get("duplicate") and dup["payment"]["id"] == p1_id, dup
    ov = call(PORT, "/api/settlement/overview")
    assert carrier_map(ov)["C-B"]["pending"] == 1500  # 没有重复占用
    ok("同一开单标识原样重送判重，待确认仍为 1500，未重复动用余额")
    expect_err(call(PORT, "/api/settlement/payment", {
        "req_id": "pay-cb-1", "carrier_id": "C-B", "amount": 1499,
        "now": hm("12:45"), "note": "篡改金额"}),
        "不同内容", "同标识不同内容开单")

    banner("5. 断网站台补传早班发车回执 d-te-01（关键变动）")
    r = must(call(PORT, "/api/sync", {"station": "S1", "now": hm("13:00"), "facts": [
        departure("d-te-01", "T-EARLY", "VE1", "07:35", "S1")]}),
        "补传 T-EARLY 实际发车回执")
    assert r["accepted"] == ["d-te-01"], r
    r2 = must(call(PORT, "/api/sync", {"station": "S1", "now": hm("13:01"), "facts": [
        departure("d-te-01", "T-EARLY", "VE1", "07:35", "S1")]}),
        "重传同一发车回执")
    assert "d-te-01" in r2["duplicates"], r2
    ok("早班发车事实入账且重传判重：T-EARLY 从此满足计费条件")

    banner("6. 第二期结算单：封顶额度在同一人同一天重新分配，两家承运方应收变化")
    s2_body = {"req_id": "bill-20261208-2", "now": hm("13:05"),
               "note": "补传早班发车回执后重算"}
    s2 = must(call(PORT, "/api/settlement/statement", s2_body), "出第二期结算单")
    st2 = s2["statement"]
    assert st2["seq"] == 2 and st2["line_count"] == 6, st2["line_count"]
    cm2 = {c["carrier_id"]: c for c in st2["carriers"]}
    assert cm2["C-A"]["previous_cumulative"] == 0
    assert cm2["C-A"]["cumulative"] == 1200 and cm2["C-A"]["period_amount"] == 1200, cm2
    assert cm2["C-B"]["previous_cumulative"] == 2000
    assert cm2["C-B"]["cumulative"] == 1400 and cm2["C-B"]["period_amount"] == -600, cm2
    ov = call(PORT, "/api/settlement/overview")
    pt2 = ov["current"]["passenger_day_total"]
    assert pt2["G1|Lin|2026-12-08"] == 1000, pt2   # 总票款未变
    assert pt2["G1|Chen|2026-12-08"] == 600, pt2
    assert pt2["G2|Zhou|2026-12-08"] == 1000, pt2
    ok("C-A 累计 0→1200（本期增加 +1200：Lin 早班 600 + Chen 早班 600）")
    ok("C-B 累计 2000→1400（本期扣减 −600）：Lin 的额度被 07:25 早班先占 600，"
       "09:05 上午班只计 400、12:05 午班计 0")
    ok("Lin 当日实计合计仍为 1000（600+400+0）——乘客总票款没变，"
       "差额全部体现在两家承运方之间的期别调整")
    print("    Lin（G1）当日封顶分配（上限 1000，按上车时间+事实 ID 排序）：")
    for ln in sorted((l for l in st2["lines"] if l["member"] == "Lin"),
                     key=lambda x: x["day_order"]):
        print("      第%d趟 %s %s %s 上车%s 票价%4d → 实计%4d（封顶挤掉%4d）→ %s"
              % (ln["day_order"], ln["fact_id"], ln["trip_id"], ln["carrier_id"],
                 ln["boarded_at"][11:16], ln["price"], ln["charged"],
                 ln["capped"], ln["carrier_id"]))
    print("    Chen（G1）：早班一趟实计 600 → C-A；Zhou（G2）：400+600=1000 → C-B")

    banner("7. 并发开单不能重复动用同一笔余额（C-A 余额 1200，两单各 800 竞争）")
    race = []

    def open_race(rid):
        race.append((rid, call(PORT, "/api/settlement/payment", {
            "req_id": rid, "carrier_id": "C-A", "amount": 800,
            "now": hm("13:10")})))

    ths = [threading.Thread(target=open_race, args=(rid,))
           for rid in ("pay-ca-race-a", "pay-ca-race-b")]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    wins = [(rid, r) for rid, r in race if "error" not in r]
    loses = [(rid, r) for rid, r in race if "error" in r]
    for rid, r in race:
        print("    %s → %s" % (rid, "成功 " + r["payment"]["id"]
                               if "error" not in r else "拒绝：" + r["error"]))
    assert len(wins) == 1 and len(loses) == 1, race
    assert "可开余额 400" in loses[0][1]["error"], loses
    ov = call(PORT, "/api/settlement/overview")
    ca = carrier_map(ov)["C-A"]
    assert ca["billed"] == 1200 and ca["pending"] == 800 and ca["available"] == 400, ca
    race_pid = wins[0][1]["payment"]["id"]
    ok("两个并发开单经单库串行化：恰好一方占用 800，另一方因可开余额仅 400 被拒；"
       "C-A 待确认=800、可开=400")

    banner("8. 票务冲销：冲销 Zhou 午班那一名乘客，保留原事实与其他票款，重算封顶")
    rev_body = {"req_id": "rev-zhou-l2", "fact_id": "f-b-l2-zhou",
                "member": "Zhou", "reason": "现场核对该乘客午班未实际乘坐，票务冲销",
                "now": hm("13:20")}
    rv = must(call(PORT, "/api/settlement/reversal", rev_body), "登记冲销")
    assert rv["reversal"]["fact_id"] == "f-b-l2-zhou"
    assert rv["current_cumulative"] == {"C-A": 1200, "C-B": 800}, rv
    ok("冲销入账：Zhou 午班趟次（实计 600）移除后，其上午班 400 独立计费；"
       "当前重算累计 C-A=1200 / C-B=800（原上车事实 f-b-l2-zhou 仍在 facts 中）")
    assert any(f["id"] == "f-b-l2-zhou" and f["kind"] == "boarding"
               for f in call(PORT, "/api/state")["facts"])
    # 幂等 / 冲突 / 重复冲销 / 乘客不在事实名单
    dup = must(call(PORT, "/api/settlement/reversal", rev_body), "重送冲销")
    assert dup.get("duplicate") and dup["reversal"]["id"] == rv["reversal"]["id"], dup
    expect_err(call(PORT, "/api/settlement/reversal", dict(
        rev_body, reason="篡改原因")), "不同内容", "同标识不同内容冲销")
    expect_err(call(PORT, "/api/settlement/reversal", {
        "req_id": "rev-zhou-l2-2", "fact_id": "f-b-l2-zhou", "member": "Zhou",
        "reason": "再次冲销"}), "已冲销", "同一乘客同一事实二次冲销")
    expect_err(call(PORT, "/api/settlement/reversal", {
        "req_id": "rev-bad-member", "fact_id": "f-b-l1-zhou", "member": "Lin",
        "reason": "张冠李戴"}), "不在上车事实", "冲销非该事实乘客")
    ok("冲销重放判重、同标识异内容拒绝、重复冲销与越名单冲销均被拒")

    banner("9. 第三期结算单：冲销差额单独成期；原结算单不回写")
    s3 = must(call(PORT, "/api/settlement/statement", {
        "req_id": "bill-20261208-3", "now": hm("13:25"),
        "note": "Zhou 午班冲销后重算"}), "出第三期结算单")
    st3 = s3["statement"]
    cm3 = {c["carrier_id"]: c for c in st3["carriers"]}
    assert cm3["C-A"]["cumulative"] == 1200 and cm3["C-A"]["period_amount"] == 0, cm3
    assert cm3["C-B"]["previous_cumulative"] == 1400
    assert cm3["C-B"]["cumulative"] == 800 and cm3["C-B"]["period_amount"] == -600, cm3
    assert all(not (l["fact_id"] == "f-b-l2-zhou" and l["member"] == "Zhou")
               for l in st3["lines"])
    assert rv["reversal"]["id"] in st3["reversal_ids"]
    ok("第三期：C-B 本期扣减 −600（冲销趟次按其实计 600 出账），C-A 本期 0；"
       "冲销依据随单快照")
    # 原单查询：第一期仍是 4 行、C-B 累计 2000，不被后续事实回写
    old = must(call(PORT, "/api/settlement/statement/get",
                    {"id": st1["id"]}), "查询第一期原单")["statement"]
    assert old["seq"] == 1 and old["line_count"] == 4
    old_cb = next(c for c in old["carriers"] if c["carrier_id"] == "C-B")
    assert old_cb["cumulative"] == 2000 and old_cb["period_amount"] == 2000, old_cb
    lst = must(call(PORT, "/api/settlement/statements"), "结算单列表")
    assert [s["seq"] for s in lst["statements"]] == [1, 2, 3]
    ok("第一期结算单原样可查：4 条依据、C-B 累计 2000 未回写；三期 seq 连续")

    banner("10. 先前开出的 C-B 付款单登记人工最终实付（扣减后余额不足也照常入账）")
    res = must(call(PORT, "/api/settlement/payment/result", {
        "req_id": "payres-cb-1", "payment_id": p1_id,
        "actual_amount": 1500, "now": hm("13:30"),
        "note": "人工回执：承运方现场确认到账 1500 分"}), "登记 C-B 付款最终结果")
    assert res["payment"]["status"] == "settled"
    assert res["payment"]["result_amount"] == 1500
    cb = res["carrier"]
    # 此刻第三期后 C-B 累计已出账 800，而该单开单 1500、实付 1500
    assert cb["billed"] == 800 and cb["paid"] == 1500 and cb["pending"] == 0
    assert cb["balance"] == -700 and cb["available"] == -700, cb
    ok("付款单 %s 最终实付 1500 入账：C-B 已出账 800 − 实付 1500 = 余额 −700；"
       "结算扣减后余额不足仍成功登记，负余额留待后续票款抵扣" % p1_id)
    expect_err(call(PORT, "/api/settlement/payment/result", {
        "req_id": "payres-cb-2", "payment_id": p1_id, "actual_amount": 100,
        "now": hm("13:31")}), "已登记最终实付结果", "重复登记付款结果")
    expect_err(call(PORT, "/api/settlement/payment/result", {
        "req_id": "payres-cb-bad", "payment_id": race_pid, "actual_amount": 900,
        "now": hm("13:31")}), "超出开单金额", "实付超过开单 800")
    expect_err(call(PORT, "/api/settlement/payment/result", {
        "req_id": "payres-cb-neg", "payment_id": race_pid, "actual_amount": -1,
        "now": hm("13:31")}), "非负整数", "负实付")
    # 竞争胜出的 C-A 付款单按开单金额足额入账（允许部分实付，这里演示足额）
    rca = must(call(PORT, "/api/settlement/payment/result", {
        "req_id": "payres-ca-race", "payment_id": race_pid,
        "actual_amount": 800, "now": hm("13:32"),
        "note": "人工回执：C-A 到账 800"}), "登记 C-A 竞争单结果")
    ca = rca["carrier"]
    assert ca["billed"] == 1200 and ca["paid"] == 800 and ca["pending"] == 0
    assert ca["balance"] == 400 and ca["available"] == 400, ca
    ok("C-A 竞争胜出付款单实付 800 入账：余额 1200−800=400（待确认清零）")
    dup = must(call(PORT, "/api/settlement/payment/result", {
        "req_id": "payres-cb-1", "payment_id": p1_id,
        "actual_amount": 1500, "now": hm("13:30"),
        "note": "人工回执：承运方现场确认到账 1500 分"}), "重送付款结果")
    assert dup.get("duplicate"), dup
    ok("付款结果请求标识重放判重，实付不重复累计")

    banner("11. 协调台重启：全部结算状态与幂等标识恢复，旧标识重放只生效一次")
    before = call(PORT, "/api/settlement/overview")
    srv.shutdown()
    srv.server_close()
    coord2, srv2 = make_coordinator(PORT, dbpath)
    after = call(PORT, "/api/settlement/overview")
    assert after["cap"] == before["cap"] == 1000
    assert {c["carrier_id"]: (c["billed"], c["paid"], c["pending"], c["balance"])
            for c in after["carriers"]} == \
        {c["carrier_id"]: (c["billed"], c["paid"], c["pending"], c["balance"])
         for c in before["carriers"]}
    assert len(after["statements"]) == 3 and len(after["payments"]) == 2
    assert len(after["reversals"]) == 1
    ok("重启后封顶/承运方四项金额/3 期结算单/2 张付款单/1 条冲销完整恢复")
    replay_bill = must(call(PORT, "/api/settlement/statement", s1_body),
                       "重启后重放第一期出账")
    assert replay_bill.get("duplicate") and replay_bill["statement"]["id"] == st1["id"]
    replay_res = must(call(PORT, "/api/settlement/payment/result", {
        "req_id": "payres-cb-1", "payment_id": p1_id, "actual_amount": 1500,
        "now": hm("13:30"), "note": "人工回执：承运方现场确认到账 1500 分"}),
        "重启后重放付款结果")
    assert replay_res.get("duplicate")
    ov = call(PORT, "/api/settlement/overview")
    assert carrier_map(ov)["C-B"]["paid"] == 1500
    ok("重启后旧出账/付款结果标识重放仍返回原结果，没有新增结算单或重复实付")
    s4 = must(call(PORT, "/api/settlement/statement", {
        "req_id": "bill-20261208-4", "now": hm("13:40"),
        "note": "重启后第四期：无新变动"}), "重启后出第四期")
    assert s4["statement"]["seq"] == 4
    assert all(c["period_amount"] == 0 for c in s4["statement"]["carriers"])
    ok("重启后可继续出账：第四期无新事实，各承运方本期差额均为 0，累计不变")

    banner("12. 既有团签 / 安全封控 / 充电流程路由继续可用（回归冒烟）")
    st = must(call(PORT, "/api/state"), "既有 /api/state")
    assert len(st["facts"]) >= 8 and "commitments" in st
    must(call(PORT, "/api/solve", {"now": hm("13:40")}), "既有 /api/solve")
    ev = must(call(PORT, "/api/events"), "既有 /api/events")
    assert "events" in ev and "matrix" in ev
    chg = must(call(PORT, "/api/charging/state", {"now": hm("13:40")}),
               "既有 /api/charging/state")
    assert "vehicles" in chg and "trips" in chg
    ok("/api/state、/api/solve、/api/events、/api/charging/state 均正常；"
       "票款功能与既有接力/封控/充电流程共存于同一协调台")

    banner("13. 终态核对看板")
    ov = call(PORT, "/api/settlement/overview")
    print("    每人每日封顶：%d 分" % ov["cap"])
    print("    %-6s %-10s %8s %8s %8s %8s %8s"
          % ("承运方", "名称", "已出账", "实付", "待确认", "余额", "可开"))
    for c in ov["carriers"]:
        print("    %-6s %-10s %8d %8d %8d %8d %8d"
              % (c["carrier_id"], c["carrier_name"], c["billed"], c["paid"],
                 c["pending"], c["balance"], c["available"]))
    print("    结算单：")
    for s in ov["statements"]:
        desc = " ".join("%s 本期%+d（累计%d）"
                        % (c["carrier_id"], c["period_amount"], c["cumulative"])
                        for c in s["carriers"])
        print("      #%d %s [%s] %s 依据%d行 | %s"
              % (s["seq"], s["id"], s["now"][11:16], s["note"], s["line_count"],
                 desc))
    print("    付款单：")
    for p in ov["payments"]:
        print("      %s %s 开单%5d 状态%-8s 实付%s"
              % (p["id"], p["carrier_id"], p["amount"], p["status"],
                 p["result_amount"] if p["result_amount"] is not None else "-"))
    print("\n票款结算演示完成。")


if __name__ == "__main__":
    main()
