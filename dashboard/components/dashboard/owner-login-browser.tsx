"use client";

import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

export default function OwnerLoginBrowser({ service }: { service: "youtube" | "discord" | "instagram" }) {
  const labels = { youtube: "YouTube", discord: "Discord", instagram: "Instagram" } as const;
  const label = labels[service];
  const endpoint = `/api/${service}-login`;
  const [running, setRunning] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(`Open the login browser and sign in to ${label} yourself.`);
  const [page, setPage] = useState("");
  const [text, setText] = useState("");
  const [cookies, setCookies] = useState("");
  const [image, setImage] = useState("");
  const [viewport, setViewport] = useState({ width: 960, height: 720 });
  const imageUrl = useRef("");
  const refreshing = useRef(false);
  const busyRef = useRef(false);
  const browserInput = useRef<HTMLDivElement>(null);
  const actionQueue = useRef<Promise<void>>(Promise.resolve());
  const typedText = useRef("");
  const typingTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const setBusyState = (value: boolean) => {
    busyRef.current = value;
    setBusy(value);
  };

  const refresh = async (): Promise<boolean> => {
    if (refreshing.current) return false;
    refreshing.current = true;
    try {
      const response = await fetch(endpoint, {
        cache: "no-store",
        signal: AbortSignal.timeout(12000),
      });
      if (!response.ok) {
        let detail = `The login browser is unavailable (HTTP ${response.status}).`;
        try {
          const error = await response.json();
          detail = error.detail || detail;
          if (error.reopen || response.status === 401 || response.status === 403) {
            setRunning(false);
            setImage("");
          }
        } catch {
          // Non-JSON error page; keep the generic message.
        }
        setMessage(detail);
        return false;
      }
      const saved = response.headers.get("X-Midvox-Login-Saved");
      if (saved === "1") {
        setMessage("Session captured automatically and backed up in MongoDB. You can press Close browser now.");
      } else if (saved === "local") {
        setMessage("Session captured, but the MongoDB backup failed. Keep the browser open and press Save session after checking the database.");
      }
      const pageHeader = response.headers.get("X-Midvox-Page");
      let shown = "";
      if (pageHeader) {
        try {
          const decoded = decodeURIComponent(pageHeader);
          shown = decoded.startsWith("data:")
            ? "Session saved"
            : decoded.replace(/^https?:\/\//, "").slice(0, 140);
        } catch {
          shown = "";
        }
      }
      setPage(prev => (prev === shown ? prev : shown));
      const url = URL.createObjectURL(await response.blob());
      if (imageUrl.current) URL.revokeObjectURL(imageUrl.current);
      imageUrl.current = url;
      setImage(url);
      return true;
    } finally {
      refreshing.current = false;
    }
  };

  const queueAction = (action: string, values: Record<string, unknown> = {}) => {
    const next = actionQueue.current.then(async () => {
      setBusyState(true);
      try {
        const response = await fetch(endpoint, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action, ...values }),
          signal: AbortSignal.timeout(185000),
        });
        const result = await response.json();
        setMessage(result.detail || result.message);
        if (!response.ok) {
          if (result.reopen) { setRunning(false); setImage(""); }
          return;
        }
        if (action === "status") {
          setRunning(Boolean(result.running));
          if (result.viewport?.width && result.viewport?.height) {
            setViewport({ width: result.viewport.width, height: result.viewport.height });
          }
          if (result.running) await refresh();
        } else if (action === "stop" || action === "save" || action === "paste" || action === "clear") {
          setRunning(false);
          setImage("");
          setPage("");
        } else {
          setRunning(true);
          await refresh();
        }
      } catch {
        setMessage("Could not reach the login browser. Try opening it again.");
      } finally {
        setBusyState(false);
      }
    });
    actionQueue.current = next;
    return next;
  };

  const flushTyping = () => {
    if (typingTimer.current) clearTimeout(typingTimer.current);
    typingTimer.current = null;
    const pending = typedText.current;
    typedText.current = "";
    if (pending) void queueAction("text", { text: pending });
  };

  const action = (name: string, values: Record<string, unknown> = {}) => {
    flushTyping();
    return queueAction(name, values);
  };

  useEffect(() => { void queueAction("status"); }, [service]);

  useEffect(() => {
    if (!running) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let delay = 250;
    const tick = async () => {
      if (cancelled) return;
      // Screenshot only when the channel is idle: actions and captures share
      // one browser lock, so overlapping requests would just add latency.
      if (!refreshing.current && !busyRef.current && !document.hidden) {
        let ok = false;
        try {
          ok = await refresh();
        } catch {
          // The next tick retries; a single slow frame is not an error.
        }
        delay = ok ? 250 : Math.min(5000, delay * 2);
      }
      if (!cancelled) timer = setTimeout(tick, delay);
    };
    void tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [running]);

  useEffect(() => () => {
    if (imageUrl.current) URL.revokeObjectURL(imageUrl.current);
    if (typingTimer.current) clearTimeout(typingTimer.current);
    typedText.current = "";
  }, []);

  return <section className="mx-auto max-w-6xl space-y-4">
    <div>
      <h1 className="text-2xl font-semibold tracking-tight text-[var(--panel-ink)]">{label} login</h1>
      <p className="mt-1.5 max-w-3xl text-sm leading-6 text-[var(--panel-muted)]">Click a field inside the browser, then type or paste directly. Enter, Tab, Backspace, arrow keys and Ctrl+A work inside it. Press Escape to leave keyboard control. Complete any verification yourself, then save the session. The first <strong>Open browser</strong> can take 2–3 minutes on Render&apos;s free instance; leave the page open.</p>
    </div>
    <div className="flex flex-wrap gap-2">
      <Button disabled={busy} onClick={() => { setMessage("Starting Chrome… on Render's free CPU this can take 2–3 minutes. Keep this page open."); void action("start"); }}>Open browser</Button>
      <Button variant="outline" disabled={busy || !running} onClick={() => action(service)}>Return to {label}</Button>
      <Button disabled={busy || !running} onClick={() => action("save")}>Save session and close</Button>
      <Button variant="outline" disabled={busy || !running} onClick={() => action("stop")}>Close browser</Button>
      <Button variant="outline" disabled={busy} onClick={() => action("clear")}>Clear saved session</Button>
    </div>
    <p role="status" className="text-sm text-[var(--panel-muted)]">{busy ? "Working…" : message}</p>
    {running && page && <p className="truncate text-xs text-[var(--panel-muted)]" title={page}>{page}</p>}
    <form className="space-y-2 rounded-xl border border-[var(--panel-line)] p-4" onSubmit={event => {
      event.preventDefault();
      void action("paste", { cookies });
    }}>
      <div>
        <h2 className="text-sm font-semibold text-[var(--panel-ink)]">{service === "discord" ? "Browser crashed? Paste your Discord token" : "Browser will not start? Paste cookies"}</h2>
        <p className="mt-1 text-xs leading-5 text-[var(--panel-muted)]">{service === "discord"
          ? "In your own browser, open Discord, then DevTools → Application → Local Storage → https://discord.com and copy the value of the token key (without the surrounding quotes). This is the lightest, most reliable path on Render's free instance."
          : service === "instagram"
            ? "Sign in at instagram.com, then copy the Cookie header from any instagram.com request (DevTools → Network → a request → Request Headers → Cookie). It must contain sessionid. The dashboard checks the session with Instagram before saving, so a broken copy is rejected immediately."
            : "Sign in at youtube.com, then copy the Cookie header from a youtube.com request (DevTools → Network → a youtube.com request → Request Headers → Cookie). Copying from google.com will not work: the dashboard verifies the cookies against YouTube and rejects a session that is not signed in."}</p>
      </div>
      <textarea value={cookies} onChange={event => setCookies(event.target.value)} rows={3} spellCheck={false} autoComplete="off" placeholder={service === "youtube" ? "SID=...; HSID=...; SSID=...; APISID=...; SAPISID=..." : service === "discord" ? "MTAw...  (the token value only)" : "sessionid=..."} className="w-full rounded-lg border border-[var(--panel-line)] bg-[var(--panel-paper)] p-2 font-mono text-xs text-[var(--panel-ink)] outline-none focus-visible:ring-2 focus-visible:ring-[#B9CF7A]" />
      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" disabled={busy || !cookies.trim()}>{service === "discord" ? "Save token" : "Save pasted cookies"}</Button>
        <span className="text-xs text-[var(--panel-muted)]">{service === "discord" ? "Encrypted and backed up in MongoDB; bump uses it instead of USER_TOKEN." : "Encrypted and backed up in MongoDB; yt-dlp reads them on the next download."}</span>
      </div>
    </form>
    {running && <>
      <form className="flex flex-wrap gap-2" onSubmit={event => {
        event.preventDefault(); action("text", { text }); setText("");
      }}>
        <Input type="password" autoComplete="off" value={text} onChange={event => setText(event.target.value)} placeholder="Alternative: text for the selected browser field" className="max-w-md" />
        <Button type="submit" disabled={busy || !text}>Type into browser</Button>
        {["Enter", "Tab", "Backspace"].map(key => <Button type="button" variant="outline" disabled={busy} key={key} onClick={() => action("key", { key })}>{key}</Button>)}
        <Button type="button" variant="outline" disabled={busy} onClick={() => action("scroll", { delta: 500 })}>Scroll down</Button>
        <Button type="button" variant="outline" disabled={busy} onClick={() => action("scroll", { delta: -500 })}>Scroll up</Button>
      </form>
      {image && <div ref={browserInput} tabIndex={0} role="application" aria-label={`Remote ${label} login browser. Click a field and type. Press Escape to leave keyboard control.`} className="rounded-xl outline-none focus-visible:ring-2 focus-visible:ring-[#B9CF7A]" onPaste={event => {
        event.preventDefault();
        void action("text", { text: event.clipboardData.getData("text") });
      }} onKeyDown={event => {
        if (event.nativeEvent.isComposing) return;
        if (event.key === "Escape") {
          event.preventDefault();
          void action("key", { key: "Escape" });
          event.currentTarget.blur();
        } else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "a") {
          event.preventDefault();
          void action("key", { key: "a", modifiers: 2 });
        } else if (!event.ctrlKey && !event.metaKey && !event.altKey && event.key.length === 1) {
          event.preventDefault();
          typedText.current += event.key;
          if (typingTimer.current) clearTimeout(typingTimer.current);
          typingTimer.current = setTimeout(flushTyping, 120);
        } else if (["Enter", "Tab", "Backspace", "Delete", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) {
          event.preventDefault();
          void action("key", { key: event.key, modifiers: event.shiftKey ? 8 : 0 });
        }
      }}><img src={image} alt={`Live ${label} browser — click a field and type`} className="w-full rounded-xl border cursor-pointer" draggable={false} onClick={event => {
        browserInput.current?.focus({ preventScroll: true });
        const box = event.currentTarget.getBoundingClientRect();
        action("click", { x: (event.clientX - box.left) * viewport.width / box.width, y: (event.clientY - box.top) * viewport.height / box.height });
      }} /></div>}
    </>}
    <p className="text-xs text-[var(--panel-muted)]">{service === "discord" ? "Saving selects this Discord account for bumping instead of USER_TOKEN. " : service === "instagram" ? "Saving enables authenticated Reel downloads and is loaded by Cobalt, yt-dlp and Instagram's API. " : ""}Only one login browser runs at a time; opening this one closes the other. Saved sessions stay private and are backed up encrypted in MongoDB. Keep the same database, NEXTAUTH_SECRET, and primary OWNER_IDS entry when moving hosts. The provider may expire or revoke a session, requiring another login.</p>
  </section>;
}
