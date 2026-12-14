import { accountRef, accountUrl } from "./lib/account.js";

// 会话失效（401）全局广播：App 监听后踢回登录页，
// 避免密码改了/cookie 过期后面板还停在空壳界面上。
export const SESSION_EXPIRED_EVENT = "cr:session-expired";

// 登录请求自身的 401 是「密码错」，不是会话失效，不广播。
const AUTH_FREE = new Set(["/api/login", "/api/logout"]);

const j = async (r) => {
  if (!r.ok) {
    if (r.status === 401 && !AUTH_FREE.has(new URL(r.url, location.origin).pathname)) {
      window.dispatchEvent(new CustomEvent(SESSION_EXPIRED_EVENT));
    }
    const err = new Error(`http ${r.status}`);
    err.status = r.status;
    try {
      err.body = await r.json();
    } catch {
      /* no json body */
    }
    throw err;
  }
  return r.json();
};

export async function prepareOAuthUpload(files) {
  if (!files.length) throw new Error("请选择至少一个 JSON 文件");
  if (files.length > 1000) throw new Error("每次最多上传 1000 个文件");
  const limit = 10 * 1024 * 1024;
  const tooLarge = "上传内容不能超过 10 MB，请分批选择文件";
  if (files.reduce((sum, file) => sum + file.size, 0) > limit) throw new Error(tooLarge);
  const entries = await Promise.all(files.map(async (file) => {
    try {
      const content = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
      return { filename: file.name, content };
    } catch {
      throw new Error(`文件「${file.name}」读取失败，请使用 UTF-8 编码的 JSON 文件`);
    }
  }));
  const body = new Blob([JSON.stringify({ files: entries })], {
    type: "application/vnd.account-manager.oauth-files+json",
  });
  if (body.size > limit) throw new Error(tooLarge);
  return { body };
}

async function uploadOAuth(path, upload, params = {}, settings) {
  if (upload.filename) params.filename = upload.filename;
  let body = upload.body;
  if (settings !== undefined) {
    const batch = JSON.parse(await body.text());
    body = new Blob([JSON.stringify({ ...batch, settings })], { type: body.type });
    if (body.size > 10 * 1024 * 1024) throw new Error("上传内容不能超过 10 MB，请分批选择文件");
  }
  return fetch(`${path}?${new URLSearchParams(params)}`, {
    method: "POST",
    headers: { "content-type": upload.filename ? "application/json" : upload.body.type },
    body,
  }).then(j);
}

async function takeoverStart(account, onStage, codexDashboard = false) {
  const response = await fetch("/api/takeover/start", {
    method: "POST",
    headers: { "content-type": "application/json", accept: "application/x-ndjson" },
    body: JSON.stringify({ ...accountRef(account), ...(codexDashboard && { codex_dashboard: true }) }),
  });
  return readProgress(response, onStage);
}

async function readProgress(response, onStage) {
  if (!response.ok || !response.headers.get("content-type")?.includes("application/x-ndjson")) {
    return j(response);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let pending = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) throw new Error("进度连接已中断");
      const lines = (pending + decoder.decode(value, { stream: true })).split("\n");
      pending = lines.pop();
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.error) throw Object.assign(new Error(event.detail || "请求失败"), { status: event.error, body: event });
        if (event.ready) return event.ready;
        onStage?.(event.stage);
      }
    }
  } finally {
    reader.releaseLock();
  }
}

export const api = {
  login: (password) =>
    fetch("/api/login", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ password }),
    }).then(j),

  getConfig: () => fetch("/api/config").then(j),

  logout: () => fetch("/api/logout", { method: "POST" }).then(j),

  putConfig: (body) =>
    fetch("/api/config", {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then(j),

  startRun: (email, domain, proxyId) =>
    fetch("/api/runs", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ email, domain, proxy_id: proxyId }),
    }).then(j),

  listRuns: () => fetch("/api/runs").then(j),

  runDetail: (id) => fetch(`/api/runs/${id}`).then(j),

  listAccounts: () => fetch("/api/accounts").then(j),

  codexUsage: (account, login, onStage, signal) =>
    fetch(accountUrl(account, "/codex/usage", { login }), { method: "POST", signal })
      .then((response) => readProgress(response, onStage)),

  codexBrowserUsage: (account, signal) =>
    fetch(accountUrl(account, "/codex/browser-usage"), { method: "POST", signal }).then(j),

  disconnectCodex: (account) =>
    fetch(accountUrl(account, "/codex"), { method: "DELETE" }).then(j),

  importAccounts: (body) =>
    fetch("/api/accounts/import", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then(j),

  exportAccountsText: (params) =>
    fetch(`/api/accounts/export${params ? `?${new URLSearchParams(params)}` : ""}`).then((r) => {
      if (!r.ok) {
        if (r.status === 401) window.dispatchEvent(new CustomEvent(SESSION_EXPIRED_EVENT));
        const err = new Error(`http ${r.status}`);
        err.status = r.status;
        throw err;
      }
      return r.text();
    }),

  exportFields: () => fetch("/api/export/fields").then(j),

  rotateApiKey: () => fetch("/api/api-key", { method: "POST" }).then(j),

  accountCreate: (fields) =>
    fetch("/api/accounts", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(fields),
    }).then(j),

  accountsBatchDelete: (accounts) =>
    fetch("/api/accounts/batch-delete", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ accounts: accounts.map(accountRef) }),
    }).then(j),

  // proxyId 为代理池条目 id，空串表示不使用代理
  accountsBatchProxy: (accounts, proxyId) =>
    fetch("/api/accounts/batch-proxy", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ accounts: accounts.map(accountRef), proxy_id: proxyId }),
    }).then(j),

  accountUpdate: (account, fields) =>
    fetch(accountUrl(account), {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(fields),
    }).then(j),

  accountDelete: (account) =>
    fetch(accountUrl(account), {
      method: "DELETE",
    }).then(j),

  rerun: (email) =>
    fetch(accountUrl({ email, account_type: "claude" }, "/rerun"), {
      method: "POST",
    }).then(j),

  setAccountClaimed: (account, claimed) =>
    fetch(accountUrl(account, "/claimed"), {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ claimed }),
    }).then(j),

  checkAccount: (email) =>
    fetch(accountUrl({ email, account_type: "claude" }, "/check"), {
      method: "POST",
    }).then(j),

  // 切换账号额度显示的工作空间（组织）并立即查询它的用量；查不到时回包带 usage_error
  switchUsageOrg: (email, orgUuid) =>
    fetch(accountUrl({ email, account_type: "claude" }, "/usage"), {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ org_uuid: orgUuid }),
    }).then(j),

  accountOAuthOrgs: (email, preferred) =>
    fetch(
      accountUrl({ email, account_type: "claude" }, "/oauth/organizations", preferred ? { preferred } : {}),
    ).then(j),

  // orgUuid 为空时由后端按「上次授权的组织 → team → 第一个」选择
  accountOAuth: (email, orgUuid) =>
    fetch(accountUrl({ email, account_type: "claude" }, "/oauth"), {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(orgUuid ? { org_uuid: orgUuid } : {}),
    }).then(j),

  sub2apiAccounts: () => fetch("/api/sub2api/accounts").then(j),

  sub2apiImportPreview: (upload) => uploadOAuth("/api/sub2api/import/preview", upload),

  sub2apiImportOptions: () => fetch("/api/sub2api/import/options").then(j),

  sub2apiImport: (upload, settings) =>
    uploadOAuth("/api/sub2api/import", upload, {}, settings),

  sub2apiReauth: (id, orgUuid) =>
    fetch(`/api/sub2api/accounts/${encodeURIComponent(id)}/reauth`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(orgUuid ? { org_uuid: orgUuid } : {}),
    }).then(j),

  sub2apiProxies: () => fetch("/api/sub2api/proxies").then(j),

  sub2apiProxiesImport: (ids) =>
    fetch("/api/sub2api/proxies/import", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ ids }),
    }).then(j),

  sub2apiProxiesSync: () =>
    fetch("/api/sub2api/proxies/sync", { method: "POST" }).then(j),

  // body: { id }（代理池条目）或 { url }（未保存的地址）
  proxyTest: (body) =>
    fetch("/api/proxies/test", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then(j),

  // { usage: { 代理池条目 id: 绑定的账号数 }, accounts: { 代理池条目 id: [{ email, account_type, display_name, check_status }] } }
  proxyUsage: () => fetch("/api/proxies/usage").then(j),

  proxySubscriptions: () => fetch("/api/proxy-subscriptions").then(j),

  proxySubscriptionCreate: (body) =>
    fetch("/api/proxy-subscriptions", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then(j),

  proxySubscriptionUpdate: (id, body) =>
    fetch(`/api/proxy-subscriptions/${encodeURIComponent(id)}`, {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then(j),

  proxySubscriptionRefresh: (id) =>
    fetch(`/api/proxy-subscriptions/${encodeURIComponent(id)}/refresh`, { method: "POST" }).then(j),

  proxySubscriptionDelete: (id) =>
    fetch(`/api/proxy-subscriptions/${encodeURIComponent(id)}`, { method: "DELETE" }).then(j),

  xuiTest: (node) =>
    fetch("/api/xui/test", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(node),
    }).then(j),

  xuiCleanup: () =>
    fetch("/api/xui/cleanup", { method: "POST" }).then(j),

  takeoverStart,

  takeoverManual: (body) =>
    fetch("/api/takeover/manual", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then(j),

  takeoverCapture: () =>
    fetch("/api/takeover/capture", { method: "POST" }).then(j),

  takeoverStop: () =>
    fetch("/api/takeover/stop", { method: "POST" }).then(j),

  takeoverRelogin: () =>
    fetch("/api/takeover/relogin", { method: "POST" }).then(j),

  takeoverStatus: () => fetch("/api/takeover").then(j),

  takeoverPasscode: (code) =>
    fetch("/api/takeover/passcode", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ code }),
    }).then(j),

  androidStatus: () => fetch("/api/android").then(j),

  androidInstall: () => fetch("/api/android/install", { method: "POST" }).then(j),

  androidStart: (account) =>
    fetch("/api/android/start", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(accountRef(account)),
    }).then(j),

  androidStop: () => fetch("/api/android/stop", { method: "POST" }).then(j),
};
