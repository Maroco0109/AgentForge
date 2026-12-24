"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { chatKind } from "@/app/components/harness/HarnessSidebar";
import HooksPanel from "@/app/components/harness/HooksPanel";
import {
  harnessApi,
  type HarnessChat,
  type HarnessItem,
  type HarnessStatus,
} from "@/lib/harness";

export default function HarnessHomePage() {
  const router = useRouter();
  const [status, setStatus] = useState<HarnessStatus | null>(null);
  const [harnesses, setHarnesses] = useState<HarnessItem[]>([]);
  const [chats, setChats] = useState<HarnessChat[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let stopped = false;
    (async () => {
      try {
        const now = await harnessApi.status();
        if (stopped) return;
        setStatus(now);
        if (!now.enabled) return;
        const [items, list] = await Promise.all([harnessApi.harnesses(), harnessApi.chats()]);
        if (stopped) return;
        setHarnesses(items);
        setChats(list);
      } catch (err) {
        if (!stopped) setError(err instanceof Error ? err.message : "불러오지 못했습니다.");
      }
    })();
    return () => {
      stopped = true;
    };
  }, []);

  const open = async (create: () => Promise<HarnessChat>) => {
    setBusy(true);
    setError("");
    try {
      const chat = await create();
      router.push(`/harness/${chat.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "대화를 만들지 못했습니다.");
      setBusy(false);
    }
  };

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="mx-auto max-w-3xl space-y-8 px-6 py-8">
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-2xl font-bold text-gray-100">내 하네스</h1>
            <p className="mt-1 text-sm text-gray-500">
              채팅으로 요청하면 업무에 맞는 에이전트를 만들고 테스트합니다.
            </p>
          </div>
          <button
            disabled={busy || !status?.ready}
            onClick={() => open(() => harnessApi.createChat("build"))}
            className="rounded-md bg-primary-600 px-4 py-2 text-sm font-medium text-white hover:bg-primary-700 disabled:cursor-not-allowed disabled:bg-gray-700"
          >
            새 하네스 만들기
          </button>
        </div>

        {error && (
          <p role="alert" className="rounded-md border border-red-800 bg-red-900/20 px-3 py-2 text-sm text-red-400">
            {error}
          </p>
        )}
        {status && !status.enabled && (
          <p className="text-sm text-amber-300">
            하네스 빌더가 꺼져 있습니다. HARNESS_ENABLED와 HARNESS_OWNER_EMAIL을 설정해 주세요.
          </p>
        )}
        {status?.problems.map((problem) => (
          <p key={problem} className="text-sm text-amber-300">
            {problem}
          </p>
        ))}

        <section>
          <h2 className="mb-3 text-sm font-semibold text-gray-400">승인한 하네스</h2>
          {harnesses.length === 0 && <p className="text-sm text-gray-500">아직 없습니다.</p>}
          <div className="space-y-2">
            {harnesses
              .filter((item) => item.current)
              .map((item) => (
                <div
                  key={item.version_id}
                  className="flex items-center justify-between rounded-lg border border-gray-800 bg-gray-900 px-5 py-4"
                >
                  <div className="min-w-0">
                    <Link
                      href={`/harness/manage/${item.id}`}
                      className="block truncate text-sm font-medium text-gray-200 hover:text-white"
                    >
                      {item.title}
                    </Link>
                    <p className="text-xs text-gray-500">
                      버전 {item.version} 사용 중 · 테스트 {item.tests}건 통과
                    </p>
                  </div>
                  <div className="flex flex-shrink-0 gap-2">
                    <Link
                      href={`/harness/manage/${item.id}`}
                      className="rounded border border-gray-600 px-3 py-1.5 text-xs text-gray-200 hover:bg-gray-800"
                    >
                      관리
                    </Link>
                    <button
                      disabled={busy || !status?.ready}
                      onClick={() => open(() => harnessApi.improve(item.id))}
                      className="rounded border border-gray-600 px-3 py-1.5 text-xs text-gray-200 hover:bg-gray-800 disabled:text-gray-600"
                    >
                      반복 업무 추가
                    </button>
                    <button
                      disabled={busy || !status?.ready}
                      onClick={() => open(() => harnessApi.createChat("work", item.version_id))}
                      className="rounded border border-gray-600 px-3 py-1.5 text-xs text-gray-200 hover:bg-gray-800 disabled:text-gray-600"
                    >
                      업무 시작
                    </button>
                  </div>
                </div>
              ))}
          </div>
        </section>

        {status?.enabled && harnesses.length > 0 && (
          <section>
            <h2 className="mb-3 text-sm font-semibold text-gray-400">자동 실행</h2>
            <HooksPanel />
          </section>
        )}

        <section>
          <h2 className="mb-3 text-sm font-semibold text-gray-400">대화</h2>
          {chats.length === 0 && <p className="text-sm text-gray-500">아직 없습니다.</p>}
          <div className="space-y-2">
            {chats.map((chat) => (
              <button
                key={chat.id}
                onClick={() => router.push(`/harness/${chat.id}`)}
                className="flex w-full items-center justify-between rounded-lg border border-gray-800 bg-gray-900 px-5 py-3 text-left hover:bg-gray-800"
              >
                <span className="truncate text-sm text-gray-200">{chat.title}</span>
                <span className="ml-4 flex-shrink-0 text-xs text-gray-500">
                  {chatKind(chat)}
                </span>
              </button>
            ))}
          </div>
        </section>
      </div>
    </div>
  );
}
