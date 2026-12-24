"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { harnessApi, type HarnessChat, type HarnessItem, type HookItem } from "@/lib/harness";

const REFRESH_MS = 10000;
const RECENT = 8;
const HOOK_STATE: Record<HookItem["state"], string> = { off: "꺼짐", active: "켜짐", paused: "일시정지" };

export const chatKind = (chat: HarnessChat) =>
  chat.running ? "진행 중" : chat.hook ? "자동 실행" : chat.mode === "build" ? "만들기" : "업무";

function Group({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="mt-2">
      <h4 className="text-[11px] text-gray-500">{title}</h4>
      <ul className="mt-0.5 space-y-0.5 text-xs text-gray-300">{children}</ul>
    </div>
  );
}

function ChatLink({ chat, active }: { chat: HarnessChat; active: boolean }) {
  return (
    <li>
      <Link
        href={`/harness/${chat.id}`}
        aria-current={active ? "page" : undefined}
        className={`flex justify-between gap-2 rounded px-1.5 py-1 hover:bg-gray-800 ${active ? "bg-gray-800 text-white" : ""}`}
      >
        <span className="truncate">{chat.title}</span>
        <span className="flex-shrink-0 text-gray-500">{chatKind(chat)}</span>
      </Link>
    </li>
  );
}

/** Harnesses with their versions, skills, hooks and history, next to every harness page. */
export default function HarnessSidebar() {
  const pathname = usePathname();
  const [items, setItems] = useState<HarnessItem[]>([]);
  const [hooks, setHooks] = useState<HookItem[]>([]);
  const [chats, setChats] = useState<HarnessChat[]>([]);
  const [error, setError] = useState("");
  // The status check starts programs on the Mac, so it is not repeated once it said yes.
  const enabled = useRef(false);

  useEffect(() => {
    let stopped = false;
    const load = async () => {
      try {
        if (!enabled.current) enabled.current = (await harnessApi.status()).enabled;
        if (!enabled.current || stopped) return;
        const found = await Promise.all([harnessApi.harnesses(), harnessApi.hooks(), harnessApi.chats()]);
        if (stopped) return;
        setItems(found[0]);
        setHooks(found[1]);
        setChats(found[2]);
        setError("");
      } catch (err) {
        if (!stopped) setError(err instanceof Error ? err.message : "불러오지 못했습니다.");
      }
    };
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [pathname]);

  const loose = chats.filter((chat) => !chat.harness_id).slice(0, RECENT);
  return (
    <aside
      aria-label="하네스"
      className="hidden w-60 flex-shrink-0 overflow-y-auto border-r border-gray-800 bg-gray-900/50 px-3 py-4 xl:block"
    >
      <Link href="/harness" className="px-1.5 text-sm font-semibold text-gray-200 hover:text-white">
        내 하네스
      </Link>
      {error && (
        <p role="alert" className="mt-2 text-xs text-red-400">
          {error}
        </p>
      )}
      {items
        .filter((item) => item.current)
        .map((item) => {
          const mine = hooks.filter((hook) => hook.harness_id === item.id);
          const history = chats.filter((chat) => chat.harness_id === item.id).slice(0, RECENT);
          return (
            <section key={item.id} className="mt-4 border-t border-gray-800 px-1.5 pt-3">
              <Link
                href={`/harness/manage/${item.id}`}
                className="block truncate text-sm text-gray-100 hover:text-white"
              >
                {item.title}
              </Link>
              <Group title="버전">
                {items
                  .filter((other) => other.id === item.id)
                  .map((other) => (
                    <li key={other.version_id} className={other.current ? "text-primary-300" : "text-gray-500"}>
                      버전 {other.version}
                      {other.current && " · 사용 중"}
                    </li>
                  ))}
              </Group>
              {item.skills.length > 0 && (
                <Group title="스킬">
                  {item.skills.map((skill) => (
                    <li key={skill.name} title={skill.description} className="truncate">
                      {skill.name}
                    </li>
                  ))}
                </Group>
              )}
              {mine.length > 0 && (
                <Group title="훅 (자동 실행)">
                  {mine.map((hook) => (
                    <li key={hook.key} className="flex justify-between gap-2">
                      <span className="truncate">{hook.title}</span>
                      <span className="flex-shrink-0 text-gray-500">{HOOK_STATE[hook.state]}</span>
                    </li>
                  ))}
                </Group>
              )}
              {history.length > 0 && (
                <Group title="이력">
                  {history.map((chat) => (
                    <ChatLink key={chat.id} chat={chat} active={pathname === `/harness/${chat.id}`} />
                  ))}
                </Group>
              )}
            </section>
          );
        })}
      {loose.length > 0 && (
        <section className="mt-4 border-t border-gray-800 px-1.5 pt-1">
          <Group title="만드는 중인 대화">
            {loose.map((chat) => (
              <ChatLink key={chat.id} chat={chat} active={pathname === `/harness/${chat.id}`} />
            ))}
          </Group>
        </section>
      )}
    </aside>
  );
}
