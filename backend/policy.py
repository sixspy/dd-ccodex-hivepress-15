"""业务规则与定级口径。"""
from __future__ import annotations


class PolicyError(Exception):
    pass


GRADE_ORDER = ("特等", "一等", "合格", "等外")

# hivepress-15：只有前三档是合格等级；「等外」即采样不合格，
# 等外章与正式定级证严格隔离，禁止任何升正/正式化路径。
QUALIFYING_GRADES = ("特等", "一等", "合格")
UNQUALIFIED_GRADE = "等外"


def is_qualified_grade(grade: str | None) -> bool:
    return grade in QUALIFYING_GRADES


def assert_grade_qualifies_for_formal(grade: str) -> None:
    if not is_qualified_grade(grade):
        raise PolicyError(
            f"采样等级为「{grade}」（不合格）：等外章与定级证隔离，"
            "不合格等级禁止升正正式定级证"
        )


def assert_colony_locked(colony: dict) -> None:
    if not colony.get("locked"):
        raise PolicyError("蜂群群势未锁定，禁止开摇蜜场次")


def assert_session_closed(session: dict) -> None:
    if not session.get("closed"):
        raise PolicyError("摇蜜场次未结场，禁止正式封桶")


def assert_fill_sealed(fill: dict) -> None:
    if not fill.get("sealed"):
        raise PolicyError("桶批未封存，禁止出具正式定级证")


def assert_formal_ticket(ticket: dict) -> None:
    if ticket.get("is_shadow") or ticket.get("status") != "正式":
        raise PolicyError("须绑定正式定级证方可出库扣余")


def grade_from_metrics(moisture_pct: float, brix: float) -> str:
    if moisture_pct <= 18.0 and brix >= 80.0:
        return "特等"
    if moisture_pct <= 19.5 and brix >= 78.0:
        return "一等"
    if moisture_pct <= 21.0 and brix >= 75.0:
        return "合格"
    return "等外"


def handbook_blocks() -> list[dict]:
    from backend.nectar_rules import HANDBOOK_EXTRA

    base = [
        {
            "title": "群势锁定",
            "body": "开摇前核对继箱框数与群势分，锁定后禁止改分。未锁场次入口保持拒写。",
        },
        {
            "title": "封桶与采样",
            "body": "结场后才能正式封桶。折光仪空桩未接通时不得用缓存糖度顶替。",
        },
        {
            "title": "定级与出库",
            "body": "正式定级证绑定已封存桶批。出库扣余必须持合格正式证，禁止影子证顶替。",
        },
        {
            "title": "不合格禁升正（hivepress-15）",
            "body": "采样联查为等外即不合格：等外只落红色等外章，影子定级证不得升正。"
            "升正写口在等级升正令牌下、于同一数据库事务内联查蜜样等级，不合格一律拒写，"
            "正式定级区零新增行并留 grade.promote.blocked 审计；定级出证页不渲染可升正绿钮。",
        },
        {
            "title": "争用",
            "body": "封桶与定级写口使用互斥锁。落败会话只记痕迹，禁止继续写正式行。",
        },
    ]
    return base + list(HANDBOOK_EXTRA)


DOMAIN_BLURB = """
蜂场摇蜜封桶定级台用于记录蜂群锁定、摇蜜场次、蜜桶封存、折光采样、定级出证与冷库扣余。
主链路强调封存戳与正式证的账实一致，外置折光仪与湿度计保持空桩可联。
""".strip()
