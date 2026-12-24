import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AnswerEditor from "@/app/components/harness/AnswerEditor";
import BuildPanel from "@/app/components/harness/BuildPanel";
import ChatLog from "@/app/components/harness/ChatLog";
import HooksPanel, { hookTime } from "@/app/components/harness/HooksPanel";
import {
  harnessApi,
  parseCell,
  pendingApproval,
  type BuildView,
  type HarnessEvent,
  type HookItem,
  type OutputTable,
} from "@/lib/harness";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const outputs: OutputTable[] = [
  {
    name: "totals",
    description: "거래처별 합계",
    columns: [
      { name: "거래처", type: "text", description: "" },
      { name: "금액", type: "integer", description: "" },
    ],
  },
];

const event = (id: number, kind: string, data: Record<string, unknown> = {}): HarnessEvent => ({
  id,
  kind,
  data,
  run_id: null,
  created_at: "",
});

const view = (changes: Partial<BuildView> = {}): BuildView => ({
  phase: "review",
  approved_version: null,
  changes: "+[규칙] 새 규칙",
  assumptions: [{ text: "금액은 원 단위다.", confirmed: false }],
  version: 1,
  base_version: null,
  proposals: [],
  can_restore: false,
  added: null,
  harness: {
    title: "집계",
    summary: "합산",
    inputs: "",
    model: "m",
    instructions: "",
    rules: ["취소 제외"],
    outputs,
    tools: [{ name: "sum", description: "d", code: "print(1)" }],
    skills: [],
    hooks: [],
    permissions: { allow: [], ask: [], deny: [] },
  },
  tests: [
    {
      id: "m-1",
      name: "정상",
      author: "model",
      request: "집계",
      files: [],
      expect: "result",
      expected: { totals: [["A", 1500]] },
      status: "failed",
      reason: "저장된 결과가 정답과 다릅니다.",
      actual: { totals: [["A", 1700]] },
      seconds: 1,
      confirmed_by_user: false,
      doubt: "수정 모델은 현재 결과가 맞다고 봅니다.",
      from_base: false,
    },
  ],
  blockers: ["확인하지 않은 가정이 1건 있습니다."],
  ...changes,
});

const run = async (request: () => Promise<unknown>) => {
  await request();
  return true;
};

beforeEach(() => vi.restoreAllMocks());

describe("parseCell", () => {
  it("accepts numbers with commas and refuses anything that does not fit", () => {
    expect(parseCell("1,500", "integer")).toBe(1500);
    expect(parseCell("1.5", "integer")).toBeUndefined();
    expect(parseCell("abc", "number")).toBeUndefined();
    expect(parseCell("1.5", "number")).toBe(1.5);
    expect(parseCell("9007199254740993", "integer")).toBeUndefined();
    expect(parseCell("9007199254740993", "number")).toBeUndefined();
    expect(parseCell(" ", "number")).toBeNull();
    expect(parseCell("001", "text")).toBe("001");
  });
});

describe("pendingApproval", () => {
  it("ends with a decision or a new message", () => {
    const asked = event(1, "approval_requested", { approval_id: "a" });
    expect(pendingApproval([asked])).toBe("a");
    expect(pendingApproval([asked, event(2, "approval_decided")])).toBeNull();
    expect(pendingApproval([asked, event(2, "user_message")])).toBeNull();
    expect(pendingApproval([asked, event(2, "run_failed", { status: "expired" })])).toBeNull();
    expect(pendingApproval([asked, event(2, "run_failed", { status: "failed" })])).toBe("a");
  });
});

describe("AnswerEditor", () => {
  it("does not submit an empty or invalid answer", async () => {
    const submit = vi.fn();
    render(<AnswerEditor outputs={outputs} submitLabel="확인" onSubmit={submit} />);
    await userEvent.click(screen.getByText("확인"));
    expect(screen.getByRole("alert").textContent).toContain("한 줄 이상");
    await userEvent.type(screen.getByLabelText("totals 1행 거래처"), "A");
    await userEvent.type(screen.getByLabelText("totals 1행 금액"), "많이");
    await userEvent.click(screen.getByText("확인"));
    expect(submit).not.toHaveBeenCalled();
    await userEvent.clear(screen.getByLabelText("totals 1행 금액"));
    await userEvent.type(screen.getByLabelText("totals 1행 금액"), "1,500");
    await userEvent.click(screen.getByText("확인"));
    expect(submit).toHaveBeenCalledWith({ totals: [["A", 1500]] });
  });
});

describe("BuildPanel", () => {
  it("blocks approval while something is open and shows both results", () => {
    render(<BuildPanel chatId="c" view={view()} inputDir={null} busy={false} act={run} />);
    expect((screen.getByText("버전 1 승인") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("1,500")).toBeTruthy();
    expect(screen.getByText("1,700")).toBeTruthy();
    expect(screen.getByText(/확인하지 않은 가정이 1건/)).toBeTruthy();
    expect(screen.getByText(/아래 정답이 맞는지 확인/)).toBeTruthy();
    expect(screen.getByText("+[규칙] 새 규칙")).toBeTruthy();
  });

  it("approves when nothing is open and confirms assumptions one by one", async () => {
    const approve = vi.spyOn(harnessApi, "approve").mockResolvedValue({ version_id: "v" });
    const confirm = vi.spyOn(harnessApi, "confirm").mockResolvedValue({});
    render(
      <BuildPanel chatId="c" view={view({ blockers: [] })} inputDir={null} busy={false} act={run} />
    );
    await userEvent.click(screen.getByLabelText("금액은 원 단위다."));
    expect(confirm).toHaveBeenCalledWith("c", "금액은 원 단위다.", true);
    await userEvent.click(screen.getByText("버전 1 승인"));
    expect(approve).toHaveBeenCalledWith("c");
  });
});

describe("ChatLog", () => {
  it("offers buttons only for the request that is still open", async () => {
    const decide = vi.fn();
    const request = (id: number, approval: string) =>
      event(id, "approval_requested", {
        approval_id: approval,
        tool: "save_result",
        target: "r.json",
        reason: "덮어씁니다.",
        arguments: { result_id: "r_9" },
      });
    const result = vi
      .spyOn(harnessApi, "result")
      .mockResolvedValue({ totals: [["A상사", 1800]] });
    render(
      <ChatLog
        chatId="c"
        running={false}
        outputs={outputs}
        onDecide={decide}
        events={[request(1, "old"), event(2, "user_message", { text: "다시" }), request(3, "new")]}
      />
    );
    expect(screen.getAllByText("이번만 덮어쓰기")).toHaveLength(1);
    await waitFor(() => expect(screen.getByText("1,800")).toBeTruthy());
    expect(result).toHaveBeenCalledWith("c", "r_9");
    await userEvent.click(screen.getByText("거부"));
    expect(decide).toHaveBeenCalledWith("new", false);
  });

  it("shows exact numbers and offers only the newest file of a name", async () => {
    vi.spyOn(harnessApi, "result").mockResolvedValue({ totals: [["A상사", 1500.4567]] });
    const saved = (id: number) =>
      event(id, "file_saved", { filename: "r.json", result_id: `r_${id}`, path: "/x/r.json" });
    render(
      <ChatLog
        chatId="c"
        running={false}
        outputs={outputs}
        onDecide={vi.fn()}
        events={[saved(1), saved(2)]}
      />
    );
    await waitFor(() => expect(screen.getAllByText("1,500.4567")).toHaveLength(2));
    expect(screen.getAllByText("내려받기")).toHaveLength(1);
    expect(screen.getAllByText("이후에 덮어쓴 내용")).toHaveLength(1);
  });

  it("shows a saved result as a table", async () => {
    vi.spyOn(harnessApi, "result").mockResolvedValue({ totals: [["A상사", 1500]] });
    render(
      <ChatLog
        chatId="c"
        running={false}
        outputs={outputs}
        onDecide={vi.fn()}
        events={[event(1, "file_saved", { filename: "r.json", result_id: "r_1", path: "/x/r.json" })]}
      />
    );
    await waitFor(() => expect(screen.getByText("1,500")).toBeTruthy());
  });
});

describe("new versions", () => {
  it("adds only the proposals that are checked", async () => {
    const choose = vi.spyOn(harnessApi, "chooseProposals").mockResolvedValue({});
    const item = (id: string, title: string) => ({
      id,
      kind: "skill" as const,
      title,
      description: "",
      rules: [],
      request: "집계",
      asked: "",
      in_draft: id === "p1",
      changed: id === "p1",
      evidence: [
        { date: "2026-12-07 (월)", request: "집계" },
        { date: "2026-12-14 (월)", request: "집계" },
      ],
    });
    const proposals = [item("p1", "주간 집계"), item("p2", "월간 집계")];
    render(
      <BuildPanel
        chatId="c"
        view={view({ phase: "proposals", harness: null, base_version: 1, version: 2, proposals })}
        inputDir={null}
        busy={false}
        act={run}
      />
    );
    const button = screen.getByText("고른 업무로 버전 2 만들기") as HTMLButtonElement;
    expect(button.disabled).toBe(false); // what the draft already has is checked
    await userEvent.click(screen.getByLabelText(/주간 집계/));
    expect(button.disabled).toBe(true);
    expect(screen.getAllByText("2026-12-07 (월) · 집계")).toHaveLength(2);
    await userEvent.click(screen.getByLabelText(/월간 집계/));
    await userEvent.click(button);
    expect(choose).toHaveBeenCalledWith("c", ["p2"]);
  });

  it("names new tools and removes an old test only after a confirmation", async () => {
    const remove = vi.spyOn(harnessApi, "removeExample").mockResolvedValue({});
    const added = { skills: [], tools: ["sum"], hooks: [], changed: [], tests_removed: ["옛 예시"], tests_changed: [] };
    const tests = [{ ...view().tests[0], from_base: true }];
    render(
      <BuildPanel
        chatId="c"
        view={view({ base_version: 1, version: 2, added, tests })}
        inputDir={null}
        busy={false}
        act={run}
      />
    );
    expect(screen.getByText(/새 도구가 생깁니다: sum/)).toBeTruthy();
    expect(screen.getByText(/빠진 테스트: 옛 예시/)).toBeTruthy();
    expect(screen.getByText("버전 2 승인")).toBeTruthy();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await userEvent.click(screen.getByText("이 테스트 빼기"));
    expect(remove).not.toHaveBeenCalled();
    confirm.mockReturnValue(true);
    await userEvent.click(screen.getByText("이 테스트 빼기"));
    expect(remove).toHaveBeenCalledWith("c", "m-1");
  });
});

describe("HooksPanel", () => {
  const hook = (changes: Partial<HookItem> = {}): HookItem => ({
    harness_id: "h",
    harness_title: "집계",
    key: "monday",
    kind: "schedule",
    title: "월요일 집계",
    request: "집계해 줘",
    when: "매주 월요일 09:00 (Asia/Seoul)",
    problem: null,
    version: 2,
    version_id: "v2",
    state: "off",
    hook_id: null,
    input_dir: null,
    next_run_at: null,
    timezone: "Asia/Seoul",
    current_version: 2,
    move_to: null,
    runs: [],
    ...changes,
  });

  it("shows times in the zone of the schedule", async () => {
    expect(hookTime("2026-12-28T00:00:00Z", "Asia/Seoul")).toMatch(/12월 28일.*월.*09:00/);
    const runs = [
      { id: "r", due_at: "2026-12-21T14:00:00Z", status: "done", reason: null, chat_id: null, can_rerun: false, can_skip: false },
    ];
    const abroad = hook({ state: "active", hook_id: "k", timezone: "America/New_York", next_run_at: "2026-12-28T14:00:00Z", runs });
    vi.spyOn(harnessApi, "hooks").mockResolvedValue([abroad]);
    render(<HooksPanel />);
    expect((await screen.findByText(/다음 실행/)).textContent).toMatch(/12월 28일.*09:00/);
    expect(screen.getByText(/완료/).textContent).toMatch(/12월 21일.*09:00/);
  });

  it("turns a schedule on only with a folder", async () => {
    vi.spyOn(harnessApi, "hooks").mockResolvedValue([hook()]);
    const activate = vi.spyOn(harnessApi, "activateHook").mockResolvedValue({});
    render(<HooksPanel />);
    await userEvent.click(await screen.findByText("자동 실행 켜기"));
    expect((screen.getByText("켜기") as HTMLButtonElement).disabled).toBe(true);
    await userEvent.type(screen.getByLabelText("자동 실행이 읽을 폴더"), "/data");
    await userEvent.click(screen.getByText("켜기"));
    expect(activate).toHaveBeenCalledWith("v2", "monday", "/data");
  });

  it("lets the user decide a missed run and move to the version in use", async () => {
    const runs = [
      { id: "r", due_at: "2026-12-28T00:00:00Z", status: "missed", reason: "잠자기", chat_id: null, can_rerun: true, can_skip: true },
    ];
    const move_to = { version: 3, version_id: "v3" };
    const active = hook({ state: "active", hook_id: "k", input_dir: "/data", runs, move_to });
    vi.spyOn(harnessApi, "hooks").mockResolvedValue([active]);
    const decide = vi.spyOn(harnessApi, "decideHookRun").mockResolvedValue({});
    const activate = vi.spyOn(harnessApi, "activateHook").mockResolvedValue({});
    render(<HooksPanel />);
    await userEvent.click(await screen.findByText("실행 안 함"));
    expect(decide).toHaveBeenCalledWith("r", false);
    await userEvent.click(screen.getByText("쓰는 버전으로 옮기기"));
    await userEvent.click(screen.getByText("버전 3에서 켜기"));
    expect(activate).toHaveBeenCalledWith("v3", "monday", "/data");
  });

  it("says when the version in use does not have a hook that still runs", async () => {
    const left = hook({ state: "active", hook_id: "k", current_version: 1 });
    vi.spyOn(harnessApi, "hooks").mockResolvedValue([left]);
    render(<HooksPanel />);
    await screen.findByText(/지금 쓰는 버전\(1\)에는 없는 자동 실행/);
    expect(screen.queryByText("쓰는 버전으로 옮기기")).toBeNull();
    expect(screen.getByText("해제")).toBeTruthy();
  });
});
