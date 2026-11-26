import { SheetStates, States } from "../../constants/states.js";
import { el } from "../../utils/dom.js";

export function status(value) {
  return el("span", {class: `status state-${value}`, "data-state": value}, States[value] || value);
}

export function sheetStatus(sheet) {
  const label = SheetStates[sheet.state] || sheet.state;
  const classes = ["status", `state-${sheet.state}`];
  if (sheet.suspended) classes.push("state-suspended");
  return el("span", {class: classes.join(" "), "data-state": sheet.state},
    sheet.suspended ? `${label}·暂缓` : label);
}
