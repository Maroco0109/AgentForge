import type { Cell, OutputTable, Tables } from "@/lib/harness";

// The default would round to three decimals and hide a difference from what is saved.
const EXACT = { maximumFractionDigits: 20 };

const show = (value: Cell) =>
  value === null ? "—" : typeof value === "number" ? value.toLocaleString("ko-KR", EXACT) : value;

interface ResultTablesProps {
  outputs: OutputTable[];
  tables: Tables;
}

export default function ResultTables({ outputs, tables }: ResultTablesProps) {
  return (
    <div className="space-y-3">
      {outputs.map((output) => {
        const rows = tables[output.name] ?? [];
        return (
          <div key={output.name} className="overflow-x-auto">
            <table className="w-full text-xs">
              <caption className="pb-1 text-left text-gray-500">
                {output.description || output.name}
              </caption>
              <thead>
                <tr className="border-b border-gray-700 text-gray-400">
                  {output.columns.map((column) => (
                    <th
                      key={column.name}
                      scope="col"
                      className={`px-2 py-1 font-medium ${column.type === "text" ? "text-left" : "text-right"}`}
                    >
                      {column.name}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.slice(0, 100).map((row, i) => (
                  <tr key={i} className="border-b border-gray-800 text-gray-200">
                    {row.map((cell, j) => (
                      <td
                        key={j}
                        className={`px-2 py-1 ${output.columns[j]?.type === "text" ? "text-left" : "text-right tabular-nums"}`}
                      >
                        {show(cell)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
            {rows.length === 0 && <p className="px-2 py-1 text-xs text-gray-500">해당 없음</p>}
            {rows.length > 100 && (
              <p className="px-2 py-1 text-xs text-gray-500">
                전체 {rows.length.toLocaleString("ko-KR")}행 중 100행만 표시합니다.
              </p>
            )}
          </div>
        );
      })}
    </div>
  );
}
