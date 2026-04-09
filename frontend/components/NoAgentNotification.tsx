// @ts-ignore - Supress missing type check locally that isn't missing on Vercel
import type { AgentState } from "@livekit/components-react";
import { useEffect, useRef, useState } from "react";

interface NoAgentNotificationProps extends React.PropsWithChildren<object> {
  state: AgentState;
}

/**
 * Shows a branded, informative notification when the agent takes too long to connect.
 * Fires after 15 seconds (increased from 10s to account for OpenClaw latency).
 */
export function NoAgentNotification(props: NoAgentNotificationProps) {
  // Increased timeout to 15s to account for AI model warm-up latency
  const timeToWaitMs = 15_000;
  const timeoutRef = useRef<number | null>(null);
  const [showNotification, setShowNotification] = useState(false);
  const agentHasConnected = useRef(false);

  if (
    ["listening", "thinking", "speaking"].includes(props.state) &&
    agentHasConnected.current == false
  ) {
    agentHasConnected.current = true;
  }

  useEffect(() => {
    if (props.state === "connecting") {
      timeoutRef.current = window.setTimeout(() => {
        if (props.state === "connecting" && agentHasConnected.current === false) {
          setShowNotification(true);
        }
      }, timeToWaitMs);
    } else {
      if (timeoutRef.current) {
        window.clearTimeout(timeoutRef.current);
      }
      setShowNotification(false);
    }

    return () => {
      if (timeoutRef.current) {
        window.clearTimeout(timeoutRef.current);
      }
    };
  }, [props.state]);

  if (!showNotification) return null;

  return (
    <div
      className="fixed top-5 left-1/2 -translate-x-1/2 z-50 max-w-[92vw] w-full sm:w-auto"
      style={{ maxWidth: 480 }}
    >
      <div className="flex items-start gap-4 bg-[#111111] border border-[#00E3AA]/20 px-5 py-4 rounded-2xl shadow-[0_8px_32px_rgba(0,0,0,0.6)] backdrop-blur-md">
        {/* Pulsing status dot */}
        <div className="shrink-0 mt-0.5 w-3 h-3 rounded-full bg-amber-400 shadow-[0_0_8px_rgba(251,191,36,0.8)] animate-pulse" />

        <div className="flex-1 min-w-0">
          <p className="text-sm font-bold text-white leading-snug">
            Still warming up...
          </p>
          <p className="text-xs text-neutral-400 mt-1 leading-relaxed">
            The AI model is still initializing. This can take up to 30 seconds on first load — please hang tight!
          </p>
          <a
            href="https://docs.livekit.io/agents/quickstarts/s2s/"
            target="_blank"
            rel="noopener noreferrer"
            className="inline-block text-[11px] text-[#00E3AA] mt-2 underline decoration-[#00E3AA]/40 hover:decoration-[#00E3AA] transition-colors"
          >
            View setup guide →
          </a>
        </div>

        <button
          onClick={() => setShowNotification(false)}
          className="shrink-0 p-1 rounded-lg text-neutral-600 hover:text-white hover:bg-white/10 transition-all"
          aria-label="Dismiss"
        >
          <svg width="14" height="14" viewBox="0 0 16 16" fill="none" xmlns="http://www.w3.org/2000/svg">
            <path d="M3.166 3.167L12.833 12.833M12.833 3.167L3.166 12.833" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round"/>
          </svg>
        </button>
      </div>
    </div>
  );
}
