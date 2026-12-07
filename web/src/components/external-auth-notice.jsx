import { useEffect, useState } from "react";
import { KeyRound, Smartphone, ShieldCheck } from "lucide-react";
import { fmtDuration } from "@/lib/time";
import { externalAuthCopy } from "@/lib/external-auth";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

/**
 * 接管期间停在 Duo / 学校 SSO 验证页时显示这一条。
 *
 * 这里刻意只提供「代填你自己手机上的验证码」：系统不生成验证码、不自动批准、
 * 也不缓存任何第二个因素。推送确认仍然要在账号主人自己的设备上点。
 */
export function ExternalAuthNotice({ state, since, busy, onPasscode, onOpen }) {
  const [code, setCode] = useState("");
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  if (!state) return null;
  const copy = externalAuthCopy(state);
  const Icon = copy.isPush ? Smartphone : KeyRound;
  return (
    <div className="mt-1 space-y-2 rounded-lg bg-warning/10 px-3 py-2.5 ring-1 ring-warning/30">
      <div className="flex items-start gap-2">
        <Icon className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden />
        <div className="min-w-0 flex-1 space-y-1">
          <div className="text-sm font-medium text-foreground">{copy.title}</div>
          <div className="text-xs text-pretty text-muted-foreground">
            {copy.body}
            {since ? ` 已等待 ${fmtDuration(since, now)}。` : ""}
          </div>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" onClick={onOpen}>
          <ShieldCheck />
          打开接管画面
        </Button>
        {copy.showInput && (
          <>
            <Input
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\s/g, ""))}
              onKeyDown={(e) => {
                if (e.key === "Enter" && code && !busy) onPasscode(code);
              }}
              placeholder="手机上的 6 位验证码"
              inputMode="numeric"
              autoComplete="one-time-code"
              className="h-8 w-44 font-mono"
              aria-label="验证码"
            />
            <Button size="sm" disabled={!code || busy} onClick={() => onPasscode(code)}>
              {busy ? "提交中…" : "填入验证码"}
            </Button>
          </>
        )}
      </div>
      <div className="text-xs text-muted-foreground">{copy.note}</div>
      {state.passcode_result && (
        <div className="text-xs text-info">{state.passcode_result}</div>
      )}
    </div>
  );
}
