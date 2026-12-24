// Types and requests for the personal agent harness builder

import { apiFetch } from "./api";
import { getAccessToken } from "./auth";

const API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const BASE = "/api/v1/harness";

export type Cell = string | number | null;
export type Tables = Record<string, Cell[][]>;

export interface HarnessStatus {
  enabled: boolean;
  ready: boolean;
  model: string | null;
  problems: string[];
}

export interface HarnessChat {
  id: string;
  mode: "build" | "work";
  title: string;
  version_id: string | null;
  input_dir: string | null;
  running: boolean;
  /** Title of the hook that started this chat, if any. */
  hook: string | null;
  updated_at: string;
  /** Only in the list. A build chat has none until its harness is approved. */
  harness_id?: string | null;
}

/** One approved version. Every version of a harness has the same `id`. */
export interface HarnessItem {
  id: string;
  title: string;
  /** The version for new work. Going back changes only this. */
  current: boolean;
  base_version: number | null;
  /** Skills of the version in use; empty for the others. */
  skills: { name: string; description: string }[];
  version_id: string;
  version: number;
  approved_at: string;
  tests: number;
}

export interface HarnessEvent {
  id: number;
  run_id: string | null;
  kind: string;
  data: Record<string, unknown>;
  created_at: string;
}

export interface OutputTable {
  name: string;
  description: string;
  columns: { name: string; type: "text" | "integer" | "number"; description: string }[];
}

export type TestStatus = "passed" | "failed" | "question" | "error";

export interface BuildTest {
  id: string;
  name: string;
  author: "model" | "user";
  request: string;
  files: { name: string; content: string; encoding: string }[];
  expect: "result" | "question";
  expected: Tables;
  status: TestStatus;
  reason: string;
  actual: Tables | null;
  seconds: number | null;
  confirmed_by_user: boolean;
  doubt: string | null;
  from_base: boolean;
}

export interface Proposal {
  id: string;
  kind: "skill" | "schedule" | "after_run";
  title: string;
  description: string;
  rules: string[];
  request: string;
  when?: string;
  /** The user's own words about this work, or empty when it comes from the history. */
  asked: string;
  in_draft: boolean;
  /** The user asked for a change to what the draft has. */
  changed?: boolean;
  /** Set when it changes something that exists: tests of the old version that go away. */
  replaces?: string[];
  evidence: { date: string; request: string }[];
}

export interface HookRun {
  id: string;
  due_at: string;
  status: string;
  reason: string | null;
  chat_id: string | null;
  can_rerun: boolean;
  /** Also true for a hook that is off, so that old runs can be put aside. */
  can_skip: boolean;
}

export interface HookItem {
  harness_id: string;
  harness_title: string;
  key: string;
  kind: "schedule" | "after_run";
  title: string;
  request: string;
  when: string;
  problem: string | null;
  version: number;
  version_id: string;
  state: "off" | "active" | "paused";
  hook_id: string | null;
  input_dir: string | null;
  next_run_at: string | null;
  timezone: string;
  current_version: number;
  /** The version in use, when the hook runs on another one and that version has it too. */
  move_to: { version: number; version_id: string } | null;
  runs: HookRun[];
}

export interface BuildView {
  phase: string;
  assumptions: { text: string; confirmed: boolean }[];
  approved_version: string | null;
  changes: string;
  version: number;
  base_version: number | null;
  proposals: Proposal[];
  can_restore: boolean;
  added: {
    skills: string[];
    tools: string[];
    hooks: string[];
    changed: string[];
    tests_removed: string[];
    tests_changed: string[];
  } | null;
  harness: {
    title: string;
    summary: string;
    inputs: string;
    model: string;
    instructions: string;
    rules: string[];
    outputs: OutputTable[];
    tools: { name: string; description: string; code: string }[];
    skills: { name: string; description: string; body: string }[];
    hooks: { id: string; kind: string; title: string; request: string; when: string }[];
    permissions: { allow: string[]; ask: string[]; deny: string[] };
  } | null;
  tests: BuildTest[];
  blockers: string[];
}

export type BatchKind = "mock" | "live" | "compare";

export interface BatchGroup {
  version: number;
  concurrency: number;
  planned: number;
  /** Always adds up to `planned`. */
  counts: Record<TestStatus | "not_run", number>;
  wall_seconds: number;
  per_minute: number | null;
  mean_seconds: number | null;
  p95_seconds: number | null;
  match_rate: number | null;
  tokens: Record<string, number>;
  problems: { n: number; name: string; status: TestStatus; reason: string }[];
}

interface BatchSide {
  status: TestStatus;
  reason: string;
  actual: Tables | null;
}

export interface Batch {
  id: string;
  kind: BatchKind;
  status: "running" | "done" | "limited" | "stopped" | "cancelled" | "interrupted" | "failed";
  reason: string | null;
  created_at: string;
  groups: BatchGroup[];
  /** Tests that could not be compared, or that have no recording to send again. */
  skipped_tests: string[];
  differences: { name: string; old: BatchSide; new: BatchSide }[];
}

interface Finding {
  file: string;
  kind: string;
  text: string;
}

/** What was found in an export. `seen` names exactly this list. */
export interface ExportCheck {
  name: string;
  left_out: number;
  blocked: Finding[];
  review: Finding[];
  unchecked: string[];
  /** Column names and two-letter words that are also in the input files. */
  words: string[];
  seen: string;
}

export interface WorkHarness {
  title: string;
  summary: string;
  inputs: string;
  model: string;
  rules: string[];
  assumptions: string[];
  outputs: OutputTable[];
  skills: { name: string; description: string }[];
  harness_id: string;
}

const send = (method: string, body?: unknown): RequestInit => ({
  method,
  ...(body === undefined ? {} : { body: JSON.stringify(body) }),
});

export const harnessApi = {
  status: () => apiFetch<HarnessStatus>(`${BASE}/status`),
  harnesses: () => apiFetch<HarnessItem[]>(`${BASE}/harnesses`),
  chats: () => apiFetch<HarnessChat[]>(`${BASE}/chats`),
  chat: (id: string) => apiFetch<HarnessChat>(`${BASE}/chats/${id}`),
  createChat: (mode: "build" | "work", versionId?: string) =>
    apiFetch<HarnessChat>(`${BASE}/chats`, send("POST", { mode, version_id: versionId ?? null })),
  events: (id: string, after: number) =>
    apiFetch<{ running: boolean; events: HarnessEvent[] }>(
      `${BASE}/chats/${id}/events?after=${after}`
    ),
  linkFolder: (id: string, path: string) =>
    apiFetch<{ input_dir: string }>(`${BASE}/chats/${id}/folder`, send("PUT", { path })),
  sendMessage: (id: string, text: string) =>
    apiFetch(`${BASE}/chats/${id}/messages`, send("POST", { text })),
  cancel: (id: string) => apiFetch(`${BASE}/chats/${id}/cancel`, send("POST")),
  decide: (id: string, approvalId: string, approve: boolean) =>
    apiFetch(`${BASE}/chats/${id}/approvals/${approvalId}`, send("POST", { approve })),
  build: (id: string) => apiFetch<BuildView>(`${BASE}/chats/${id}/build`),
  confirm: (id: string, text: string, confirmed: boolean) =>
    apiFetch(`${BASE}/chats/${id}/build/assumptions`, send("PUT", { text, confirmed })),
  addExample: (
    id: string,
    example: { request: string; expected: Tables; files: { name: string; data: string }[] }
  ) => apiFetch(`${BASE}/chats/${id}/build/examples`, send("POST", example)),
  removeExample: (id: string, testId: string) =>
    apiFetch(`${BASE}/chats/${id}/build/examples/${testId}`, send("DELETE")),
  correctAnswer: (id: string, testId: string, expected: Tables) =>
    apiFetch(`${BASE}/chats/${id}/build/tests/${testId}/answer`, send("PUT", { expected })),
  fix: (id: string) => apiFetch(`${BASE}/chats/${id}/build/fix`, send("POST")),
  approve: (id: string) =>
    apiFetch<{ version_id: string }>(`${BASE}/chats/${id}/build/approve`, send("POST")),
  improve: (harnessId: string, text = "") =>
    apiFetch<HarnessChat>(`${BASE}/harnesses/${harnessId}/improve`, send("POST", { text })),
  chooseProposals: (id: string, chosen: string[]) =>
    apiFetch(`${BASE}/chats/${id}/build/proposals`, send("POST", { chosen })),
  restoreDraft: (id: string) => apiFetch(`${BASE}/chats/${id}/build/restore`, send("POST")),
  hooks: (harnessId?: string) =>
    apiFetch<HookItem[]>(`${BASE}/hooks${harnessId ? `?harness_id=${harnessId}` : ""}`),
  activateHook: (versionId: string, key: string, folder: string | null) =>
    apiFetch(`${BASE}/hooks`, send("POST", { version_id: versionId, key, folder })),
  changeHook: (id: string, action: "pause" | "resume" | "release") =>
    apiFetch(`${BASE}/hooks/${id}`, send("PUT", { action })),
  decideHookRun: (id: string, rerun: boolean) =>
    apiFetch(`${BASE}/hook-runs/${id}`, send("POST", { rerun })),
  workHarness: (id: string) => apiFetch<WorkHarness>(`${BASE}/chats/${id}/harness`),
  result: (id: string, resultId: string) =>
    apiFetch<Tables>(`${BASE}/chats/${id}/results/${resultId}`),
  useVersion: (versionId: string) => apiFetch(`${BASE}/versions/${versionId}/use`, send("POST")),
  checkExport: (versionId: string) =>
    apiFetch<ExportCheck>(`${BASE}/versions/${versionId}/export/check`),
  batches: (harnessId: string) => apiFetch<Batch[]>(`${BASE}/harnesses/${harnessId}/batches`),
  startBatch: (kind: BatchKind, versionId: string, otherVersionId?: string) =>
    apiFetch<Batch>(
      `${BASE}/batches`,
      send("POST", { kind, version_id: versionId, other_version_id: otherVersionId ?? null })
    ),
  cancelBatch: (id: string) => apiFetch(`${BASE}/batches/${id}/cancel`, send("POST")),
};

export const downloadResult = (chatId: string, filename: string) =>
  download(`/chats/${chatId}/files/${encodeURIComponent(filename)}`, filename);

export const downloadExport = (versionId: string, check: ExportCheck) =>
  download(`/versions/${versionId}/export?seen=${check.seen}`, `${check.name}.zip`);

async function download(path: string, filename: string): Promise<void> {
  const response = await fetch(`${API_URL}${BASE}${path}`, {
    headers: { Authorization: `Bearer ${getAccessToken() ?? ""}` },
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => null))?.detail;
    throw new Error(typeof detail === "string" ? detail : "파일을 내려받지 못했습니다.");
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

/** Read a picked file byte for byte, so its original encoding reaches the test. */
export async function fileToBase64(file: File): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let text = "";
  bytes.forEach((byte) => (text += String.fromCharCode(byte)));
  return btoa(text);
}

/** Shown where a folder is linked: hidden files are not listed, but a generated tool can open them. */
export const FOLDER_NOTICE =
  "만든 도구는 숨김 파일(.env 등)과 하위 폴더까지 이 폴더 전체를 읽을 수 있습니다. 업무에 쓸 파일만 모은 폴더를 연결하세요.";

/** Turn what the user typed into a table cell. Returns undefined when it does not fit. */
export function parseCell(raw: string, type: "text" | "integer" | "number"): Cell | undefined {
  const text = raw.trim();
  if (text === "") return null;
  if (type === "text") return text;
  const value = Number(text.replace(/,/g, ""));
  if (!Number.isFinite(value) || (type === "integer" && !Number.isInteger(value))) return undefined;
  // A larger whole number would be sent with other last digits than the user typed.
  if (Number.isInteger(value) && !Number.isSafeInteger(value)) return undefined;
  return value;
}

/** The approval request that still waits for an answer, if any. */
export function pendingApproval(events: HarnessEvent[]): string | null {
  let pending: string | null = null;
  for (const event of events) {
    if (event.kind === "approval_requested") pending = String(event.data.approval_id);
    if (event.kind === "approval_decided" || event.kind === "user_message") pending = null;
    if (event.kind === "run_failed" && event.data.status === "expired") pending = null;
  }
  return pending;
}
