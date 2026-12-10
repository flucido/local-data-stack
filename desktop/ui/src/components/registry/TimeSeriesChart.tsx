import React, { useEffect, useMemo, useState } from "react";
import { TimeSeriesChartProps } from "../../schemas/workspace-ui";
import {
  detectColumnIsRatio,
  formatMetricValue,
  humanizeColumnLabel,
} from "../../lib/formatters";

interface ComponentProps {
  spec: TimeSeriesChartProps;
  rows: Record<string, unknown>[];
}

const SERIES_PALETTE = [
  "#38bdf8",
  "#34d399",
  "#f472b6",
  "#fbbf24",
  "#a78bfa",
  "#fb7185",
  "#2dd4bf",
  "#fb923c",
];

const CHRONO_LABEL_RE = /^\d{4}(?:[-/]\d{2,4}){0,2}$/;

const SVG_W = 720;
const SVG_H = 276;
const PAD_LEFT = 66;
const PAD_RIGHT = 44;
const PAD_TOP = 28;
const PAD_BOTTOM = 38;
const PLOT_W = SVG_W - PAD_LEFT - PAD_RIGHT;
const PLOT_H = SVG_H - PAD_TOP - PAD_BOTTOM;

/** Round an axis step to a clean 1 / 2 / 2.5 / 5 * 10^n magnitude. */
function niceStep(roughStep: number): number {
  if (!Number.isFinite(roughStep) || roughStep <= 0) return 1;
  const pow10 = Math.pow(10, Math.floor(Math.log10(roughStep)));
  const fraction = roughStep / pow10;
  let niceFrac = 10;
  if (fraction <= 1) niceFrac = 1;
  else if (fraction <= 2) niceFrac = 2;
  else if (fraction <= 2.5) niceFrac = 2.5;
  else if (fraction <= 5) niceFrac = 5;
  return niceFrac * pow10;
}

function computeNiceAxis(
  minVal: number,
  maxVal: number,
  tickCount = 4,
  isRatioPercent = false
): { axisMin: number; axisMax: number; ticks: number[] } {
  const low = Math.min(0, minVal);
  const high = Math.max(0, maxVal);
  if (high === low) {
    const step = 1;
    return {
      axisMin: low,
      axisMax: low + step * tickCount,
      ticks: Array.from({ length: tickCount + 1 }, (_, i) => low + i * step),
    };
  }
  let paddedHigh = high > 0 ? high * 1.12 : high;
  if (isRatioPercent && high <= 1.0 && paddedHigh > 1.0) {
    paddedHigh = 1.0;
  }
  const paddedLow = low < 0 ? low * 1.12 : low;
  const step = niceStep((paddedHigh - paddedLow) / tickCount);
  const axisMin = Math.floor(paddedLow / step) * step;
  const axisMax = Math.ceil(paddedHigh / step) * step;
  const ticks: number[] = [];
  const totalSteps = Math.max(1, Math.round((axisMax - axisMin) / step));
  for (let i = 0; i <= totalSteps; i++) {
    ticks.push(Number((axisMin + i * step).toPrecision(10)));
  }
  return { axisMin, axisMax, ticks };
}

interface ActivePointInfo {
  series: string;
  xVal: string;
  value: number;
  formatted: string;
  deltaText?: string;
}

export const TimeSeriesChart: React.FC<ComponentProps> = ({ spec, rows }) => {
  const [variantOverride, setVariantOverride] = useState<
    TimeSeriesChartProps["chart_variant"] | null
  >(null);
  const [highlightedSeries, setHighlightedSeries] = useState<string | null>(null);
  const [activePoint, setActivePoint] = useState<ActivePointInfo | null>(null);

  const yColKey = spec.y_columns.join(",");
  useEffect(() => {
    setVariantOverride(null);
    setHighlightedSeries(null);
    setActivePoint(null);
  }, [spec.chart_variant, spec.x_column, spec.series_column, yColKey]);

  const activeVariant = variantOverride ?? spec.chart_variant;

  const isRatioScale = useMemo(
    () =>
      detectColumnIsRatio(
        rows.flatMap((r) => spec.y_columns.map((col) => r[col])),
        spec.y_columns[0]
      ),
    [rows, spec.y_columns]
  );

  // Single-pass O(rows) aggregation inside useMemo
  const { seriesNames, periodBuckets, minBound, maxBound, maxTotal } = useMemo(() => {
    const xOrder: string[] = [];
    const xSeen = new Set<string>();
    const sOrder: string[] = [];
    const sSeen = new Set<string>();
    const primaryY = spec.y_columns[0];
    const shouldAverageDuplicates =
      spec.value_format === "percent" || spec.value_format === "decimal";

    const grouped = new Map<string, Map<string, { sum: number; count: number }>>();

    if (!spec.series_column) {
      for (const yCol of spec.y_columns) {
        if (!sSeen.has(yCol)) {
          sSeen.add(yCol);
          sOrder.push(yCol);
        }
      }
    }

    const recordValue = (
      bucketMap: Map<string, { sum: number; count: number }>,
      key: string,
      v: number
    ) => {
      const prev = bucketMap.get(key);
      if (prev) {
        prev.sum += v;
        prev.count += 1;
      } else {
        bucketMap.set(key, { sum: v, count: 1 });
      }
    };

    for (const row of rows) {
      const xVal = String(row[spec.x_column] ?? "");
      if (!xVal) continue;
      if (!xSeen.has(xVal)) {
        xSeen.add(xVal);
        xOrder.push(xVal);
      }
      let bucketMap = grouped.get(xVal);
      if (!bucketMap) {
        bucketMap = new Map<string, { sum: number; count: number }>();
        grouped.set(xVal, bucketMap);
      }

      if (spec.series_column) {
        const sName = String(row[spec.series_column] ?? "");
        if (!sName) continue;
        if (!sSeen.has(sName)) {
          sSeen.add(sName);
          sOrder.push(sName);
        }
        const v = Number(row[primaryY] ?? 0);
        if (Number.isFinite(v)) {
          recordValue(bucketMap, sName, v);
        }
      } else {
        for (const yCol of spec.y_columns) {
          const v = Number(row[yCol] ?? 0);
          if (Number.isFinite(v)) {
            recordValue(bucketMap, yCol, v);
          }
        }
      }
    }

    // Ensure time always flows chronologically left-to-right for years / ISO dates
    if (xOrder.length > 1 && xOrder.every((x) => CHRONO_LABEL_RE.test(x))) {
      xOrder.sort((a, b) => a.localeCompare(b));
    }

    const buckets = xOrder.map((xVal) => {
      const bMap = grouped.get(xVal) ?? new Map<string, { sum: number; count: number }>();
      const seriesValues = sOrder.map((sName, sIdx) => {
        const entry = bMap.get(sName);
        const hasValue = Boolean(entry && entry.count > 0);
        const value =
          entry && entry.count > 0
            ? shouldAverageDuplicates
              ? entry.sum / entry.count
              : entry.sum
            : 0;
        return {
          series: sName,
          value,
          hasValue,
          color: SERIES_PALETTE[sIdx % SERIES_PALETTE.length],
        };
      });
      const total = seriesValues.reduce((sum, item) => sum + item.value, 0);
      const absTotal = seriesValues.reduce((sum, item) => sum + Math.abs(item.value), 0);
      return { xVal, seriesValues, total, absTotal };
    });

    const allSeriesVals = buckets.flatMap((b) =>
      b.seriesValues.filter((s) => s.hasValue).map((s) => s.value)
    );
    const computedMin = allSeriesVals.length > 0 ? Math.min(0, ...allSeriesVals) : 0;
    const computedMax = allSeriesVals.length > 0 ? Math.max(0, ...allSeriesVals) : 1;

    const rawMaxTotal = Math.max(
      0,
      ...buckets.map((b) =>
        activeVariant === "stacked_bar"
          ? b.absTotal
          : Math.max(0, ...b.seriesValues.map((s) => Math.abs(s.value)))
      )
    );
    const computedMaxTotal = rawMaxTotal > 0 ? rawMaxTotal : 1;

    return {
      seriesNames: sOrder,
      periodBuckets: buckets,
      minBound: computedMin,
      maxBound: computedMax === computedMin ? computedMin + 1 : computedMax,
      maxTotal: computedMaxTotal,
    };
  }, [rows, spec.x_column, spec.y_columns, spec.series_column, activeVariant, spec.value_format]);

  const { axisMin, axisMax, ticks } = useMemo(
    () =>
      computeNiceAxis(
        minBound,
        maxBound,
        4,
        spec.value_format === "percent" && isRatioScale
      ),
    [minBound, maxBound, spec.value_format, isRatioScale]
  );

  // Precompute SVG geometry + collision-avoided point label positions
  const svgGeometry = useMemo(() => {
    const count = periodBuckets.length;
    const span = Math.max(1e-9, axisMax - axisMin);
    const toY = (v: number) => PAD_TOP + PLOT_H - ((v - axisMin) / span) * PLOT_H;
    const toX = (bIdx: number) => {
      if (count <= 1) return PAD_LEFT + PLOT_W / 2;
      if (count === 2) {
        return PAD_LEFT + (bIdx === 0 ? PLOT_W * 0.22 : PLOT_W * 0.78);
      }
      const inset = 28;
      return PAD_LEFT + inset + (bIdx / (count - 1)) * (PLOT_W - inset * 2);
    };

    const zeroY = toY(0);
    const xCoords = periodBuckets.map((b, idx) => ({ x: toX(idx), xVal: b.xVal }));

    const seriesGeoms = seriesNames.map((sName, sIdx) => {
      const color = SERIES_PALETTE[sIdx % SERIES_PALETTE.length];
      const pts = periodBuckets
        .map((bucket, bIdx) => {
          const sv = bucket.seriesValues[sIdx];
          if (!sv || !sv.hasValue) return null;
          const x = toX(bIdx);
          const y = toY(sv.value);
          const formatted = formatMetricValue(
            sv.value,
            spec.value_format,
            isRatioScale
          );
          return { bIdx, x, y, xVal: bucket.xVal, value: sv.value, formatted };
        })
        .filter((p): p is NonNullable<typeof p> => p !== null);

      const firstVal = pts.length >= 2 ? pts[0].value : null;
      const lastVal = pts.length >= 2 ? pts[pts.length - 1].value : null;
      let deltaText: string | undefined;
      if (firstVal !== null && lastVal !== null) {
        const diff = lastVal - firstVal;
        const sign = diff > 0 ? "+" : "";
        const fmtDiff = formatMetricValue(diff, spec.value_format, isRatioScale);
        deltaText = `${pts[0].xVal} → ${pts[pts.length - 1].xVal}: ${sign}${fmtDiff}`;
      }

      return { sName, sIdx, color, pts, deltaText };
    });

    // Separate vertically overlapping point value labels within each X column
    const labelYMap = new Map<string, number>();
    const MIN_LABEL_GAP = 15;
    for (let bIdx = 0; bIdx < count; bIdx++) {
      const colPts: Array<{ key: string; rawY: number }> = [];
      for (const sg of seriesGeoms) {
        const pt = sg.pts.find((p) => p.bIdx === bIdx);
        if (pt) {
          colPts.push({ key: `${sg.sName}::${pt.xVal}`, rawY: pt.y - 10 });
        }
      }
      colPts.sort((a, b) => a.rawY - b.rawY);
      const placed: number[] = [];
      for (const item of colPts) {
        let yPos = Math.max(14, item.rawY);
        if (placed.length > 0 && yPos - placed[placed.length - 1] < MIN_LABEL_GAP) {
          yPos = placed[placed.length - 1] + MIN_LABEL_GAP;
        }
        placed.push(yPos);
      }
      // Pull back up from bottom if stack pushed past plot bottom
      const maxLabelY = PAD_TOP + PLOT_H - 4;
      for (let i = placed.length - 1; i >= 0; i--) {
        if (placed[i] > maxLabelY) {
          placed[i] = maxLabelY;
        }
        if (i > 0 && placed[i] - placed[i - 1] < MIN_LABEL_GAP) {
          placed[i - 1] = Math.max(14, placed[i] - MIN_LABEL_GAP);
        }
      }
      colPts.forEach((item, idx) => {
        labelYMap.set(item.key, placed[idx]);
      });
    }

    return { toY, zeroY, xCoords, seriesGeoms, labelYMap };
  }, [periodBuckets, seriesNames, axisMin, axisMax, spec.value_format, isRatioScale]);

  const isLineOrArea = activeVariant === "line" || activeVariant === "area";
  const showStackedTotals =
    activeVariant === "stacked_bar" && spec.value_format !== "percent";
  const showAllPointLabels =
    seriesNames.length * Math.max(1, periodBuckets.length) <= 28;

  const yMetricsHuman = spec.y_columns.map(humanizeColumnLabel).join(", ");
  const xLabelHuman = humanizeColumnLabel(spec.x_column);
  const seriesLabelHuman = spec.series_column
    ? humanizeColumnLabel(spec.series_column)
    : null;

  const displaySeriesLabel = (rawName: string) =>
    spec.series_column ? rawName : humanizeColumnLabel(rawName);

  const toggleHighlight = (name: string) => {
    setHighlightedSeries((prev) => (prev === name ? null : name));
  };

  return (
    <section
      className="workspace-panel"
      aria-label={`Trend of ${yMetricsHuman} over ${xLabelHuman}`}
    >
      <header className="panel-header">
        <div>
          <h3 className="panel-title">Trends Over Time</h3>
          <span className="panel-subtitle">
            {yMetricsHuman} by {xLabelHuman}
            {seriesLabelHuman ? ` • grouped by ${seriesLabelHuman}` : ""}
          </span>
        </div>

        <div className="ts-controls-row">
          <div
            className="ts-mode-toggle"
            role="group"
            aria-label="Chart display mode"
          >
            <button
              type="button"
              className={`ts-mode-btn ${isLineOrArea ? "ts-mode-btn-active" : ""}`}
              aria-pressed={isLineOrArea}
              onClick={() =>
                setVariantOverride(spec.chart_variant === "area" ? "area" : "line")
              }
            >
              Line
            </button>
            <button
              type="button"
              className={`ts-mode-btn ${activeVariant === "bar" ? "ts-mode-btn-active" : ""}`}
              aria-pressed={activeVariant === "bar"}
              onClick={() => setVariantOverride("bar")}
            >
              Bars
            </button>
            {seriesNames.length > 1 && (
              <button
                type="button"
                className={`ts-mode-btn ${activeVariant === "stacked_bar" ? "ts-mode-btn-active" : ""}`}
                aria-pressed={activeVariant === "stacked_bar"}
                onClick={() => setVariantOverride("stacked_bar")}
              >
                Stacked
              </button>
            )}
          </div>
        </div>
      </header>

      {seriesNames.length > 0 && (
        <div className="legend-row ts-legend-bar" role="group" aria-label="Chart series">
          {seriesNames.map((name, idx) => {
            const isSelected = highlightedSeries === name;
            const isDimmed = highlightedSeries !== null && !isSelected;
            const friendlyName = displaySeriesLabel(name);
            return (
              <button
                key={name}
                type="button"
                className={`legend-pill legend-pill-btn ${
                  isSelected ? "legend-pill-active" : ""
                } ${isDimmed ? "legend-pill-dim" : ""}`}
                aria-label={`Highlight ${friendlyName} series`}
                aria-pressed={isSelected}
                onClick={() => toggleHighlight(name)}
              >
                <span
                  className="legend-dot"
                  style={{
                    backgroundColor: SERIES_PALETTE[idx % SERIES_PALETTE.length],
                  }}
                />
                {friendlyName}
              </button>
            );
          })}
        </div>
      )}

      {periodBuckets.length === 0 || seriesNames.length === 0 ? (
        <div
          className="ts-empty-state"
          data-testid="timeseries-chart"
          role="status"
        >
          No matching data for the active filters.
        </div>
      ) : isLineOrArea ? (
        <div className="timeseries-svg-wrap" data-testid="timeseries-chart">
          <svg
            className="ts-svg-chart"
            viewBox={`0 0 ${SVG_W} ${SVG_H}`}
            width="100%"
            height="276"
            role="img"
            aria-label={`Trend line chart for ${yMetricsHuman} by ${xLabelHuman}`}
          >
            {/* Horizontal Y-axis gridlines & tick labels */}
            {ticks.map((tickVal) => {
              const y = svgGeometry.toY(tickVal);
              const isBaseline = Math.abs(tickVal - axisMin) < 1e-9;
              return (
                <g key={`ytick-${tickVal}`}>
                  <line
                    x1={PAD_LEFT}
                    x2={SVG_W - PAD_RIGHT}
                    y1={y}
                    y2={y}
                    className={isBaseline ? "ts-svg-axis-line" : "ts-svg-gridline"}
                  />
                  <text
                    x={PAD_LEFT - 10}
                    y={y + 4}
                    textAnchor="end"
                    className="ts-svg-axis-label"
                  >
                    {formatMetricValue(tickVal, spec.value_format, isRatioScale)}
                  </text>
                </g>
              );
            })}

            {/* Dashed zero line when negative values exist (e.g. Distance from Standard) */}
            {minBound < 0 && (
              <line
                x1={PAD_LEFT}
                x2={SVG_W - PAD_RIGHT}
                y1={svgGeometry.zeroY}
                y2={svgGeometry.zeroY}
                stroke="#64748b"
                strokeDasharray="4 4"
                strokeWidth={1.25}
              />
            )}

            {/* Vertical period guide ticks & X-axis labels aligned directly under points */}
            {svgGeometry.xCoords.map((xc) => (
              <g key={`xtick-${xc.xVal}`}>
                <line
                  x1={xc.x}
                  x2={xc.x}
                  y1={PAD_TOP}
                  y2={PAD_TOP + PLOT_H}
                  className="ts-svg-vguide"
                />
                <text
                  x={xc.x}
                  y={PAD_TOP + PLOT_H + 22}
                  textAnchor="middle"
                  className="ts-svg-x-label"
                >
                  {xc.xVal}
                </text>
              </g>
            ))}

            {/* Trend lines, area fills, markers, and direct value labels */}
            {svgGeometry.seriesGeoms.map(({ sName, color, pts, deltaText }) => {
              if (pts.length === 0) return null;
              const isSelected = highlightedSeries === sName;
              const isDimmed = highlightedSeries !== null && !isSelected;
              const polyPoints = pts.map((p) => `${p.x},${p.y}`).join(" ");
              const areaPath =
                pts.length > 0
                  ? `M ${pts[0].x},${svgGeometry.zeroY} L ${pts
                      .map((p) => `${p.x},${p.y}`)
                      .join(" L ")} L ${pts[pts.length - 1].x},${svgGeometry.zeroY} Z`
                  : "";
              const showLabelsForSeries = showAllPointLabels || isSelected;
              const friendlySeries = displaySeriesLabel(sName);

              return (
                <g
                  key={sName}
                  className="ts-series-group"
                  style={{ opacity: isDimmed ? 0.2 : 1 }}
                >
                  {activeVariant === "area" && areaPath && (
                    <path d={areaPath} fill={color} fillOpacity={0.18} />
                  )}
                  <polyline
                    fill="none"
                    stroke={color}
                    strokeWidth={isSelected ? 3.5 : 2.6}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    points={polyPoints}
                  />
                  {pts.map((pt) => {
                    const label = `${pt.xVal} • ${friendlySeries}: ${pt.formatted}`;
                    const labelY =
                      svgGeometry.labelYMap.get(`${sName}::${pt.xVal}`) ?? pt.y - 10;
                    const pointInfo: ActivePointInfo = {
                      series: friendlySeries,
                      xVal: pt.xVal,
                      value: pt.value,
                      formatted: pt.formatted,
                      deltaText,
                    };
                    return (
                      <g key={`${sName}-${pt.xVal}`}>
                        <circle
                          className="ts-data-point"
                          cx={pt.x}
                          cy={pt.y}
                          r={isSelected ? 6 : 5}
                          fill={color}
                          stroke="#0f172a"
                          strokeWidth={1.75}
                          tabIndex={0}
                          aria-label={label}
                          onMouseEnter={() => setActivePoint(pointInfo)}
                          onMouseLeave={() => setActivePoint(null)}
                          onFocus={() => setActivePoint(pointInfo)}
                          onBlur={() => setActivePoint(null)}
                        >
                          <title>{label}</title>
                        </circle>
                        {showLabelsForSeries && !isDimmed && (
                          <text
                            x={pt.x}
                            y={labelY}
                            textAnchor="middle"
                            className="ts-point-label"
                            fill={color}
                          >
                            {pt.formatted}
                          </text>
                        )}
                      </g>
                    );
                  })}
                </g>
              );
            })}
          </svg>

          <div className="ts-active-readout" aria-live="polite">
            {activePoint ? (
              <span>
                <strong>{activePoint.series}</strong> ({activePoint.xVal}):{" "}
                <strong>{activePoint.formatted}</strong>
                {activePoint.deltaText ? ` • ${activePoint.deltaText}` : ""}
              </span>
            ) : seriesNames.length > 1 ? (
              <span>
                Click any series pill above to isolate its trend line, or hover/focus a data point for details.
              </span>
            ) : (
              <span>Hover or focus any data point for exact values.</span>
            )}
          </div>
        </div>
      ) : (
        <div className="timeseries-grid" data-testid="timeseries-chart">
          {periodBuckets.map((bucket) => (
            <div key={bucket.xVal} className="ts-column">
              <div className="ts-bars-area">
                {activeVariant === "stacked_bar" ? (
                  <div className="ts-stacked-bar">
                    {bucket.seriesValues.map((sv) => {
                      const heightPct = Math.min(
                        100,
                        Math.max(2, (Math.abs(sv.value) / maxTotal) * 100)
                      );
                      const formatted = formatMetricValue(
                        sv.value,
                        spec.value_format,
                        isRatioScale
                      );
                      const friendlySeries = displaySeriesLabel(sv.series);
                      const label = `${bucket.xVal} • ${friendlySeries}: ${formatted}`;
                      const isDimmed =
                        highlightedSeries !== null && highlightedSeries !== sv.series;
                      return (
                        <div
                          key={sv.series}
                          className="ts-bar-segment"
                          tabIndex={0}
                          role="img"
                          aria-label={label}
                          style={{
                            height: `${heightPct}%`,
                            backgroundColor: sv.color,
                            opacity: isDimmed ? 0.25 : 1,
                          }}
                          title={label}
                        >
                          {heightPct >= 10 && (
                            <span className="ts-segment-label">{formatted}</span>
                          )}
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="ts-grouped-bars">
                    {bucket.seriesValues.map((sv) => {
                      const heightPct = Math.min(
                        100,
                        Math.max(4, (Math.abs(sv.value) / maxTotal) * 100)
                      );
                      const formatted = formatMetricValue(
                        sv.value,
                        spec.value_format,
                        isRatioScale
                      );
                      const friendlySeries = displaySeriesLabel(sv.series);
                      const label = `${bucket.xVal} • ${friendlySeries}: ${formatted}`;
                      const isDimmed =
                        highlightedSeries !== null && highlightedSeries !== sv.series;
                      return (
                        <div
                          key={sv.series}
                          className="ts-single-bar"
                          tabIndex={0}
                          role="img"
                          aria-label={label}
                          style={{
                            height: `${heightPct}%`,
                            backgroundColor: sv.color,
                            opacity: isDimmed ? 0.25 : 1,
                          }}
                          title={label}
                        >
                          <span className="ts-bar-value" aria-hidden="true">
                            {formatted}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
              {showStackedTotals && (
                <span className="ts-total-label">
                  {formatMetricValue(bucket.total, spec.value_format, isRatioScale)}
                </span>
              )}
              <span className="ts-x-label">{bucket.xVal}</span>
            </div>
          ))}
        </div>
      )}

      <table className="sr-only">
        <caption>Aggregated time series values for {xLabelHuman}</caption>
        <thead>
          <tr>
            <th scope="col">{spec.x_column}</th>
            {seriesNames.map((s) => (
              <th key={s} scope="col">
                {s}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {periodBuckets.map((bucket) => (
            <tr key={bucket.xVal}>
              <th scope="row">{bucket.xVal}</th>
              {bucket.seriesValues.map((sv) => (
                <td key={sv.series}>
                  {formatMetricValue(sv.value, spec.value_format, isRatioScale)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
};
