import { api } from "../api/workbench.js";
import { errorText, field } from "../components/common/fields.js";
import { empty, pageHeading, section } from "../components/common/panel.js";
import { resultTable } from "../components/common/table.js";
import { submit } from "../hooks/submit.js";
import { el } from "../utils/dom.js";
import { cell, download, time } from "../utils/format.js";

function selectableRows(run) {
  // 只有带副侧记录的差异树才能补录；副本缺行（无副侧记录）不进入选择。
  return (run.result?.rows || []).filter(row => row["树号"] !== null && row["副侧记录"]);
}

function treePicker(rows) {
  return el("fieldset", {class: "tree-picker"},
    el("legend", {}, "选定要补录的副侧记录（默认全选）"),
    rows.map(row => el("label", {class: "check-line"},
      el("input", {type: "checkbox", name: "tree_ids", value: String(row["树号"]), checked: true}),
      el("span", {}, `树号 ${row["树号"]} · ${row["结论"]} · ${row["副侧记录"]}`))));
}

function reviewForm(id, run, saved) {
  const rows = selectableRows(run);
  const form = el("form", {id: "review-form"},
    treePicker(rows),
    field("复核意见", el("textarea", {name: "note", required: true, minlength: 3, maxlength: 500, rows: 3})),
    errorText(), el("button", {type: "submit"}, "签署复核并生成核查单"));
  submit(form, async values => {
    const tree_ids = [...values.getAll("tree_ids")].map(Number);
    saved(await api.submitReview(id, {note: values.get("note"), tree_ids}));
  });
  return form;
}

function signature(review) {
  return el("div", {"data-testid": "reviewed", class: "signature"},
    el("strong", {}, `已签署 · ${review.actor}`), el("p", {}, review.note), el("time", {}, time(review.created_at)));
}

export async function evidencePage(config, user, route) {
  const runs = (await api.runs()).filter(item => item.status === "done");
  const run = route.id ? await api.run(route.id) : runs[0];
  if (!run?.result) return el("div", {class: "page"},
    pageHeading(config.modules[3], null), empty("成功执行一个批次后可以查看、签核和下载证据。"),
    el("a", {href: "#runs"}, config.modules[2]));

  const review = await api.review(run.id);
  const issue = errorText();
  const button = el("button", {type: "button", onclick: async () => {
    button.disabled = true;
    issue.textContent = "";
    try {
      await download(await api.export(run.id), `evidence-${run.id}.json`);
    } catch (error) {
      issue.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }}, "导出证据");
  const signing = el("div", {});
  function renderSigning(payload) {
    if (payload?.backfill_sheet) {
      const sheet = payload.backfill_sheet;
      signing.replaceChildren(signature(payload.review),
        el("p", {class: "stack"}, el("a", {class: "button", href: `#backfill/${sheet.id}`},
          `查看核查单 #${sheet.id}（${sheet.state_label}）`)));
    } else if (review) {
      signing.replaceChildren(signature(review));
    }
  }
  if (review) {
    renderSigning({review, backfill_sheet: await api.sheetByRun(run.id)});
  } else if (user.role === "reviewer") {
    signing.append(reviewForm(run.id, run, renderSigning));
  } else {
    signing.append(empty("待复核员签署。"));
  }
  const options = el("select", {"aria-label": "选择已完成的批次", onchange: event => {
    location.hash = `evidence/${event.target.value}`;
  }}, runs.map(item => el("option", {value: item.id, selected: item.id === run.id}, `#${item.id} ${item.case_title}`)));
  return el("div", {class: "page evidence"},
    pageHeading(config.modules[3], run.case_title, button),
    issue, options,
    el("section", {class: "feature evidence-summary"}, el("div", {}, el("h2", {}, "批次判定"), el("p", {}, run.result.summary)),
      el("details", {}, el("summary", {}, "证据摘要"), el("code", {}, run.digest))),
    el("dl", {class: "metrics"}, Object.entries(run.result.metrics).map(([label, value]) =>
      el("div", {}, el("dt", {}, label), el("dd", {}, cell(value))))),
    section("业务结果明细", run.result.rows.length ? resultTable(run.result.rows) : empty("此批次无明细。")),
    section("复核签署", signing));
}
