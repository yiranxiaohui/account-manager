import { describe, expect, test } from "bun:test";
import { externalAuthCopy } from "./external-auth.js";

describe("外部验证提示文案", () => {
  test("推送确认只提示去手机上点，不显示输入框", () => {
    const copy = externalAuthCopy({ kind: "push", label: "Duo" });
    expect(copy.isPush).toBe(true);
    expect(copy.showInput).toBe(false);
    expect(copy.title).toContain("Duo");
    expect(copy.body).toContain("Approve");
  });

  test("验证码页显示输入框", () => {
    const copy = externalAuthCopy({ kind: "passcode", label: "Duo" });
    expect(copy.showInput).toBe(true);
    expect(copy.body).toContain("验证码");
  });

  test("认不出验证方式时也给输入框兜底", () => {
    const copy = externalAuthCopy({ kind: "unknown", label: "学校 SSO" });
    expect(copy.showInput).toBe(true);
    expect(copy.title).toContain("学校 SSO");
  });

  test("缺少 label 时用通用称呼", () => {
    expect(externalAuthCopy({ kind: "push" }).label).toBe("外部 SSO");
    expect(externalAuthCopy(null).label).toBe("外部 SSO");
  });

  test("始终声明第二个因素在用户设备上完成", () => {
    for (const kind of ["push", "passcode", "unknown"]) {
      expect(externalAuthCopy({ kind }).note).toContain("你自己的设备");
    }
  });
});
