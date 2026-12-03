"""采样与定级出证。"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

from backend import optics_stub, store
from backend.mutex import acquire, release, require_holder
from backend.policy import (
    PolicyError,
    assert_fill_sealed,
    grade_from_metrics,
    is_qualified_grade,
)

# hivepress-15 写法甲：等级联查与影子升正必须同一数据库事务。
# 本仓 FastAPI 多线程共享同一个 sqlite 连接（check_same_thread=False），
# 显式 BEGIN IMMEDIATE 的事务边界用此进程内锁串行化，避免跨线程
# “cannot start a transaction within a transaction”；跨进程/跨演员的
# 写互斥仍由 grade:fill:<fill_id> 令牌（mutex_holders）承担。
_TXN_LOCK = threading.Lock()


def list_samples(conn, fill_id: int | None = None) -> list[dict]:
    if fill_id is None:
        return store.fetchall(conn, "SELECT * FROM nectar_samples ORDER BY id DESC")
    return store.fetchall(
        conn,
        "SELECT * FROM nectar_samples WHERE fill_id=? ORDER BY seq",
        (fill_id,),
    )


def capture_sample(
    conn,
    *,
    fill_id: int,
    moisture_pct: float | None,
    brix: float | None,
    actor: str,
) -> dict:
    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,))
    if not fill:
        raise LookupError("桶批不存在")
    if not fill["sealed"]:
        raise PolicyError("未封存桶批禁止采样定级")

    source = "人工"
    if moisture_pct is None or brix is None:
        if not optics_stub.is_linked(conn):
            raise PolicyError("折光仪空桩未接通，禁止用本地缓存顶替实测")
        state = optics_stub.get_state(conn)
        if state.get("last_brix") is None:
            raise PolicyError("折光仪空桩无有效读数")
        # 空桩只给糖度；湿度由人工补，或用 brix 反推示意水分上限
        brix = float(state["last_brix"]) if brix is None else float(brix)
        if moisture_pct is None:
            moisture_pct = max(16.0, 95.0 - brix)
        source = "折光仪"

    prev = store.fetchone(
        conn,
        "SELECT COALESCE(MAX(seq),0) AS m FROM nectar_samples WHERE fill_id=?",
        (fill_id,),
    )
    seq = int(prev["m"]) + 1 if prev else 1
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """INSERT INTO nectar_samples(fill_id, seq, moisture_pct, brix, source, captured_at)
           VALUES (?,?,?,?,?,?)""",
        (fill_id, seq, moisture_pct, brix, source, now),
    )
    sid = cur.lastrowid
    store.write_journal(
        conn,
        actor,
        "sample.capture",
        f"sample:{sid}",
        {"moisture": moisture_pct, "brix": brix, "source": source},
    )
    conn.commit()
    return store.fetchone(conn, "SELECT * FROM nectar_samples WHERE id=?", (sid,))


def adjudicate_grade(conn, ticket: dict) -> dict:
    """等级联查：以桶批最新一条蜜样记录重算等级（升正/出证页共用同一口径）。

    无采样记录时回退证面落库的 moisture/brix（影子证凭空桩读数开票的情形）。
    绝不只信证面 grade 字段，防止证面被改写后把不合格影子映成可升正。
    """
    samples = list_samples(conn, ticket["fill_id"])
    if samples:
        latest = samples[-1]  # list_samples 对指定 fill 按 seq 升序返回
        moisture = float(latest["moisture_pct"])
        brix = float(latest["brix"])
        return {
            "grade": grade_from_metrics(moisture, brix),
            "moisture_pct": moisture,
            "brix": brix,
            "grade_source": "蜜样联查",
        }
    moisture = float(ticket["moisture_pct"])
    brix = float(ticket["brix"])
    return {
        "grade": grade_from_metrics(moisture, brix),
        "moisture_pct": moisture,
        "brix": brix,
        "grade_source": "证面回退",
    }


def promotion_state(conn, ticket: dict) -> dict:
    """读模型联查结论：定级出证页动作映射的唯一依据（修「假绿」第二落点）。

    返回 grade_qualified / promotable / promote_block_reason。
    等外（不合格）影子证 promotable 恒为 False，页面只能落等外红章。
    """
    adj = adjudicate_grade(conn, ticket)
    grade = adj["grade"]
    qualified = is_qualified_grade(grade)
    sealed_val = ticket.get("fill_sealed")
    if sealed_val is None:
        sealed_val = ticket.get("sealed")
    sealed = bool(sealed_val)
    is_shadow = bool(ticket.get("is_shadow"))

    if not is_shadow:
        return {"grade_qualified": qualified, "promotable": False, "promote_block_reason": ""}
    if not sealed:
        reason = "桶批尚未封存，影子证待封存后才可升正"
    elif not qualified:
        reason = (
            f"采样等级为「{grade}」（不合格），等外章与定级证隔离，"
            "禁止升正正式定级证"
        )
    else:
        reason = ""
    return {"grade_qualified": qualified, "promotable": bool(sealed and qualified), "promote_block_reason": reason}


def list_tickets(conn) -> list[dict]:
    rows = store.fetchall(
        conn,
        """
        SELECT g.*, f.fill_code, f.sealed, d.drum_code
        FROM grade_tickets g
        JOIN drum_fills f ON f.id=g.fill_id
        JOIN drum_units d ON d.id=f.drum_id
        ORDER BY g.id DESC
        """,
    )
    for row in rows:
        row.update(promotion_state(conn, row))
    return rows


def get_ticket(conn, ticket_id: int) -> dict | None:
    return store.fetchone(
        conn,
        """
        SELECT g.*, f.fill_code, f.sealed AS fill_sealed, d.drum_code
        FROM grade_tickets g
        JOIN drum_fills f ON f.id=g.fill_id
        JOIN drum_units d ON d.id=f.drum_id
        WHERE g.id=?
        """,
        (ticket_id,),
    )


def issue_ticket(
    conn,
    *,
    ticket_code: str,
    fill_id: int,
    as_shadow: bool,
    actor: str,
) -> dict:
    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,))
    if not fill:
        raise LookupError("桶批不存在")
    if not as_shadow:
        assert_fill_sealed(fill)

    samples = list_samples(conn, fill_id)
    if samples:
        latest = samples[-1]
        moisture = float(latest["moisture_pct"])
        brix = float(latest["brix"])
    elif as_shadow:
        # 影子证允许在封存前凭折光仪空桩读数开票，封存后升正
        if not optics_stub.is_linked(conn):
            raise PolicyError("折光仪空桩未接通，禁止开影子定级证")
        state = optics_stub.get_state(conn)
        if state.get("last_brix") is None:
            raise PolicyError("折光仪空桩无有效读数")
        brix = float(state["last_brix"])
        moisture = max(16.0, 95.0 - brix)
    else:
        raise PolicyError("无采样记录，禁止出正式定级证")
    grade = grade_from_metrics(moisture, brix)

    if not as_shadow and not is_qualified_grade(grade):
        # 蜂核15「不合格正式证零增」：直接出具正式等外证同样拒写。
        # 影子等外证允许落「等外章」留存，但升正口由 promote_shadow 同事务联查锁死。
        raise PolicyError(
            f"采样等级为「{grade}」（不合格）：等外章与定级证隔离，"
            "禁止出具正式定级证（不合格等级禁升正正式定级证）"
        )

    lock_name = f"grade:fill:{fill_id}"
    acquire(conn, lock_name, actor)
    try:
        require_holder(conn, lock_name, actor)
        now = datetime.now(timezone.utc).isoformat()
        status = "影子" if as_shadow else "正式"
        cur = conn.execute(
            """INSERT INTO grade_tickets(
                 ticket_code, fill_id, grade, moisture_pct, brix, is_shadow, status, operator, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                ticket_code,
                fill_id,
                grade,
                moisture,
                brix,
                1 if as_shadow else 0,
                status,
                actor,
                now,
            ),
        )
        tid = cur.lastrowid
        store.write_journal(
            conn,
            actor,
            "grade.issue",
            f"ticket:{tid}",
            {"grade": grade, "shadow": as_shadow},
        )
        conn.commit()
    finally:
        release(conn, lock_name, actor)
    return get_ticket(conn, tid)


def promote_shadow(conn, ticket_id: int, actor: str) -> dict:
    """影子定级证升正（hivepress-15 写法甲）。

    等级联查与影子升正必须在同一数据库事务、同一把
    ``grade:fill:<fill_id>`` 升正令牌下完成：事务内重读影子证与桶批，
    以最新蜜样重算等级；判定为等外（不合格）时回滚落库、只写
    ``grade.promote.blocked`` 审计，正式定级区保持零新增/零翻正。
    """
    ticket = get_ticket(conn, ticket_id)
    if not ticket:
        raise LookupError("定级证不存在")
    if not ticket["is_shadow"]:
        raise PolicyError("非影子证无需升正")
    if not ticket["fill_sealed"]:
        raise PolicyError("桶批尚未封存，影子证不得升正")

    lock_name = f"grade:fill:{ticket['fill_id']}"
    acquire(conn, lock_name, actor)
    try:
        require_holder(conn, lock_name, actor)
        with _TXN_LOCK:
            # 显式事务：等级联查 SELECT 与升正 UPDATE 同事务，失败整体不落地。
            conn.execute("BEGIN IMMEDIATE")
            fresh = get_ticket(conn, ticket_id)
            if not fresh or not fresh["is_shadow"]:
                conn.execute("ROLLBACK")
                raise PolicyError("影子定级证状态已变化，升正中止")

            adj = adjudicate_grade(conn, fresh)
            if not is_qualified_grade(adj["grade"]):
                reason = (
                    f"等级联查为「{adj['grade']}」（采样不合格）：等外章与定级证隔离，"
                    "不合格影子定级证禁止升正正式定级证"
                )
                # 升正 UPDATE 从未执行；结束只读事务后落一条拦截审计并提交。
                conn.execute("ROLLBACK")
                store.write_journal(
                    conn,
                    actor,
                    "grade.promote.blocked",
                    f"ticket:{ticket_id}",
                    {
                        "grade": adj["grade"],
                        "moisture_pct": adj["moisture_pct"],
                        "brix": adj["brix"],
                        "grade_source": adj["grade_source"],
                        "reason": reason,
                    },
                )
                conn.commit()
                raise PolicyError(reason)

            cur = conn.execute(
                "UPDATE grade_tickets SET is_shadow=0, status='正式' "
                "WHERE id=? AND is_shadow=1",
                (ticket_id,),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                raise PolicyError("影子定级证状态已变化，升正中止")
            store.write_journal(
                conn,
                actor,
                "grade.promote",
                f"ticket:{ticket_id}",
                {
                    "grade": adj["grade"],
                    "moisture_pct": adj["moisture_pct"],
                    "brix": adj["brix"],
                    "grade_source": adj["grade_source"],
                },
            )
            conn.commit()
    finally:
        release(conn, lock_name, actor)
    return get_ticket(conn, ticket_id)


def grade_board(conn) -> dict:
    rows = list_tickets(conn)
    formal = sum(1 for r in rows if not r["is_shadow"] and r["status"] == "正式")
    shadow = sum(1 for r in rows if r["is_shadow"])
    dengwai_shadow = sum(
        1 for r in rows if r["is_shadow"] and r.get("grade") == "等外"
    )
    dengwai_formal = sum(
        1 for r in rows if not r["is_shadow"] and r["status"] == "正式" and r.get("grade") == "等外"
    )
    return {
        "ticket_count": len(rows),
        "formal_count": formal,
        "shadow_count": shadow,
        "dengwai_shadow_count": dengwai_shadow,
        "dengwai_formal_count": dengwai_formal,
        "sample_count": len(list_samples(conn)),
    }
