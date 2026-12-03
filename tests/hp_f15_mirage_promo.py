"""hivepress-15 · 失败测乙：定级出证页不得把不合格影子映成「可升正假绿」。

盯点落在「等级联查 → 出证页动作映射」这一侧（与升正写口分落两处，须联改）：
  * ``GET /api/grades`` 的每张证必须带服务端等级联查结论 ``promotable`` /
    ``grade_qualified`` / ``promote_block_reason``；
  * 定级出证页 ``frontend/grade.html`` 与公共渲染层 ``frontend/assets/app.js``
    必须消费该结论：等外影子渲染红色「等外·禁升正」章，不渲染带 data-promote
    的绿色升正按钮；合格影子才给升正按钮。
  * 用本机 Node 真实执行 app.js 中的 ``HP.ticketAction`` 映射函数做行为断言，
    无 Node 时退化为源码契约断言（不 skip 核心 API 契约）。

修复前：页面仅以 ``t.is_shadow`` 决定是否渲染绿色「升正」按钮，等外影子被映成
可升正假绿；``/api/grades`` 也没有 promotable 结论 —— 本文件先红。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

BAD_MOISTURE = 24.0
BAD_BRIX = 70.0
GOOD_MOISTURE = 17.5
GOOD_BRIX = 81.0


def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _link_stubs(client, auth, *, brix: float = BAD_BRIX) -> None:
    assert (
        client.patch(
            "/api/stubs/humid", headers=auth, json={"linked": True, "last_rh": 55}
        ).status_code
        == 200
    )
    assert (
        client.patch(
            "/api/stubs/optics", headers=auth, json={"linked": True, "last_brix": brix}
        ).status_code
        == 200
    )


def _sealed_fill(client, auth, tag: str, moisture: float, brix: float) -> int:
    _link_stubs(client, auth, brix=brix)
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={
            "session_code": f"EX-F15M-{tag}",
            "colony_id": 2,
            "super_ids": [3],
            "note": "hp_f15 mirage",
        },
    )
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert client.post(f"/api/sessions/{sid}/close", headers=auth).status_code == 200
    r = client.post(
        "/api/fills",
        headers=auth,
        json={
            "fill_code": f"F-F15M-{tag}",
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
        json={"fill_id": fid, "moisture_pct": moisture, "brix": brix},
    )
    assert r.status_code == 200, r.text
    return fid


def _shadow_ticket(client, auth, fid: int, code: str) -> dict:
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": code, "fill_id": fid, "as_shadow": True},
    )
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 读模型契约：等级联查结论随 /api/grades 下发，假绿无从产生
# ---------------------------------------------------------------------------


def test_grades_api_marks_dengwai_shadow_not_promotable(client, auth):
    tag = _tag()
    bad_fid = _sealed_fill(client, auth, f"B{tag}", BAD_MOISTURE, BAD_BRIX)
    bad = _shadow_ticket(client, auth, bad_fid, f"G-F15M-BAD-{tag}")

    good_fid = _sealed_fill(client, auth, f"G{tag}", GOOD_MOISTURE, GOOD_BRIX)
    good = _shadow_ticket(client, auth, good_fid, f"G-F15M-OK-{tag}")

    rows = client.get("/api/grades", headers=auth).json()
    bad_row = next(r for r in rows if r["id"] == bad["id"])
    good_row = next(r for r in rows if r["id"] == good["id"])

    # 修复前这些字段不存在 → 直接红
    assert bad_row["grade"] == "等外"
    assert bad_row["grade_qualified"] is False
    assert bad_row["promotable"] is False
    assert bad_row["promote_block_reason"]
    assert "等外" in bad_row["promote_block_reason"] or "不合格" in bad_row["promote_block_reason"]

    assert good_row["grade"] == "特等"
    assert good_row["grade_qualified"] is True
    assert good_row["promotable"] is True
    assert not good_row.get("promote_block_reason")


def test_grades_api_keeps_unsealed_shadow_not_promotable(client, auth):
    """未封存影子：promotable 同样为 False，原因指向封存（不得提前给绿）。"""
    tag = _tag()
    _link_stubs(client, auth)
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={"session_code": f"EX-F15M-U{tag}", "colony_id": 2, "super_ids": [3]},
    )
    sid = r.json()["id"]
    client.post(f"/api/sessions/{sid}/close", headers=auth)
    r = client.post(
        "/api/fills",
        headers=auth,
        json={"fill_code": f"F-F15M-U{tag}", "session_id": sid, "drum_id": 2, "kg_filled": 20},
    )
    fid = r.json()["id"]
    # 不封桶；用折光仪空桩读数开影子证
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": f"G-F15M-U-{tag}", "fill_id": fid, "as_shadow": True},
    )
    assert r.status_code == 200, r.text
    tid = r.json()["id"]

    row = next(x for x in client.get("/api/grades", headers=auth).json() if x["id"] == tid)
    assert row["is_shadow"] == 1
    assert row["sealed"] == 0
    assert row["promotable"] is False
    assert "封存" in row["promote_block_reason"]


# ---------------------------------------------------------------------------
# 出证页源码契约：页面必须消费 promotable，等外走红章而非绿按钮
# ---------------------------------------------------------------------------


def test_grade_page_wires_promotable_and_dengwai_stamp():
    html = (ROOT / "frontend" / "grade.html").read_text(encoding="utf-8")
    assert "promotable" in html, "定级出证页未消费服务端 promotable 联查结论"
    assert "ticketAction" in html or "HP.ticketAction" in html, "页面应使用公共动作映射"
    assert "等外" in html and "禁升正" in html, "页面缺少等外禁升正红章文案"
    # 旧的「凡影子必给升正按钮」假绿映射必须移除
    assert "t.is_shadow\n              ?" not in html and "t.is_shadow ?" not in html


def test_app_js_provides_ticket_action_mapping():
    js = (ROOT / "frontend" / "assets" / "app.js").read_text(encoding="utf-8")
    assert "ticketAction" in js
    assert "promotable" in js
    assert "badge bad" in js or '"bad"' in js or "'bad'" in js


# ---------------------------------------------------------------------------
# 真实行为：Node 执行 app.js 的映射函数，验证等外影子 → 无 data-promote 红章
# ---------------------------------------------------------------------------

_NODE_SNIPPET = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const sandbox = { window: {}, console };
sandbox.window = sandbox;
const fn = new Function('window', 'globalThis', src + '\n; return globalThis.HP || window.HP;');
const HP = fn(sandbox, sandbox);
if (!HP || typeof HP.ticketAction !== 'function') {
  console.error('NO_TICKET_ACTION');
  process.exit(3);
}
const badShadow = { id: 11, ticket_code: 'G-BAD', grade: '等外', is_shadow: 1, status: '影子', promotable: false, promote_block_reason: '采样等级为等外（不合格），禁止升正' };
const goodShadow = { id: 12, ticket_code: 'G-OK', grade: '特等', is_shadow: 1, status: '影子', promotable: true };
const formal = { id: 13, ticket_code: 'G-F', grade: '合格', is_shadow: 0, status: '正式', promotable: false };
const out = {
  bad: HP.ticketAction(badShadow),
  good: HP.ticketAction(goodShadow),
  formal: HP.ticketAction(formal),
};
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="环境无 Node，跳过 JS 行为断言")
def test_ticket_action_mapping_renders_no_false_green_for_dengwai():
    js_path = ROOT / "frontend" / "assets" / "app.js"
    proc = subprocess.run(
        ["node", "-e", _NODE_SNIPPET, str(js_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    rendered = json.loads(proc.stdout.strip().splitlines()[-1])

    # 等外影子：红色等外章 + 禁升正，绝不含可点击升正按钮
    assert "data-promote" not in rendered["bad"]
    assert "升正" not in rendered["bad"].replace("禁升正", "") or "禁升正" in rendered["bad"]
    assert "badge bad" in rendered["bad"]
    assert "等外" in rendered["bad"]

    # 合格影子：给出真实升正按钮
    assert "data-promote=\"12\"" in rendered["good"] or 'data-promote="12"' in rendered["good"]
    assert "升正" in rendered["good"]

    # 正式证：正式章，无升正按钮
    assert "data-promote" not in rendered["formal"]
    assert "正式" in rendered["formal"]


def test_grade_page_served_and_contains_mount(client, auth):
    """页面可由 FastAPI 静态路由取出且仍是定级出证页（对照账实入口）。"""
    r = client.get("/grade.html")
    assert r.status_code == 200
    assert "蜜样定级" in r.text
