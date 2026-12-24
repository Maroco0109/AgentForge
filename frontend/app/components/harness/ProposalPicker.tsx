"use client";

import { useState } from "react";
import { harnessApi, type Proposal } from "@/lib/harness";

const KIND: Record<Proposal["kind"], string> = {
  skill: "스킬",
  schedule: "예약 실행",
  after_run: "완료 뒤 실행",
};

interface ProposalPickerProps {
  chatId: string;
  proposals: Proposal[];
  canRestore: boolean;
  version: number;
  busy: boolean;
  act: (request: () => Promise<unknown>) => Promise<boolean>;
}

/** Nothing is added to the harness unless it is checked here. */
export default function ProposalPicker({
  chatId,
  proposals,
  canRestore,
  version,
  busy,
  act,
}: ProposalPickerProps) {
  // What the current draft already has stays in, unless the user takes it out.
  const [chosen, setChosen] = useState(proposals.filter((p) => p.in_draft).map((p) => p.id));
  if (!proposals.length) {
    return (
      <p className="p-5 text-sm text-gray-500">
        제안할 것이 없습니다. 추가하고 싶은 업무를 채팅으로 적어 주세요.
      </p>
    );
  }
  return (
    <div className="space-y-3 p-5">
      <h2 className="text-base font-semibold text-gray-100">추가할 업무 고르기</h2>
      <p className="text-xs text-gray-400">
        고른 것만 버전 {version}의 초안에 넣고 테스트합니다. 바꾸고 싶은 점은 채팅으로 알려 주세요.
      </p>
      {proposals.map((item) => (
        <label
          key={item.id}
          className="flex cursor-pointer items-start gap-3 rounded-lg border border-gray-800 px-4 py-3"
        >
          <input
            type="checkbox"
            checked={chosen.includes(item.id)}
            disabled={busy}
            onChange={(e) =>
              setChosen(
                e.target.checked ? [...chosen, item.id] : chosen.filter((id) => id !== item.id)
              )
            }
            className="mt-1"
          />
          <span className="min-w-0 space-y-1 text-xs text-gray-400">
            <span className="block text-sm text-gray-100">
              <span className="mr-2 rounded bg-gray-800 px-1.5 py-0.5 text-xs text-gray-300">
                {KIND[item.kind]}
              </span>
              {item.title}
              {item.in_draft && (
                <span className={`ml-2 text-xs ${item.changed ? "text-amber-300" : "text-gray-500"}`}>
                  {item.changed ? "초안의 내용을 바꿈" : "초안에 있음"}
                </span>
              )}
            </span>
            <span className="block">{item.description}</span>
            {item.when && <span className="block text-gray-300">실행: {item.when}</span>}
            {item.rules.map((rule) => (
              <span key={rule} className="block">
                · {rule}
              </span>
            ))}
            <span className="block">요청: {item.request}</span>
            {item.asked && (
              <span className="block text-gray-500">직접 요청하신 말: “{item.asked}”</span>
            )}
            {item.evidence.length > 0 && (
              <span className="block text-gray-500">
                지난 요청 {item.evidence.length}번
                {item.evidence.map((e, index) => (
                  <span key={index} className="block pl-2">
                    {e.date} · {e.request}
                  </span>
                ))}
              </span>
            )}
            {item.replaces && (
              <span className="block text-amber-300">
                이미 있는 것을 바꿉니다.
                {item.replaces.length > 0 &&
                  ` 이전 버전의 테스트는 새 테스트로 대신합니다: ${item.replaces.join(", ")}`}
              </span>
            )}
          </span>
        </label>
      ))}
      <button
        disabled={busy || chosen.length === 0}
        onClick={() => act(() => harnessApi.chooseProposals(chatId, chosen))}
        className="rounded bg-primary-600 px-4 py-2 text-sm font-medium text-white hover:bg-primary-700 disabled:cursor-not-allowed disabled:bg-gray-700 disabled:text-gray-400"
      >
        고른 업무로 버전 {version} 만들기
      </button>
      {canRestore && (
        <button
          disabled={busy}
          onClick={() => act(() => harnessApi.restoreDraft(chatId))}
          className="ml-3 text-sm text-gray-400 hover:text-gray-200 disabled:text-gray-600"
        >
          이전 초안으로 돌아가기
        </button>
      )}
    </div>
  );
}
