import { useEffect, useRef, useState } from "react";
import { ExternalLink, Gauge, RefreshCw, Settings2 } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/api";
import { fmtDateTime } from "@/lib/time";
import { planLabel } from "@/lib/plan";
import { codexWindows, parseUsage } from "@/lib/usage";
import { TONE_TEXT } from "@/lib/tones";
import { cn } from "@/lib/utils";
import { TipButton } from "@/components/tip-button";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import {
  AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";

function Windows({ account, compact = false }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30000);
    return () => clearInterval(timer);
  }, []);
  const rows = codexWindows(account.usage, now);
  const updated = "查询于 " + fmtDateTime(account.usage_checked_at);
  if (compact) {
    const hint = ["Codex", ...rows.map((w) => [w.label, w.text, w.reset, fmtDateTime(w.resetsAt)]
      .filter(Boolean).join(" · ")), updated].join("\n");
    return (
      <span className="grid grid-cols-[auto_auto] gap-x-2 gap-y-1 text-left text-xs leading-tight" title={hint}>
        {rows.map((w) => (
          <span key={w.kind} className="contents">
            <span className="text-muted-foreground">{w.label}</span>
            <span className={cn("font-medium tabular-nums", TONE_TEXT[w.tone])}>{w.text}</span>
          </span>
        ))}
      </span>
    );
  }
  return (
    <div className="grid gap-4 text-sm">
      {rows.map((w) => (
        <div key={w.kind} className="grid gap-1.5">
          <div className="flex items-center justify-between font-medium">
            {w.label}
            <span className={cn("tabular-nums", TONE_TEXT[w.tone])}>{w.text}</span>
          </div>
          {w.remaining != null && (
            <div className="h-1.5 overflow-hidden rounded-full bg-muted">
              <div className={cn("h-full rounded-full bg-current", TONE_TEXT[w.tone])}
                style={{ width: w.remaining + "%" }} />
            </div>
          )}
          {w.reset && <div className="text-xs text-muted-foreground">
            {[w.reset, fmtDateTime(w.resetsAt)].filter(Boolean).join(" · ")}
          </div>}
        </div>
      ))}
      <p className="text-xs text-muted-foreground">{updated}</p>
    </div>
  );
}

export function CodexQuota({ account, onDashboard, onUpdate }) {
  const connected = account.codex_connected;
  const cached = Boolean(account.usage_checked_at);
  const refreshMethod = connected && parseUsage(account.usage)?.via !== "browser" ? "cli" : "browser";
  const [open, setOpen] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [action, setAction] = useState("");
  const busy = Boolean(action);
  const [prompt, setPrompt] = useState(null);
  const [error, setError] = useState("");
  const request = useRef(null);
  useEffect(() => () => request.current?.abort(), []);

  function close() {
    if (busy && action !== "login") return;
    request.current?.abort();
    setPrompt(null);
    setConfirm(false);
    setError("");
    setOpen(false);
  }

  async function run(next) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setAction(next);
    setError("");
    try {
      let fields;
      if (next === "browser") fields = await api.codexBrowserUsage(account, controller.signal);
      else if (next === "disconnect") fields = await api.disconnectCodex(account);
      else fields = await api.codexUsage(account, next === "login", setPrompt, controller.signal);
      onUpdate(fields);
      if (next === "disconnect") {
        setOpen(false);
        setConfirm(false);
      }
      toast.success(next === "disconnect" ? "已清除本地 Codex 登录和额度" : "Codex 额度已更新");
    } catch (err) {
      if (controller.signal.aborted) return;
      const message = err.body?.detail || "查询失败，请稍后重试";
      setError(message);
      setOpen(true);
    } finally {
      request.current = null;
      setPrompt(null);
      setAction("");
    }
  }

  return (
    <>
      {cached ? (
        <div className="flex items-center gap-1">
          <button type="button" aria-label={"查看 Codex 额度 · " + account.email}
            className="rounded-sm outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
            onClick={() => setOpen(true)}>
            <Windows account={account} compact />
          </button>
          <TipButton variant="ghost" size="icon-sm" tip={refreshMethod === "browser" ? "用浏览器刷新 Codex 额度" : "用 CLI 刷新 Codex 额度"}
            disabled={busy} onClick={() => run(refreshMethod)}>
            {busy ? <Spinner /> : <RefreshCw />}
          </TipButton>
        </div>
      ) : (
        <div className="flex items-center gap-1">
          <Button variant="ghost" size="sm" className="-ml-2 text-info" disabled={busy}
            onClick={() => run("browser")}>
            {busy ? <Spinner /> : <Gauge />} 查询额度
          </Button>
          <TipButton variant="ghost" size="icon-sm" tip="Codex 查询选项" disabled={busy}
            onClick={() => setOpen(true)}><Settings2 /></TipButton>
        </div>
      )}
      <AlertDialog open={open} onOpenChange={(value) => { if (!value) close(); }}>
        <AlertDialogContent className="sm:max-w-md">
          <AlertDialogHeader>
            <AlertDialogTitle className="flex items-center gap-2">
              <Gauge className="size-4 text-primary" />
              {confirm ? "断开 Codex CLI 连接" : "Codex 额度"}
            </AlertDialogTitle>
            <AlertDialogDescription className="break-all">
              {[account.email, planLabel(account.plan)].filter(Boolean).join(" · ")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {confirm ? (
            <p className="text-sm">将清除服务器上该账号的 Codex CLI 登录和额度记录。之后可以使用浏览器重新查询。</p>
          ) : prompt ? (
            <div className="grid gap-3 text-sm">
              <p>用上方邮箱登录 OpenAI，在官方页面输入下方设备代码。只确认自己发起的授权，请勿分享代码。</p>
              <code className="select-all rounded-lg bg-muted p-3 text-center text-lg font-semibold tracking-wider">
                {prompt.user_code}
              </code>
              <Button asChild>
                <a href={prompt.verification_url} target="_blank" rel="noopener noreferrer">
                  打开 OpenAI 授权页 <ExternalLink />
                </a>
              </Button>
              <p className="flex items-center gap-2 text-xs text-muted-foreground" role="status">
                <Spinner /> 等待授权，完成后自动查询额度
              </p>
            </div>
          ) : (
            <>
              {cached ? <Windows account={account} /> : (
                <p className="text-sm">使用该账号在面板保存的 ChatGPT 浏览器登录查询额度。登录过期时，请先在接管画面登录。</p>
              )}
              <Button variant="outline" disabled={busy} onClick={() => { close(); onDashboard(); }}>
                <ExternalLink /> 在接管浏览器查看官方用量页
              </Button>
              <details className="text-xs text-muted-foreground">
                <summary className="cursor-pointer">Codex CLI 查询选项</summary>
                <p className="my-2">设备授权会在服务器上单独保存该账号的 Codex CLI 登录。</p>
                <div className="flex gap-2">
                  <Button variant="outline" size="sm" disabled={busy}
                    onClick={() => run(connected ? "cli" : "login")}>
                    {connected ? "用 CLI 刷新" : "连接 Codex CLI"}
                  </Button>
                  {connected && <Button variant="ghost" size="sm" disabled={busy}
                    onClick={() => { setError(""); setConfirm(true); }}>断开连接</Button>}
                </div>
              </details>
            </>
          )}
          {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy && action !== "login"}>{busy || confirm ? "取消" : "关闭"}</AlertDialogCancel>
            {!prompt && (
              <Button variant={confirm ? "destructive" : "default"} disabled={busy} onClick={() => run(confirm ? "disconnect" : "browser")}>
                {busy && <Spinner />}
                {confirm ? "确认断开" : "用浏览器查询"}
              </Button>
            )}
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
