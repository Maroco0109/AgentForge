import type { HarnessEvent, WorkHarness } from "@/lib/harness";
import { Lines, Section } from "./BuildPanel";

interface WorkPanelProps {
  harness: WorkHarness | null;
  events: HarnessEvent[];
}

/** What the last run really did, taken from recorded tool calls and not from the reply. */
export default function WorkPanel({ harness, events }: WorkPanelProps) {
  if (!harness) return <p className="p-5 text-sm text-gray-500">하네스를 불러오는 중입니다.</p>;
  const calls = events.filter((e) => e.kind === "tool_started" && Array.isArray(e.data.inputs));
  const last = calls[calls.length - 1];
  const saved = events.filter((e) => e.kind === "file_saved");
  const files = Array.from(new Set(saved.map((e) => String(e.data.path))));
  return (
    <div>
      <div className="border-b border-gray-800 px-5 py-4">
        <h2 className="text-base font-semibold text-gray-100">{harness.title}</h2>
        <p className="mt-1 text-sm text-gray-400">{harness.summary}</p>
        <p className="mt-1 text-xs text-gray-500">{harness.model}</p>
      </div>
      <Section title="적용하는 규칙">
        <Lines items={[...harness.rules, ...harness.assumptions]} />
      </Section>
      <Section title="마지막 계산에 쓴 조건">
        {last ? (
          <pre className="overflow-auto whitespace-pre-wrap rounded bg-gray-950 p-3 text-xs text-gray-300">
            {`${last.data.tool}\n${JSON.stringify(last.data.arguments, null, 2)}`}
          </pre>
        ) : (
          <p className="text-sm text-gray-500">아직 계산하지 않았습니다.</p>
        )}
      </Section>
      <Section title="마지막 계산에 연결된 입력 파일">
        <Lines items={(last?.data.inputs as string[]) ?? []} />
      </Section>
      <Section title="저장한 결과">
        <Lines items={files} />
      </Section>
    </div>
  );
}
