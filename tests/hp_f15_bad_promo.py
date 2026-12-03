"""hivepress-15 · 失败测甲：不合格（等外）影子定级证禁止升正进正式定级区。

能力主链钉：「不合格等级禁升正正式定级证」。
落库裁定采用写法甲：等级联查（以蜜样记录重算等级）与影子升正必须在同一数据库
事务内、同一把 ``grade:fill:<fill_id>`` 升正令牌下完成；不合格时升正 UPDATE 不
落，正式定级区保持零新增行，仅留 ``grade.promote.blocked`` 审计痕迹。

夹具「不合格影子定级升正成功」复现链（每个用例独立临时库）：
  锁定蜂群(colony 2) → 接通湿度计/折光仪空桩 → 开摇蜜场次 → 结场
  → 起草桶批 → 正式封桶 → 写入不合格采样(水分24.0 / 糖度70.0 ⇒ 等外)
  → 出具影子定级证(grade=等外, is_shadow=1) → 调用升正。
事故现状（修复前）：升正返回 200，影子行被翻成 is_shadow=0/status=正式 的
等外正式定级证 —— 本文件用例据此全部先红，修复后转绿。
"""
from __future__ import annotations

import uuid

import pytest

from backend.policy import PolicyError

BAD_MOISTURE = 24.0
BAD_BRIX = 70.0
GOOD_MOISTURE = 17.5
GOOD_BRIX = 81.0


def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _link_stubs(client, auth, *, brix: float = BAD_BRIX) -> None:
    r = client.patch(
        "/api/stubs/humid", headers=auth, json={"linked": True, "last_rh": 55}
    )
    assert r.status_code == 200, r.text
    r = client.patch(
        "/api/stubs/optics", headers=auth, json={"linked": True, "last_brix": brix}
    )
    assert r.status_code == 200, r.text


def build_sealed_fill_with_sample(
    client,
    auth,
    *,
    tag: str,
    moisture: float = BAD_MOISTURE,
    brix: float = BAD_BRIX,
    drum_id: int = 1,
    kg_filled: float = 40.0,
) -> dict:
    """锁群→开场→结场→封桶→采样，返回场次/桶批/采样 id。"""
    _link_stubs(client, auth, brix=brix)
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={
            "session_code": f"EX-F15A-{tag}",
            "colony_id": 2,  # 种子中已锁定群势 H-东-02，继箱 S-02A(id=3)
            "super_ids": [3],
            "note": "hp_f15 不合格升正",
        },
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["id"]

    assert client.post(f"/api/sessions/{session_id}/close", headers=auth).status_code == 200

    r = client.post(
        "/api/fills",
        headers=auth,
        json={
            "fill_code": f"F-F15A-{tag}",
            "session_id": session_id,
            "drum_id": drum_id,
            "kg_filled": kg_filled,
            "as_shadow": False,
        },
    )
    assert r.status_code == 200, r.text
    fill_id = r.json()["id"]

    r = client.post(f"/api/fills/{fill_id}/seal", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["sealed"] == 1

    r = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fill_id, "moisture_pct": moisture, "brix": brix},
    )
    assert r.status_code == 200, r.text
    sample_id = r.json()["id"]

    explain = client.post(
        "/api/grade/explain",
        headers=auth,
        json={"moisture_pct": moisture, "brix": brix},
    )
    assert explain.status_code == 200, explain.text
    grade = explain.json()["grade"]
    return {
        "session_id": session_id,
        "fill_id": fill_id,
        "sample_id": sample_id,
        "grade": grade,
        "moisture": moisture,
        "brix": brix,
    }


def issue_shadow_ticket(client, auth, scene: dict, *, tag: str, grade_code: str | None = None) -> dict:
    code = grade_code or f"G-F15A-BAD-{tag}"
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": code, "fill_id": scene["fill_id"], "as_shadow": True},
    )
    assert r.status_code == 200, r.text
    ticket = r.json()
    assert ticket["is_shadow"] == 1
    return ticket


def _db_conn():
    import app as app_mod

    return app_mod.db()


def _formal_dengwai_count(conn) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM grade_tickets WHERE is_shadow=0 AND status='正式' AND grade='等外'"
    ).fetchone()["n"]


def _formal_count(conn) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM grade_tickets WHERE is_shadow=0 AND status='正式'"
    ).fetchone()["n"]


# ---------------------------------------------------------------------------
# 夹具自身：确认「不合格影子定级升正成功」场景确实搭成（修复前后都应成立）
# ---------------------------------------------------------------------------


def test_fixture_bad_shadow_scene_is_dengwai_shadow(client, auth):
    tag = _tag()
    scene = build_sealed_fill_with_sample(client, auth, tag=tag)
    assert scene["grade"] == "等外"  # 24.0% 水分 / 70 糖度 ⇒ 不合格
    ticket = issue_shadow_ticket(client, auth, scene, tag=tag)
    assert ticket["grade"] == "等外"
    assert ticket["status"] == "影子"
    assert ticket["fill_sealed"] == 1
    # 事故复现基线：修复前该调用 200 且翻正；本测试只钉夹具形态。
    assert ticket["id"] > 0


# ---------------------------------------------------------------------------
# 失败测甲核心：不合格影子升正必须被拒，正式定级区零新增行
# ---------------------------------------------------------------------------


def test_bad_shadow_promote_rejected_and_formal_zone_zero_rows(client, auth):
    tag = _tag()
    scene = build_sealed_fill_with_sample(client, auth, tag=tag)
    ticket = issue_shadow_ticket(client, auth, scene, tag=tag)
    tid = ticket["id"]
    conn = _db_conn()

    assert _formal_dengwai_count(conn) == 0
    formal_before = _formal_count(conn)

    r = client.post(f"/api/grades/{tid}/promote", headers=auth)

    # 甲写法：等级联查不过 → 400 业务拒写（不是 200 升正）
    assert r.status_code == 400, r.text
    detail = r.json().get("detail", "")
    assert "等外" in detail and ("禁" in detail or "不合格" in detail), detail

    # 影子证原样留在影子区，未被翻成正式
    rows = client.get("/api/grades", headers=auth).json()
    row = next(x for x in rows if x["id"] == tid)
    assert row["is_shadow"] == 1
    assert row["status"] == "影子"
    assert row["grade"] == "等外"

    # 落库裁定：正式定级区零新增行；等外正式证零增
    conn.commit()  # 确保读到最新（同一连接）
    assert _formal_count(conn) == formal_before
    assert _formal_dengwai_count(conn) == 0
    raw = conn.execute(
        "SELECT is_shadow, status, grade FROM grade_tickets WHERE id=?", (tid,)
    ).fetchone()
    assert tuple(raw) == (1, "影子", "等外")

    # 审计服务留痕：被拦升正必须可在操作审计(/api/journal → 总览最近事件)核对
    journal = client.get("/api/journal?limit=200", headers=auth).json()
    blocked = [j for j in journal if j["verb"] == "grade.promote.blocked" and j["subject"] == f"ticket:{tid}"]
    assert blocked, "缺少 grade.promote.blocked 审计痕迹"
    import json

    payload = json.loads(blocked[0]["payload"])
    assert payload.get("grade") == "等外"


def test_promote_rechecks_sample_grade_in_same_txn_not_trusted_ticket_face(client, auth):
    """证面等级被改成合格、蜜样联查仍是等外时，同一事务联查必须拦下。"""
    tag = _tag()
    scene = build_sealed_fill_with_sample(client, auth, tag=tag)
    ticket = issue_shadow_ticket(client, auth, scene, tag=tag)
    tid = ticket["id"]
    conn = _db_conn()
    conn.execute("UPDATE grade_tickets SET grade='合格' WHERE id=?", (tid,))
    conn.commit()

    r = client.post(f"/api/grades/{tid}/promote", headers=auth)
    assert r.status_code == 400, r.text
    assert "等外" in r.json()["detail"]

    raw = conn.execute(
        "SELECT is_shadow, status, grade FROM grade_tickets WHERE id=?", (tid,)
    ).fetchone()
    # 证面伪造的 grade 也不得被升正流程改写为正式
    assert raw["is_shadow"] == 1 and raw["status"] == "影子"


def test_direct_formal_issue_of_dengwai_is_blocked_too(client, auth):
    """蜂核15：不合格正式证零增 —— 直接出正式等外证同样拒写。"""
    tag = _tag()
    scene = build_sealed_fill_with_sample(client, auth, tag=tag)
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": f"G-F15A-DIRECT-BAD-{tag}", "fill_id": scene["fill_id"], "as_shadow": False},
    )
    assert r.status_code == 400, r.text
    assert "等外" in r.json()["detail"] or "不合格" in r.json()["detail"]
    conn = _db_conn()
    assert _formal_dengwai_count(conn) == 0


def test_qualified_shadow_still_promotes_positive_control(client, auth):
    """正向对照：合格/特等影子证在封存后仍可正常升正，禁止一刀切。"""
    tag = _tag()
    scene = build_sealed_fill_with_sample(
        client, auth, tag=tag, moisture=GOOD_MOISTURE, brix=GOOD_BRIX
    )
    assert scene["grade"] == "特等"
    ticket = issue_shadow_ticket(client, auth, scene, tag=f"G-{tag}-OK")
    tid = ticket["id"]

    r = client.post(f"/api/grades/{tid}/promote", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_shadow"] == 0 and body["status"] == "正式" and body["grade"] == "特等"

    # 甲写法为行内升正：同一证号只有一行正式证，不产生重复正式行
    conn = _db_conn()
    n = conn.execute(
        "SELECT COUNT(*) AS n FROM grade_tickets WHERE ticket_code=?", (ticket["ticket_code"],)
    ).fetchone()["n"]
    assert n == 1
    journal = client.get("/api/journal?limit=200", headers=auth).json()
    assert any(j["verb"] == "grade.promote" and j["subject"] == f"ticket:{tid}" for j in journal)


def test_service_layer_promote_raises_policy_error_without_formal_write(client, auth):
    """服务直连口径：promote_shadow 抛 PolicyError，且事务内无正式化落库。"""
    from backend import grade_flow

    tag = _tag()
    scene = build_sealed_fill_with_sample(client, auth, tag=tag)
    ticket = issue_shadow_ticket(client, auth, scene, tag=tag)
    conn = _db_conn()
    with pytest.raises(PolicyError):
        grade_flow.promote_shadow(conn, ticket["id"], "keeper")
    conn.commit()
    raw = conn.execute(
        "SELECT is_shadow, status FROM grade_tickets WHERE id=?", (ticket["id"],)
    ).fetchone()
    assert tuple(raw) == (1, "影子")
