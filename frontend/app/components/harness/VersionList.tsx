"use client";

import { useState } from "react";
import { downloadExport, harnessApi, type ExportCheck, type HarnessItem } from "@/lib/harness";

const BUTTON =
  "rounded border border-gray-600 px-2.5 py-1 text-xs text-gray-200 hover:bg-gray-800 disabled:text-gray-600";

type Act = (request: () => Promise<unknown>) => Promise<boolean>;

interface ExportBoxProps {
  versionId: string;
  check: ExportCheck;
  act: Act;
  onClose: () => void;
  onChecked: (check: ExportCheck) => void;
}

function ExportBox({ versionId, check, act, onClose, onChecked }: ExportBoxProps) {
  const [agreed, setAgreed] = useState(false);
  const needsLook = check.review.length + check.unchecked.length + check.words.length > 0;
  const blocked = check.blocked.length > 0;
  const take = async () => {
    try {
      await downloadExport(versionId, check);
    } catch (err) {
      // The findings may have changed since, so show them as they are now.
      await harnessApi.checkExport(versionId).then(onChecked, () => {});
      throw err;
    }
  };
  return (
    <div className="mt-3 space-y-2 rounded border border-gray-700 p-3 text-xs text-gray-300">
      {check.left_out > 0 && <p>직접 넣은 예시 {check.left_out}건은 업무 데이터일 수 있어 빼고 내보냅니다.</p>}
      {blocked && (
        <div role="alert" className="text-red-400">
          <p>인증 정보로 보이는 값이 있어 내보낼 수 없습니다.</p>
          <ul>
            {check.blocked.map((item, i) => (
              <li key={i}>
                · {item.kind}: {item.file}
              </li>
            ))}
          </ul>
        </div>
      )}
      {!blocked && !needsLook && (
        <p className="text-green-400">인증 정보나 실제 업무 데이터로 보이는 값을 찾지 못했습니다.</p>
      )}
      {!blocked && needsLook && (
        <>
          <p className="text-amber-300">
            아래 내용을 확인해 주세요. 실제 업무 데이터나 개인정보라면 내보내지 마세요.
          </p>
          <ul className="max-h-48 space-y-1 overflow-y-auto">
            {check.review.map((item, i) => (
              <li key={i} className="break-all">
                · {item.kind}: <span className="text-gray-100">{item.text}</span>{" "}
                <span className="text-gray-500">({item.file})</span>
              </li>
            ))}
          </ul>
          {check.unchecked.map((folder) => (
            <p key={folder} className="break-all">
              읽지 못해 비교하지 못한 입력 폴더: {folder}
            </p>
          ))}
          {check.words.length > 0 && (
            <p className="break-all">
              입력 파일에도 있는 열 이름이나 두 글자 낱말:{" "}
              <span className="text-gray-100">{check.words.join(", ")}</span>. 이름이 섞여 있는지 봐 주세요.
            </p>
          )}
          <label className="flex items-center gap-2">
            <input type="checkbox" checked={agreed} onChange={(e) => setAgreed(e.target.checked)} />
            확인했고, 내보내도 되는 내용입니다.
          </label>
        </>
      )}
      <div className="flex gap-2">
        {!blocked && (
          <button
            disabled={needsLook && !agreed}
            onClick={async () => {
              if (await act(take)) onClose();
            }}
            className="rounded bg-primary-600 px-3 py-1.5 text-white hover:bg-primary-700 disabled:bg-gray-700"
          >
            내려받기
          </button>
        )}
        <button onClick={onClose} className="px-2 text-gray-400">
          닫기
        </button>
      </div>
    </div>
  );
}

interface VersionListProps {
  versions: HarnessItem[];
  act: Act;
  onStart: (versionId: string) => void;
}

/** Every approved version, with a way back to an earlier one and a way out as a file. */
export default function VersionList({ versions, act, onStart }: VersionListProps) {
  const [open, setOpen] = useState<{ id: string; check: ExportCheck } | null>(null);
  const current = versions.find((item) => item.current)?.version ?? 0;
  return (
    <ul className="space-y-2">
      {versions.map((item) => (
        <li key={item.version_id} className="rounded-lg border border-gray-800 bg-gray-900 px-4 py-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <p className="text-sm text-gray-200">
                버전 {item.version}
                {item.current && <span className="ml-2 text-xs text-primary-300">사용 중</span>}
              </p>
              <p className="text-xs text-gray-500">
                {new Date(`${item.approved_at}Z`).toLocaleDateString("ko-KR")} 승인 · 테스트 {item.tests}건 통과
                {item.base_version !== null && ` · 버전 ${item.base_version}에서 시작`}
              </p>
            </div>
            <div className="flex gap-2">
              {!item.current && (
                <button
                  onClick={() => {
                    const question = `버전 ${item.version}을(를) 쓸까요? 다른 버전은 지워지지 않습니다.\n켜 둔 자동 실행은 켤 때의 버전으로 계속 실행됩니다.`;
                    if (window.confirm(question)) act(() => harnessApi.useVersion(item.version_id));
                  }}
                  className={BUTTON}
                >
                  {item.version < current ? "이 버전으로 되돌리기" : "이 버전 쓰기"}
                </button>
              )}
              <button onClick={() => onStart(item.version_id)} className={BUTTON}>
                업무 시작
              </button>
              <button
                onClick={() =>
                  act(async () => {
                    const check = await harnessApi.checkExport(item.version_id);
                    setOpen({ id: item.version_id, check });
                  })
                }
                className={BUTTON}
              >
                내보내기
              </button>
            </div>
          </div>
          {open?.id === item.version_id && (
            <ExportBox
              key={open.check.seen}
              versionId={item.version_id}
              check={open.check}
              act={act}
              onClose={() => setOpen(null)}
              onChecked={(check) => setOpen((now) => (now?.id === item.version_id ? { ...now, check } : now))}
            />
          )}
        </li>
      ))}
    </ul>
  );
}
