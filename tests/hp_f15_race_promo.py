"""hivepress-15 · 争用失败测：等级升正令牌 ``grade:fill:<fill_id>``。

对同一个「不合格（等外）影子定级证」制造双演员并发升正：
  * 确定性令牌用例：演员 race2 持令牌时，keeper 的升正必须吃 409 败方；
  * 压迫用例：16 线程屏障齐发、8 波共 128 次并发升正（keeper / race2 交替），
    任何一方都不得把不合格影子升入正式定级区；令牌痕迹 won/lost 可审计；
  * 落库终态：影子行仍是 (is_shadow=1, status='影子', grade='等外')，
    正式区等外证零增，``grade.promote.blocked`` 审计留痕。

修复前（见 /tmp 探针）：并发下出现 200 升正成功 5 次，终态等外影子被翻成正式。
"""
from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections import Counter

import pytest

BAD_MOISTURE = 24.0
BAD_BRIX = 70.0
RACE_ACTOR = "race2"
RACE_PASSWORD = "race2-pass"


def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _build_bad_shadow(client, auth, tag: str) -> dict:
    assert (
        client.patch(
            "/api/stubs/humid", headers=auth, json={"linked": True, "last_rh": 55}
        ).status_code
        == 200
    )
    assert (
        client.patch(
            "/api/stubs/optics", headers=auth, json={"linked": True, "last_brix": BAD_BRIX}
        ).status_code
        == 200
    )
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={"session_code": f"EX-F15R-{tag}", "colony_id": 2, "super_ids": [3]},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert client.post(f"/api/sessions/{sid}/close", headers=auth).status_code == 200
    r = client.post(
        "/api/fills",
        headers=auth,
        json={
            "fill_code": f"F-F15R-{tag}",
            "session_id": sid,
            "drum_id": 1,
            "kg_filled": 40,
        },
    )
    assert r.status_code == 200, r.text
    fid = r.json()["id"]
    assert client.post(f"/api/fills/{fid}/seal", headers=auth).status_code == 200
    r = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fid, "moisture_pct": BAD_MOISTURE, "brix": BAD_BRIX},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": f"G-F15R-BAD-{tag}", "fill_id": fid, "as_shadow": True},
    )
    assert r.status_code == 200, r.text
    ticket = r.json()
    assert ticket["grade"] == "等外" and ticket["is_shadow"] == 1
    return {"fill_id": fid, "ticket_id": ticket["id"], "ticket_code": ticket["ticket_code"]}


def _provision_second_actor(client) -> dict:
    """直接落库第二个可写演员（与 identity.hash_pass 同口径），并登录拿令牌。"""
    import hashlib

    import app as app_mod
    from backend import identity

    conn = app_mod.db()
    h = identity.hash_pass(RACE_PASSWORD)
    conn.execute(
        "INSERT OR IGNORE INTO staff_accounts(login_name, pass_hash, display, role_code) "
        "VALUES (?,?,?,?)",
        (RACE_ACTOR, h, "争用二号", "keeper"),
    )
    conn.commit()
    r = client.post(
        "/api/login", json={"login_name": RACE_ACTOR, "password": RACE_PASSWORD}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _grade_lock(fill_id: int) -> str:
    return f"grade:fill:{fill_id}"


# ---------------------------------------------------------------------------
# 确定性令牌争用：持锁败方不得升正
# ---------------------------------------------------------------------------


def test_grade_promote_token_loser_cannot_promote_bad_shadow(client, auth):
    scene = _build_bad_shadow(client, auth, _tag())
    tid, fid = scene["ticket_id"], scene["fill_id"]
    auth2 = _provision_second_actor(client)
    lock = _grade_lock(fid)

    # race2 先夺等级升正令牌
    r = client.post("/api/mutex/acquire", headers=auth2, json={"lock_name": lock})
    assert r.status_code == 200, r.text
    assert r.json()["holder"] == RACE_ACTOR

    # keeper 作为败方：acquire 即 409，根本进不了升正写口
    r = client.post(f"/api/grades/{tid}/promote", headers=auth)
    assert r.status_code == 409, r.text
    assert "锁" in r.json()["detail"]

    # 败方令牌痕迹确定性落库（无并发时序依赖）
    import app as app_mod

    conn = app_mod.db()
    lost_n = conn.execute(
        "SELECT COUNT(*) AS n FROM mutex_traces WHERE lock_name=? AND outcome='lost' AND actor='keeper'",
        (lock,),
    ).fetchone()["n"]
    assert lost_n >= 1, "等级升正令牌败方未记 lost 痕迹"

    # 令牌释放后，keeper 再升正：被等级联查 400 拦下（而不是升正）
    assert client.post("/api/mutex/release", headers=auth2, json={"lock_name": lock}).status_code == 200
    r = client.post(f"/api/grades/{tid}/promote", headers=auth)
    assert r.status_code == 400, r.text
    assert "等外" in r.json()["detail"]

    row = next(x for x in client.get("/api/grades", headers=auth).json() if x["id"] == tid)
    assert row["is_shadow"] == 1 and row["status"] == "影子"


# ---------------------------------------------------------------------------
# 压迫争用：128 次屏障齐发，零 200、零正式等外
# ---------------------------------------------------------------------------


def test_concurrent_dual_actors_never_promote_bad_shadow(client, auth):
    scene = _build_bad_shadow(client, auth, _tag())
    tid, fid = scene["ticket_id"], scene["fill_id"]
    auth2 = _provision_second_actor(client)
    lock = _grade_lock(fid)

    waves = 8
    workers = 16
    calls_per_wave = workers
    total_calls = waves * calls_per_wave
    assert total_calls > 110  # 与 scripts/race_hp_f15_promo.py 同一压迫量级

    outcomes: list[tuple[int, str]] = []
    outcomes_lock = threading.Lock()
    errors: list[str] = []

    def one_shot(i: int, barrier: threading.Barrier) -> None:
        barrier.wait()
        headers = auth if i % 2 == 0 else auth2
        try:
            r = client.post(f"/api/grades/{tid}/promote", headers=headers)
            with outcomes_lock:
                outcomes.append((r.status_code, r.json().get("detail", "") if r.text else ""))
        except Exception as e:  # noqa: BLE001
            with outcomes_lock:
                errors.append(repr(e))

    for _w in range(waves):
        barrier = threading.Barrier(workers)

        def _task(i: int) -> None:
            one_shot(i, barrier)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_task, range(workers)))

    histogram = Counter(code for code, _ in outcomes)
    # 所有并发升正请求都不得成功
    assert histogram.get(200, 0) == 0, f"出现不合格影子升正成功: {histogram}"
    # 允许的结果只有：等级拒写 400 / 锁争用 409 / 释放竞态导致的 403
    assert set(histogram) <= {400, 403, 409}, f"出现意外状态码: {histogram}; errors={errors[:3]}"
    assert not errors, f"并发请求抛出异常: {errors[:3]}"

    # 令牌确实被压测调用（won 痕迹齐备）；败方 409/lost 的确定性语义由
    # test_grade_promote_token_loser_cannot_promote_bad_shadow 钉死，
    # 混沌波里同名演员线程的释放竞态会使 lost 计数随调度波动，故此处不硬判。
    import app as app_mod

    conn = app_mod.db()
    trace_rows = conn.execute(
        "SELECT outcome, COUNT(*) AS n FROM mutex_traces WHERE lock_name=? GROUP BY outcome",
        (lock,),
    ).fetchall()
    trace_results = Counter({r["outcome"]: int(r["n"]) for r in trace_rows})
    assert trace_results.get("won", 0) >= 1
    assert sum(trace_results.values()) >= total_calls
    # 争用页/审计接口仍能读到该锁痕迹
    mx = client.get("/api/mutex", headers=auth).json()
    assert any(t["lock_name"] == lock for t in mx["traces"])

    # 终态账实：影子仍在影子区；正式区等外零增
    rows = client.get("/api/grades", headers=auth).json()
    row = next(x for x in rows if x["id"] == tid)
    assert row["is_shadow"] == 1
    assert row["status"] == "影子"
    assert row["grade"] == "等外"

    import app as app_mod

    conn = app_mod.db()
    formal_bad = conn.execute(
        "SELECT COUNT(*) AS n FROM grade_tickets WHERE is_shadow=0 AND status='正式' AND grade='等外'"
    ).fetchone()["n"]
    assert formal_bad == 0
    raw = conn.execute(
        "SELECT is_shadow, status FROM grade_tickets WHERE id=?", (tid,)
    ).fetchone()
    assert tuple(raw) == (1, "影子")

    # 审计：被拦升正均有 blocked 留痕（至少一批）
    import json

    journal = client.get("/api/journal?limit=200", headers=auth).json()
    blocked = [
        j
        for j in journal
        if j["verb"] == "grade.promote.blocked" and j["subject"] == f"ticket:{tid}"
    ]
    assert blocked, "并发争用下缺少 grade.promote.blocked 审计痕迹"
    for j in blocked[:3]:
        payload = json.loads(j["payload"])
        assert payload.get("grade") == "等外"
