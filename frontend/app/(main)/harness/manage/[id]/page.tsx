"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import BatchPanel from "@/app/components/harness/BatchPanel";
import { chatKind } from "@/app/components/harness/HarnessSidebar";
import HooksPanel from "@/app/components/harness/HooksPanel";
import VersionList from "@/app/components/harness/VersionList";
import { harnessApi, type HarnessChat, type HarnessItem } from "@/lib/harness";

function Part({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section>
      <h2 className="mb-3 text-sm font-semibold text-gray-400">{title}</h2>
      {children}
    </section>
  );
}

export default function HarnessManagePage({ params }: { params: { id: string } }) {
  const router = useRouter();
  const [versions, setVersions] = useState<HarnessItem[] | null>(null);
  const [chats, setChats] = useState<HarnessChat[]>([]);
  const [changes, setChanges] = useState(0);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    const [items, list] = await Promise.all([harnessApi.harnesses(), harnessApi.chats()]);
    setVersions(items.filter((item) => item.id === params.id));
    setChats(list.filter((chat) => chat.harness_id === params.id));
  }, [params.id]);

  const act = useCallback(
    async (request: () => Promise<unknown>) => {
      setError("");
      try {
        await request();
        await load();
        setChanges((n) => n + 1);
        return true;
      } catch (err) {
        setError(err instanceof Error ? err.message : "요청하지 못했습니다.");
        return false;
      }
    },
    [load]
  );

  useEffect(() => {
    act(async () => {});
  }, [act]);

  const open = (create: () => Promise<HarnessChat>) =>
    act(async () => router.push(`/harness/${(await create()).id}`));
  const current = versions?.find((item) => item.current);

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="mx-auto max-w-4xl space-y-8 px-6 py-8">
        <div className="flex items-center justify-between gap-4">
          <div className="min-w-0">
            <Link href="/harness" className="text-sm text-gray-500 hover:text-gray-300">
              ← 목록
            </Link>
            <h1 className="mt-1 truncate text-2xl font-bold text-gray-100">
              {current?.title ?? (versions ? "하네스를 찾을 수 없습니다." : "불러오는 중입니다.")}
            </h1>
          </div>
          {current && (
            <button
              onClick={() => open(() => harnessApi.improve(params.id))}
              className="flex-shrink-0 rounded-md border border-primary-600 px-4 py-2 text-sm text-primary-300 hover:bg-primary-600/20"
            >
              반복 업무 추가
            </button>
          )}
        </div>
        {error && (
          <p role="alert" className="rounded-md border border-red-800 bg-red-900/20 px-3 py-2 text-sm text-red-400">
            {error}
          </p>
        )}
        {current && versions && (
          <>
            <Part title="버전">
              <VersionList
                versions={versions}
                act={act}
                onStart={(id) => open(() => harnessApi.createChat("work", id))}
              />
            </Part>
            <Part title={`스킬 — 버전 ${current.version}`}>
              {current.skills.length === 0 && <p className="text-sm text-gray-500">아직 없습니다.</p>}
              <ul className="space-y-1 text-sm text-gray-200">
                {current.skills.map((skill) => (
                  <li key={skill.name}>
                    {skill.name} <span className="text-gray-500">{skill.description}</span>
                  </li>
                ))}
              </ul>
            </Part>
            <Part title="훅 (자동 실행)">
              <HooksPanel harnessId={params.id} refresh={changes} />
            </Part>
            <Part title="부하·회귀 테스트">
              <BatchPanel harnessId={params.id} versions={versions} />
            </Part>
            <Part title="이력">
              {chats.length === 0 && <p className="text-sm text-gray-500">아직 없습니다.</p>}
              <ul className="space-y-1">
                {chats.map((chat) => (
                  <li key={chat.id}>
                    <Link
                      href={`/harness/${chat.id}`}
                      className="flex justify-between gap-4 rounded px-2 py-1.5 text-sm text-gray-200 hover:bg-gray-800"
                    >
                      <span className="truncate">{chat.title}</span>
                      <span className="flex-shrink-0 text-xs text-gray-500">{chatKind(chat)}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            </Part>
          </>
        )}
      </div>
    </div>
  );
}
