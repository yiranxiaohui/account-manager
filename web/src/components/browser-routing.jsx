import { useState } from "react";
import { ArrowDown, ArrowUp, Ban, Globe, Plus, Route, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/api";
import { OptionSelect } from "@/components/option-select";
import { ProxySelect } from "@/components/proxy-select";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import {
  Sheet, SheetContent, SheetDescription, SheetFooter, SheetHeader, SheetTitle,
} from "@/components/ui/sheet";

const matches = [
  { value: "domain", label: "域名及子域名" },
  { value: "full", label: "精确域名" },
  { value: "ip", label: "IP 或网段" },
];

export function RoutingSheet({ initial, proxies, onClose, onSaved }) {
  const [rules, setRules] = useState(initial);
  const [saving, setSaving] = useState(false);
  const targets = [
    { value: "account", label: "跟随账号", icon: <Globe /> },
    { value: "block", label: "拦截", icon: <Ban /> },
    ...proxies.map((p) => ({
      value: "proxy/" + p.id, label: p.name + (p.active === false ? "（已停用）" : ""),
      disabled: p.active === false,
    })),
  ];

  function change(i, update) {
    setRules(rules.map((r, j) => (j === i ? { ...r, ...update } : r)));
  }

  function move(i, step) {
    const sorted = rules.slice();
    sorted.splice(i + step, 0, ...sorted.splice(i, 1));
    setRules(sorted);
  }

  async function save() {
    setSaving(true);
    try {
      const cfg = await api.putConfig({ takeover_routes: rules });
      onSaved(cfg.takeover_routes);
      toast.success("接管路由已保存，新连接将按顺序匹配规则");
      onClose();
    } catch (e) {
      if (e.status !== 401) toast.error(e.body?.detail || "保存接管路由失败");
      setSaving(false);
    }
  }

  return (
    <Sheet open onOpenChange={(open) => !open && !saving && onClose()}>
      <SheetContent className="gap-0 data-[side=right]:w-full data-[side=right]:sm:max-w-xl">
        <SheetHeader className="border-b pr-12">
          <SheetTitle className="flex items-center gap-2"><Route className="size-4" />接管路由</SheetTitle>
          <SheetDescription>
            所有接管浏览器共用，按从上到下第一条匹配的规则转发。保存后对新连接生效。
          </SheetDescription>
        </SheetHeader>
        <div className="min-h-0 flex-1 space-y-3 overflow-auto p-4">
          <p className="text-xs text-muted-foreground">
            内置拦截规则优先。域名由上游解析，IP 规则仅匹配直接访问的 IP 地址。
            localhost 和本机地址默认拦截，授权跳转到这里时会立即显示错误页，回调链接在地址栏中。
          </p>
          {rules.map((rule, i) => (
            <fieldset key={i} disabled={saving} className="min-w-0 space-y-2 rounded-xl border p-3">
              <div className="flex items-center gap-1">
                <span className="mr-auto text-xs font-medium">规则 {i + 1}</span>
                <Button variant="ghost" size="icon-sm" aria-label={`上移规则 ${i + 1}`}
                  disabled={!i} onClick={() => move(i, -1)}><ArrowUp /></Button>
                <Button variant="ghost" size="icon-sm" aria-label={`下移规则 ${i + 1}`}
                  disabled={i === rules.length - 1} onClick={() => move(i, 1)}><ArrowDown /></Button>
                <Button variant="ghost" size="icon-sm" aria-label={`删除规则 ${i + 1}`}
                  onClick={() => setRules(rules.filter((_, j) => j !== i))}><Trash2 /></Button>
              </div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-[9rem_minmax(0,1fr)]">
                <OptionSelect aria-label="匹配方式" options={matches} value={rule.type}
                  onValueChange={(type) => change(i, { type })} />
                <Input aria-label="匹配目标" value={rule.value} spellCheck={false}
                  placeholder={rule.type === "ip" ? "192.0.2.0/24" : "example.com"}
                  onChange={(e) => change(i, { value: e.target.value })} />
              </div>
              <OptionSelect aria-label="规则出口" options={targets} placeholder="重新选择代理"
                value={rule.action === "proxy" ? "proxy/" + rule.proxy_id : rule.action}
                onValueChange={(v) => change(i, v.startsWith("proxy/")
                  ? { action: "proxy", proxy_id: v.slice(6) }
                  : { action: v, proxy_id: undefined })} />
            </fieldset>
          ))}
          <Button variant="outline" className="w-full" disabled={saving || rules.length >= 256}
            onClick={() => setRules([...rules, { type: "domain", value: "", action: "account" }])}>
            <Plus /> 添加规则
          </Button>
          <div className="rounded-xl bg-muted/50 p-3 text-xs text-muted-foreground">
            <div className="mb-1 flex items-center gap-2 font-medium text-foreground"><Globe className="size-4" /> 其余流量跟随账号</div>
            已绑定代理不可用时阻断连接。选择“不使用代理”的账号会直连。
          </div>
        </div>
        <SheetFooter className="flex-row justify-end border-t">
          <Button variant="outline" onClick={onClose} disabled={saving}>取消</Button>
          <Button onClick={save} disabled={saving || rules.some((r) => !r.value.trim())}>
            {saving && <Spinner />} 保存路由
          </Button>
        </SheetFooter>
      </SheetContent>
    </Sheet>
  );
}

export function BrowserExit({ takeover, proxies, onChange }) {
  const { routing } = takeover;
  const [selected, setSelected] = useState(routing.proxy_id);
  const [busy, setBusy] = useState(false);
  if (!routing.running) return <p className="text-warning">Xray 已停止，请结束并重新接管。</p>;
  if (!takeover.email) return <p>账号确认后可切换默认出口。</p>;

  async function apply() {
    setBusy(true);
    try {
      await api.accountUpdate(takeover, { proxy_id: selected });
      toast.success("已更新账号绑定，新的连接会使用新出口");
    } catch (e) {
      setSelected(routing.proxy_id);
      if (e.status !== 401) toast.error(e.body?.detail || "切换代理失败");
    } finally {
      setBusy(false);
      onChange();
    }
  }

  return (
    <div className="space-y-1.5 pt-2">
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-1 text-xs font-medium" htmlFor="browser-exit">
          <Route className="size-3.5" /> Xray 默认出口
        </label>
        <div className="min-w-0 max-w-xs flex-1 basis-40">
          <ProxySelect id="browser-exit" aria-label="Xray 默认出口" value={selected}
            proxies={proxies} onChange={setSelected} disabled={busy} />
        </div>
        <Button size="sm" disabled={busy || selected === routing.proxy_id} onClick={apply}>
          {busy ? <><Spinner />切换中…</> : selected ? "测试并切换" : "切换为直连"}
        </Button>
      </div>
      <p className="text-xs">
        {routing.blocked && <span className="text-warning">当前代理已停用，默认出口已阻断。 </span>}
        切换会同步修改账号绑定，已有连接需重连。
      </p>
    </div>
  );
}
