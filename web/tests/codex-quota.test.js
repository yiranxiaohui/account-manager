import test from "node:test";
import assert from "node:assert/strict";
import { codexWindows, usageSortValue } from "../src/lib/usage.js";
import { planFilterOptions, planLabel, matchPlanFilter } from "../src/lib/plan.js";

const now = Date.parse("2026-12-14T08:00:00Z");
const weekly = { kind: "weekly_all", percent: 20, resets_at: "2026-12-16T12:00:00Z" };
const five = { kind: "session", percent: 91, resets_at: "2026-12-14T11:00:00Z" };
const usage = JSON.stringify({ source: "codex", windows: [weekly, five] });

test("Codex shows remaining quota, reset countdown and the tightest window for sorting", () => {
  const [short, week] = codexWindows(usage, now);
  assert.equal(short.text, "剩余 9%");
  assert.equal(short.reset, "3 小时后重置");
  assert.equal(week.text, "剩余 80%");
  assert.equal(week.reset, "2 天 4 小时后重置");
  assert.equal(usageSortValue({ usage }, now), 91);
});

test("missing and expired windows never turn into 100% remaining", () => {
  assert.equal(codexWindows({ windows: [weekly] }, now)[0].text, "未提供");
  const later = Date.parse(five.resets_at);
  assert.equal(codexWindows(usage, later)[0].text, "待刷新");
  assert.equal(usageSortValue({ usage }, later), 20);
  assert.equal(usageSortValue({ usage }, Date.parse(weekly.resets_at)), null);
});

test("zero and full usage are both valid", () => {
  const rows = codexWindows({ windows: [{ ...five, percent: 100 }, { ...weekly, percent: 0 }] }, now);
  assert.deepEqual(rows.map((w) => w.text), ["剩余 0%", "剩余 100%"]);
});

test("ChatGPT plans are filterable without changing the Claude filters", () => {
  const options = planFilterOptions([{ plan: "plus" }, { plan: "unknown" }, { plan: "max_5x" }]);
  assert.equal(planLabel("plus"), "Plus");
  assert.equal(options.find((o) => o.value === "none").count, 1);
  assert.equal(options.find((o) => o.value === "plus").count, 1);
  assert.equal(matchPlanFilter("max_5x", "group:max"), true);
  assert.equal(matchPlanFilter("plus", "group:max"), false);
});
