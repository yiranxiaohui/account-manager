import { useEffect, useState } from "react";
import { fmtDuration } from "@/lib/time";
import { cn } from "@/lib/utils";

const steps = [
  ["request", "核对账号和接管请求"],
  ["display", "准备虚拟屏幕"],
  ["stream", "启动画面服务"],
  ["network", "准备浏览器网络"],
  ["browser", "启动 Google Chrome"],
  ["session", "载入账号登录状态"],
  ["page", "尝试打开账号首页"],
  ["window", "适配浏览器窗口"],
];

export function TakeoverProgress({ email, requestedAt, stage, outcome, finishedAt, pageUnavailable }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (finishedAt) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [finishedAt]);

  const ready = outcome === "ready";
  const current = Math.max(0, steps.findIndex(([id]) => id === stage));
  const completed = ready ? steps.length : current;
  const label = ready ? "启动完成" : steps[current][1];
  return (
    <div className="space-y-1.5">
      <div className="break-all">{email}</div>
      <div className="flex items-baseline justify-between gap-2 text-foreground">
        <span>{label}</span>
        <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
          {ready ? "已完成" : "步骤"} {ready ? completed : current + 1}/{steps.length}
        </span>
      </div>
      <div role="progressbar" aria-label="接管启动进度" aria-valuemin={0}
        aria-valuemax={steps.length} aria-valuenow={completed} aria-valuetext={`已完成 ${completed} 项，${label}`}
        className="h-1.5 overflow-hidden rounded-full bg-muted">
        <div className={cn("h-full rounded-full bg-info transition-[width] motion-reduce:transition-none",
          ready && "bg-success", outcome === "error" && "bg-destructive")}
          style={{ width: `${completed / steps.length * 100}%` }} />
      </div>
      <div className="text-xs text-muted-foreground">
        {new Date(requestedAt).toLocaleTimeString()} 发起 ·{" "}
        <span role="timer">{finishedAt ? "耗时" : "已等待"} {fmtDuration(requestedAt, finishedAt ?? now)}</span>
      </div>
      {pageUnavailable && <div className="text-warning">账号首页暂未打开，可在接管画面中刷新。</div>}
      <details className="text-xs">
        <summary className="cursor-pointer">查看启动步骤</summary>
        <ol className="mt-1 list-decimal space-y-0.5 pl-5">
          {steps.map(([id, name], index) => (
            <li key={id} aria-current={!ready && index === current ? "step" : undefined}
              className={cn(index >= completed && "text-muted-foreground", !ready && index === current && "font-medium text-foreground")}>
              {name}{index < completed ? " ✓" : ""}
            </li>
          ))}
        </ol>
      </details>
    </div>
  );
}
