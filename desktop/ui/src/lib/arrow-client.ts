import { DataType, tableFromArrays, tableFromIPC, tableToIPC } from "apache-arrow";

export interface DecodedArrowDataset {
  queryId: string;
  columns: string[];
  rows: Record<string, unknown>[];
  byteLength: number;
  decodeTimeMs: number;
}

/**
 * Decode an Apache Arrow Decimal128 little-endian two's complement Uint32Array
 * into a JS number scaled by 10^-scale.
 */
export function decodeArrowDecimal(
  words: Uint32Array,
  scale: number
): number {
  let acc = 0n;
  for (let i = words.length - 1; i >= 0; i--) {
    acc = (acc << 32n) | BigInt(words[i] >>> 0);
  }
  const bitWidth = BigInt(words.length * 32);
  const signBit = 1n << (bitWidth - 1n);
  if ((acc & signBit) !== 0n) {
    acc -= 1n << bitWidth;
  }
  return Number(acc) / Math.pow(10, scale);
}

function normalizeArrowCell(val: unknown, fieldType: DataType): unknown {
  if (val === null || val === undefined) {
    return null;
  }
  if (DataType.isDecimal(fieldType)) {
    if (val instanceof Uint32Array) {
      return decodeArrowDecimal(val, fieldType.scale);
    }
    if (typeof val === "bigint") {
      return Number(val) / Math.pow(10, fieldType.scale);
    }
  }
  if (DataType.isDate(fieldType)) {
    const dt = val instanceof Date ? val : new Date(Number(val));
    if (!Number.isNaN(dt.getTime())) {
      return dt.toISOString().slice(0, 10);
    }
  }
  if (DataType.isTimestamp(fieldType)) {
    const dt = val instanceof Date ? val : new Date(Number(val));
    if (!Number.isNaN(dt.getTime())) {
      return dt.toISOString();
    }
  }
  if (typeof val === "bigint") {
    return Number(val);
  }
  if (val instanceof Date && !Number.isNaN(val.getTime())) {
    return val.toISOString().slice(0, 10);
  }
  return val;
}

/**
 * Decode raw Apache Arrow IPC stream bytes directly into lightweight row objects in <5ms.
 */
export function decodeArrowIPCStream(
  ipcBytes: Uint8Array,
  queryId = "q_arrow"
): DecodedArrowDataset {
  const start = performance.now();
  const table = tableFromIPC(ipcBytes);
  const fields = table.schema.fields;
  const columns = fields.map((f) => f.name);
  const rows: Record<string, unknown>[] = [];

  const numRows = table.numRows;
  const colVectors = fields.map((_, idx) => table.getChildAt(idx));

  for (let r = 0; r < numRows; r++) {
    const obj: Record<string, unknown> = {};
    for (let c = 0; c < columns.length; c++) {
      const raw = colVectors[c]?.get(r);
      obj[columns[c]] = normalizeArrowCell(raw, fields[c].type);
    }
    rows.push(obj);
  }

  return {
    queryId,
    columns,
    rows,
    byteLength: ipcBytes.byteLength,
    decodeTimeMs: Number((performance.now() - start).toFixed(2)),
  };
}

/**
 * Encode plain JS row objects into an Apache Arrow IPC binary stream (`Uint8Array`).
 * Used by tests and standalone dev previews so every component always consumes genuine Arrow IPC streams.
 */
export function encodeRowsToArrowIPC(
  rows: Record<string, unknown>[],
  columnOrder?: string[]
): Uint8Array {
  const cols =
    columnOrder && columnOrder.length > 0
      ? columnOrder
      : rows.length > 0
      ? Object.keys(rows[0])
      : [];

  const arrays: Record<string, unknown[]> = {};
  for (const col of cols) {
    arrays[col] = rows.map((r) => {
      const v = r[col];
      return v === undefined ? null : v;
    });
  }

  const arrowTable = tableFromArrays(arrays);
  return tableToIPC(arrowTable, "stream");
}

/**
 * Fetch zero-copy Apache Arrow RecordBatches over the custom Wry `arrow://<query_id>` protocol.
 */
export async function fetchArrowDataset(
  queryId: string,
  fallbackRows?: Record<string, unknown>[],
  fallbackColumns?: string[]
): Promise<DecodedArrowDataset> {
  const encodedId = encodeURIComponent(queryId);
  let response: Response | null = null;
  try {
    response = await fetch(`arrow://${encodedId}`);
  } catch (err) {
    if (err instanceof TypeError) {
      try {
        response = await fetch(`http://arrow.localhost/${encodedId}`);
      } catch {
        // Fall through to original error / fallbackRows handling below
      }
    }
    if (response === null && fallbackRows === undefined) {
      throw err instanceof Error
        ? err
        : new Error(`Failed to fetch dataset for ${queryId}`);
    }
  }

  if (response !== null) {
    if (response.ok) {
      const buf = await response.arrayBuffer();
      return decodeArrowIPCStream(new Uint8Array(buf), queryId);
    }
    if (fallbackRows === undefined) {
      let detail = "";
      try {
        detail = await response.text();
      } catch {
        detail = "";
      }
      throw new Error(
        `Failed to load results from local data engine (HTTP ${response.status}${
          detail ? `: ${detail}` : ""
        }).`
      );
    }
  }

  const ipcBytes = encodeRowsToArrowIPC(fallbackRows ?? [], fallbackColumns);
  return decodeArrowIPCStream(ipcBytes, queryId);
}
