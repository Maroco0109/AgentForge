"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import {
  fileToBase64,
  harnessApi,
  type BuildTest,
  type BuildView,
  type OutputTable,
  type Tables,
} from "@/lib/harness";
import AnswerEditor from "./AnswerEditor";
import HooksPanel from "./HooksPanel";
import ProposalPicker from "./ProposalPicker";
import ResultTables from "./ResultTables";

type Act = (request: () => Promise<unknown>) => Promise<boolean>;

const STATUS: Record<string, [string, string]> = {
  passed: ["통과", "text-green-400"],
  failed: ["실패", "text-red-400"],
  question: ["질문", "text-amber-300"],
  error: ["오류", "text-red-400"],
};

export function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="border-b border-gray-800 px-5 py-4">
      <h3 className="mb-2 text-xs font-semibold text-gray-400">{title}</h3>
      {children}
    </section>
  );
}

export function Lines({ items, empty = "없음" }: { items: string[]; empty?: string }) {
  if (!items.length) return <p className="text-sm text-gray-500">{empty}</p>;
  return (
    <ul className="space-y-1 text-sm text-gray-200">
      {items.map((item) => (
        <li key={item}>· {item}</li>
      ))}
    </ul>
  );
}

interface TestRowProps {
  test: BuildTest;
  outputs: OutputTable[];
  chatId: string;
  busy: boolean;
  act: Act;
}

function TestRow({ test, outputs, chatId, busy, act }: TestRowProps) {
  const [editing, setEditing] = useState(false);
  const [label, color] = STATUS[test.status] ?? [test.status, ""];
  return (
    <details open={test.status !== "passed"} className="rounded border border-gray-800 px-3 py-2">
      <summary className="cursor-pointer text-sm text-gray-200">
        <span className={`mr-2 font-medium ${color}`}>{label}</span>
        {test.name}
      </summary>
      <div className="mt-3 space-y-3">
        <p className="text-xs text-gray-400">요청: {test.request}</p>
        {test.reason && <p className="text-xs text-red-300">{test.reason}</p>}
        {test.doubt && (
          <p className="text-xs text-amber-300">
            {test.doubt} 아래 정답이 맞는지 확인하고, 틀렸다면 고쳐 주세요.
          </p>
        )}
        <details>
          <summary className="cursor-pointer text-xs text-gray-500">입력 파일</summary>
          {test.files.map((file) => (
            <pre
              key={file.name}
              className="mt-1 max-h-40 overflow-auto rounded bg-gray-950 p-2 text-xs text-gray-300"
            >
              {`${file.name} (${file.encoding})\n${file.content}`}
            </pre>
          ))}
        </details>
        {editing ? (
          <AnswerEditor
            outputs={outputs}
            initial={test.expected}
            submitLabel="이 정답으로 다시 확인"
            disabled={busy}
            allowEmpty={test.author === "model"}
            onCancel={() => setEditing(false)}
            onSubmit={async (tables) => {
              if (await act(() => harnessApi.correctAnswer(chatId, test.id, tables)))
                setEditing(false);
            }}
          />
        ) : (
          <>
            <div>
              <p className="mb-1 text-xs font-medium text-gray-400">
                정답 {test.confirmed_by_user ? "(내가 확인)" : "(모델이 작성)"}
              </p>
              <ResultTables outputs={outputs} tables={test.expected} />
            </div>
            {test.status !== "passed" && test.actual && (
              <div>
                <p className="mb-1 text-xs font-medium text-gray-400">실제 결과</p>
                <ResultTables outputs={outputs} tables={test.actual} />
              </div>
            )}
            <div className="flex gap-4 text-xs">
              {test.status !== "passed" && (
                <button
                  disabled={busy}
                  onClick={() => setEditing(true)}
                  className="text-primary-400 hover:text-primary-300 disabled:text-gray-600"
                >
                  정답 고치기
                </button>
              )}
              {test.author === "user" && (
                <button
                  disabled={busy}
                  onClick={() => act(() => harnessApi.removeExample(chatId, test.id))}
                  className="text-gray-400 hover:text-red-400 disabled:text-gray-600"
                >
                  예시 빼기
                </button>
              )}
              {test.from_base && test.author === "model" && (
                <button
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm(`이전 버전의 테스트를 새 버전에서 뺄까요?\n${test.name}`))
                      act(() => harnessApi.removeExample(chatId, test.id));
                  }}
                  className="text-gray-400 hover:text-red-400 disabled:text-gray-600"
                >
                  이 테스트 빼기
                </button>
              )}
            </div>
          </>
        )}
      </div>
    </details>
  );
}

interface ExampleFormProps {
  chatId: string;
  outputs: OutputTable[];
  inputDir: string | null;
  busy: boolean;
  act: Act;
}

function ExampleForm({ chatId, outputs, inputDir, busy, act }: ExampleFormProps) {
  const [open, setOpen] = useState(false);
  const [request, setRequest] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [error, setError] = useState("");

  const submit = async (expected: Tables) => {
    if (!request.trim()) return setError("실제로 요청할 말을 적어 주세요.");
    if (!files.length && !inputDir) return setError("예시 파일을 골라 주세요.");
    setError("");
    const done = await act(async () => {
      const data = await Promise.all(
        files.map(async (file) => ({ name: file.name, data: await fileToBase64(file) }))
      );
      return harnessApi.addExample(chatId, { request, expected, files: data });
    });
    if (done) {
      setOpen(false);
      setFiles([]);
      setRequest("");
    }
  };

  if (!open) {
    return (
      <button
        disabled={busy}
        onClick={() => setOpen(true)}
        className="rounded border border-primary-600 px-3 py-1.5 text-xs text-primary-300 hover:bg-primary-600/20 disabled:border-gray-700 disabled:text-gray-600"
      >
        정답을 아는 예시 넣기
      </button>
    );
  }
  return (
    <div className="space-y-3 rounded border border-gray-700 p-3">
      <p className="text-xs text-gray-400">
        결과를 보기 전에, 이미 정답을 아는 예시를 적어 주세요. 모델이 요청을 잘못 이해했는지 찾는
        가장 확실한 방법입니다. 실제 개인정보 대신 합성하거나 익명 처리한 데이터를 쓰세요.
        이 예시가 통과하지 못하면 하네스를 고칠 때 파일 내용이 그대로 모델에 전송됩니다. 요구사항을 바꿔
        다시 만들거나 새 버전을 만들 때는 자동으로 고칩니다.
      </p>
      <input
        value={request}
        onChange={(e) => setRequest(e.target.value)}
        aria-label="예시 요청"
        placeholder="예: 거래처별로 합산해 줘"
        className="w-full rounded border border-gray-700 bg-gray-950 px-2 py-1.5 text-sm text-gray-100 focus:border-primary-500 focus:outline-none"
      />
      <label className="block text-xs text-gray-400">
        입력 파일 {inputDir && "(고르지 않으면 연결한 폴더의 파일을 씁니다)"}
        <input
          type="file"
          multiple
          accept=".csv,.tsv,.txt"
          onChange={(e) => setFiles(Array.from(e.target.files ?? []))}
          className="mt-1 block w-full text-xs text-gray-300 file:mr-3 file:rounded file:border-0 file:bg-gray-700 file:px-3 file:py-1 file:text-gray-100"
        />
      </label>
      {error && (
        <p role="alert" className="text-xs text-red-400">
          {error}
        </p>
      )}
      <AnswerEditor
        outputs={outputs}
        submitLabel="예시로 확인"
        disabled={busy}
        onSubmit={submit}
        onCancel={() => setOpen(false)}
      />
    </div>
  );
}

interface BuildPanelProps {
  chatId: string;
  view: BuildView | null;
  inputDir: string | null;
  busy: boolean;
  act: Act;
}

export default function BuildPanel({ chatId, view, inputDir, busy, act }: BuildPanelProps) {
  const router = useRouter();
  if (view?.approved_version) {
    const version = view.approved_version;
    return (
      <div className="space-y-3 p-5">
        <p className="text-sm text-gray-200">승인을 마쳤습니다. 이 버전의 내용은 바뀌지 않습니다.</p>
        <button
          onClick={() =>
            act(async () => {
              const chat = await harnessApi.createChat("work", version);
              router.push(`/harness/${chat.id}`);
            })
          }
          className="rounded bg-primary-600 px-4 py-2 text-sm font-medium text-white hover:bg-primary-700"
        >
          이 하네스로 업무 시작
        </button>
        {view.base_version !== null && (
          <div className="space-y-2 pt-3">
            <h3 className="text-xs font-semibold text-gray-400">
              자동 실행 — 승인만으로는 켜지지 않습니다
            </h3>
            <HooksPanel />
          </div>
        )}
      </div>
    );
  }
  if (view?.phase === "proposals") {
    return (
      <ProposalPicker
        key={view.proposals.map((p) => p.id).join()}
        chatId={chatId}
        proposals={view.proposals}
        canRestore={view.can_restore}
        version={view.version}
        busy={busy}
        act={act}
      />
    );
  }
  const harness = view?.harness;
  if (!view || !harness) {
    return (
      <div className="p-5 text-sm text-gray-500">
        {view?.phase === "broken"
          ? view.blockers.join(" ")
          : view?.phase === "stopped"
            ? "만들기가 중단되었습니다. 메시지를 다시 보내면 처음부터 만듭니다."
            : view?.base_version
              ? "지난 이력에서 찾은 반복 업무와 테스트 결과가 여기에 나옵니다."
              : "하네스가 만들어지면 규칙과 테스트 결과가 여기에 나옵니다."}
      </div>
    );
  }

  const failed = view.tests.some((test) => test.status !== "passed");
  const groups: [string, BuildTest[]][] = [
    ["내가 넣은 예시", view.tests.filter((test) => test.author === "user")],
    ["모델이 만든 테스트", view.tests.filter((t) => t.author === "model" && !t.from_base)],
    ["이전 버전의 테스트", view.tests.filter((t) => t.author === "model" && t.from_base)],
  ];
  const added = view.added;
  return (
    <div>
      <div className="border-b border-gray-800 px-5 py-4">
        <h2 className="text-base font-semibold text-gray-100">{harness.title}</h2>
        <p className="mt-1 text-sm text-gray-400">{harness.summary}</p>
      </div>
      {added && (
        <Section title={`버전 ${view.base_version}에서 늘어나는 것`}>
          <Lines
            items={[
              ...harness.skills
                .filter((s) => added.skills.includes(s.name))
                .map((s) => `스킬 ${s.name}: ${s.description}`),
              ...added.changed.map((name) => `${name}: 이전 버전의 내용을 바꿉니다.`),
              ...harness.hooks
                .filter((h) => added.hooks.includes(h.id))
                .map((h) => `자동 실행 ${h.title}: ${h.when} (승인 뒤 따로 켜야 합니다)`),
            ]}
          />
          {added.tools.length > 0 && (
            <p className="mt-2 text-sm text-amber-300">
              새 도구가 생깁니다: {added.tools.join(", ")}. 아래에서 코드를 확인해 주세요. 권한은 그대로입니다.
            </p>
          )}
          {(added.tests_removed.length > 0 || added.tests_changed.length > 0) && (
            <p className="mt-2 text-xs text-amber-300">
              {added.tests_removed.length > 0 &&
                `이전 버전에서 빠진 테스트: ${added.tests_removed.join(", ")}. `}
              {added.tests_changed.length > 0 && `정답을 고친 테스트: ${added.tests_changed.join(", ")}.`}
            </p>
          )}
        </Section>
      )}
      <Section title="규칙">
        <Lines items={harness.rules} />
      </Section>
      <Section title="모델이 정한 가정 — 맞는지 하나씩 확인해 주세요">
        {view.assumptions.length === 0 && <p className="text-sm text-gray-500">없음</p>}
        <div className="space-y-2">
          {view.assumptions.map((item) => (
            <label key={item.text} className="flex items-start gap-2 text-sm text-gray-200">
              <input
                type="checkbox"
                checked={item.confirmed}
                disabled={busy}
                onChange={(e) => {
                  const confirmed = e.target.checked;
                  act(() => harnessApi.confirm(chatId, item.text, confirmed));
                }}
                className="mt-1"
              />
              {item.text}
            </label>
          ))}
        </div>
        {view.assumptions.length > 0 && (
          <p className="mt-2 text-xs text-gray-500">
            다르면 체크하지 말고, 채팅으로 어떻게 바꿀지 알려 주세요.
          </p>
        )}
      </Section>
      {view.changes && (
        <Section title="바뀐 부분">
          <details>
            <summary className="cursor-pointer text-sm text-gray-200">{view.base_version ? `이전 버전(${view.base_version})과 비교` : "이전 초안과 비교"}</summary>
            <pre className="mt-2 max-h-80 overflow-auto rounded bg-gray-950 p-3 text-xs">
              {view.changes.split("\n").map((line, i) => (
                <span
                  key={i}
                  className={`block ${line.startsWith("+") ? "text-green-400" : line.startsWith("-") ? "text-red-400" : "text-gray-500"}`}
                >
                  {line}
                </span>
              ))}
            </pre>
          </details>
        </Section>
      )}
      {groups
        .filter(([title, tests]) => tests.length > 0 || title !== "이전 버전의 테스트")
        .map(([title, tests]) => (
        <Section key={title} title={`${title} (${tests.length}건)`}>
          <div className="space-y-2">
            {tests.map((test) => (
              <TestRow
                key={`${test.id}-${test.status}`}
                test={test}
                outputs={harness.outputs}
                chatId={chatId}
                busy={busy}
                act={act}
              />
            ))}
            {title === "내가 넣은 예시" && (
              <ExampleForm
                chatId={chatId}
                outputs={harness.outputs}
                inputDir={inputDir}
                busy={busy}
                act={act}
              />
            )}
          </div>
        </Section>
      ))}
      <Section title="권한">
        <Lines
          items={[
            "허용: 연결한 폴더 읽기, 결과 폴더에 새 파일 저장",
            "승인 필요: 이미 있는 결과 파일 덮어쓰기",
            "차단: 삭제, 다른 폴더, 인터넷, 등록하지 않은 도구",
          ]}
        />
      </Section>
      <Section title="스킬, 도구와 지침">
        {harness.skills.map((skill) => (
          <details key={skill.name} className="mb-2">
            <summary className="cursor-pointer text-sm text-gray-200">스킬 {skill.name}</summary>
            <p className="mt-1 text-xs text-gray-400">{skill.description}</p>
            <p className="mt-2 whitespace-pre-wrap rounded bg-gray-950 p-3 text-xs text-gray-300">
              {skill.body}
            </p>
          </details>
        ))}
        {harness.tools.map((tool) => (
          <details key={tool.name} className="mb-2">
            <summary className="cursor-pointer text-sm text-gray-200">{tool.name}</summary>
            <p className="mt-1 text-xs text-gray-400">{tool.description}</p>
            <pre className="mt-2 max-h-80 overflow-auto rounded bg-gray-950 p-3 text-xs text-gray-300">
              {tool.code}
            </pre>
          </details>
        ))}
        <details>
          <summary className="cursor-pointer text-sm text-gray-200">에이전트 지침</summary>
          <p className="mt-2 whitespace-pre-wrap text-xs text-gray-400">{harness.instructions}</p>
        </details>
      </Section>
      <div className="sticky bottom-0 space-y-3 border-t border-gray-800 bg-gray-900 px-5 py-4">
        {view.blockers.length > 0 && (
          <ul className="space-y-1 text-xs text-amber-300">
            {view.blockers.map((blocker) => (
              <li key={blocker}>· {blocker}</li>
            ))}
          </ul>
        )}
        <div className="flex gap-2">
          <button
            disabled={busy || view.blockers.length > 0}
            onClick={() => act(() => harnessApi.approve(chatId))}
            className="rounded bg-primary-600 px-4 py-2 text-sm font-medium text-white hover:bg-primary-700 disabled:cursor-not-allowed disabled:bg-gray-700 disabled:text-gray-400"
          >
            버전 {view.version} 승인
          </button>
          {failed && (
            <button
              disabled={busy}
              onClick={() => act(() => harnessApi.fix(chatId))}
              className="rounded border border-gray-600 px-4 py-2 text-sm text-gray-200 hover:bg-gray-800 disabled:text-gray-600"
            >
              실패한 테스트 고치기
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
