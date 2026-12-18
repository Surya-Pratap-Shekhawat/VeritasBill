/**
 * A deliberately small Markdown reader for the dispute notice produced by
 * `backend/app/services/dispute_generator.py`: ATX headings, paragraphs (line breaks kept),
 * ordered / unordered lists, pipe tables with alignment rows, and `**bold**` inline runs.
 * It never rewrites text: every figure in the notice is displayed exactly as generated.
 */

export type Inline = { text: string; bold: boolean };

export type TableAlign = "left" | "right" | "center";

export type NoticeBlock =
  | { kind: "heading"; level: number; inline: Inline[] }
  | { kind: "paragraph"; lines: Inline[][] }
  | { kind: "list"; ordered: boolean; items: Inline[][] }
  | { kind: "table"; align: TableAlign[]; header: Inline[][]; rows: Inline[][][] };

/** Split `a **b** c` into runs. Unpaired `**` stays literal. */
export function parseInline(text: string): Inline[] {
  const runs: Inline[] = [];
  const pattern = /\*\*(.+?)\*\*/g;
  let last = 0;
  for (let match = pattern.exec(text); match; match = pattern.exec(text)) {
    if (match.index > last) runs.push({ text: text.slice(last, match.index), bold: false });
    runs.push({ text: match[1] ?? "", bold: true });
    last = match.index + match[0].length;
  }
  if (last < text.length) runs.push({ text: text.slice(last), bold: false });
  return runs;
}

/** Split a pipe-table row on unescaped `|`; `\|` inside a cell is a literal pipe. */
function splitRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "");
  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < trimmed.length; i += 1) {
    const char = trimmed[i];
    if (char === "\\" && trimmed[i + 1] === "|") {
      current += "|";
      i += 1;
    } else if (char === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += char;
    }
  }
  cells.push(current.trim());
  return cells;
}

function isAlignmentRow(cells: string[]): boolean {
  return cells.length > 0 && cells.every((cell) => /^:?-{2,}:?$/.test(cell));
}

function alignmentOf(cell: string): TableAlign {
  const left = cell.startsWith(":");
  const right = cell.endsWith(":");
  if (left && right) return "center";
  if (right) return "right";
  return "left";
}

const ORDERED = /^\s*\d+[.)]\s+(.*)$/;
const UNORDERED = /^\s*[-*]\s+(.*)$/;

export function parseNotice(markdown: string): NoticeBlock[] {
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  const blocks: NoticeBlock[] = [];
  let index = 0;

  while (index < lines.length) {
    const line = lines[index] ?? "";

    if (line.trim() === "" || /^\s*(-{3,}|\*{3,})\s*$/.test(line)) {
      index += 1;
      continue;
    }

    const heading = /^(#{1,6})\s+(.*)$/.exec(line);
    if (heading) {
      blocks.push({ kind: "heading", level: heading[1]?.length ?? 2, inline: parseInline(heading[2] ?? "") });
      index += 1;
      continue;
    }

    if (line.trimStart().startsWith("|")) {
      const tableLines: string[] = [];
      while (index < lines.length && (lines[index] ?? "").trimStart().startsWith("|")) {
        tableLines.push(lines[index] ?? "");
        index += 1;
      }
      const [headerLine, maybeAlign, ...rest] = tableLines.map(splitRow);
      const header = headerLine ?? [];
      const hasAlign = maybeAlign !== undefined && isAlignmentRow(maybeAlign);
      const bodyRows = hasAlign ? rest : [maybeAlign, ...rest].filter((row): row is string[] => row !== undefined);
      const align = header.map((_, column) => (hasAlign ? alignmentOf(maybeAlign[column] ?? "") : "left"));
      blocks.push({
        kind: "table",
        align,
        header: header.map(parseInline),
        rows: bodyRows.map((row) => header.map((_, column) => parseInline(row[column] ?? ""))),
      });
      continue;
    }

    const ordered = ORDERED.test(line);
    if (ordered || UNORDERED.test(line)) {
      const pattern = ordered ? ORDERED : UNORDERED;
      const items: Inline[][] = [];
      while (index < lines.length) {
        const current = lines[index] ?? "";
        const item = pattern.exec(current);
        if (item) {
          items.push(parseInline(item[1] ?? ""));
        } else if (current.trim() !== "" && /^\s{2,}\S/.test(current) && items.length > 0) {
          // Indented continuation of the previous item.
          const previous = items[items.length - 1] ?? [];
          previous.push({ text: ` ${current.trim()}`, bold: false });
        } else {
          break;
        }
        index += 1;
      }
      blocks.push({ kind: "list", ordered, items });
      continue;
    }

    const paragraph: Inline[][] = [];
    while (index < lines.length) {
      const current = lines[index] ?? "";
      if (
        current.trim() === "" ||
        /^#{1,6}\s/.test(current) ||
        current.trimStart().startsWith("|") ||
        ORDERED.test(current) ||
        UNORDERED.test(current)
      ) {
        break;
      }
      paragraph.push(parseInline(current.trim()));
      index += 1;
    }
    blocks.push({ kind: "paragraph", lines: paragraph });
  }

  return blocks;
}
