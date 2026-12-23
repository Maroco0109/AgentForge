import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AnswerEditor from "@/app/components/harness/AnswerEditor";
import BuildPanel from "@/app/components/harness/BuildPanel";
import ChatLog from "@/app/components/harness/ChatLog";
import {
  harnessApi,
  parseCell,
  pendingApproval,
  type BuildView,
  type HarnessEvent,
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
  harness: {
    title: "집계",
    summary: "합산",
    inputs: "",
    model: "m",
    instructions: "",
    rules: ["취소 제외"],
    outputs,
    tools: [{ name: "sum", description: "d", code: "print(1)" }],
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
    expect((screen.getByText("버전 1로 승인") as HTMLButtonElement).disabled).toBe(true);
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
    await userEvent.click(screen.getByText("버전 1로 승인"));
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
