import { useEffect, useState } from "react";
import { toast } from "sonner";
import { LogIn } from "lucide-react";
import { api } from "../api.js";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Spinner } from "@/components/ui/spinner";
import { OptionSelect } from "@/components/option-select";
import { ProxySelect } from "@/components/proxy-select";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";

export const browserSites = { claude: "Claude", chatgpt: "ChatGPT", google: "Google" };

export function ManualLoginDialog({ open, onOpenChange, onStarted }) {
  const [provider, setProvider] = useState("claude");
  const [proxies, setProxies] = useState([]);
  const [proxyId, setProxyId] = useState("");
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    setProxyId("");
    api
      .getConfig()
      .then((cfg) => {
        setProxies(cfg.saved_proxies || []);
      })
      .catch((e) => {
        if (e?.status !== 401) toast.error("代理列表加载失败");
      });
  }, [open]);

  async function doStart() {
    if (busy || !email.trim()) return;
    setBusy(true);
    try {
      const info = await api.takeoverManual({
        provider,
        email: email.trim(),
        proxy_id: proxyId || undefined,
      });
      toast.success(`已保存账号 ${info.email}，浏览器已就绪`);
      setEmail("");
      onOpenChange(false);
      onStarted?.(info);
    } catch (e) {
      if (e?.status === 401) return;
      toast.error(
        e.status === 409
          ? "已有接管会话，请先结束"
          : e.status === 403
            ? "接管功能已禁用"
            : e.body?.detail || `启动失败（${e.status || "?"}）`,
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <AlertDialog open={open} onOpenChange={(o) => !busy && onOpenChange(o)}>
      <AlertDialogContent className="sm:max-w-lg">
        <AlertDialogHeader>
          <AlertDialogTitle className="flex items-center gap-2">
            <LogIn className="size-4 text-primary" /> 手动登录
          </AlertDialogTitle>
          <AlertDialogDescription className="sr-only">账号的 Chrome 资料</AlertDialogDescription>
        </AlertDialogHeader>
        <div className="space-y-4 text-sm">
          <div className="space-y-1.5">
            <Label htmlFor="manual-provider">登录网站</Label>
            <OptionSelect
              id="manual-provider"
              value={provider}
              onValueChange={setProvider}
              disabled={busy}
              options={Object.entries(browserSites).map(([value, label]) => ({ value, label }))}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="manual-email">账号邮箱</Label>
            <Input
              id="manual-email"
              type="email"
              required
              placeholder="user@example.com"
              value={email}
              disabled={busy}
              spellCheck={false}
              onChange={(e) => setEmail(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && !busy && doStart()}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="manual-proxy">账号代理（所有网站共用）</Label>
            <ProxySelect
              id="manual-proxy"
              value={proxyId}
              proxies={proxies}
              disabled={busy}
              noneLabel="沿用账号代理"
              noneHint="新账号直连"
              onChange={setProxyId}
            />
          </div>
        </div>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={busy}>取消</AlertDialogCancel>
          <Button onClick={doStart} disabled={busy || !email.trim()}>
            {busy ? <Spinner /> : <LogIn />} {busy ? "正在启动浏览器…" : "开始"}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
