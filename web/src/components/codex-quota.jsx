import { useEffect, useRef, useState } from "react";
import { ExternalLink, Gauge, RefreshCw } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/api";
import { fmtDateTime } from "@/lib/time";
import { planLabel } from "@/lib/plan";
import { codexWindows } from "@/lib/usage";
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

export function CodexQuota({ account, onUpdate }) {
  const connected = account.codex_connected;
  const [open, setOpen] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [prompt, setPrompt] = useState(null);
  const [error, setError] = useState("");
  const request = useRef(null);
  useEffect(() => () => request.current?.abort(), []);

  function close() {
    if (busy && connected) return;
    request.current?.abort();
    setPrompt(null);
    setConfirm(false);
    setError("");
    setOpen(false);
  }

  async function run(disconnect = false) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    try {
      const fields = disconnect
        ? await api.disconnectCodex(account)
        : await api.codexUsage(account, !connected, setPrompt, controller.signal);
      onUpdate(fields);
      if (disconnect) {
        setOpen(false);
        setConfirm(false);
      }
      toast.success(disconnect ? "已清除本地 Codex 登录和额度" : "Codex 额度已更新");
    } catch (err) {
      if (controller.signal.aborted) return;
      const message = err.body?.detail || "查询失败，请稍后重试";
      if (open) setError(message);
      else toast.error(message);
    } finally {
      request.current = null;
      setPrompt(null);
      setBusy(false);
    }
  }

  return (
    <>
      {connected ? (
        <div className="flex items-center gap-1">
          <button type="button" aria-label={"查看 Codex 额度 · " + account.email}
            className="rounded-sm outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
            onClick={() => setOpen(true)}>
            <Windows account={account} compact />
          </button>
          <TipButton variant="ghost" size="icon-sm" tip="刷新 Codex 额度" disabled={busy}
            onClick={() => run()}>
            {busy ? <Spinner /> : <RefreshCw />}
          </TipButton>
        </div>
      ) : (
        <Button variant="ghost" size="sm" className="-ml-2 text-info" onClick={() => setOpen(true)}>
          <Gauge /> 连接 Codex
        </Button>
      )}
      <AlertDialog open={open} onOpenChange={(value) => { if (!value) close(); }}>
        <AlertDialogContent className="sm:max-w-md">
          <AlertDialogHeader>
            <AlertDialogTitle className="flex items-center gap-2">
              <Gauge className="size-4 text-primary" />
              {confirm ? "断开 Codex 连接" : connected ? "Codex 额度" : "连接 Codex"}
            </AlertDialogTitle>
            <AlertDialogDescription className="break-all">
              {[account.email, planLabel(account.plan)].filter(Boolean).join(" · ")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {confirm ? (
            <p className="text-sm">将清除服务器上该账号的 Codex 登录和额度记录。下次查询需要重新授权。浏览器资料会保留。</p>
          ) : connected ? (
            <Windows account={account} />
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
            <p className="text-sm leading-relaxed">
              需要通过 OpenAI 的设备代码登录 Codex。官方客户端会在此服务器上单独保存登录，面板只查询套餐和额度。请仅在信任的服务器上连接自己的账号。
            </p>
          )}
          {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
          <AlertDialogFooter>
            {connected && !confirm && <Button variant="ghost" className="sm:mr-auto" disabled={busy}
              onClick={() => { setError(""); setConfirm(true); }}>断开连接</Button>}
            <AlertDialogCancel disabled={busy && connected}>{busy || confirm ? "取消" : "关闭"}</AlertDialogCancel>
            {!prompt && (
              <Button variant={confirm ? "destructive" : "default"} disabled={busy} onClick={() => run(confirm)}>
                {busy && <Spinner />}
                {confirm ? "确认断开" : connected ? "刷新额度" : "开始授权"}
              </Button>
            )}
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
