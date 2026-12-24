import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import HarnessChatPage from "@/app/(main)/harness/[id]/page";
import BatchPanel from "@/app/components/harness/BatchPanel";
import HarnessSidebar from "@/app/components/harness/HarnessSidebar";
import RunPanel from "@/app/components/harness/RunPanel";
import { useHarnessChat } from "@/app/components/harness/useHarnessChat";
import VersionList from "@/app/components/harness/VersionList";
import * as lib from "@/lib/harness";
import type { Batch, BatchGroup, ExportCheck, HarnessChat, HarnessEvent, HarnessItem } from "@/lib/harness";

vi.mock("next/navigation", () => ({
  usePathname: () => "/harness/c1",
  useRouter: () => ({ push: vi.fn() }),
}));
const { harnessApi } = lib;
afterEach(() => vi.restoreAllMocks());

const version = (number: number, changes: Partial<HarnessItem> = {}): HarnessItem => ({
  id: "h",
  title: "거래 집계",
  current: number === 2,
  base_version: number === 1 ? null : 1,
  skills: [],
  version_id: `v${number}`,
  version: number,
  approved_at: "2026-12-24T00:00:00",
  tests: 7,
  ...changes,
});
const versions = [version(2, { skills: [{ name: "weekly_sum", description: "주간" }] }), version(1)];

const check = (changes: Partial<ExportCheck> = {}): ExportCheck => ({
  name: "sum-v2",
  left_out: 1,
  blocked: [],
  review: [],
  unchecked: [],
  words: [],
  seen: "s",
  ...changes,
});

const group = (changes: Partial<BatchGroup> = {}): BatchGroup => ({
  version: 2,
  concurrency: 1,
  planned: 100,
  counts: { passed: 97, failed: 1, question: 0, error: 2, not_run: 0 },
  wall_seconds: 60,
  per_minute: 100,
  mean_seconds: 0.6,
  p95_seconds: 0.9,
  match_rate: 0.9898,
  tokens: {},
  problems: [{ n: 4, name: "느린 도구", status: "error", reason: "시간 초과" }],
  ...changes,
});
const batch = (changes: Partial<Batch> = {}): Batch => ({
  id: "b",
  kind: "mock",
  status: "done",
  reason: null,
  created_at: "2026-12-24T00:00:00",
  groups: [group(), group({ concurrency: 5 })],
  skipped_tests: [],
  differences: [],
  ...changes,
});

const run = async (request: () => Promise<unknown>) => {
  await request();
  return true;
};

describe("VersionList", () => {
  it("goes back to an earlier version only after a confirmation", async () => {
    const use = vi.spyOn(harnessApi, "useVersion").mockResolvedValue({});
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
    render(<VersionList versions={versions} act={run} onStart={vi.fn()} />);
    const back = screen.getByText("이 버전으로 되돌리기");
    await userEvent.click(back);
    expect(use).not.toHaveBeenCalled();
    await userEvent.click(back);
    expect(use).toHaveBeenCalledWith("v1");
    expect(confirm.mock.calls[0][0]).toContain("자동 실행");
  });

  it("downloads an export only after the findings were looked at", async () => {
    const review = [{ file: "f", kind: "실제 파일에 있는 값", text: "한빛상사" }];
    vi.spyOn(harnessApi, "checkExport").mockResolvedValue(check({ review }));
    render(<VersionList versions={versions} act={run} onStart={vi.fn()} />);
    await userEvent.click(screen.getAllByText("내보내기")[0]);
    await screen.findByText("한빛상사");
    const button = screen.getByText("내려받기") as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    await userEvent.click(screen.getByRole("checkbox"));
    expect(button.disabled).toBe(false);
  });

  it("shows the new findings when the download is refused", async () => {
    const found = (text: string) => check({ review: [{ file: "f", kind: "실제 파일에 있는 값", text }], seen: text });
    vi.spyOn(harnessApi, "checkExport").mockResolvedValueOnce(found("한빛상사")).mockResolvedValue(found("두리물산"));
    const refusal = new Response(JSON.stringify({ detail: "검사 결과를 먼저 확인해 주세요." }), { status: 409 });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(refusal);
    let said = "";
    const refused = (request: () => Promise<unknown>) =>
      request().then(
        () => true,
        (err: Error) => {
          said = err.message;
          return false;
        }
      );
    render(<VersionList versions={versions} act={refused} onStart={vi.fn()} />);
    await userEvent.click(screen.getAllByText("내보내기")[0]);
    await userEvent.click(await screen.findByRole("checkbox"));
    await userEvent.click(screen.getByText("내려받기"));
    await screen.findByText("두리물산");
    expect(said).toBe("검사 결과를 먼저 확인해 주세요.");
    expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(false);
  });

  it("offers no download when a credential was found", async () => {
    const blocked = [{ file: "tools/a.py", kind: "API 키나 토큰", text: "" }];
    vi.spyOn(harnessApi, "checkExport").mockResolvedValue(check({ blocked }));
    render(<VersionList versions={versions} act={run} onStart={vi.fn()} />);
    await userEvent.click(screen.getAllByText("내보내기")[0]);
    expect((await screen.findByRole("alert")).textContent).toContain("tools/a.py");
    expect(screen.queryByText("내려받기")).toBeNull();
  });

  it("does not call an export clean when only common words were found", async () => {
    vi.spyOn(harnessApi, "checkExport").mockResolvedValue(check({ review: [], words: ["삼성", "상태"] }));
    render(<VersionList versions={versions} act={run} onStart={vi.fn()} />);
    await userEvent.click(screen.getAllByText("내보내기")[0]);
    await screen.findByText("삼성, 상태");
    expect(screen.queryByText(/찾지 못했습니다/)).toBeNull();
    expect((screen.getByText("내려받기") as HTMLButtonElement).disabled).toBe(true);
    await userEvent.click(screen.getByRole("checkbox"));
    expect((screen.getByText("내려받기") as HTMLButtonElement).disabled).toBe(false);
  });
});

describe("BatchPanel", () => {
  it("shows mock results apart from the real model, and what was not run", async () => {
    const limited = batch({
      id: "l",
      kind: "live",
      status: "limited",
      reason: "사용 한도에 도달했습니다.",
      groups: [
        group({
          planned: 5,
          counts: { passed: 2, failed: 0, question: 0, error: 0, not_run: 3 },
          tokens: { input_tokens: 10, cache_read_input_tokens: 1000, output_tokens: 7 },
          problems: [],
        }),
      ],
    });
    vi.spyOn(harnessApi, "batches").mockResolvedValue([limited, batch({ skipped_tests: ["보류 질문"] })]);
    render(<BatchPanel harnessId="h" versions={versions} />);
    await screen.findByText(/남은 요청 3건은 실행하지 않았습니다/);
    expect(screen.getByText("1,010 / 7")).toBeTruthy();
    expect(screen.getByText(/기록이 없어 뺀 테스트: 보류 질문/)).toBeTruthy();
    expect(screen.getByText(/모델 성능이 아닙니다/)).toBeTruthy();
    expect(screen.getAllByText("99%")).toHaveLength(3);
    expect(screen.getAllByText(/느린 도구/)).toHaveLength(2);
  });

  it("asks before it spends the subscription, and compares with the other version", async () => {
    vi.spyOn(harnessApi, "batches").mockResolvedValue([]);
    const start = vi.spyOn(harnessApi, "startBatch").mockResolvedValue(batch());
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(<BatchPanel harnessId="h" versions={[versions[0], version(1, { tests: 5 })]} />);
    await userEvent.click(screen.getByText("실제 모델 5건"));
    expect(start).not.toHaveBeenCalled();
    await userEvent.click(screen.getByText("모의 100건 (모델 없음)"));
    expect(start).toHaveBeenLastCalledWith("mock", "v2", undefined);
    expect(confirm).toHaveBeenCalledTimes(1);
    confirm.mockReturnValue(true);
    await userEvent.click(screen.getByText("다른 버전과 비교"));
    expect(start).toHaveBeenLastCalledWith("compare", "v2", "v1");
    expect(confirm.mock.calls[0][0]).toContain("5건");
    expect(confirm.mock.calls[1][0]).toContain("최대 14건");
  });

  it("drops a load error after the next good load, but keeps why a request failed", async () => {
    vi.useFakeTimers();
    try {
      vi.spyOn(harnessApi, "batches").mockRejectedValueOnce(new Error("연결 끊김")).mockResolvedValue([]);
      vi.spyOn(harnessApi, "startBatch").mockRejectedValue(new Error("진행 중인 작업이 있음"));
      render(<BatchPanel harnessId="h" versions={versions} />);
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(screen.getByRole("alert").textContent).toBe("연결 끊김");
      await act(() => vi.advanceTimersByTimeAsync(16000));
      expect(screen.queryByRole("alert")).toBeNull();
      fireEvent.click(screen.getByText("모의 100건 (모델 없음)"));
      await act(() => vi.advanceTimersByTimeAsync(16000));
      expect(screen.getByRole("alert").textContent).toBe("진행 중인 작업이 있음");
    } finally {
      vi.useRealTimers();
    }
  });

  it("lists what came out differently", async () => {
    const side = { status: "passed" as const, reason: "", actual: { t: [["가", 1]] } };
    const differences = [{ name: "보류 건", old: side, new: { ...side, status: "failed" as const, reason: "값이 다름" } }];
    const compared = batch({ kind: "compare", groups: [group({ version: 1 }), group()], differences, skipped_tests: ["주간"] });
    vi.spyOn(harnessApi, "batches").mockResolvedValue([compared]);
    render(<BatchPanel harnessId="h" versions={versions} />);
    await screen.findByText("달라진 결과 1건");
    expect(screen.getByText(/버전 2: 실패 값이 다름/)).toBeTruthy();
    expect(screen.getByText(/뺀 테스트: 주간/)).toBeTruthy();
  });
});

describe("an unfinished comparison", () => {
  it("does not say that the results are the same", async () => {
    const none = { passed: 0, failed: 0, question: 0, error: 0, not_run: 5 };
    const groups = [group({ version: 1 }), group({ planned: 5, counts: none, problems: [] })];
    vi.spyOn(harnessApi, "batches").mockResolvedValue([batch({ kind: "compare", status: "limited", reason: "한도", groups })]);
    render(<BatchPanel harnessId="h" versions={versions} />);
    await screen.findByText(/비교가 완전하지 않습니다/);
    expect(screen.queryByText(/결과가 같습니다/)).toBeNull();
  });
});

const event = (id: number, kind: string, run_id: string, data: Record<string, unknown> = {}): HarnessEvent => ({
  id,
  kind,
  run_id,
  data,
  created_at: "",
});

describe("RunPanel", () => {
  it("shows the steps of the last run and an approval that waits", () => {
    const events = [
      event(1, "build_step", "r1", { text: "옛 단계" }),
      event(2, "tool_started", "r2", { tool: "save_result" }),
      event(3, "approval_requested", "r2", { approval_id: "a", tool: "save_result", target: "r.json", reason: "이미 있는 파일" }),
    ];
    const { rerender } = render(<RunPanel events={events} running={false} />);
    expect(screen.queryByText("옛 단계")).toBeNull();
    expect(screen.getByText("결과 저장")).toBeTruthy();
    expect(screen.getByText("이미 있는 파일")).toBeTruthy();
    rerender(<RunPanel events={[...events, event(4, "approval_decided", "r2", { status: "denied" })]} running={false} />);
    expect(screen.queryByText("승인 요청")).toBeNull();
  });
});

describe("HarnessSidebar", () => {
  it("asks for the status only once while it keeps refreshing", async () => {
    vi.useFakeTimers();
    try {
      const status = vi
        .spyOn(harnessApi, "status")
        .mockResolvedValue({ enabled: true, ready: true, model: "m", problems: [] });
      const list = vi.spyOn(harnessApi, "harnesses").mockResolvedValue([]);
      vi.spyOn(harnessApi, "chats").mockResolvedValue([]);
      vi.spyOn(harnessApi, "hooks").mockResolvedValue([]);
      render(<HarnessSidebar />);
      await act(() => vi.advanceTimersByTimeAsync(35000));
      expect(list).toHaveBeenCalledTimes(4);
      expect(status).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("groups versions, skills, hooks and history under each harness", async () => {
    const chat = (id: string, changes: Partial<HarnessChat>) =>
      ({ id, mode: "work", title: id, running: false, hook: null, harness_id: "h", ...changes }) as HarnessChat;
    vi.spyOn(harnessApi, "status").mockResolvedValue({ enabled: true, ready: true, model: "m", problems: [] });
    vi.spyOn(harnessApi, "harnesses").mockResolvedValue(versions);
    vi.spyOn(harnessApi, "chats").mockResolvedValue([
      chat("c1", { title: "12월 집계" }),
      chat("c2", { title: "새 업무", mode: "build", harness_id: null }),
    ]);
    vi.spyOn(harnessApi, "hooks").mockResolvedValue([
      { harness_id: "h", key: "monday", title: "월요일 집계", state: "active" } as lib.HookItem,
    ]);
    render(<HarnessSidebar />);
    await screen.findByText("weekly_sum");
    expect(screen.getByText(/버전 2/).textContent).toContain("사용 중");
    expect(screen.getByText("월요일 집계").parentElement?.textContent).toContain("켜짐");
    await waitFor(() => expect(screen.getByText("12월 집계").closest("a")?.getAttribute("aria-current")).toBe("page"));
    expect(screen.getByText("만드는 중인 대화").parentElement?.textContent).toContain("새 업무");
  });
});

describe("HarnessChatPage", () => {
  it("clears the error of the second request once it works again", async () => {
    vi.spyOn(harnessApi, "chat").mockResolvedValue({ id: "c1", mode: "build", title: "t" } as HarnessChat);
    const page = { events: [], running: false };
    const events = vi.spyOn(harnessApi, "events").mockResolvedValue(page);
    const build = vi
      .spyOn(harnessApi, "build")
      .mockRejectedValueOnce(new Error("끊김"))
      .mockReturnValue(new Promise(() => {}));
    vi.useFakeTimers();
    const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
    render(<HarnessChatPage params={{ id: "c1" }} />);
    await wait(0);
    expect(screen.getByRole("alert")).toHaveTextContent("끊김");

    build.mockResolvedValue({ phase: "idle", tests: [], proposals: [], assumptions: [], blockers: [] } as never);
    events.mockResolvedValue({ ...page, running: true });
    await wait(5000);
    expect(build).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).toBeNull();
    vi.useRealTimers();
  });
});

describe("useHarnessChat", () => {
  afterEach(() => vi.useRealTimers());

  it("clears a connection error by itself once polling works again, but keeps other errors", async () => {
    vi.useFakeTimers();
    vi.spyOn(harnessApi, "chat").mockResolvedValue({ id: "c1" } as HarnessChat);
    const events = vi
      .spyOn(harnessApi, "events")
      .mockRejectedValueOnce(new Error("끊김"))
      .mockResolvedValue({ events: [], running: false });
    const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
    const { result } = renderHook(() => useHarnessChat("c1"));
    await wait(0);
    expect(result.current.error).toBe("끊김");
    await wait(5000);
    expect(events).toHaveBeenCalledTimes(2);
    expect(result.current.error).toBe("");

    await act(async () => {
      await result.current.act(() => Promise.reject(new Error("거절")));
    });
    await wait(5000);
    expect(events).toHaveBeenCalledTimes(4);
    expect(result.current.error).toBe("거절");
  });

  it("loads the chat later when the first try failed", async () => {
    vi.useFakeTimers();
    const load = vi
      .spyOn(harnessApi, "chat")
      .mockRejectedValueOnce(new Error("끊김"))
      .mockResolvedValue({ id: "c1" } as HarnessChat);
    vi.spyOn(harnessApi, "events").mockResolvedValue({ events: [], running: false });
    const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
    const { result } = renderHook(() => useHarnessChat("c1"));
    await wait(0);
    expect([result.current.error, result.current.chat]).toEqual(["끊김", null]);
    await wait(5000);
    expect([result.current.error, result.current.chat?.id]).toEqual(["", "c1"]);
    await wait(5000);
    expect(load).toHaveBeenCalledTimes(2);
  });
});
