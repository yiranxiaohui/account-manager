import { useEffect, useState } from "react";
import { RefreshCw, Rss, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { api } from "../api.js";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { Spinner } from "@/components/ui/spinner";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";

function formatTime(value) {
  if (!value) return "从未刷新";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function nodeSummary(item) {
  const active = item.nodes.filter((node) => node.active).length;
  const total = item.nodes.length;
  return total ? `${active}/${total} 个节点可用` : "尚未解析节点";
}

export function ProxySubscriptionDialog({ open, onOpenChange, onChanged }) {
  const [items, setItems] = useState([]);
  const [form, setForm] = useState({ name: "", url: "", refresh_interval_min: 360 });
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [busy, setBusy] = useState("");

  async function load() {
    setLoading(true);
    try {
      const result = await api.proxySubscriptions();
      setItems(result.subscriptions || []);
    } catch (error) {
      if (error?.status !== 401) toast.error(error.body?.detail || "订阅加载失败");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    if (open) load();
  }, [open]);

  function setField(key) {
    return (event) => setForm((prev) => ({ ...prev, [key]: event.target.value }));
  }

  async function add(event) {
    event.preventDefault();
    if (!form.name.trim() || !form.url.trim()) {
      toast.error("请填写订阅名称和地址");
      return;
    }
    setSaving(true);
    try {
      const result = await api.proxySubscriptionCreate({
        name: form.name.trim(),
        url: form.url.trim(),
        refresh_interval_min: Number(form.refresh_interval_min),
      });
      setForm({ name: "", url: "", refresh_interval_min: 360 });
      await load();
      onChanged?.();
      if (result.last_error) toast.warning(`订阅已保存，但首次刷新失败：${result.last_error}`);
      else toast.success("订阅已添加，节点已加入代理池");
    } catch (error) {
      if (error?.status !== 401) toast.error(error.body?.detail || "订阅添加失败");
    } finally {
      setSaving(false);
    }
  }

  async function refresh(item) {
    setBusy(`refresh:${item.id}`);
    try {
      const result = await api.proxySubscriptionRefresh(item.id);
      await load();
      onChanged?.();
      if (result.last_error) toast.warning(`「${item.name}」刷新失败：${result.last_error}`);
      else toast.success(`「${item.name}」已刷新`);
    } catch (error) {
      if (error?.status !== 401) toast.error(error.body?.detail || "订阅刷新失败");
    } finally {
      setBusy("");
    }
  }

  async function toggle(item) {
    setBusy(`toggle:${item.id}`);
    try {
      await api.proxySubscriptionUpdate(item.id, { enabled: !item.enabled });
      await load();
      onChanged?.();
    } catch (error) {
      if (error?.status !== 401) toast.error(error.body?.detail || "订阅设置失败");
    } finally {
      setBusy("");
    }
  }

  async function remove(item) {
    if (!window.confirm(`删除订阅「${item.name}」？未被账号使用的节点会从代理池移除。`)) return;
    setBusy(`delete:${item.id}`);
    try {
      await api.proxySubscriptionDelete(item.id);
      await load();
      onChanged?.();
      toast.success("订阅已删除");
    } catch (error) {
      if (error?.status !== 401) toast.error(error.body?.detail || "订阅删除失败");
    } finally {
      setBusy("");
    }
  }

  return (
    <AlertDialog open={open} onOpenChange={(value) => !saving && onOpenChange(value)}>
      <AlertDialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <AlertDialogHeader>
          <AlertDialogTitle className="flex items-center gap-2"><Rss className="size-4 text-primary" />机场订阅</AlertDialogTitle>
          <AlertDialogDescription>
            订阅节点由 Xray 转成本地 SOCKS5，再加入代理池。刷新后仍保留相同节点的账号绑定和本地端口。
          </AlertDialogDescription>
        </AlertDialogHeader>

        <form onSubmit={add} className="grid gap-3 rounded-lg border bg-muted/20 p-3">
          <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_7rem]">
            <div className="space-y-1.5">
              <Label htmlFor="subscription-name">名称</Label>
              <Input id="subscription-name" placeholder="例如：日本机场" value={form.name} onChange={setField("name")} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="subscription-interval">刷新间隔（分钟）</Label>
              <Input id="subscription-interval" type="number" min="5" max="10080" value={form.refresh_interval_min} onChange={setField("refresh_interval_min")} />
            </div>
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="subscription-url">订阅地址</Label>
            <Input id="subscription-url" type="url" placeholder="https://example.com/subscribe/..." value={form.url} onChange={setField("url")} autoComplete="off" />
          </div>
          <Button type="submit" disabled={saving}>{saving && <Spinner />}添加并解析</Button>
        </form>

        <div className="space-y-2">
          <div className="text-sm font-medium">已保存的订阅</div>
          {loading ? <div className="flex items-center gap-2 py-4 text-sm text-muted-foreground"><Spinner />正在加载…</div> : null}
          {!loading && !items.length ? <p className="py-4 text-sm text-muted-foreground">还没有订阅</p> : null}
          {items.map((item) => (
            <div key={item.id} className="space-y-2 rounded-lg border p-3">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium">{item.name}</span>
                    <Badge variant={item.enabled ? "secondary" : "outline"}>{item.enabled ? "运行中" : "已停用"}</Badge>
                    <span className="text-xs text-muted-foreground">{nodeSummary(item)}</span>
                  </div>
                  <p className="mt-1 truncate font-mono text-xs text-muted-foreground" title={item.url}>{item.url}</p>
                </div>
                <div className="flex shrink-0 gap-1">
                  <Button variant="outline" size="sm" disabled={!!busy} onClick={() => toggle(item)}>{item.enabled ? "停用" : "启用"}</Button>
                  <Button variant="outline" size="sm" disabled={!!busy} onClick={() => refresh(item)}>{busy === `refresh:${item.id}` ? <Spinner /> : <RefreshCw />}刷新</Button>
                  <Button variant="ghost" size="icon-sm" className="text-destructive hover:text-destructive" disabled={!!busy} onClick={() => remove(item)} aria-label={`删除 ${item.name}`}><Trash2 /></Button>
                </div>
              </div>
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
                <span>上次刷新：{formatTime(item.last_refresh_at)}</span>
                <span>每 {item.refresh_interval_min} 分钟</span>
              </div>
              {item.last_error ? <p className="text-xs text-destructive">{item.last_error}</p> : null}
            </div>
          ))}
        </div>

        <AlertDialogFooter><AlertDialogCancel>关闭</AlertDialogCancel></AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
