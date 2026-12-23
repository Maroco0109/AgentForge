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
  updated_at: string;
}

export interface HarnessItem {
  id: string;
  title: string;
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
}

export interface BuildView {
  phase: string;
  assumptions: { text: string; confirmed: boolean }[];
  approved_version: string | null;
  changes: string;
  harness: {
    title: string;
    summary: string;
    inputs: string;
    model: string;
    instructions: string;
    rules: string[];
    outputs: OutputTable[];
    tools: { name: string; description: string; code: string }[];
    permissions: { allow: string[]; ask: string[]; deny: string[] };
  } | null;
  tests: BuildTest[];
  blockers: string[];
}

export interface WorkHarness {
  title: string;
  summary: string;
  inputs: string;
  model: string;
  rules: string[];
  assumptions: string[];
  outputs: OutputTable[];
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
  workHarness: (id: string) => apiFetch<WorkHarness>(`${BASE}/chats/${id}/harness`),
  result: (id: string, resultId: string) =>
    apiFetch<Tables>(`${BASE}/chats/${id}/results/${resultId}`),
};

export async function downloadResult(chatId: string, filename: string): Promise<void> {
  const response = await fetch(
    `${API_URL}${BASE}/chats/${chatId}/files/${encodeURIComponent(filename)}`,
    { headers: { Authorization: `Bearer ${getAccessToken() ?? ""}` } }
  );
  if (!response.ok) throw new Error("파일을 내려받지 못했습니다.");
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

/** Turn what the user typed into a table cell. Returns undefined when it does not fit. */
export function parseCell(raw: string, type: "text" | "integer" | "number"): Cell | undefined {
  const text = raw.trim();
  if (text === "") return null;
  if (type === "text") return text;
  const value = Number(text.replace(/,/g, ""));
  if (!Number.isFinite(value) || (type === "integer" && !Number.isSafeInteger(value))) return undefined;
  return value;
}

/** The approval request that still waits for an answer, if any. */
export function pendingApproval(events: HarnessEvent[]): string | null {
  let pending: string | null = null;
  for (const event of events) {
    if (event.kind === "approval_requested") pending = String(event.data.approval_id);
    if (event.kind === "approval_decided" || event.kind === "user_message") pending = null;
  }
  return pending;
}
