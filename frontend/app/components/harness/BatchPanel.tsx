"use client";

import { useCallback, useEffect, useState } from "react";
import { harnessApi, type Batch, type BatchGroup, type BatchKind, type HarnessItem } from "@/lib/harness";

const KIND: Record<BatchKind, [string, string]> = {
  mock: [
    "모의 부하",
    "모델을 부르지 않고 고정된 도구 호출을 보냈습니다. 정답 일치율은 도구의 정확도만 뜻하며, 모델 성능이 아닙니다.",
  ],
  live: ["실제 모델", "실제 모델이 지침을 따랐는지, 걸린 시간과 토큰을 잰 결과입니다."],
  compare: ["버전 비교 (실제 모델)", "두 버전에 공통되는 테스트만 실행합니다."],
};
const STATUS: Record<Batch["status"], string> = {
  running: "진행 중",
  done: "완료",
  limited: "사용 한도 도달",
  stopped: "중단됨",
  cancelled: "중지함",
  interrupted: "중단됨",
  failed: "실패",
};
const RESULT = { passed: "통과", failed: "실패", question: "질문", error: "오류", not_run: "미실행" } as const;
const BUSY_MS = 1500;
const IDLE_MS = 15000;
const BUTTON =
  "rounded border border-gray-600 px-3 py-1.5 text-xs text-gray-200 hover:bg-gray-800 disabled:text-gray-600";

const show = (value: number | null, unit = "") => (value === null ? "–" : `${value.toLocaleString()}${unit}`);

function tokens(group: BatchGroup): string {
  const entries = Object.entries(group.tokens);
  if (!entries.length) return "–";
  const sum = (output: boolean) =>
    entries.reduce((total, [key, value]) => total + (key.startsWith("output") === output ? value : 0), 0);
  return `${sum(false).toLocaleString()} / ${sum(true).toLocaleString()}`;
}

function BatchCard({ batch, onCancel }: { batch: Batch; onCancel: () => void }) {
  const [title, note] = KIND[batch.kind];
  const problems = batch.groups.flatMap((group) =>
    group.problems.map((problem) => ({ ...problem, version: group.version, concurrency: group.concurrency }))
  );
  const left = batch.groups.reduce((total, group) => total + group.counts.not_run, 0);
  return (
    <div className="space-y-2 rounded-lg border border-gray-800 bg-gray-900 px-4 py-3">
      <div className="flex items-center justify-between">
        <p className="text-sm text-gray-200">
          {title}
          <span className="ml-2 text-xs text-gray-500">
            {new Date(`${batch.created_at}Z`).toLocaleString("ko-KR")} · {STATUS[batch.status]}
          </span>
        </p>
        {batch.status === "running" && (
          <button onClick={onCancel} className="text-xs text-red-300 hover:text-red-200">
            중지
          </button>
        )}
      </div>
      <p className="text-xs text-gray-500">{note}</p>
      {batch.reason && (
        <p className="text-xs text-amber-300">
          {batch.reason} {left > 0 && `남은 요청 ${left}건은 실행하지 않았습니다.`}
        </p>
      )}
      <div className="overflow-x-auto">
        <table className="w-full whitespace-nowrap text-left text-xs text-gray-300">
          <thead className="text-gray-500">
            <tr>
              {["버전", "동시", "요청", ...Object.values(RESULT), "건/분", "평균", "p95", "정답 일치율"].map((name) => (
                <th key={name} className="py-1 pr-3 font-normal">
                  {name}
                </th>
              ))}
              {batch.kind !== "mock" && <th className="py-1 font-normal">토큰 (입력 / 출력)</th>}
            </tr>
          </thead>
          <tbody>
            {batch.groups.map((group, i) => (
              <tr key={i} className="border-t border-gray-800">
                <td className="py-1 pr-3">{group.version}</td>
                <td className="pr-3">{group.concurrency}</td>
                <td className="pr-3">{group.planned}</td>
                {(Object.keys(RESULT) as (keyof typeof RESULT)[]).map((key) => (
                  <td key={key} className="pr-3">
                    {group.counts[key]}
                  </td>
                ))}
                <td className="pr-3">{show(group.per_minute)}</td>
                <td className="pr-3">{show(group.mean_seconds, "초")}</td>
                <td className="pr-3">{show(group.p95_seconds, "초")}</td>
                <td className="pr-3">
                  {show(group.match_rate === null ? null : Math.round(group.match_rate * 1000) / 10, "%")}
                </td>
                {batch.kind !== "mock" && <td>{tokens(group)}</td>}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {batch.kind === "compare" && batch.status !== "running" && (
        <div className="text-xs text-gray-300">
          {left > 0 && <p className="text-amber-300">두 버전을 끝까지 실행하지 못해 비교가 완전하지 않습니다.</p>}
          {batch.differences.length === 0 ? (
            left === 0 && <p>두 버전에서 모두 실행한 테스트의 결과가 같습니다.</p>
          ) : (
            <details open>
              <summary className="cursor-pointer text-amber-300">달라진 결과 {batch.differences.length}건</summary>
              {batch.differences.map((item, i) => (
                <div key={i} className="mt-2">
                  <p>{item.name}</p>
                  {(["old", "new"] as const).map((side, s) => (
                    <p key={side} className="break-all text-gray-500">
                      버전 {batch.groups[s].version}: {RESULT[item[side].status]} {item[side].reason}{" "}
                      {item[side].actual && JSON.stringify(item[side].actual)}
                    </p>
                  ))}
                </div>
              ))}
            </details>
          )}
        </div>
      )}
      {batch.skipped_tests.length > 0 && (
        <p className="text-xs text-gray-500">
          {batch.kind === "mock" ? "다시 보낼 도구 호출 기록이 없어" : "두 버전에 공통되지 않아"} 뺀 테스트:{" "}
          {batch.skipped_tests.join(", ")}
        </p>
      )}
      {problems.length > 0 && (
        <details className="text-xs text-gray-400">
          <summary className="cursor-pointer">통과하지 못한 요청</summary>
          {problems.map((item, i) => (
            <p key={i} className="mt-1">
              버전 {item.version}, 동시 {item.concurrency}건, {item.n}번째 {item.name}: {RESULT[item.status]} {item.reason}
            </p>
          ))}
        </details>
      )}
    </div>
  );
}

/** Load tests, live checks and comparisons, started by hand and kept with their results. */
export default function BatchPanel({ harnessId, versions }: { harnessId: string; versions: HarnessItem[] }) {
  const inUse = versions.find((item) => item.current)?.version_id ?? "";
  const [picked, setPicked] = useState("");
  const [other, setOther] = useState("");
  const [batches, setBatches] = useState<Batch[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // Apart from `error`, so that the next good load clears only this one.
  const [loadError, setLoadError] = useState("");
  const version = picked || inUse;
  const others = versions.filter((item) => item.version_id !== version);
  const against = others.some((item) => item.version_id === other) ? other : others[0]?.version_id;
  const running = batches.some((batch) => batch.status === "running");

  const load = useCallback(async () => {
    try {
      setBatches(await harnessApi.batches(harnessId));
      setLoadError("");
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "불러오지 못했습니다.");
    }
  }, [harnessId]);

  useEffect(() => {
    load();
    const timer = setInterval(load, running ? BUSY_MS : IDLE_MS);
    return () => clearInterval(timer);
  }, [load, running]);

  const act = async (request: () => Promise<unknown>) => {
    setError("");
    setBusy(true);
    try {
      await request();
    } catch (err) {
      setError(err instanceof Error ? err.message : "요청하지 못했습니다.");
    }
    await load();
    setBusy(false);
  };
  const start = (kind: BatchKind) => {
    // A comparison runs tests of the newer version, once on each version.
    const pair = versions.filter((item) => item.version_id === version || item.version_id === against);
    const newer = pair.reduce((a, b) => (b.version > a.version ? b : a), pair[0]);
    const calls = kind === "live" ? "5건" : `최대 ${2 * (newer?.tests ?? 0)}건`;
    const question = `실제 모델에 ${calls}을 요청해 구독 사용량을 씁니다. 시작할까요?`;
    if (kind !== "mock" && !window.confirm(question)) return;
    act(() => harnessApi.startBatch(kind, version, kind === "compare" ? against : undefined));
  };
  const select = "rounded border border-gray-700 bg-gray-950 px-2 py-1.5 text-xs text-gray-200";
  const off = busy || running || !version;

  return (
    <div className="space-y-3">
      <p className="text-xs text-gray-500">
        요청마다 입력 사본과 결과 폴더를 따로 만들고, 끝날 때까지 자동 실행은 시작하지 않습니다.
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <select aria-label="테스트할 버전" value={version} onChange={(e) => setPicked(e.target.value)} className={select}>
          {versions.map((item) => (
            <option key={item.version_id} value={item.version_id}>
              버전 {item.version}
            </option>
          ))}
        </select>
        <button disabled={off} onClick={() => start("mock")} className={BUTTON}>
          모의 100건 (모델 없음)
        </button>
        <button disabled={off} onClick={() => start("live")} className={BUTTON}>
          실제 모델 5건
        </button>
        {others.length > 0 && (
          <>
            <button disabled={off} onClick={() => start("compare")} className={BUTTON}>
              다른 버전과 비교
            </button>
            <select aria-label="비교할 버전" value={against} onChange={(e) => setOther(e.target.value)} className={select}>
              {others.map((item) => (
                <option key={item.version_id} value={item.version_id}>
                  버전 {item.version}
                </option>
              ))}
            </select>
          </>
        )}
      </div>
      {(error || loadError) && (
        <p role="alert" className="text-xs text-red-400">
          {error || loadError}
        </p>
      )}
      {batches.map((batch) => (
        <BatchCard key={batch.id} batch={batch} onCancel={() => act(() => harnessApi.cancelBatch(batch.id))} />
      ))}
    </div>
  );
}
