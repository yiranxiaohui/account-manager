/** 外部验证（Duo / SSO）提示条要显示什么，抽成纯函数好测。 */

/**
 * @param {{kind?: string, label?: string, passcode_result?: string} | null} state
 * @returns {{isPush: boolean, label: string, title: string, body: string, showInput: boolean, note: string}}
 */
export function externalAuthCopy(state) {
  const label = state?.label || "外部 SSO";
  const isPush = state?.kind === "push";
  const showInput = state?.kind === "passcode" || state?.kind === "unknown";
  return {
    isPush,
    label,
    title: `登录已交给 ${label}，需要在你的设备上确认`,
    body: isPush
      ? "已向你的手机推送确认请求：在 Duo 里点 Approve，页面会自动继续并取回 sessionKey。"
      : "请在手机上取一次性验证码，填在下面（或直接在接管画面里操作）。",
    showInput,
    note: "验证码由你本人的设备生成，系统不生成、不缓存；第二个因素始终在你自己的设备上完成。",
  };
}
