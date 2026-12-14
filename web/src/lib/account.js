export const browserSites = { claude: "Claude", chatgpt: "ChatGPT", google: "Google" };
export const accountTypes = Object.entries(browserSites).map(([value, label]) => ({ value, label }));

export const accountKey = ({ email, account_type }) => `${account_type}:${email}`;
export const accountRef = ({ email, account_type }) => ({ email, account_type });
export const accountLabel = ({ email, account_type }) => `${browserSites[account_type]} · ${email}`;
export const isClaude = (account) => account.account_type === "claude";

export function accountUrl({ email, account_type }, action = "", params = {}) {
  const query = new URLSearchParams({ account_type, ...params });
  return `/api/accounts/${encodeURIComponent(email)}${action}?${query}`;
}
