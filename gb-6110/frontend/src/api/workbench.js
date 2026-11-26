import { request } from "./http.js";

export const api = {
  config: () => request("/workbench"),
  login: data => request("/auth/login", {method: "POST", data}),
  cases: () => request("/cases"),
  createCase: data => request("/cases", {method: "POST", data}),
  runs: () => request("/runs"),
  run: (id, signal) => request(`/runs/${id}`, {signal}),
  enqueue: (id, data) => request(`/cases/${id}/runs`, {method: "POST", data}),
  review: id => request(`/runs/${id}/review`),
  submitReview: (id, data) => request(`/runs/${id}/review`, {method: "POST", data}),
  export: id => request(`/runs/${id}/export`, {raw: true}),
  audit: () => request("/audit", {signal: AbortSignal.timeout(5000)}),
  // 现场补录
  sheets: () => request("/backfill/sheets"),
  sheet: id => request(`/backfill/sheets/${id}`),
  sheetByRun: id => request(`/backfill/runs/${id}/sheet`),
  verifySheet: id => request(`/backfill/sheets/${id}/verify`, {method: "POST"}),
  amendLine: (id, tree, data) => request(`/backfill/sheets/${id}/lines/${tree}`, {method: "PATCH", data}),
  postSheet: (id, idempotencyKey) => request(`/backfill/sheets/${id}/post`, {
    method: "POST",
    headers: idempotencyKey ? {"Idempotency-Key": idempotencyKey} : undefined,
  }),
  revokeSheet: (id, reason) => request(`/backfill/sheets/${id}/revoke`, {method: "POST", data: {reason}}),
  runPending: () => request("/backfill/run", {method: "POST"}),
  ledger: area => request(`/backfill/ledger${area ? `?area=${encodeURIComponent(area)}` : ""}`),
  journal: area => request(`/backfill/journal${area ? `?area=${encodeURIComponent(area)}` : ""}`),
};
