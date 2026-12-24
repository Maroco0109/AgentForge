import { pendingApproval, type HarnessEvent } from "@/lib/harness";
import { Section } from "./BuildPanel";
import { activity, TOOL_LABELS } from "./ChatLog";

const SHOWN = 6;

interface RunPanelProps {
  events: HarnessEvent[];
  running: boolean;
}

/** What the current run is doing, and whether it waits for the user. */
export default function RunPanel({ events, running }: RunPanelProps) {
  const run = events.filter((e) => e.run_id).at(-1)?.run_id;
  const steps = events
    .filter((e) => run && e.run_id === run)
    .map((e) => ({ id: e.id, line: e.kind === "run_failed" ? String(e.data.message) : activity(e) }))
    .filter((step) => step.line);
  const pending = pendingApproval(events);
  const request = events.find((e) => e.kind === "approval_requested" && e.data.approval_id === pending);
  if (!steps.length && !running) return null;
  return (
    <>
      {request && (
        <Section title="승인 요청">
          <div className="rounded border border-amber-700 bg-amber-950/40 p-3 text-sm">
            <p className="text-gray-200">{String(request.data.reason)}</p>
            <p className="mt-1 break-all text-xs text-gray-400">
              도구: {TOOL_LABELS[String(request.data.tool)] ?? String(request.data.tool)} · 대상:{" "}
              {String(request.data.target)}
            </p>
            <button
              onClick={() =>
                document.getElementById(`approval-${pending}`)?.scrollIntoView({ behavior: "smooth", block: "center" })
              }
              className="mt-2 rounded border border-amber-600 px-3 py-1.5 text-xs text-amber-200 hover:bg-amber-900/40"
            >
              저장할 내용 보고 결정하기
            </button>
          </div>
        </Section>
      )}
      <Section title={running ? "진행 상황 — 진행 중" : "마지막 진행 상황"}>
        {steps.length > SHOWN && <p className="text-xs text-gray-500">앞 단계 {steps.length - SHOWN}개</p>}
        <ol className="space-y-1 text-xs text-gray-300">
          {steps.slice(-SHOWN).map((step) => (
            <li key={step.id}>{step.line}</li>
          ))}
        </ol>
      </Section>
    </>
  );
}
