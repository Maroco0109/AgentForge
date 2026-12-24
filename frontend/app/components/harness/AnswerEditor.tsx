"use client";

import { useState } from "react";
import { parseCell, type OutputTable, type Tables } from "@/lib/harness";

interface AnswerEditorProps {
  outputs: OutputTable[];
  initial?: Tables;
  submitLabel: string;
  disabled?: boolean;
  allowEmpty?: boolean;
  onSubmit: (tables: Tables) => void;
  onCancel?: () => void;
}

const blank = (table: OutputTable) => table.columns.map(() => "");

/** A small table editor for an answer the user already knows. */
export default function AnswerEditor({
  outputs,
  initial,
  submitLabel,
  disabled,
  allowEmpty,
  onSubmit,
  onCancel,
}: AnswerEditorProps) {
  const [cells, setCells] = useState<Record<string, string[][]>>(() =>
    Object.fromEntries(
      outputs.map((table, i) => {
        const rows = (initial?.[table.name] ?? []).map((row) =>
          row.map((cell) => (cell === null ? "" : String(cell)))
        );
        return [table.name, rows.length || i > 0 ? rows : [blank(table)]];
      })
    )
  );
  const [error, setError] = useState("");

  const setRows = (name: string, rows: string[][]) => setCells((old) => ({ ...old, [name]: rows }));

  const submit = () => {
    const tables: Tables = {};
    for (const table of outputs) {
      tables[table.name] = [];
      for (const row of cells[table.name]) {
        if (row.every((cell) => cell.trim() === "")) continue;
        const parsed = row.map((cell, i) => parseCell(cell, table.columns[i].type));
        const bad = parsed.findIndex((cell) => cell === undefined);
        if (bad >= 0) {
          const long = /^-?[\d,]{16,}$/.test(row[bad].trim());
          const why = long
            ? "숫자가 너무 깁니다. 이 열을 글자로 다루도록 채팅으로 요청해 주세요"
            : "숫자를 입력해 주세요";
          setError(`'${table.columns[bad].name}': ${why} (${row[bad]})`);
          return;
        }
        tables[table.name].push(parsed as (string | number | null)[]);
      }
    }
    if (!allowEmpty && Object.values(tables).every((rows) => rows.length === 0)) {
      setError("정답을 한 줄 이상 입력해 주세요.");
      return;
    }
    setError("");
    onSubmit(tables);
  };

  return (
    <div className="space-y-3">
      {outputs.map((table) => (
        <div key={table.name}>
          <p className="mb-1 text-xs text-gray-400">{table.description || table.name}</p>
          <ul className="mb-2 space-y-0.5 text-xs text-gray-500">
            {table.columns
              .filter((column) => column.description)
              .map((column) => (
                <li key={column.name}>
                  <span className="text-gray-400">{column.name}</span>: {column.description}
                </li>
              ))}
          </ul>
          <div className="space-y-1">
            {cells[table.name].map((row, i) => (
              <div key={i} className="flex gap-1">
                {table.columns.map((column, j) => (
                  <input
                    key={column.name}
                    value={row[j] ?? ""}
                    aria-label={`${table.name} ${i + 1}행 ${column.name}`}
                    placeholder={column.name}
                    inputMode={column.type === "text" ? "text" : "decimal"}
                    onChange={(e) =>
                      setRows(
                        table.name,
                        cells[table.name].map((old, k) =>
                          k === i ? old.map((cell, m) => (m === j ? e.target.value : cell)) : old
                        )
                      )
                    }
                    className="min-w-0 flex-1 rounded border border-gray-700 bg-gray-950 px-2 py-1 text-xs text-gray-100 focus:border-primary-500 focus:outline-none"
                  />
                ))}
                <button
                  type="button"
                  aria-label={`${table.name} ${i + 1}행 지우기`}
                  onClick={() => setRows(table.name, cells[table.name].filter((_, k) => k !== i))}
                  className="px-2 text-gray-500 hover:text-red-400"
                >
                  ×
                </button>
              </div>
            ))}
          </div>
          <button
            type="button"
            onClick={() => setRows(table.name, [...cells[table.name], blank(table)])}
            className="mt-1 text-xs text-primary-400 hover:text-primary-300"
          >
            + 행 추가
          </button>
          {cells[table.name].length === 0 && (
            <span className="ml-2 text-xs text-gray-500">해당 없음으로 둡니다.</span>
          )}
        </div>
      ))}
      {error && (
        <p role="alert" className="text-xs text-red-400">
          {error}
        </p>
      )}
      <div className="flex gap-2">
        <button
          type="button"
          onClick={submit}
          disabled={disabled}
          className="rounded bg-primary-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-primary-700 disabled:bg-gray-700"
        >
          {submitLabel}
        </button>
        {onCancel && (
          <button
            type="button"
            onClick={onCancel}
            className="px-3 py-1.5 text-xs text-gray-400 hover:text-gray-200"
          >
            닫기
          </button>
        )}
      </div>
    </div>
  );
}
