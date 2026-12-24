"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import BuildPanel from "@/app/components/harness/BuildPanel";
import ChatLog from "@/app/components/harness/ChatLog";
import RunPanel from "@/app/components/harness/RunPanel";
import WorkPanel from "@/app/components/harness/WorkPanel";
import { useHarnessChat } from "@/app/components/harness/useHarnessChat";
import { FOLDER_NOTICE, harnessApi, type BuildView, type WorkHarness } from "@/lib/harness";

const RETRY_MS = 5000;

export default function HarnessChatPage({ params }: { params: { id: string } }) {
  const router = useRouter();
  const { chat, setChat, events, running, error: chatError, act } = useHarnessChat(params.id);
  const [view, setView] = useState<BuildView | null>(null);
  const [harness, setHarness] = useState<WorkHarness | null>(null);
  const [draft, setDraft] = useState("");
  const [folder, setFolder] = useState("");
  const [confirmations, setConfirmations] = useState(0);
  // Kept apart, so that the next load that works clears it and nothing else.
  const [loadError, setLoadError] = useState("");
  const [retry, setRetry] = useState(0);
  const error = chatError || loadError;
  const mode = chat?.mode;

  useEffect(() => {
    if (!mode) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const load =
      mode === "build"
        ? harnessApi.build(params.id).then((value) => !stopped && setView(value))
        : harnessApi.workHarness(params.id).then((value) => !stopped && setHarness(value));
    load
      .then(() => !stopped && setLoadError(""))
      .catch((err) => {
        if (stopped) return;
        setLoadError(err.message);
        // Nothing else may change in an idle chat, so it asks again by itself.
        timer = setTimeout(() => setRetry((n) => n + 1), RETRY_MS);
      });
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [params.id, mode, running, events.length, confirmations, retry]);

  if (!chat) return <p className="p-6 text-sm text-gray-500">{error || "불러오는 중입니다."}</p>;

  const approved = Boolean(view?.approved_version);
  const needsFolder = mode === "work" && !chat.input_dir;
  const blocked = running || approved || needsFolder;

  const send = async () => {
    const message = draft.trim();
    if (!message || blocked) return;
    if (await act(() => harnessApi.sendMessage(params.id, message))) setDraft("");
  };
  const link = () =>
    act(async () => {
      const { input_dir } = await harnessApi.linkFolder(params.id, folder.trim());
      setChat({ ...chat, input_dir });
      setFolder("");
    });

  return (
    <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <header className="flex items-center gap-3 border-b border-gray-800 px-6 py-4">
          <Link href="/harness" className="text-sm text-gray-500 hover:text-gray-300">
            ← 목록
          </Link>
          <h1 className="truncate text-sm font-semibold text-gray-100">{chat.title}</h1>
          <span className="rounded bg-gray-800 px-2 py-0.5 text-xs text-gray-400">
            {chat.hook ? "자동 실행" : mode === "build" ? "만들기" : "업무"}
          </span>
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto px-6 py-5">
          {events.length === 0 && (
            <p className="text-sm text-gray-500">
              {mode === "build"
                ? "어떤 업무를 맡기고 싶은지 적어 주세요. 예: 거래명세서 CSV를 거래처별로 합산하고, 취소 건은 빼 줘."
                : "입력 폴더를 연결하고 업무를 요청해 주세요."}
            </p>
          )}
          <ChatLog
            chatId={params.id}
            events={events}
            running={running}
            progress={mode === "build" ? "진행 중입니다. 새로 만들 때는 보통 2~4분 걸립니다…" : undefined}
            outputs={harness?.outputs ?? []}
            onDecide={(id, approve) => act(() => harnessApi.decide(params.id, id, approve))}
          />
        </div>

        <footer className="space-y-3 border-t border-gray-800 px-6 py-4">
          {error && (
            <p role="alert" className="text-xs text-red-400">
              {error}
            </p>
          )}
          {!approved && (
            <div className="flex items-center gap-2 text-xs">
              <input
                value={folder}
                onChange={(e) => setFolder(e.target.value)}
                aria-label="입력 폴더 경로"
                placeholder={chat.input_dir ?? "입력 폴더 전체 경로 (합성·익명 데이터만)"}
                className="min-w-0 flex-1 rounded border border-gray-700 bg-gray-950 px-2 py-1.5 text-gray-200 focus:border-primary-500 focus:outline-none"
              />
              <button
                disabled={running || !folder.trim()}
                onClick={link}
                className="rounded border border-gray-600 px-3 py-1.5 text-gray-200 hover:bg-gray-800 disabled:text-gray-600"
              >
                {chat.input_dir ? "폴더 바꾸기" : "폴더 연결"}
              </button>
            </div>
          )}
          {!approved && <p className="text-xs text-gray-500">{FOLDER_NOTICE}</p>}
          <div className="flex gap-2">
            <textarea
              value={draft}
              rows={2}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                // Enter also ends Korean composition, which must not send the message.
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  send();
                }
              }}
              disabled={approved}
              aria-label="메시지"
              placeholder={
                approved
                  ? "승인을 마친 대화입니다."
                  : needsFolder
                    ? "먼저 입력 폴더를 연결해 주세요."
                    : "메시지를 입력하세요"
              }
              className="min-w-0 flex-1 resize-none rounded-md border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-primary-500 focus:outline-none"
            />
            {running ? (
              <button
                onClick={() => act(() => harnessApi.cancel(params.id))}
                className="rounded-md border border-red-700 px-4 text-sm text-red-300 hover:bg-red-900/30"
              >
                중지
              </button>
            ) : (
              <button
                disabled={blocked || !draft.trim()}
                onClick={send}
                className="rounded-md bg-primary-600 px-4 text-sm font-medium text-white hover:bg-primary-700 disabled:bg-gray-700"
              >
                보내기
              </button>
            )}
          </div>
        </footer>
      </div>

      <aside className="max-h-[45vh] w-full overflow-y-auto border-t border-gray-800 bg-gray-900 lg:max-h-none lg:w-80 2xl:w-[28rem] lg:border-l lg:border-t-0">
        <RunPanel events={events} running={running} />
        {mode === "build" ? (
          <BuildPanel
            chatId={params.id}
            view={view}
            inputDir={chat.input_dir}
            busy={running}
            act={async (request) => {
              const done = await act(request);
              setConfirmations((n) => n + 1);
              return done;
            }}
          />
        ) : (
          <WorkPanel
            harness={harness}
            events={events}
            onImprove={
              chat.hook || !harness
                ? undefined
                : () =>
                    act(async () => {
                      const made = await harnessApi.improve(harness.harness_id);
                      router.push(`/harness/${made.id}`);
                    })
            }
          />
        )}
      </aside>
    </div>
  );
}
