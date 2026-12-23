import { useRef, useState, useEffect, useCallback } from "react";
import { Radio, Send } from "lucide-react";

const WS_URL = "ws://localhost:8765";

interface DriverRadioInputProps {
  onSend?: (text: string, time: string) => void;
  onSessionReset?: () => void;
}

function formatSessionTime(seconds: number): string {
  const total = Math.floor(seconds);
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function DriverRadioInput({ onSend, onSessionReset }: DriverRadioInputProps) {
  const [message, setMessage] = useState("");
  const [voice, setVoice] = useState<{
    available: boolean; input?: string; recording?: boolean; message?: string; wheelButton?: number;
  }>({ available: false });
  const inputRef = useRef<HTMLInputElement | null>(null);
  const prevSessionTime = useRef<number>(0);
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimer = useRef<ReturnType<typeof setTimeout>>();

  const sendTyping = useCallback((typing: boolean) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ radioTyping: typing }));
  }, []);

  useEffect(() => {
    let unmounted = false;

    function connect() {
      if (unmounted) return;
      const ws = new WebSocket(WS_URL);
      wsRef.current = ws;

      ws.onopen = () => sendTyping(document.hasFocus() && document.activeElement === inputRef.current);

      ws.onmessage = (event) => {
        try {
          const msg = JSON.parse(event.data);
          if (msg.voice) {
            setVoice((previous) => previous.available === msg.voice.available && previous.input === msg.voice.input
              && previous.recording === msg.voice.recording && previous.message === msg.voice.message
              && previous.wheelButton === msg.voice.wheelButton
              ? previous : msg.voice);
          }
          const st = msg.sessionTime ?? 0;
          if (st < prevSessionTime.current) {
            onSessionReset?.();
          }
          prevSessionTime.current = st;
        } catch {
          // ignore
        }
      };

      ws.onclose = () => {
        setVoice({ available: false });
        if (!unmounted) {
          reconnectTimer.current = setTimeout(connect, 2000);
        }
      };
      ws.onerror = () => ws.close();
    }

    const handleWindowBlur = () => sendTyping(false);
    const handleWindowFocus = () => sendTyping(document.activeElement === inputRef.current);
    window.addEventListener("blur", handleWindowBlur);
    window.addEventListener("focus", handleWindowFocus);
    connect();
    return () => {
      unmounted = true;
      window.removeEventListener("blur", handleWindowBlur);
      window.removeEventListener("focus", handleWindowFocus);
      clearTimeout(reconnectTimer.current);
      wsRef.current?.close();
    };
  }, [sendTyping, onSessionReset]);

  const send = useCallback(() => {
    const text = message.trim();
    if (!text) return;
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ driverMessage: text }));
      onSend?.(text, formatSessionTime(prevSessionTime.current));
      setMessage("");
    }
  }, [message, onSend]);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        send();
      }
    },
    [send],
  );

  return (
    <div className="bg-card border border-primary/20 rounded-md glow-primary overflow-hidden telemetry-grid">
      <div className="flex items-center gap-2 px-4 py-3 border-b border-border/50 bg-primary/5">
        <Radio className="h-4 w-4 text-primary animate-pulse" />
        <h2 className="font-display text-sm font-bold tracking-widest uppercase text-foreground">
          Driver Radio
        </h2>
        <span className="ml-auto text-[10px] text-muted-foreground" aria-live="polite">
          {voice.available
            ? voice.recording ? "Listening…" : voice.input === "wheel" ? `Hold wheel button ${voice.wheelButton}` : "Hold Space"
            : voice.message || "Voice unavailable"}
        </span>
      </div>
      <div className="flex items-center gap-2 p-3">
        <span className="font-display text-[10px] font-bold tracking-wider text-accent shrink-0">
          FERNANDO &gt;
        </span>
        <input
          ref={inputRef}
          type="text"
          value={message}
          onChange={(e) => setMessage(e.target.value)}
          onKeyDown={handleKeyDown}
          onFocus={() => sendTyping(true)}
          onBlur={() => sendTyping(false)}
          placeholder="Type a message to the race engineer..."
          className="flex-1 bg-secondary/50 border border-border/50 rounded px-3 py-2 text-[11px] text-card-foreground placeholder:text-muted-foreground/50 outline-none focus:border-primary/50 focus:ring-1 focus:ring-primary/30"
        />
        <button
          onClick={send}
          disabled={!message.trim()}
          className="shrink-0 p-2 rounded border border-border/50 bg-secondary/50 text-muted-foreground hover:text-primary hover:border-primary/50 disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
        >
          <Send className="h-3.5 w-3.5" />
        </button>
      </div>
      <p className="px-3 pb-2 text-[9px] text-muted-foreground">Voice replies are AI-generated.</p>
    </div>
  );
}
