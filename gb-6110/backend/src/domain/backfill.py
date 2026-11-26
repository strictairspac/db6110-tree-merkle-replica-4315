"""现场补录的纯领域规则。

本模块不接触数据库与 HTTP，只表达核查单的业务规则，便于离线单测：

* 签核时从副侧差异记录中选定要补录的树，整单生成、整单写回；
* 点验之后再改动（哪怕改回原样）粘滞为脏，整单暂缓；
* 撤销只恢复本单写过的树，任一棵树事后被别的单据动过则整单不退。
"""

from dataclasses import dataclass, field as dataclass_field, replace

from src.constants.backfill_state import RESULT_LABELS, SheetState


class BackfillError(Exception):
    """补录领域错误的基类，由路由层映射为 HTTP 状态码。"""


class SheetNotPending(BackfillError):
    """核查单不在待入账状态，无法入账。"""


class SheetNotPosted(BackfillError):
    """核查单未入账，无法撤销。"""


class LinesNotVerified(BackfillError):
    """存在尚未完成现场点验的树，不能入账。"""


class SheetSuspended(BackfillError):
    """点验后有树被改动，整单暂缓。"""


class RevocationConflict(BackfillError):
    """本单写过的树事后被别的单据动过，整单不退。"""


class UnknownTrees(BackfillError):
    """签核选定的树号不在可补录的副侧记录范围内。"""


@dataclass(frozen=True)
class LineData:
    """一条副侧补录记录（来自点验批次的副侧快照）。"""

    tree: int
    street: str
    status: str
    revision: int

    def as_dict(self):
        return {"tree": self.tree, "street": self.street, "status": self.status, "revision": self.revision}


@dataclass
class LineRecord:
    """核查单上的一行，带点验与改动标记。"""

    tree: int
    street: str
    status: str
    revision: int
    verified: bool = False
    dirty: bool = False               # 点验后改动即粘滞为脏，改回原样也不清除
    updated_at: int | None = None

    def business(self):
        """用于和主账比较的业务口径（不含点验/脏标记）。"""
        return {"tree": self.tree, "street": self.street, "status": self.status, "revision": self.revision}


@dataclass
class SheetRecord:
    id: int
    run_id: int
    area: str
    state: SheetState
    created_by: str
    created_at: int
    lines: list[LineRecord]
    suspended: bool = False
    receipt_no: str | None = None
    posted_at: int | None = None
    revoked_at: int | None = None
    revoke_reason: str | None = None


@dataclass
class LedgerRecord:
    """片区巡养主账上的一棵树。"""

    area: str
    tree: int
    street: str
    status: str
    revision: int
    updated_at: int

    def business(self):
        return {"tree": self.tree, "street": self.street, "status": self.status, "revision": self.revision}

    def snapshot(self):
        """返回一份脱离原对象的不可变快照，作为撤销恢复用的前像。"""

        return replace(self)


@dataclass
class JournalEntry:
    """一次入账/撤销在主账流水上留下的痕迹。"""

    area: str
    tree: int
    sheet_id: int
    action: str                  # post | revoke
    before: dict | None          # 动作前的主账内容，新增树为 None
    after: dict | None           # 动作后的主账内容，撤销删除时为 None
    receipt_no: str | None
    created_at: int


@dataclass
class PostingResult:
    sheet_id: int
    state: SheetState
    label: str
    suspended: bool
    receipt_no: str | None
    posted_trees: list[int] = dataclass_field(default_factory=list)


def selectable_trees(run_rows):
    """点验结果中可以补录的树：必须存在副侧记录（副本缺行没有可补录内容）。"""

    return [row["树号"] for row in run_rows if row.get("树号") is not None and row.get("副侧记录")]


def build_lines(run_payload_rows, selected_trees):
    """签核时按选定树号从副侧记录构造核查单整单的明细。"""

    available = {
        row["树号"]: row for row in run_payload_rows
        if row.get("树号") is not None and row.get("副侧记录")
    }
    selected = list(dict.fromkeys(selected_trees))
    unknown = [tree for tree in selected if tree not in available]
    if unknown:
        raise UnknownTrees(f"树号 {sorted(unknown)} 不在该批次可补录的副侧记录内")
    if not selected:
        raise UnknownTrees("至少选择一条副侧记录补录")
    lines = []
    for tree in selected:
        row = available[tree]
        # 副侧记录文本形如「槐河路｜待扶正｜v1」，结构化值以批次输入快照为准更稳妥，
        # 这里由服务层直接传入结构化行，故要求行内带结构化副侧字段。
        lines.append(LineRecord(
            tree=tree,
            street=row["_replica"]["street"],
            status=row["_replica"]["status"],
            revision=row["_replica"]["revision"],
        ))
    return lines


def mark_verified(lines, now):
    """现场点验：逐树确认。点验会清掉此前累积的脏标记（重新点验后可重新入账）。"""

    for line in lines:
        line.verified = True
        line.dirty = False
        line.updated_at = now


def amend_line(line, changes, now):
    """点验后修正一条记录。

    只要该行已经点验过，任何修正——包括把值改回原样——都把整单粘滞为脏；
    尚未点验时的修正属于正常录入，不留脏标记。
    """

    after_verified = line.verified
    for key in ("street", "status", "revision"):
        if key in changes and changes[key] is not None:
            setattr(line, key, changes[key])
    line.updated_at = now
    if after_verified:
        line.dirty = True
    return line.dirty


def ensure_postable(sheet):
    """入账前的整单闸门：未点验拒绝，点验后有改动整单暂缓。"""

    if sheet.state != SheetState.PENDING:
        raise SheetNotPending(f"核查单 {sheet.id} 当前状态为 {sheet.state.value}，不能入账")
    unverified = [line.tree for line in sheet.lines if not line.verified]
    if unverified:
        raise LinesNotVerified(f"树号 {sorted(unverified)} 尚未完成现场点验")
    dirty = [line.tree for line in sheet.lines if line.dirty]
    if dirty:
        raise SheetSuspended(f"树号 {sorted(dirty)} 在点验后被改动，整单暂缓入账")


def drifted_trees(sheet, current_ledger):
    """本单写过、但事后被别的单据动过的树（撤销时整单不退的依据）。"""

    drifted = []
    for line in sheet.lines:
        current = current_ledger.get((sheet.area, line.tree))
        if current is None or current.business() != line.business():
            drifted.append(line.tree)
    return sorted(drifted)


def ensure_revocable(sheet, current_ledger):
    if sheet.state != SheetState.POSTED:
        raise SheetNotPosted(f"核查单 {sheet.id} 尚未入账，不能撤销")
    drifted = drifted_trees(sheet, current_ledger)
    if drifted:
        raise RevocationConflict(f"树号 {drifted} 在入账后又被改动，整单不退")


def result_label(state):
    return RESULT_LABELS[state]


def with_updated(line, **changes):
    """返回一行的拷贝（测试与不可变场景使用）。"""

    return replace(line, **changes)
