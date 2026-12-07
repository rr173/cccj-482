"""安全事件封控的纯规则核心（协调台与站台共用）。

生效顺序只认服务持久化的事实：
  * 协调台为每个事件分配单调 seq（入库顺序），并追加 event_log；
  * 站台离线登记的事件带本地 lseq，恢复合并时由协调台重新分配 seq；
  * 事件的 occurred_at（发生时间）只是情报字段，不参与生效排序；
  * 封控集合是“仍有效事件”作用域的并集——清除其中一个重叠事件，
    只要另一个覆盖同站/同班的事件仍有效（或清除尚未获必要站台确认），
    风险站点就不会恢复。

站台侧执法只依据本站已落库的事件状态（断网也不例外）；
协调台侧为“新承诺”加确认门：已清除但必要站台尚未回执 cleared 的事件，
其作用域仍按封控处理。
"""
from common import jl


def scope_of(ev):
    """返回 (站点列表, 班次列表)，兼容 JSON 字符串或已解析列表。"""
    sts = ev.get("scope_stations", [])
    tps = ev.get("scope_trips", [])
    if isinstance(sts, str):
        sts = jl(sts) or []
    if isinstance(tps, str):
        tps = jl(tps) or []
    return list(sts or []), list(tps or [])


def scope_json(stations=None, trips=None):
    import json
    return json.dumps({"stations": stations or [], "trips": trips or []},
                       ensure_ascii=False)


def required_stations(ev, trips):
    """清除/发布后必须确认收到的“必要站台”：
    作用域直接点名的站点 + 被封班次的始发站（上车执法点）。"""
    sts, tps = scope_of(ev)
    req = set(sts)
    for tid in tps:
        t = trips.get(tid) if isinstance(trips, dict) else None
        if t:
            req.add(t["origin"])
    return sorted(req)


def event_label(ev):
    return ev.get("coord_id") or ev.get("id") or ev.get("cid") or "事件"


def lock_message(ev):
    sts, tps = scope_of(ev)
    scope = []
    if sts:
        scope.append("站" + "/".join(sts))
    if tps:
        scope.append("班次" + "/".join(tps))
    sev = {"critical": "紧急", "high": "高", "warn": "警告", "info": "提示"}.get(
        ev.get("severity"), ev.get("severity") or "安全")
    return "安全封控（%s %s｜%s）覆盖%s" % (
        sev, event_label(ev), ev.get("title") or ev.get("kind") or "事件",
        "、".join(scope) or "相关范围")


def operation_locked(events, station, trip_id, trips):
    """站台登记上车时的封控判定。

    对一次上车（可能是同车连续多段合并登记），任一段班次的始发站或
    班次本身被某个仍 active 的持久化事件覆盖，即拒绝新上车。
    events 应按服务/本地顺序排列；返回命中的事件行，否则 None。
    """
    t = trips.get(trip_id) if isinstance(trips, dict) else None
    origins = {station}
    if t is not None:
        origins.add(t["origin"])
    for ev in events:
        if ev.get("status") != "active":
            continue
        sts, tps = scope_of(ev)
        if trip_id in tps:
            return ev
        if any(s in sts for s in origins):
            return ev
    return None


def coordinator_lock(events, acks, trips, gate=True):
    """协调台求解/规划用的有效封控视图。

    events: events 表行（含 status）；acks: event_acks 表行。
    返回 {stations: {station: [event_id,...]}, trips: {trip_id:[...]},
          effective: [事件行], pending_clear: {event_id: [未确认站台]}}。
    """
    ack_map = {(a["event_id"], a["station"]): a for a in (acks or [])}
    lock_stations, lock_trips = {}, {}
    effective, pending_clear = [], {}

    def add(ev, key_stations, key_trips):
        eid = ev["id"]
        for s in key_stations:
            lock_stations.setdefault(s, []).append(eid)
        for tid in key_trips:
            lock_trips.setdefault(tid, []).append(eid)

    for ev in events:
        sts, tps = scope_of(ev)
        if ev["status"] == "active":
            effective.append(ev)
            add(ev, sts, tps)
            continue
        if ev["status"] == "cleared" and gate:
            req = required_stations(ev, trips)
            unconfirmed = [s for s in req
                           if (ack_map.get((ev["id"], s)) or {}).get("state")
                           != "cleared"]
            if unconfirmed:
                # 清除尚未传播并获必要站台确认：新承诺仍按封控处理
                effective.append(ev)
                pending_clear[ev["id"]] = unconfirmed
                add(ev, sts, tps)
                for tid in tps:
                    t = trips.get(tid)
                    if t:
                        lock_stations.setdefault(t["origin"], []).append(ev["id"])
    return {"stations": lock_stations, "trips": lock_trips,
            "effective": effective, "pending_clear": pending_clear}


def is_trip_locked(lock, trip):
    return trip["id"] in lock["trips"] or trip["origin"] in lock["stations"]


def locked_event_ids(lock, trip):
    ids = set(lock["trips"].get(trip["id"], []))
    ids.update(lock["stations"].get(trip["origin"], []))
    return sorted(ids)
