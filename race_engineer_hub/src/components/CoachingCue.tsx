import { useEffect, useState } from "react";

interface CoachingCueProps {
  text: string;
  remainingMs: number;
}

export function CoachingCue({ text, remainingMs }: CoachingCueProps) {
  const [duration] = useState(remainingMs);
  const [visible, setVisible] = useState(duration > 0);

  useEffect(() => {
    const timeout = window.setTimeout(() => setVisible(false), duration);
    return () => window.clearTimeout(timeout);
  }, [duration]);

  if (!visible) return null;

  return (
    <div role="status" className="pointer-events-none fixed inset-x-4 top-24 z-40 flex justify-center">
      <div className="max-w-2xl rounded border border-accent bg-background px-5 py-3 text-center text-lg font-semibold text-foreground shadow-lg">
        {text}
      </div>
    </div>
  );
}
