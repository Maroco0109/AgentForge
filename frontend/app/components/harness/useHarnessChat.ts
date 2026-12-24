"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { harnessApi, type HarnessChat, type HarnessEvent } from "@/lib/harness";

const BUSY_MS = 900;
const IDLE_MS = 5000;
const PAGE = 500; // the most events one response holds

/** Follow a chat by polling its event log. Reconnecting simply continues from the last id. */
export function useHarnessChat(chatId: string) {
  const [chat, setChat] = useState<HarnessChat | null>(null);
  const [events, setEvents] = useState<HarnessEvent[]>([]);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  // Kept apart, so that the next poll that works clears it and nothing else.
  const [pollError, setPollError] = useState("");
  const last = useRef(0);
  const wake = useRef<() => void>(() => {});

  useEffect(() => {
    let stopped = false;
    let loaded = false;
    let timer: ReturnType<typeof setTimeout>;
    last.current = 0;
    setEvents([]);
    setPollError("");

    const poll = async () => {
      clearTimeout(timer);
      let delay = IDLE_MS;
      try {
        if (!loaded) {
          // Part of the poll, so a first load that failed is tried again.
          const value = await harnessApi.chat(chatId);
          if (stopped) return;
          loaded = true;
          setChat(value);
        }
        const page = await harnessApi.events(chatId, last.current);
        if (stopped) return;
        setPollError("");
        const fresh = page.events.filter((event) => event.id > last.current);
        if (fresh.length) {
          last.current = fresh[fresh.length - 1].id;
          setEvents((old) => [...old, ...fresh]);
        }
        setRunning(page.running);
        if (page.running) delay = BUSY_MS;
        if (fresh.length >= PAGE) delay = 0;
      } catch (err) {
        if (stopped) return;
        setPollError(err instanceof Error ? err.message : "연결하지 못했습니다.");
      }
      clearTimeout(timer);
      timer = setTimeout(poll, delay);
    };

    wake.current = poll;
    poll();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [chatId]);

  /** Send a request, show its error, and pick up the resulting events at once. */
  const act = useCallback(async (request: () => Promise<unknown>): Promise<boolean> => {
    setError("");
    try {
      await request();
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : "요청하지 못했습니다.");
      return false;
    } finally {
      wake.current();
    }
  }, []);

  return { chat, setChat, events, running, error: error || pollError, setError, act };
}
