"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import {
  downloadResult,
  harnessApi,
  pendingApproval,
  type HarnessEvent,
  type OutputTable,
  type Tables,
} from "@/lib/harness";
import ResultTables from "./ResultTables";

export const TOOL_LABELS: Record<string, string> = {
  list_files: "입력 파일 목록 확인",
  preview_file: "파일 구조 확인",
  read_skill: "스킬 읽기",
  ask_user: "사용자에게 질문",
  save_result: "결과 저장",
  add_repeated_work: "반복 업무 추가 요청",
  list_hooks: "자동 실행 확인",
  stop_hook: "자동 실행 멈추기",
};
const TEST_LABELS: Record<string, string> = {
  passed: "통과",
  failed: "실패",
  question: "질문",
  error: "오류",
};

const text = (value: unknown) => (typeof value === "string" ? value : "");

export function activity(event: HarnessEvent): string | null {
  const { kind, data } = event;
  const tool = text(data.tool);
  const label = TOOL_LABELS[tool] ?? `계산 도구 ${tool}`;
  switch (kind) {
    case "folder_linked":
      return `입력 폴더 연결: ${text(data.path)}`;
    case "hook_changed":
      return `자동 실행 ${data.action === "pause" ? "일시정지" : "해제"}: ${text(data.title)}`;
    case "build_step":
      return text(data.text);
    case "build_test":
      return `테스트 ${TEST_LABELS[text(data.status)] ?? ""}: ${text(data.name)}`;
    case "tool_started":
      return label;
    case "tool_denied":
      return `차단: ${label} (${text(data.reason)})`;
    case "tool_failed":
      return `도구 오류: ${label} (${text(data.reason)})`;
    case "approval_decided":
      return data.status === "approved" ? "덮어쓰기를 승인했습니다." : "덮어쓰기를 거부했습니다.";
    case "run_finished":
      return `${data.status === "waiting_approval" ? "승인 대기" : data.status === "waiting_user" ? "답변 대기" : "완료"} · ${data.seconds}초`;
    default:
      return null;
  }
}

function Bubble({ mine, children }: { mine?: boolean; children: React.ReactNode }) {
  return (
    <div className={`flex ${mine ? "justify-end" : "justify-start"}`}>
      <div
        className={`max-w-[85%] whitespace-pre-wrap break-words rounded-2xl px-4 py-3 text-sm ${
          mine ? "bg-primary-600 text-white" : "bg-gray-800 text-gray-100"
        }`}
      >
        {children}
      </div>
    </div>
  );
}

interface ResultProps {
  chatId: string;
  resultId: string;
  outputs: OutputTable[];
}

/** The tables as the tool computed them, not as the reply describes them. */
function Result({ chatId, resultId, outputs }: ResultProps) {
  const [tables, setTables] = useState<Tables | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let stopped = false;
    harnessApi
      .result(chatId, resultId)
      .then((value) => !stopped && setTables(value))
      .catch((err) => !stopped && setError(err.message));
    return () => {
      stopped = true;
    };
  }, [chatId, resultId]);

  if (error) return <p className="text-xs text-red-400">{error}</p>;
  return tables && <ResultTables outputs={outputs} tables={tables} />;
}

interface SavedFileProps {
  chatId: string;
  event: HarnessEvent;
  outputs: OutputTable[];
  replaced: boolean;
}

function SavedFile({ chatId, event, outputs, replaced }: SavedFileProps) {
  const [error, setError] = useState("");
  const filename = text(event.data.filename);

  return (
    <div className="rounded-lg border border-gray-700 bg-gray-900 p-4">
      <div className="mb-3 flex items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate text-sm font-medium text-gray-100">{filename}</p>
          <p className="break-all text-xs text-gray-500">{text(event.data.path)}</p>
        </div>
        {replaced ? (
          <p className="flex-shrink-0 text-xs text-gray-500">이후에 덮어쓴 내용</p>
        ) : (
          <button
            onClick={() => downloadResult(chatId, filename).catch((err) => setError(err.message))}
            className="flex-shrink-0 rounded border border-gray-600 px-3 py-1.5 text-xs text-gray-200 hover:bg-gray-800"
          >
            내려받기
          </button>
        )}
      </div>
      <Result chatId={chatId} resultId={text(event.data.result_id)} outputs={outputs} />
      {error && <p className="text-xs text-red-400">{error}</p>}
    </div>
  );
}

interface ChatLogProps {
  chatId: string;
  events: HarnessEvent[];
  running: boolean;
  progress?: string;
  outputs: OutputTable[];
  onDecide: (approvalId: string, approve: boolean) => void;
}

export default function ChatLog({
  chatId,
  events,
  running,
  progress = "진행 중입니다…",
  outputs,
  onDecide,
}: ChatLogProps) {
  const end = useRef<HTMLDivElement>(null);
  const pending = pendingApproval(events);
  const newest = new Map(
    events.filter((e) => e.kind === "file_saved").map((e) => [e.data.filename, e.id]),
  );

  useEffect(() => {
    end.current?.scrollIntoView?.({ behavior: "smooth", block: "end" });
  }, [events.length, running]);

  return (
    <div className="space-y-3" aria-live="polite">
      {events.map((event) => {
        const { data } = event;
        switch (event.kind) {
          case "user_message":
            return (
              <Bubble key={event.id} mine>
                {data.hook ? (
                  <span className="mb-1 block text-xs opacity-80">자동 실행 · {text(data.when)}</span>
                ) : null}
                {text(data.text)}
              </Bubble>
            );
          case "assistant_text":
            return <Bubble key={event.id}>{text(data.text)}</Bubble>;
          case "question":
            return (
              <Bubble key={event.id}>
                <span className="mb-1 block text-xs text-amber-300">답변이 필요합니다</span>
                {text(data.text)}
              </Bubble>
            );
          case "build_questions":
            return (
              <Bubble key={event.id}>
                <span className="mb-1 block text-xs text-amber-300">확인할 것이 있습니다</span>
                {(data.questions as string[]).map((q, i) => `${i + 1}. ${q}`).join("\n")}
              </Bubble>
            );
          case "proposals_ready": {
            const titles = data.titles as string[];
            return (
              <Bubble key={event.id}>
                {[
                  titles.length > 0 &&
                    `추가할 만한 업무 ${titles.length}가지를 찾았습니다. 오른쪽에서 골라 주세요.\n${titles.map((t) => `· ${t}`).join("\n")}`,
                  text(data.message),
                ]
                  .filter(Boolean)
                  .join("\n")}
              </Bubble>
            );
          }
          case "improve_opened":
            return (
              <Bubble key={event.id}>
                <Link href={`/harness/${text(data.chat_id)}`} className="text-primary-300 underline">
                  {text(data.title)} — 제안 보러 가기
                </Link>
              </Bubble>
            );
          case "build_ready":
            return (
              <Bubble key={event.id}>
                {`'${text(data.title)}' 하네스의 테스트 ${data.total}건 중 ${data.passed}건이 통과했습니다.\n`}
                {data.ready
                  ? "오른쪽에서 규칙과 결과를 확인해 주세요."
                  : "통과하지 못한 테스트가 있습니다. 오른쪽에서 정답이 맞는지 확인해 주세요."}
              </Bubble>
            );
          case "harness_approved":
            return (
              <Bubble key={event.id}>
                {`'${text(data.title)}' 버전 ${data.version} 승인을 마쳤습니다. 이제 업무에 쓸 수 있습니다.`}
              </Bubble>
            );
          case "file_saved":
            return (
              <SavedFile
                key={event.id}
                chatId={chatId}
                event={event}
                outputs={outputs}
                replaced={newest.get(data.filename) !== event.id}
              />
            );
          case "approval_requested":
            return (
              <div
                key={event.id}
                id={`approval-${text(data.approval_id)}`}
                className="rounded-lg border border-amber-700 bg-amber-950/40 p-4 text-sm"
              >
                <p className="font-medium text-amber-200">승인이 필요합니다</p>
                <p className="mt-1 text-gray-200">{text(data.reason)}</p>
                <p className="mt-1 text-xs text-gray-400">
                  도구: {TOOL_LABELS[text(data.tool)] ?? text(data.tool)} · 대상: {text(data.target)}
                </p>
                {pending === data.approval_id && (
                  <div className="mt-3 rounded bg-gray-950 p-3">
                    <p className="mb-2 text-xs text-gray-400">기존 파일 대신 저장할 내용</p>
                    <Result
                      chatId={chatId}
                      resultId={text((data.arguments as Record<string, unknown>)?.result_id)}
                      outputs={outputs}
                    />
                  </div>
                )}
                {pending === data.approval_id ? (
                  <div className="mt-3 flex gap-2">
                    <button
                      disabled={running}
                      onClick={() => onDecide(text(data.approval_id), true)}
                      className="rounded bg-amber-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-amber-700 disabled:bg-gray-700"
                    >
                      이번만 덮어쓰기
                    </button>
                    <button
                      disabled={running}
                      onClick={() => onDecide(text(data.approval_id), false)}
                      className="rounded border border-gray-600 px-3 py-1.5 text-xs text-gray-200 hover:bg-gray-800 disabled:text-gray-600"
                    >
                      거부
                    </button>
                  </div>
                ) : (
                  <p className="mt-2 text-xs text-gray-500">처리된 요청입니다.</p>
                )}
              </div>
            );
          case "run_failed":
            return (
              <p key={event.id} role="alert" className="text-center text-xs text-red-400">
                {text(data.message)}
              </p>
            );
          default: {
            const line = activity(event);
            return line ? (
              <p key={event.id} className="pl-2 text-xs text-gray-500">
                {line}
              </p>
            ) : null;
          }
        }
      })}
      {running && <p className="animate-pulse pl-2 text-xs text-primary-400">{progress}</p>}
      <div ref={end} />
    </div>
  );
}
