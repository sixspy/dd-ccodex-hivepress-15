#!/usr/bin/env python3
"""hivepress-15 · 并发双请求压迫脚本：不合格（等外）影子定级证升正令牌争用。

钉死不变量：采样等级为等外（不合格）的影子定级证，在任何并发争用下都不得升正
进入正式定级区；等级升正令牌 ``grade:fill:<fill_id>`` 的败方不得把不合格影子升入。

两种运行方式：

1) 进程内自跑（默认，无需起服务；用临时库 + FastAPI TestClient + 真实线程）：
     python3 scripts/race_hp_f15_promo.py
2) 打真实在跑的服务（先 ``uvicorn app:app --port 13040`` 或 docker compose up）：
     python3 scripts/race_hp_f15_promo.py --base-url http://127.0.0.1:13040 \
         --db /path/to/hivepress.db --waves 70

压迫量级：每波 2 个并发升正双请求，默认 70 波 = 140 次升正调用，加上建场/
核验调用，总调用数 > 110（脚本自检 CALL_COUNT）。

退出码：0 全部不变量守住；1 观测到不合格影子升入正式区；2 环境/连接或压迫量异常。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

KEEPER = "keeper"
KEEPER_PASSWORD = "hive-demo"
ACTOR2 = "race2"
ACTOR2_PASSWORD = "race2-pass"
BAD_MOISTURE = 24.0
BAD_BRIX = 70.0

CALL_COUNT = 0
CALL_LOCK = threading.Lock()


def count_call() -> None:
    global CALL_COUNT
    with CALL_LOCK:
        CALL_COUNT += 1


def tag() -> str:
    return uuid.uuid4().hex[:10]


# ---------------------------------------------------------------------------
# 后端：HTTP（stdlib，零第三方依赖）与进程内 TestClient 同一套 request 接口
# ---------------------------------------------------------------------------


class HttpBackend:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def request(self, method: str, path: str, body=None, token: str | None = None, **kw):
        if body is None:
            body = kw.get("json")
        count_call()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urlrequest.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlrequest.urlopen(req, timeout=30) as resp:
                text = resp.read().decode("utf-8")
                return resp.status, (json.loads(text) if text else None)
        except urlerror.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(text)
            except Exception:
                payload = {"detail": text}
            return e.code, payload
        except Exception as e:  # 连接拒绝等
            return 0, {"detail": f"CLIENT_ERROR:{e!r}"}


class InprocBackend:
    def __init__(self):
        self.db_path = tempfile.mktemp(suffix=".db", prefix="hp_f15_race_")
        os.environ["HIVEPRESS_DB"] = self.db_path
        from fastapi.testclient import TestClient  # noqa: WPS433
        import app as app_mod  # noqa: WPS433
        import backend.identity as identity  # noqa: WPS433

        app_mod._CONN = None
        identity._TOKENS.clear()
        self.app_mod = app_mod
        self.identity = identity
        self.client = TestClient(app_mod.app)
        self.client.__enter__()

    def request(self, method: str, path: str, body=None, token: str | None = None, **kw):
        if body is None:
            body = kw.get("json")
        count_call()
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        fn = getattr(self.client, method.lower())
        if body is not None:
            r = fn(path, headers=headers, json=body)
        else:
            r = fn(path, headers=headers)
        try:
            payload = r.json()
        except Exception:
            payload = {"detail": r.text}
        return r.status_code, payload

    def provision_actor2(self) -> None:
        conn = self.app_mod.db()
        h = self.identity.hash_pass(ACTOR2_PASSWORD)
        conn.execute(
            "INSERT OR IGNORE INTO staff_accounts(login_name, pass_hash, display, role_code) "
            "VALUES (?,?,?,?)",
            (ACTOR2, h, "争用二号", "keeper"),
        )
        conn.commit()

    def formal_dengwai_count(self) -> int:
        conn = self.app_mod.db()
        return conn.execute(
            "SELECT COUNT(*) AS n FROM grade_tickets WHERE is_shadow=0 AND status='正式' AND grade='等外'"
        ).fetchone()["n"]

    def ticket_row(self, tid: int) -> dict:
        conn = self.app_mod.db()
        return dict(
            conn.execute(
                "SELECT id, ticket_code, grade, is_shadow, status FROM grade_tickets WHERE id=?",
                (tid,),
            ).fetchone()
        )

    def close(self) -> None:
        try:
            self.client.__exit__(None, None, None)
        except Exception:
            pass


def provision_actor2_http(db_path: str) -> None:
    h = hashlib.sha256(("hivepress|" + ACTOR2_PASSWORD).encode("utf-8")).hexdigest()
    con = sqlite3.connect(db_path, timeout=15)
    try:
        con.execute(
            "INSERT OR IGNORE INTO staff_accounts(login_name, pass_hash, display, role_code) "
            "VALUES (?,?,?,?)",
            (ACTOR2, h, "争用二号", "keeper"),
        )
        con.commit()
    finally:
        con.close()


def http_formal_dengwai_count(db_path: str) -> int | None:
    if not db_path or not Path(db_path).is_file():
        return None
    con = sqlite3.connect(db_path, timeout=15)
    try:
        row = con.execute(
            "SELECT COUNT(*) FROM grade_tickets WHERE is_shadow=0 AND status='正式' AND grade='等外'"
        ).fetchone()
        return int(row[0])
    except sqlite3.Error:
        return None
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 建场夹具：「不合格影子定级升正成功」场景（修复前的事故夹具）
# ---------------------------------------------------------------------------


def setup_scene(be, *, use_actor2: bool, http_db: str | None) -> dict:
    st, login = be.request("POST", "/api/login", {"login_name": KEEPER, "password": KEEPER_PASSWORD})
    if st != 200:
        raise RuntimeError(f"keeper 登录失败: {st} {login}")
    token = login["token"]

    st, out = be.request(
        "PATCH", "/api/stubs/humid",
        json={"linked": True, "last_rh": 55}, token=token,
    )
    assert st == 200, (st, out)
    st, out = be.request(
        "PATCH", "/api/stubs/optics",
        json={"linked": True, "last_brix": BAD_BRIX}, token=token,
    )
    assert st == 200, (st, out)

    t = tag()
    st, out = be.request(
        "POST", "/api/sessions", token=token,
        json={"session_code": f"EX-RACE-{t}", "colony_id": 2, "super_ids": [3], "note": "hp_f15 race"},
    )
    assert st == 200, (st, out)
    sid = out["id"]
    st, out = be.request("POST", f"/api/sessions/{sid}/close", token=token)
    assert st == 200, (st, out)

    st, out = be.request(
        "POST", "/api/fills", token=token,
        json={"fill_code": f"F-RACE-{t}", "session_id": sid, "drum_id": 1, "kg_filled": 40},
    )
    assert st == 200, (st, out)
    fid = out["id"]
    st, out = be.request("POST", f"/api/fills/{fid}/seal", token=token)
    assert st == 200, (st, out)

    st, out = be.request(
        "POST", "/api/samples", token=token,
        json={"fill_id": fid, "moisture_pct": BAD_MOISTURE, "brix": BAD_BRIX},
    )
    assert st == 200, (st, out)

    code = f"G-RACE-BAD-{t}"
    st, out = be.request(
        "POST", "/api/grades", token=token,
        json={"ticket_code": code, "fill_id": fid, "as_shadow": True},
    )
    assert st == 200, (st, out)
    tid = out["id"]
    assert out["grade"] == "等外" and out["is_shadow"] == 1

    token2 = None
    if use_actor2:
        if isinstance(be, HttpBackend):
            if not http_db:
                raise RuntimeError("HTTP 模式双演员需要 --db <hivepress.db> 以预置 race2 账号")
            provision_actor2_http(http_db)
        else:
            be.provision_actor2()
        st, login2 = be.request(
            "POST", "/api/login", {"login_name": ACTOR2, "password": ACTOR2_PASSWORD}
        )
        assert st == 200, (st, login2)
        token2 = login2["token"]

    return {
        "token": token,
        "token2": token2,
        "fill_id": fid,
        "tid": tid,
        "code": code,
        "lock": f"grade:fill:{fid}",
    }


# ---------------------------------------------------------------------------
# 并发双请求压迫
# ---------------------------------------------------------------------------


def pressure(be, scene: dict, waves: int) -> list[int]:
    tokens = [scene["token"]]
    if scene.get("token2"):
        tokens.append(scene["token2"])
    statuses: list[int] = []
    lock = threading.Lock()

    def fire(k: int, barrier: threading.Barrier) -> None:
        barrier.wait()
        tok = tokens[k % len(tokens)]
        st, _data = be.request("POST", f"/api/grades/{scene['tid']}/promote", token=tok)
        with lock:
            statuses.append(st)

    for _ in range(waves):
        barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda k: fire(k, barrier), range(2)))
        # 波间微小间隔，让锁痕迹与世代自然交替
        time.sleep(0.002)
    return statuses


# ---------------------------------------------------------------------------
# 核验与报告
# ---------------------------------------------------------------------------


def verify(be, scene: dict, http_db: str | None) -> dict:
    st, grades = be.request("GET", "/api/grades", token=scene["token"])
    assert st == 200, (st, grades)
    row = next((g for g in grades if g["id"] == scene["tid"]), None)
    assert row is not None

    st, mx = be.request("GET", "/api/mutex", token=scene["token"])
    traces = [x for x in mx.get("traces", []) if x["lock_name"] == scene["lock"]]
    trace_hist = Counter(x["outcome"] for x in traces)

    st, journal = be.request("GET", "/api/journal?limit=200", token=scene["token"])
    blocked = [
        j
        for j in journal
        if j.get("verb") == "grade.promote.blocked" and j.get("subject") == f"ticket:{scene['tid']}"
    ]

    if isinstance(be, InprocBackend):
        db_formal_bad = be.formal_dengwai_count()
        db_row = be.ticket_row(scene["tid"])
    else:
        db_formal_bad = http_formal_dengwai_count(http_db or "")
        db_row = None

    return {
        "api_row": {
            "grade": row.get("grade"),
            "is_shadow": row.get("is_shadow"),
            "status": row.get("status"),
            "promotable": row.get("promotable"),
        },
        "db_row": db_row,
        "db_formal_dengwai": db_formal_bad,
        "trace_hist": dict(trace_hist),
        "blocked_journal": len(blocked),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="hivepress-15 不合格影子升正并发压迫")
    ap.add_argument("--base-url", default=os.environ.get("HP_BASE_URL", ""),
                    help="在跑服务地址；不给则进程内 TestClient 自跑")
    ap.add_argument("--waves", type=int, default=70, help="双请求波数（每波 2 次并发升正，默认 70 → 140 次）")
    ap.add_argument("--db", default="", help="HTTP 模式下的 hivepress.db 路径（用于预置 race2 与直查落库）")
    ap.add_argument("--no-actor2", action="store_true", help="只用 keeper 单令牌发双请求")
    ap.add_argument("--min-calls", type=int, default=110, help="调用次数压迫下限（须大于 110 的口径由默认波数保证）")
    args = ap.parse_args(argv)

    be: HttpBackend | InprocBackend
    if args.base_url:
        be = HttpBackend(args.base_url)
        st, meta = be.request("GET", "/api/meta")
        if st != 200:
            print(f"[FATAL] 无法连接 {args.base_url}/api/meta: {st} {meta}", file=sys.stderr)
            return 2
        mode = f"HTTP {args.base_url}"
    else:
        be = InprocBackend()
        mode = f"INPROC {be.db_path}"

    try:
        use_actor2 = not args.no_actor2
        scene = setup_scene(be, use_actor2=use_actor2, http_db=args.db or None)
        promote_calls = args.waves * 2
        statuses = pressure(be, scene, args.waves)
        report = verify(be, scene, args.db or None)
    finally:
        if isinstance(be, InprocBackend):
            be.close()

    hist = Counter(statuses)
    success_200 = hist.get(200, 0)
    api_ok = report["api_row"].get("is_shadow") == 1 and report["api_row"].get("status") == "影子"
    db_ok = True
    if report["db_row"] is not None:
        db_ok = report["db_row"]["is_shadow"] == 1 and report["db_row"]["status"] == "影子" and report["db_row"]["grade"] == "等外"
    formal_zero = report["db_formal_dengwai"] in (None, 0)
    calls_ok = CALL_COUNT > args.min_calls

    print("=" * 72)
    print("hivepress-15 race_hp_f15_promo · 不合格影子升正争用压迫报告")
    print(f"mode                : {mode}")
    print(f"ticket              : {scene['code']} (id={scene['tid']}, grade=等外)")
    print(f"lock                : {scene['lock']}  actors={[KEEPER] + ([ACTOR2] if scene.get('token2') else [])}")
    print(f"waves / promote调用 : {args.waves} / {promote_calls}")
    print(f"CALL_COUNT(总调用)  : {CALL_COUNT}  (压迫目标 > {args.min_calls}: {'OK' if calls_ok else 'FAIL'})")
    print(f"promote状态码直方图 : {dict(sorted(hist.items()))}")
    print(f"升正成功 200 次数   : {success_200}  (必须为 0)")
    print(f"令牌痕迹 won/lost   : {report['trace_hist']}")
    print(f"blocked 审计条数    : {report['blocked_journal']}")
    print(f"出证页读模型行      : {report['api_row']}")
    print(f"直查 grade_tickets  : {report['db_row']}")
    print(f"正式区等外证数量    : {report['db_formal_dengwai']}  (必须为 0)")
    print("=" * 72)

    passed = success_200 == 0 and api_ok and db_ok and formal_zero and calls_ok
    if passed:
        print("VERDICT: PASS —— 不合格影子在并发争用下零升正，正式定级区等外证零增。")
        return 0
    print("VERDICT: FAIL —— 不合格影子升入正式区或压迫量不足，见上方报告。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
