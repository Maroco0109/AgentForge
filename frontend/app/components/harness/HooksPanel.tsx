"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { FOLDER_NOTICE, harnessApi, type HookItem, type HookRun } from "@/lib/harness";

const STATE: Record<HookItem["state"], [string, string]> = {
  off: ["꺼짐", "text-gray-400"],
  active: ["켜짐", "text-green-400"],
  paused: ["일시정지", "text-amber-300"],
};
const RUN: Record<string, string> = {
  queued: "대기 중",
  running: "실행 중",
  waiting: "답변·승인 대기",
  done: "완료",
  failed: "실패",
  cancelled: "취소됨",
  interrupted: "중단됨",
  expired: "대기 만료",
  missed: "놓침",
  skipped: "건너뜀",
};
const REFRESH_MS = 10000;

/** Show a UTC time in the time zone the hook's schedule is written in. */
export function hookTime(value: string, timeZone: string): string {
  return new Intl.DateTimeFormat("ko-KR", {
    timeZone,
    month: "long",
    day: "numeric",
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date(value));
}

type Act = (request: () => Promise<unknown>) => Promise<void>;

function RunRow({ run, timeZone, act }: { run: HookRun; timeZone: string; act: Act }) {
  return (
    <li className="text-xs text-gray-400">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span>
          {hookTime(run.due_at, timeZone)} · {RUN[run.status] ?? run.status}
        </span>
        {run.chat_id && (
          <Link href={`/harness/${run.chat_id}`} className="text-primary-400 hover:text-primary-300">
            결과 보기
          </Link>
        )}
        {run.can_rerun && (
          <button
            onClick={() => act(() => harnessApi.decideHookRun(run.id, true))}
            className="text-primary-400 hover:text-primary-300"
          >
            다시 실행
          </button>
        )}
        {run.can_skip && (
          <button
            onClick={() => act(() => harnessApi.decideHookRun(run.id, false))}
            className="text-gray-500 hover:text-gray-300"
          >
            실행 안 함
          </button>
        )}
      </div>
      {run.reason && <p className="text-gray-500">{run.reason}</p>}
    </li>
  );
}

function HookCard({ hook, act }: { hook: HookItem; act: Act }) {
  const [folder, setFolder] = useState("");
  const [open, setOpen] = useState(false);
  const [label, color] = STATE[hook.state];
  const scheduled = hook.kind === "schedule";
  const target = hook.move_to?.version_id ?? hook.version_id;

  const turnOn = async () => {
    const path = folder.trim() || hook.input_dir || "";
    await act(() => harnessApi.activateHook(target, hook.key, scheduled ? path : null));
    setOpen(false);
  };
  const change = (action: "pause" | "resume" | "release") =>
    act(() => harnessApi.changeHook(hook.hook_id as string, action));
  const button = "rounded border border-gray-600 px-2.5 py-1 text-xs text-gray-200 hover:bg-gray-800";

  return (
    <div className="space-y-2 rounded-lg border border-gray-800 bg-gray-900 px-4 py-3">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-sm font-medium text-gray-200">{hook.title}</p>
          <p className="text-xs text-gray-500">
            {hook.when} · {hook.harness_title} 버전 {hook.version}
          </p>
        </div>
        <span className={`flex-shrink-0 text-xs ${color}`}>{label}</span>
      </div>
      {hook.problem && <p className="text-xs text-red-400">{hook.problem}</p>}
      {hook.request && <p className="text-xs text-gray-400">보낼 요청: {hook.request}</p>}
      {hook.next_run_at && (
        <p className="text-xs text-gray-300">다음 실행: {hookTime(hook.next_run_at, hook.timezone)}</p>
      )}
      {hook.input_dir && <p className="break-all text-xs text-gray-500">읽는 폴더: {hook.input_dir}</p>}
      {hook.move_to && (
        <p className="text-xs text-amber-300">
          지금 쓰는 버전은 {hook.move_to.version}입니다. 옮기기 전까지는 버전 {hook.version}의 내용으로 실행합니다.
        </p>
      )}
      {hook.hook_id && !hook.problem && !hook.move_to && hook.version !== hook.current_version && (
        <p className="text-xs text-amber-300">
          지금 쓰는 버전({hook.current_version})에는 없는 자동 실행입니다. 해제하기 전까지는 버전 {hook.version}의
          내용으로 실행합니다.
        </p>
      )}

      {open ? (
        <div className="space-y-2 rounded border border-gray-700 p-3">
          <p className="text-xs text-gray-400">
            {scheduled
              ? "켜면 정해진 시각마다 아래 폴더만 읽고, 실행할 때마다 새 결과 폴더에 저장합니다."
              : "켜면 이 버전으로 결과를 저장한 업무가 끝날 때마다, 그 업무의 입력 폴더로 이어서 실행합니다."}
          </p>
          {scheduled && (
            <input
              value={folder}
              onChange={(e) => setFolder(e.target.value)}
              aria-label="자동 실행이 읽을 폴더"
              placeholder={hook.input_dir ?? "입력 폴더 전체 경로 (합성·익명 데이터만)"}
              className="w-full rounded border border-gray-700 bg-gray-950 px-2 py-1.5 text-xs text-gray-200 focus:border-primary-500 focus:outline-none"
            />
          )}
          {scheduled && <p className="text-xs text-gray-500">{FOLDER_NOTICE}</p>}
          <div className="flex gap-2">
            <button
              disabled={scheduled && !folder.trim() && !hook.input_dir}
              onClick={turnOn}
              className="rounded bg-primary-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-primary-700 disabled:bg-gray-700"
            >
              {hook.move_to ? `버전 ${hook.move_to.version}에서 켜기` : "켜기"}
            </button>
            <button onClick={() => setOpen(false)} className="px-2 text-xs text-gray-400">
              닫기
            </button>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap gap-2">
          {(hook.state === "off" || hook.move_to) && (
            <button onClick={() => setOpen(true)} className={button}>
              {hook.move_to ? "쓰는 버전으로 옮기기" : "자동 실행 켜기"}
            </button>
          )}
          {hook.state === "active" && (
            <button onClick={() => change("pause")} className={button}>
              일시정지
            </button>
          )}
          {hook.state === "paused" && !hook.problem && (
            <button onClick={() => change("resume")} className={button}>
              다시 시작
            </button>
          )}
          {hook.state !== "off" && (
            <button onClick={() => change("release")} className={button}>
              해제
            </button>
          )}
        </div>
      )}
      {hook.runs.length > 0 && (
        <ul className="space-y-1 border-t border-gray-800 pt-2">
          {hook.runs.map((run) => (
            <RunRow key={run.id} run={run} timeZone={hook.timezone} act={act} />
          ))}
        </ul>
      )}
    </div>
  );
}

interface HooksPanelProps {
  harnessId?: string;
  /** Load again when this changes, for example after the agent paused a hook. */
  refresh?: number;
}

/** Everything that runs by itself, with the switch that only the owner has. */
export default function HooksPanel({ harnessId, refresh }: HooksPanelProps) {
  const [hooks, setHooks] = useState<HookItem[] | null>(null);
  const [error, setError] = useState("");
  const [offline, setOffline] = useState("");

  const load = useCallback(async () => {
    try {
      setHooks(await harnessApi.hooks(harnessId));
      setOffline("");
    } catch (err) {
      setOffline(err instanceof Error ? err.message : "불러오지 못했습니다.");
    }
  }, [harnessId]);

  useEffect(() => {
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => clearInterval(timer);
  }, [load, refresh]);

  const act: Act = async (request) => {
    setError("");
    try {
      await request();
    } catch (err) {
      setError(err instanceof Error ? err.message : "요청하지 못했습니다.");
    }
    await load();
  };

  return (
    <div className="space-y-2">
      {(error || offline) && (
        <p role="alert" className="text-xs text-red-400">
          {error || offline}
        </p>
      )}
      {hooks?.length === 0 && <p className="text-sm text-gray-500">아직 없습니다.</p>}
      {hooks?.map((hook) => <HookCard key={`${hook.harness_id}-${hook.key}`} hook={hook} act={act} />)}
    </div>
  );
}
