#!/usr/bin/env python3
"""充电协调 HTTP 边界规则测试（独立于主演示，可重复跑）。"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import call  # noqa: E402
from coordinator import make_coordinator  # noqa: E402

DAY = "2026-12-08T"


def ts(slot):
    return "%s%02d:%02d:00" % (DAY, slot // 6, (slot % 6) * 10)


def main():
    base = tempfile.mkdtemp()
    coord, srv = make_coordinator(8921, os.path.join(base, "c.db"))
    try:
        P = 8921
        # 两个充电位、一辆车，验证同车在同一时隙只能参与一次充电
        call(P, "/api/charging/vehicles", {"vehicles": [
            {"id": "VA", "initial_soc": 0, "capacity": 100}]})
        call(P, "/api/charging/spots", {"spots": [
            {"id": "P1", "per_slot": 10}, {"id": "P2", "per_slot": 8}]})
        call(P, "/api/charging/trips", {"day": "2026-12-08", "trips": [
            {"id": "TA", "vehicle": "VA", "depart_slot": 60, "return_slot": 64,
             "energy": 50}]})
        r = call(P, "/api/charging/publish", {"now": ts(48)})
        assert r["ok"], r
        # 每个时隙 VA 最多出现在一个位上
        seen = {}
        for s in r["sessions"]:
            for sl in range(s["start_slot"], s["end_slot"]):
                assert sl not in seen, (sl, seen[sl], s)
                seen[sl] = (s["spot_id"], s["id"])
        print("PASS 同车同一时隙只在一个充电位充电（%d 个会话）" % len(r["sessions"]))
        # 每个时隙每个位也最多一条
        spot_cells = [(s["spot_id"], sl) for s in r["sessions"]
                      for sl in range(s["start_slot"], s["end_slot"])]
        assert len(spot_cells) == len(set(spot_cells))
        print("PASS 同充电位同一时隙最多一条充电")

        # 插枪后另一个位同时隙再插同车 → 拒绝
        s0 = sorted(r["sessions"], key=lambda x: x["start_slot"])[0]
        ok = call(P, "/api/charging/plug", {"cid": "p1", "vehicle": "VA",
                                            "spot_id": s0["spot_id"],
                                            "session_id": s0["id"],
                                            "now": ts(s0["start_slot"])})
        assert "error" not in ok, ok
        other = "P2" if s0["spot_id"] == "P1" else "P1"
        rej = call(P, "/api/charging/plug", {"cid": "p2", "vehicle": "VA",
                                             "spot_id": other,
                                             "now": ts(s0["start_slot"])})
        assert "error" in rej and "进行中" in rej["error"], rej
        print("PASS 同车同时隙第二位插枪被拒：", rej["error"])

        # 超上限拔枪 → 拒绝且不改变状态
        over = call(P, "/api/charging/unplug", {"cid": "u-over", "vehicle": "VA",
                                                "session_id": s0["id"],
                                                "actual_energy": 101,
                                                "now": ts(s0["start_slot"] + 1)})
        assert "error" in over and "上限" in over["error"], over
        st = call(P, "/api/charging/state", {"now": ts(s0["start_slot"] + 1)})
        va = next(v for v in st["vehicles"] if v["id"] == "VA")
        assert va["confirmed_soc"] == 0, va
        print("PASS 超电池上限回执被拒且电量未入账：", over["error"])

        # 正常拔枪（实充 10），随后无会话时再拔枪 → 拒绝
        ok = call(P, "/api/charging/unplug", {"cid": "u1", "vehicle": "VA",
                                              "session_id": s0["id"],
                                              "actual_energy": 10,
                                              "now": ts(s0["start_slot"] + 1)})
        assert ok["soc"] == 10, ok
        rej = call(P, "/api/charging/unplug", {"cid": "u2", "vehicle": "VA",
                                               "session_id": s0["id"],
                                               "actual_energy": 5,
                                               "now": ts(s0["start_slot"] + 2)})
        assert "error" in rej, rej
        print("PASS 已结束会话不能重复拔枪：", rej["error"])

        # 返场早于/无发车 → 拒绝
        rej = call(P, "/api/charging/return", {"cid": "r1", "trip_id": "TA",
                                               "now": ts(60)})
        assert "尚未登记实际发车" in rej["error"], rej
        print("PASS 未发车先返场被拒：", rej["error"])

        # 登记校验：初始电量超上限 / 返场早于发车
        rej = call(P, "/api/charging/vehicles", {"vehicles": [
            {"id": "VB", "initial_soc": 9, "capacity": 8}]})
        assert "error" in rej and "上限" in rej["error"], rej
        rej = call(P, "/api/charging/trips", {"day": "2026-12-08", "trips": [
            {"id": "TB", "vehicle": "VA", "depart_slot": 50, "return_slot": 50,
             "energy": 1}]})
        assert "error" in rej and "返场" in rej["error"], rej
        print("PASS 登记非法数据被拒（初始超上限、返场不晚于发车）")

        # 未知车辆/充电位
        assert "error" in call(P, "/api/charging/plug", {
            "cid": "px", "vehicle": "NOPE", "spot_id": "P1", "now": ts(48)})
        assert "error" in call(P, "/api/charging/reservations", {
            "spot_id": "NOPE", "start_slot": 48, "end_slot": 49, "now": ts(48)})
        print("PASS 未知车辆/充电位操作被拒")

        print("\n边界规则测试全部通过。")
    finally:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    main()
