import { ValueFormat } from "../schemas/workspace-ui";

const currencyFormatter = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const integerFormatter = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 0,
});

const decimalFormatter = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

/**
 * Determine across an entire column of values whether a rate/percent column
 * is expressed as a 0..1 ratio (`max(|col|) <= 1.0`) or an already-scaled
 * 0..100 percentage (`max(|col|) > 1.0`).
 */
const ALREADY_PERCENT_COL_RE = /(?:^pct_|_pct$|_percent$|_pct_)/i;

export function detectColumnIsRatio(
  values: unknown[],
  columnName?: string
): boolean {
  if (columnName && ALREADY_PERCENT_COL_RE.test(columnName)) {
    return false;
  }
  let maxAbs = 0;
  let seenNumeric = false;
  for (const v of values) {
    if (v === null || v === undefined || v === "") continue;
    const n = typeof v === "number" ? v : Number(v);
    if (Number.isFinite(n)) {
      seenNumeric = true;
      const abs = Math.abs(n);
      if (abs > maxAbs) maxAbs = abs;
    }
  }
  return seenNumeric && maxAbs <= 1.0;
}

export function formatMetricValue(
  value: unknown,
  format: ValueFormat = "raw",
  isRatioScale?: boolean
): string {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  const num = typeof value === "number" ? value : Number(value);
  if (Number.isNaN(num)) {
    return String(value);
  }
  switch (format) {
    case "currency":
      return currencyFormatter.format(num);
    case "percent": {
      const shouldScale =
        isRatioScale !== undefined ? isRatioScale : Math.abs(num) <= 1.0 && num !== 0;
      const pct = shouldScale ? num * 100 : num;
      return `${decimalFormatter.format(pct)}%`;
    }
    case "integer":
      return integerFormatter.format(Math.round(num));
    case "decimal":
      return decimalFormatter.format(num);
    case "raw":
    default:
      return String(value);
  }
}

const ACRONYMS: Record<string, string> = {
  avg: "Average",
  gpa: "GPA",
  pct: "%",
  id: "ID",
  ela: "ELA",
  elpi: "ELPI",
  elpac: "ELPAC",
  sbac: "SBAC",
  cde: "CDE",
  frpm: "FRPM",
  ell: "ELL",
  dfs: "DFS",
  sed: "SED",
  swd: "SWD",
};

/**
 * Convert SQL column identifiers (e.g. `avg_su_suspension_rate_pct`) into
 * clean educator-facing labels (`Average Suspension Rate`).
 */
export function humanizeColumnLabel(colName: string): string {
  const parts = colName
    .split("_")
    .filter(Boolean)
    .map((p) => p.toLowerCase());
  const out: string[] = [];

  for (let i = 0; i < parts.length; i++) {
    const token = parts[i];
    const next = parts[i + 1];
    const prev = parts[i - 1];

    const isCdePrefix =
      (token === "su" && next?.startsWith("susp")) ||
      (token === "ca" && (next?.startsWith("chronic") || next?.startsWith("absent"))) ||
      (token === "ex" && next?.startsWith("expul")) ||
      (token === "en" && next?.startsWith("enroll")) ||
      (token === "hs" && (next?.startsWith("grad") || next?.startsWith("cohort") || next?.startsWith("drop"))) ||
      (token === "rs" && (next?.startsWith("rate") || next?.startsWith("status")));
    if (isCdePrefix) continue;
    if (token === "pct" && prev === "rate") continue;
    if (token === "label" && i === parts.length - 1 && prev === "category") continue;

    out.push(ACRONYMS[token] ?? token.charAt(0).toUpperCase() + token.slice(1));
  }

  return out.length > 0 ? out.join(" ") : colName;
}
