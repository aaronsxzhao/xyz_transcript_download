import {useEffect, useState} from "react";
import {getPreference} from "./preferences";
export function dismissedTasks(): string[] {
  try {
    const value = JSON.parse(getPreference("dismissed_tasks") || "[]");
    return Array.isArray(value)
      ? value.filter((v) => typeof v === "string")
      : [];
  } catch {
    return [];
  }
}

/** One account-scoped snapshot per mounted view, independent of queue length. */
export function useDismissedTasks() {
  const snapshot = () => new Set(dismissedTasks())
  const [ids, setIds] = useState(snapshot)
  useEffect(() => {
    const sync = () => setIds(snapshot())
    window.addEventListener("xyz:tasks-dismissed", sync)
    window.addEventListener("storage", sync)
    return () => {
      window.removeEventListener("xyz:tasks-dismissed", sync)
      window.removeEventListener("storage", sync)
    }
  }, [])
  return ids
}

/** Active attempts are always visible; persisted acknowledgement owns terminal visibility. */
export function taskVisible(status: string, key: string, saved?: boolean | number | null, ids?: ReadonlySet<string>): boolean {
  if (!["success", "completed", "failed", "cancelled"].includes(status)) return true;
  return saved == null ? !(ids ? ids.has(key) : dismissedTasks().includes(key)) : !saved;
}
