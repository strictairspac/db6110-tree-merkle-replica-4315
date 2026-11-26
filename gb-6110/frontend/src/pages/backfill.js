import { api } from "../api/workbench.js";
import { errorText, field } from "../components/common/fields.js";
import { empty, pageHeading, section } from "../components/common/panel.js";
import { sheetStatus } from "../components/common/status.js";
import { table } from "../components/common/table.js";
import { el } from "../utils/dom.js";
import { cell, time } from "../utils/format.js";

// 暂存最近一次批量运行结果，供 hashchange 重渲染后继续展示。
let lastRunOutcome = null;

function lineTable(sheet, user, reload) {
  const headings = ["树号", "路段", "状态", "修订号", "点验", "点验后改动", "操作"];
  const rows = sheet.lines.map(line => {
    const canEdit = user.role === "reviewer" && sheet.state === "pending";
    const amend = el("details", {}, el("summary", {}, "修正"),
      el("form", {class: "amend-form"},
        field("路段", el("input", {name: "street", maxlength: 32, value: line.street})),
        field("状态", el("select", {name: "status"},
          ["巡检完成", "待修枝", "待扶正", "待复验"].map(value =>
            el("option", {value, selected: value === line.status}, value)))),
        field("修订号", el("input", {name: "revision", type: "number", min: 1, max: 1000000, value: line.revision})),
        el("p", {role: "alert", class: "feedback"}),
        el("button", {type: "submit"}, "保存修正")));
    amend.querySelector("form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.currentTarget;
      const feedback = form.querySelector("[role=alert]");
      form.querySelector("button").disabled = true;
      try {
        const values = new FormData(form);
        await api.amendLine(sheet.id, line.tree, {
          street: values.get("street"),
          status: values.get("status"),
          revision: Number(values.get("revision")),
        });
        await reload();
      } catch (error) {
        feedback.textContent = error.message;
        form.querySelector("button").disabled = false;
      }
    });
    return [
      line.tree, line.street, line.status, `v${line.revision}`,
      line.verified ? "已点验" : "未点验",
      line.dirty ? el("strong", {class: "feedback"}, "已改动") : "—",
      canEdit ? amend : "—",
    ];
  });
  return table(headings, rows, "核查单明细");
}

function detailActions(sheet, user, reload) {
  const issue = errorText();
  const block = el("div", {class: "stack"});

  function busy(flag) {
    block.querySelectorAll("button").forEach(button => { button.disabled = flag; });
  }

  if (sheet.state === "pending" && user.role === "reviewer") {
    const verify = el("button", {type: "button"}, "整单点验确认");
    verify.addEventListener("click", async () => {
      busy(true); issue.textContent = "";
      try {
        await api.verifySheet(sheet.id);
        await reload();
      } catch (error) { issue.textContent = error.message; busy(false); }
    });
    block.append(verify);
  }

  if (sheet.state === "pending" && user.role === "operator") {
    const post = el("button", {type: "button"}, "整单写回主账");
    post.addEventListener("click", async () => {
      busy(true); issue.textContent = "";
      try {
        // 每次入账生成稳定幂等键；断线重试沿用同一键，取回原回执、不重复写账。
        const key = `post-${sheet.id}-${sheet.lines.map(line => line.tree).join("-")}`;
        const receipt = await api.postSheet(sheet.id, key);
        await reload();
        if (receipt.suspended) issue.textContent = "整单暂缓：点验后有树被改动，重新点验后再入账。";
      } catch (error) { issue.textContent = error.message; busy(false); }
    });
    block.append(post);
  }

  if (sheet.state === "posted" && user.role === "operator") {
    const form = el("form", {class: "queue-form"},
      field("撤销原因", el("input", {name: "reason", required: true, minlength: 3, maxlength: 500})),
      el("button", {type: "submit"}, "整单撤销（仅恢复本单写过的树）"));
    form.addEventListener("submit", async event => {
      event.preventDefault();
      busy(true); issue.textContent = "";
      try {
        await api.revokeSheet(sheet.id, new FormData(form).get("reason"));
        await reload();
      } catch (error) { issue.textContent = error.message; busy(false); }
    });
    block.append(form);
  }

  if (!block.children.length) block.append(empty("当前账号在此状态下没有可执行操作。"));
  return el("div", {}, block, issue);
}

async function sheetDetail(sheetId, user, reload) {
  const sheet = await api.sheet(sheetId);
  const meta = el("dl", {class: "metrics"},
    [["片区", sheet.area], ["状态", null], ["回执号", sheet.receipt_no || "—"],
     ["签核人", sheet.created_by], ["入账时间", time(sheet.posted_at)], ["撤销时间", time(sheet.revoked_at)]]
      .map(([label, value]) => el("div", {}, el("dt", {}, label),
        el("dd", {}, label === "状态" ? sheetStatus(sheet) : cell(value)))));
  return el("div", {class: "stack", id: "sheet-detail"},
    meta,
    sheet.revoke_reason ? el("p", {class: "feedback"}, `撤销原因：${sheet.revoke_reason}`) : null,
    section("核查单明细", lineTable(sheet, user, reload)),
    section("入账操作", detailActions(sheet, user, reload)));
}

function runSummary(grouped) {
  const items = [
    ["待入账", grouped["待入账"]], ["已入账", grouped["已入账"]], ["已撤销", grouped["已撤销"]],
  ];
  return section("运行结果", el("div", {class: "stack"},
    ...items.map(([label, rows]) => el("div", {},
      el("h3", {}, `${label}（${rows.length}）`),
      rows.length ? table(["核查单", "状态", "回执号", "说明"], rows.map(row =>
        [el("a", {href: `#backfill/${row.sheet_id}`}, `#${row.sheet_id}`),
         row.label + (row.suspended ? "·暂缓" : ""), row.receipt_no || "—", row.error || ""])) :
        empty("无")))));
}

export async function backfillPage(config, user, route) {
  const [sheets, ledger, journal] = await Promise.all([
    api.sheets(), api.ledger(), api.journal(),
  ]);
  const selectedId = route.id ?? sheets[0]?.id;
  const host = el("div", {class: "page backfill"});
  const runIssue = errorText();

  async function reload() {
    // 点验/修正/入账/撤销后整页重渲染，让列表、明细、主账与流水保持一致。
    window.dispatchEvent(new Event("hashchange"));
  }

  const runButton = el("button", {type: "button"}, "运行全部待入账核查单");
  runButton.addEventListener("click", async () => {
    runButton.disabled = true; runIssue.textContent = "";
    try {
      const outcome = await api.runPending();
      lastRunOutcome = outcome.grouped;
      window.dispatchEvent(new Event("hashchange"));
    } catch (error) {
      runIssue.textContent = error.message;
    } finally {
      runButton.disabled = false;
    }
  });

  host.append(
    pageHeading(config.modules[4], "签核生成核查单，点验后整单写回本片区巡养主账", runButton),
    runIssue,
    section("核查单（旧单照样查）", sheets.length ? table(
      ["编号", "片区", "来源批次", "状态", "回执号", "签核时间"],
      sheets.map(sheet => [
        el("a", {href: `#backfill/${sheet.id}`, "aria-current": sheet.id === selectedId ? "true" : null},
          `#${sheet.id}`),
        sheet.area, sheet.run_id, sheetStatus(sheet), sheet.receipt_no || "—", time(sheet.created_at),
      ]), "核查单目录") : empty("复核员在补录核查单页签核后，这里会出现核查单。")),
    selectedId ? await sheetDetail(selectedId, user, reload) :
      section("核查单明细", empty("选择左侧核查单查看明细。")),
    lastRunOutcome ? el("div", {id: "run-summary"}, runSummary(lastRunOutcome)) : null,
    section("片区巡养主账", ledger.trees.length ? table(
      ["片区", "树号", "路段", "状态", "修订号", "更新时间"],
      ledger.trees.map(row => [row.area, row.tree, row.street, row.status, `v${row.revision}`, time(row.updated_at)]),
      "巡养主账") : empty("主账暂无数据。")),
    section("主账流水", journal.entries.length ? table(
      ["片区", "树号", "核查单", "动作", "前像", "后像", "回执号", "时间"],
      journal.entries.map(entry => [
        entry.area, entry.tree, entry.sheet_id,
        entry.action === "post" ? "入账" : "撤销",
        cell(entry.before_value), cell(entry.after_value),
        entry.receipt_no || "—", time(entry.created_at),
      ]), "主账流水") : empty("尚无入账流水。")),
  );
  return host;
}
