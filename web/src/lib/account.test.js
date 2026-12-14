import { expect, test } from "bun:test";
import { accountKey, accountLabel, accountRef, accountTypes, accountUrl } from "./account";

test("the same email on different sites has distinct keys and labels", () => {
  const rows = accountTypes.map(({ value }) => ({ email: "a@example.com", account_type: value }));
  expect(new Set(rows.map(accountKey)).size).toBe(3);
  expect(new Set(rows.map(accountLabel)).size).toBe(3);
});

test("only the email and type are sent when targeting a row", () => {
  const row = { email: "a+x@example.com", account_type: "google", password: "example" };
  expect(accountRef(row)).toEqual({ email: row.email, account_type: "google" });
  expect(accountUrl(row, "/claimed")).toBe("/api/accounts/a%2Bx%40example.com/claimed?account_type=google");
});
