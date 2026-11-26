export const States = Object.freeze({
  queued: "等待执行", done: "已完成", failed: "执行失败",
});

// 核查单状态：暂缓不是独立状态，而是「待入账」下的粘滞标记。
export const SheetStates = Object.freeze({
  pending: "待入账", posted: "已入账", revoked: "已撤销",
});

export const Actions = Object.freeze({
  create_case: "登记资料", enqueue: "提交执行", done: "执行完成", failed: "执行失败",
  review: "复核签署", create_backfill: "签核建单", verify_backfill: "现场点验",
  amend_backfill: "点验修正", post_backfill: "整单入账", revoke_backfill: "整单撤销",
  run_backfill: "批量入账",
});
