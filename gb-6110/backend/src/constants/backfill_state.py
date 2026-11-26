from enum import StrEnum


class SheetState(StrEnum):
    """核查单生命周期状态。"""

    PENDING = "pending"        # 已签核，待入账（含暂缓，暂缓只是待入账下的标记）
    POSTED = "posted"          # 整单已写回巡养主账
    REVOKED = "revoked"        # 已整单撤销


# 运行结果三大类：待入账、已入账、已撤销。暂缓属于待入账。
RESULT_LABELS = {
    SheetState.PENDING: "待入账",
    SheetState.POSTED: "已入账",
    SheetState.REVOKED: "已撤销",
}
