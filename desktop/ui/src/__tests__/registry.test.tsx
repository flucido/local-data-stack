import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import {
  ExecuteDuckDBQuerySchema,
  RenderWorkspaceUISchema,
  validateWorkspaceUISemantics,
} from "../schemas/workspace-ui";
import {
  decodeArrowDecimal,
  decodeArrowIPCStream,
  encodeRowsToArrowIPC,
  fetchArrowDataset,
} from "../lib/arrow-client";
import { PRESET_SCENARIOS, runPromptScenario } from "../lib/local-ai-provider";
import { App } from "../App";
import { WorkspaceRenderer } from "../components/registry/WorkspaceRenderer";

describe("Generative UI Canonical Registry & Arrow IPC Client", () => {
  afterEach(() => {
    // @ts-ignore ensure a mocked Wry bridge never leaks between tests
    delete window.sendRustRpc;
  });

  it("validates Hop 1 execute_duckdb_query and rejects mutating SQL", () => {
    const valid = ExecuteDuckDBQuerySchema.safeParse({
      tool: "execute_duckdb_query",
      arguments: {
        explanation: "Count students",
        sql: "SELECT COUNT(*) FROM main_core.dim_students",
      },
    });
    expect(valid.success).toBe(true);

    const invalid = ExecuteDuckDBQuerySchema.safeParse({
      tool: "execute_duckdb_query",
      arguments: {
        explanation: "Drop table",
        sql: "DROP TABLE main_core.dim_students",
      },
    });
    expect(invalid.success).toBe(false);
  });

  it("round-trips rows through Apache Arrow IPC binary stream via tableFromIPC", () => {
    const sampleRows = [
      { academic_year: "2023-2024", school_name: "Lincoln High School", avg_gpa: 2.92 },
      { academic_year: "2024-2025", school_name: "Roosevelt Middle School", avg_gpa: 3.09 },
    ];
    const ipcBytes = encodeRowsToArrowIPC(sampleRows, [
      "academic_year",
      "school_name",
      "avg_gpa",
    ]);
    expect(ipcBytes.byteLength).toBeGreaterThan(64);

    const decoded = decodeArrowIPCStream(ipcBytes, "q_test_ipc");
    expect(decoded.queryId).toBe("q_test_ipc");
    expect(decoded.columns).toEqual(["academic_year", "school_name", "avg_gpa"]);
    expect(decoded.rows).toHaveLength(2);
    expect(decoded.rows[0].school_name).toBe("Lincoln High School");
    expect(Number(decoded.rows[0].avg_gpa)).toBeCloseTo(2.92, 2);
  });

  it("enforces Hop 2 column binding integrity and KPIGrid row_count semantics", () => {
    const scenario = PRESET_SCENARIOS[0];
    const validRes = validateWorkspaceUISemantics(
      scenario.hop2Call,
      scenario.summary
    );
    expect(validRes.valid).toBe(true);

    const badColCall = structuredClone(scenario.hop2Call);
    if (badColCall.arguments.components[1].component === "TimeSeriesChart") {
      badColCall.arguments.components[1].y_columns = ["hallucinated_column"];
    }
    const badRes = validateWorkspaceUISemantics(badColCall, scenario.summary);
    expect(badRes.valid).toBe(false);
    expect(badRes.errors.join(" ")).toContain("hallucinated_column");
  });

  it("mounts FilterBar, TimeSeriesChart, BudgetVarianceChart, CategoryBarChart, KPIGrid, and DataTable", () => {
    const onApplyFilters = vi.fn();

    // 1. Render Multi-Year School Enrollment Trend (FilterBar + TimeSeriesChart + DataTable)
    const enrollmentScen = PRESET_SCENARIOS[0];
    const { unmount } = render(
      <WorkspaceRenderer
        uiPayload={enrollmentScen.hop2Call}
        resultSummary={enrollmentScen.summary}
        rows={enrollmentScen.seedRows}
        baseRows={enrollmentScen.seedRows}
        onApplyFilters={onApplyFilters}
        filterLatencyMs={4.2}
      />
    );
    expect(screen.getByTestId("filter-bar")).toBeInTheDocument();
    expect(screen.getByTestId("timeseries-chart")).toBeInTheDocument();
    expect(screen.getByTestId("data-table")).toBeInTheDocument();

    // Click a school pill in FilterBar and verify Zero-LLM callback fires
    const lincolnPill = screen.getByRole("button", { name: "Lincoln High School" });
    fireEvent.click(lincolnPill);
    expect(onApplyFilters).toHaveBeenCalledWith([
      {
        column: "school_name",
        control_type: "multi_select",
        values: ["Lincoln High School"],
      },
    ]);
    unmount();

    // 2. Render KPIGrid + CategoryBarChart on Equity Outcomes by Race
    const multiCompPayload = RenderWorkspaceUISchema.parse({
      tool: "render_workspace_ui",
      arguments: {
        title: "District Equity Overview",
        narrative_summary: "Subgroup GPA and attendance rate comparison.",
        components: [
          {
            component: "KPIGrid",
            metrics: [
              {
                label: "Subgroup Average GPA",
                value_column: "avg_gpa",
                value_format: "decimal",
                delta_column: "avg_attendance_rate",
              },
            ],
          },
          {
            component: "CategoryBarChart",
            chart_variant: "horizontal",
            category_column: "primary_race",
            value_columns: ["avg_gpa", "avg_attendance_rate"],
            value_format: "decimal",
          },
        ],
      },
    });

    const equityScen = PRESET_SCENARIOS[1];
    render(
      <WorkspaceRenderer
        uiPayload={multiCompPayload}
        rows={equityScen.seedRows}
        baseRows={equityScen.seedRows}
        onApplyFilters={onApplyFilters}
      />
    );
    expect(screen.getByTestId("kpi-value-avg_gpa")).toBeInTheDocument();
    expect(screen.getByTestId("category-bar-chart")).toBeInTheDocument();
  });

  it("maps a run_prompt trace into a TwoHopTurnState", async () => {
    const scenario = PRESET_SCENARIOS[0];
    const origFetch = globalThis.fetch;
    const validBytes = encodeRowsToArrowIPC(scenario.seedRows);
    globalThis.fetch = vi.fn(
      async () => new Response(validBytes as unknown as BodyInit, { status: 200 })
    ) as unknown as typeof fetch;

    window.sendRustRpc = vi.fn(async () => ({
      question: "What is enrollment?",
      hop1_call: scenario.hop1Call,
      hop2_call: scenario.hop2Call,
      result_summary: scenario.summary,
      arrow_uri: `arrow://${scenario.summary.query_id}`,
      retries_used: 0,
      total_latency_ms: 12.5,
    }));
    try {
      const state = await runPromptScenario("What is enrollment?");
      expect(state.prompt).toBe("What is enrollment?");
      expect(state.hop1Call.tool).toBe("execute_duckdb_query");
      expect(state.resultSummary.query_id).toBe(scenario.summary.query_id);
      expect(state.dataset.rows).toHaveLength(scenario.seedRows.length);
      expect(state.selfHealedRetries).toBe(0);
      expect(window.sendRustRpc).toHaveBeenCalledWith(
        expect.objectContaining({ cmd: "run_prompt", prompt: "What is enrollment?" })
      );
    } finally {
      globalThis.fetch = origFetch;
    }
  });

  it("rejects empty prompt and missing bridge", async () => {
    await expect(runPromptScenario("   ")).rejects.toThrowError("Type a question");
    // @ts-ignore test cleanup of any leaked mock
    delete window.sendRustRpc;
    await expect(runPromptScenario("What is enrollment?")).rejects.toThrowError(
      "requires the native desktop host"
    );
  });

  it("renders the question input box in App", async () => {
    render(<App />);
    expect(document.getElementById("ask-question")).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/Ask in plain English/)).toBeInTheDocument();
    // Wait for initial preset load to settle cleanly inside act()
    expect(await screen.findByTestId("workspace-renderer")).toBeInTheDocument();
  });

  it("determines percent 0..1 vs 0..100 scale across the entire column rather than per cell", async () => {
    const { detectColumnIsRatio, formatMetricValue } = await import("../lib/formatters");
    const pctCol = [0.85, 4.2];
    const ratioCol = [0.85, 0.94];
    expect(detectColumnIsRatio(pctCol)).toBe(false);
    expect(detectColumnIsRatio(ratioCol)).toBe(true);
    expect(formatMetricValue(0.85, "percent", detectColumnIsRatio(pctCol))).toBe("0.85%");
    expect(formatMetricValue(0.85, "percent", detectColumnIsRatio(ratioCol))).toBe("85.00%");
  });

  it("supports FilterBar single_select, decimal dual-bound numeric_range, debounce, date clamping, aria-pressed, and Show all", () => {
    vi.useFakeTimers();
    try {
      const onApplyFilters = vi.fn();
      const baseRows = Array.from({ length: 10 }, (_, i) => ({
        school_name: `School ${String(i + 1).padStart(2, "0")}`,
        academic_year: i < 5 ? "2022-2023" : "2024-2025",
        avg_gpa: Number((2.15 + i * 0.15).toFixed(2)),
        grade_band: i % 2 === 0 ? "Middle" : "High",
      }));

      const payload = RenderWorkspaceUISchema.parse({
        tool: "render_workspace_ui",
        arguments: {
          title: "Filter Fidelity Suite",
          narrative_summary: "Tests all FilterBar controls.",
          components: [
            {
              component: "FilterBar",
              controls: [
                { column: "school_name", control_type: "multi_select", label: "Schools" },
                { column: "grade_band", control_type: "single_select", label: "Grade Band" },
                { column: "academic_year", control_type: "date_range", label: "School Year" },
                { column: "avg_gpa", control_type: "numeric_range", label: "GPA Range" },
              ],
            },
          ],
        },
      });

      render(
        <WorkspaceRenderer
          uiPayload={payload}
          rows={baseRows}
          baseRows={baseRows}
          onApplyFilters={onApplyFilters}
        />
      );

      // D2 + D3 + D11: aria-pressed, group labelledby, and Show all (10)
      const pill01 = screen.getByRole("button", { name: "School 01" });
      expect(pill01).toHaveAttribute("aria-pressed", "false");
      fireEvent.click(pill01);
      expect(pill01).toHaveAttribute("aria-pressed", "true");

      const showAllBtn = screen.getByRole("button", { name: /Show all \(10\)/i });
      fireEvent.click(showAllBtn);
      expect(screen.getByRole("button", { name: "School 10" })).toBeInTheDocument();

      // U10: single_select renders <select> with "All"
      const gradeSelect = screen.getByLabelText("Grade Band") as HTMLSelectElement;
      expect(gradeSelect.tagName).toBe("SELECT");
      fireEvent.change(gradeSelect, { target: { value: "High" } });
      expect(onApplyFilters).toHaveBeenLastCalledWith(
        expect.arrayContaining([
          { column: "grade_band", control_type: "single_select", value: "High" },
        ])
      );

      // U13: date_range clamps max when min > max
      const startSel = screen.getByLabelText("School Year Start") as HTMLSelectElement;
      const endSel = screen.getByLabelText("School Year End") as HTMLSelectElement;
      fireEvent.change(endSel, { target: { value: "2022-2023" } });
      fireEvent.change(startSel, { target: { value: "2024-2025" } });
      expect(onApplyFilters).toHaveBeenLastCalledWith(
        expect.arrayContaining([
          {
            column: "academic_year",
            control_type: "date_range",
            min: "2024-2025",
            max: "2024-2025",
          },
        ])
      );

      // U10 + U1: decimal numeric_range has Min & Max sliders with step=0.05 and 250ms debounce
      const minSlider = screen.getByLabelText("GPA Range Minimum") as HTMLInputElement;
      const maxSlider = screen.getByLabelText("GPA Range Maximum") as HTMLInputElement;
      expect(minSlider.step).toBe("0.05");
      expect(maxSlider.step).toBe("0.05");

      const callsBeforeSlider = onApplyFilters.mock.calls.length;
      fireEvent.change(minSlider, { target: { value: "2.5" } });
      expect(onApplyFilters.mock.calls.length).toBe(callsBeforeSlider);
      vi.advanceTimersByTime(260);
      expect(onApplyFilters.mock.calls.length).toBe(callsBeforeSlider + 1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("enforces DataTable accessible sorting, empty state, CSV formula neutralization, SVG line/area TimeSeriesChart, CategoryBarChart pivoting, and KPIGrid adverse metric polarity", async () => {
    const { buildCsvContent } = await import("../components/registry/DataTable");

    // D23: Quote CSV headers and neutralize leading =, +, -, @ formula injection
    const csv = buildCsvContent(
      ["school_name", "formula_col"],
      [{ school_name: "Lincoln, High", formula_col: "=CMD|' /C calc'!A0" }]
    );
    expect(csv.split("\n")[0]).toBe('"school_name","formula_col"');
    expect(csv.split("\n")[1]).toContain("\"'=CMD|' /C calc'!A0\"");

    // D1 + D19: DataTable keyboard button sorting + aria-sort + empty state with Clear search
    const tablePayload = RenderWorkspaceUISchema.parse({
      tool: "render_workspace_ui",
      arguments: {
        title: "School Records",
        narrative_summary: "Sortable accessible table.",
        components: [
          {
            component: "DataTable",
            columns: ["school_name", "avg_gpa"],
            default_sort: { column: "avg_gpa", direction: "desc" },
          },
          {
            component: "TimeSeriesChart",
            chart_variant: "line",
            x_column: "academic_year",
            y_columns: ["avg_gpa"],
            value_format: "decimal",
          },
          {
            component: "CategoryBarChart",
            chart_variant: "stacked",
            category_column: "school_name",
            value_columns: ["avg_gpa"],
            series_column: "academic_year",
            value_format: "decimal",
          },
          {
            component: "KPIGrid",
            metrics: [
              {
                label: "Chronic Absenteeism Rate",
                value_column: "chronic_rate",
                value_format: "percent",
                delta_column: "chronic_delta",
              },
            ],
          },
        ],
      },
    });

    const rows = [
      {
        school_name: "Lincoln High",
        academic_year: "2023-2024",
        avg_gpa: 3.1,
        chronic_rate: 14.2,
        chronic_delta: 2.5,
      },
    ];

    const { container, unmount } = render(
      <WorkspaceRenderer
        uiPayload={tablePayload}
        rows={rows}
        baseRows={rows}
        onApplyFilters={vi.fn()}
      />
    );

    // D1: <th aria-sort="descending"> with inner <button>
    const gpaHeader = container.querySelector('th[aria-sort="descending"]');
    expect(gpaHeader).not.toBeNull();
    expect(gpaHeader?.querySelector("button")).not.toBeNull();

    // U11 + D4: TimeSeriesChart renders SVG polyline/path on "line" variant + sr-only table
    expect(container.querySelector("svg polyline, svg path")).not.toBeNull();
    expect(container.querySelector("table.sr-only")).not.toBeNull();

    // D15: Positive delta on Chronic Absenteeism Rate is adverse (.kpi-delta-neg)
    expect(container.querySelector(".kpi-delta-neg")).not.toBeNull();

    // D19: Filter table to 0 matches -> "No matching records found" + "Clear search"
    const searchInput = screen.getByLabelText(/Filter table rows|Search table/i);
    fireEvent.change(searchInput, { target: { value: "zzz_nomatch" } });
    expect(screen.getByText(/No matching records found/i)).toBeInTheDocument();
    const clearBtn = screen.getByRole("button", { name: /Clear search/i });
    fireEvent.click(clearBtn);
    expect(screen.queryByText(/No matching records found/i)).toBeNull();

    unmount();

    // D15: KPIGrid with rows=[] shows "No data"
    const emptyKpiPayload = RenderWorkspaceUISchema.parse({
      tool: "render_workspace_ui",
      arguments: {
        title: "Empty KPI",
        narrative_summary: "Empty check.",
        components: [
          {
            component: "KPIGrid",
            metrics: [{ label: "Attendance Rate", value_column: "att", value_format: "percent" }],
          },
        ],
      },
    });
    render(
      <WorkspaceRenderer
        uiPayload={emptyKpiPayload}
        rows={[]}
        baseRows={[]}
        onApplyFilters={vi.fn()}
      />
    );
    expect(screen.getByText("No data")).toBeInTheDocument();
  });

  it("renders educator-friendly copy, aria-pressed/expanded states, How this answer was computed disclosure, polite live region, Demo Mode indicator, and surfaces arrow:// fetch errors", async () => {
    const { fetchArrowDataset } = await import("../lib/arrow-client");
    const origFetch = globalThis.fetch;
    globalThis.fetch = vi.fn(async () => new Response("Not Found", { status: 404 })) as unknown as typeof fetch;
    try {
      await expect(fetchArrowDataset("q_missing_no_fallback")).rejects.toThrowError(/404|Failed to load/i);
    } finally {
      globalThis.fetch = origFetch;
    }

    const scenario = PRESET_SCENARIOS[0];
    window.sendRustRpc = vi.fn(async (req: Record<string, unknown>) => {
      if (req.cmd === "run_prompt") {
        return {
          status: "ok",
          mode: "deterministic_demo",
          question: "How is enrollment trending?",
          hop1_call: scenario.hop1Call,
          hop2_call: scenario.hop2Call,
          result_summary: scenario.summary,
          arrow_uri: `arrow://${scenario.summary.query_id}`,
          retries_used: 0,
          total_latency_ms: 8.4,
        };
      }
      return {
        status: "ok",
        result_summary: scenario.summary,
      };
    });

    // Provide valid Arrow stream for fetchArrowDataset when sendRustRpc is mocked
    const validBytes = encodeRowsToArrowIPC(scenario.seedRows);
    globalThis.fetch = vi.fn(
      async () => new Response(validBytes as unknown as BodyInit, { status: 200 })
    ) as unknown as typeof fetch;

    try {
      const { container } = render(<App />);

      // Wait for initial preset load
      const summaryHeading = await screen.findByText(/How this answer was computed/i);
      expect(summaryHeading).toBeInTheDocument();

      // D8/D9: No developer protocol jargon in main header
      expect(container.textContent).not.toContain("Tao + Wry");
      expect(container.textContent).not.toContain("Two-Hop GBNF");

      // D16: aria-pressed on active preset button & aria-expanded on details toggle
      const activePreset = container.querySelector('.scenario-btn[aria-pressed="true"]');
      expect(activePreset).not.toBeNull();
      const inspectorBtn = container.querySelector(".inspector-toggle");
      expect(inspectorBtn).toHaveAttribute("aria-expanded", "false");

      // D10: Polite live region present
      const liveRegion = container.querySelector('[role="status"][aria-live="polite"]');
      expect(liveRegion).not.toBeNull();

      // Demo Mode indicator when mode === "deterministic_demo"
      const textarea = document.getElementById("ask-question") as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: "How is enrollment trending?" } });
      fireEvent.submit(textarea.closest("form")!);
      expect(await screen.findByText(/Demo Mode/i)).toBeInTheDocument();
    } finally {
      globalThis.fetch = origFetch;
    }
  });

  it("handles Decimal128 decoding, fetch TypeError propagation, BudgetVarianceChart, negative values, KPIGrid decimal delta, and DataTable pagination", async () => {
    // 1. Arrow Decimal128 decoding (positive and two's complement negative)
    expect(decodeArrowDecimal(new Uint32Array([12345, 0, 0, 0]), 2)).toBeCloseTo(123.45, 5);
    // -4250 in 128-bit two's complement
    const negVal = (1n << 128n) - 4250n;
    const negWords = new Uint32Array([
      Number(negVal & 0xffffffffn),
      Number((negVal >> 32n) & 0xffffffffn),
      Number((negVal >> 64n) & 0xffffffffn),
      Number((negVal >> 96n) & 0xffffffffn),
    ]);
    expect(decodeArrowDecimal(negWords, 2)).toBeCloseTo(-42.5, 5);

    // 2. fetchArrowDataset propagates TypeError when no fallbackRows provided
    const origFetch = globalThis.fetch;
    globalThis.fetch = vi.fn(async () => {
      throw new TypeError("Failed to fetch arrow://q_broken");
    }) as unknown as typeof fetch;
    try {
      await expect(fetchArrowDataset("q_broken")).rejects.toThrowError(/Failed to fetch/i);
    } finally {
      globalThis.fetch = origFetch;
    }

    // 3. BudgetVarianceChart + negative DFS values in CategoryBarChart/TimeSeriesChart + decimal KPIGrid delta
    const chartPayload = RenderWorkspaceUISchema.parse({
      tool: "render_workspace_ui",
      arguments: {
        title: "DFS & Budget Check",
        narrative_summary: "Verifies negative DFS and budget variance.",
        components: [
          {
            component: "BudgetVarianceChart",
            category_column: "dept",
            actual_column: "actual_spend",
            budget_column: "budget_spend",
            value_format: "currency",
          },
          {
            component: "TimeSeriesChart",
            chart_variant: "line",
            x_column: "academic_year",
            y_columns: ["ela_dfs"],
            value_format: "decimal",
          },
          {
            component: "CategoryBarChart",
            chart_variant: "horizontal",
            category_column: "dept",
            value_columns: ["ela_dfs"],
            value_format: "decimal",
          },
          {
            component: "KPIGrid",
            metrics: [
              {
                label: "Average GPA",
                value_column: "avg_gpa",
                value_format: "decimal",
                delta_column: "gpa_delta",
              },
            ],
          },
        ],
      },
    });
    const chartRows = [
      {
        dept: "ELA",
        academic_year: "2022-23",
        actual_spend: 120000,
        budget_spend: 100000,
        ela_dfs: -38.4,
        avg_gpa: 3.12,
        gpa_delta: 0.15,
      },
      {
        dept: "Math",
        academic_year: "2023-24",
        actual_spend: 90000,
        budget_spend: 100000,
        ela_dfs: 12.1,
        avg_gpa: 3.27,
        gpa_delta: 0.15,
      },
    ];
    const { container, unmount } = render(
      <WorkspaceRenderer
        uiPayload={chartPayload}
        rows={chartRows}
        baseRows={chartRows}
        onApplyFilters={vi.fn()}
      />
    );
    expect(screen.getByTestId("budget-variance-chart")).toBeInTheDocument();
    // Zero-line rendered for negative values in TimeSeriesChart SVG
    expect(container.querySelector("svg line")).not.toBeNull();
    // Decimal KPIGrid delta must NOT append '%'
    const deltaEl = container.querySelector(".kpi-delta");
    expect(deltaEl?.textContent).toBe("+0.15");
    unmount();

    // 4. DataTable pagination over >100 rows + CSV header/tab sanitization
    const { buildCsvContent } = await import("../components/registry/DataTable");
    const sanitizedCsv = buildCsvContent(
      ["=header", "val"],
      [{ "=header": "\tmalicious", val: "\r+1" }]
    );
    expect(sanitizedCsv.split("\n")[0]).toContain("'=header");
    expect(sanitizedCsv.split("\n")[1]).toContain("'\tmalicious");

    const manyRows = Array.from({ length: 105 }, (_, i) => ({
      school_name: `School ${String(i + 1).padStart(3, "0")}`,
    }));
    const bigTablePayload = RenderWorkspaceUISchema.parse({
      tool: "render_workspace_ui",
      arguments: {
        title: "Paginated Schools",
        narrative_summary: "105 schools across 2 pages.",
        components: [{ component: "DataTable", columns: ["school_name"] }],
      },
    });
    render(
      <WorkspaceRenderer
        uiPayload={bigTablePayload}
        rows={manyRows}
        baseRows={manyRows}
        onApplyFilters={vi.fn()}
      />
    );
    expect(screen.getByText(/Page 1 of 2/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText(/Page 2 of 2/i)).toBeInTheDocument();
    expect(screen.getByText("School 105")).toBeInTheDocument();
  });

  it("preserves FilterBar state across query_id updates, handles sub-1% *_pct columns, and avoids null +0.0% KPI deltas", async () => {
    const { detectColumnIsRatio, formatMetricValue } = await import(
      "../lib/formatters"
    );
    // Sub-1% *_pct column (e.g., ex_expulsion_rate_pct = 0.264%) must NOT inflate 100x
    const isExpulsionRatio = detectColumnIsRatio(
      [0.065, 0.142, 0.264],
      "ex_expulsion_rate_pct"
    );
    expect(isExpulsionRatio).toBe(false);
    expect(formatMetricValue(0.264, "percent", isExpulsionRatio)).toBe("0.26%");

    // True 0..1 ratio column (attendance_rate = 0.942) still scales to 94.20%
    const isAttRatio = detectColumnIsRatio([0.912, 0.942], "attendance_rate");
    expect(isAttRatio).toBe(true);
    expect(formatMetricValue(0.942, "percent", isAttRatio)).toBe("94.20%");

    // KPIGrid with null delta_column must NOT render a bogus +0.0% badge
    const kpiNullDelta = RenderWorkspaceUISchema.parse({
      tool: "render_workspace_ui",
      arguments: {
        title: "Null Delta Check",
        narrative_summary: "Checks SQL null delta handling.",
        components: [
          {
            component: "KPIGrid",
            metrics: [
              {
                label: "Expulsion Rate",
                value_column: "ex_expulsion_rate_pct",
                value_format: "percent",
                delta_column: "expulsion_delta",
              },
            ],
          },
        ],
      },
    });
    const { container, unmount } = render(
      <WorkspaceRenderer
        turnId="q_stable_turn"
        uiPayload={kpiNullDelta}
        rows={[{ ex_expulsion_rate_pct: 0.264, expulsion_delta: null }]}
        baseRows={[{ ex_expulsion_rate_pct: 0.264, expulsion_delta: null }]}
        onApplyFilters={vi.fn()}
      />
    );
    expect(screen.getByTestId("kpi-value-ex_expulsion_rate_pct").textContent).toBe(
      "0.26%"
    );
    expect(container.querySelector(".kpi-delta")).toBeNull();
    unmount();

    // FilterBar keeps active pill state when resultSummary.query_id changes under stable turnId
    const filterPayload = RenderWorkspaceUISchema.parse({
      tool: "render_workspace_ui",
      arguments: {
        title: "Filter Persistence",
        narrative_summary: "Verifies FilterBar stays mounted.",
        components: [
          {
            component: "FilterBar",
            controls: [
              { column: "school_name", control_type: "multi_select", label: "School" },
            ],
          },
          { component: "DataTable", columns: ["school_name"] },
        ],
      },
    });
    const base = [{ school_name: "Lincoln" }, { school_name: "Roosevelt" }];
    const onApply = vi.fn();
    const { rerender } = render(
      <WorkspaceRenderer
        turnId="turn_01"
        uiPayload={filterPayload}
        resultSummary={{
          status: "ok",
          query_id: "q_base",
          row_count: 2,
          columns: [{ name: "school_name", type: "VARCHAR", distinct_count: 2 }],
          sample_rows: [["Lincoln"], ["Roosevelt"]],
        }}
        rows={base}
        baseRows={base}
        onApplyFilters={onApply}
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Lincoln" }));
    expect(screen.getByRole("button", { name: "✓ Lincoln" })).toHaveAttribute(
      "aria-pressed",
      "true"
    );
    rerender(
      <WorkspaceRenderer
        turnId="turn_01"
        uiPayload={filterPayload}
        resultSummary={{
          status: "ok",
          query_id: "q_filtered_uuid_2",
          row_count: 1,
          columns: [{ name: "school_name", type: "VARCHAR", distinct_count: 1 }],
          sample_rows: [["Lincoln"]],
        }}
        rows={[{ school_name: "Lincoln" }]}
        baseRows={base}
        onApplyFilters={onApply}
      />
    );
    expect(screen.getByRole("button", { name: "✓ Lincoln" })).toHaveAttribute(
      "aria-pressed",
      "true"
    );
  });

  it("renders multi-series TimeSeriesChart trend lines chronologically with direct percentage labels, series highlight, and labeled bar/stacked modes", () => {
    const payload = RenderWorkspaceUISchema.parse({
      tool: "render_workspace_ui",
      arguments: {
        title: "Average Suspension Rate by Reporting Category Over Time",
        narrative_summary: "Multi-year suspension rates by race.",
        components: [
          {
            component: "TimeSeriesChart",
            chart_variant: "line",
            x_column: "academic_year",
            y_columns: ["avg_su_suspension_rate_pct"],
            series_column: "reporting_category_label",
            value_format: "percent",
          },
        ],
      },
    });

    // Deliberately pass 2023-24 before 2022-23 to verify chronological left-to-right sorting
    const rows = [
      { academic_year: "2023-24", reporting_category_label: "African American", avg_su_suspension_rate_pct: 6.8 },
      { academic_year: "2023-24", reporting_category_label: "Hispanic or Latino", avg_su_suspension_rate_pct: 4.1 },
      { academic_year: "2023-24", reporting_category_label: "White", avg_su_suspension_rate_pct: 2.5 },
      { academic_year: "2023-24", reporting_category_label: "Asian", avg_su_suspension_rate_pct: 1.1 },
      { academic_year: "2022-23", reporting_category_label: "African American", avg_su_suspension_rate_pct: 6.4 },
      { academic_year: "2022-23", reporting_category_label: "Hispanic or Latino", avg_su_suspension_rate_pct: 3.9 },
      { academic_year: "2022-23", reporting_category_label: "White", avg_su_suspension_rate_pct: 2.7 },
      { academic_year: "2022-23", reporting_category_label: "Asian", avg_su_suspension_rate_pct: 1.0 },
    ];

    const { container } = render(
      <WorkspaceRenderer
        uiPayload={payload}
        rows={rows}
        baseRows={rows}
        onApplyFilters={vi.fn()}
      />
    );

    // 4 colored trend lines (one per race) + Y-axis gridlines + direct formatted percentage labels
    expect(container.querySelectorAll("svg polyline")).toHaveLength(4);
    expect(container.querySelectorAll("svg .ts-svg-axis-label").length).toBeGreaterThanOrEqual(4);
    const pointLabels = Array.from(container.querySelectorAll("svg .ts-point-label")).map(
      (el) => el.textContent
    );
    expect(pointLabels).toContain("6.80%");
    expect(pointLabels).toContain("6.40%");
    expect(pointLabels).toContain("1.10%");

    // Chronological X-axis order: 2022-23 first, 2023-24 second
    const xLabels = Array.from(container.querySelectorAll("svg .ts-svg-x-label")).map(
      (el) => el.textContent
    );
    expect(xLabels).toEqual(["2022-23", "2023-24"]);

    // Subtitle humanizes raw SQL column names
    expect(container.textContent).toContain(
      "Average Suspension Rate by Academic Year • grouped by Reporting Category"
    );

    // Clicking a legend pill isolates/highlights that series
    const aaBtn = screen.getByRole("button", { name: "Highlight African American series" });
    expect(aaBtn).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(aaBtn);
    expect(aaBtn).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(aaBtn);
    expect(aaBtn).toHaveAttribute("aria-pressed", "false");

    // Switching to Stacked mode shows percentage labels inside colored blocks
    fireEvent.click(screen.getByRole("button", { name: "Stacked" }));
    const segLabels = Array.from(container.querySelectorAll(".ts-segment-label")).map(
      (el) => el.textContent
    );
    expect(segLabels).toContain("6.80%");
    expect(segLabels).toContain("4.10%");

    // Switching to Bars mode shows percentage labels above grouped bars
    fireEvent.click(screen.getByRole("button", { name: "Bars" }));
    const barLabels = Array.from(container.querySelectorAll(".ts-bar-value")).map(
      (el) => el.textContent
    );
    expect(barLabels).toContain("6.80%");
    expect(barLabels).toContain("1.00%");

    // Filtered-down empty rows render an explicit accessible empty state instead of blank SVG axes
    const { container: emptyContainer } = render(
      <WorkspaceRenderer
        uiPayload={payload}
        rows={[]}
        baseRows={rows}
        onApplyFilters={vi.fn()}
      />
    );
    expect(
      emptyContainer.querySelector('[data-testid="timeseries-chart"]')?.textContent
    ).toContain("No matching data for the active filters.");
    expect(emptyContainer.querySelector("svg polyline")).toBeNull();
  });
});
