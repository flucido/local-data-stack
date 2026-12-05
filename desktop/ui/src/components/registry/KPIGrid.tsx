import React from "react";
import { KPIGridProps } from "../../schemas/workspace-ui";
import { detectColumnIsRatio, formatMetricValue } from "../../lib/formatters";

interface ComponentProps {
  spec: KPIGridProps;
  rows: Record<string, unknown>[];
}

const ADVERSE_KEYWORDS = ["chronic", "absent", "suspension", "incident", "risk"];

function isAdverseMetric(label: string, colName: string): boolean {
  const combined = `${label} ${colName}`.toLowerCase();
  return ADVERSE_KEYWORDS.some((kw) => combined.includes(kw));
}

export const KPIGrid: React.FC<ComponentProps> = ({ spec, rows }) => {
  if (rows.length === 0) {
    return (
      <section className="workspace-panel" aria-label="Key Highlights">
        <div className="kpi-grid">
          {spec.metrics.map((m, idx) => (
            <article key={`${m.value_column}-${idx}`} className="kpi-card">
              <span className="kpi-label">{m.label}</span>
              <strong className="kpi-value" data-testid={`kpi-value-${m.value_column}`}>
                No data
              </strong>
            </article>
          ))}
        </div>
      </section>
    );
  }

  const firstRow = rows[0] ?? {};

  return (
    <section className="workspace-panel" aria-label="Key Highlights">
      <div className="kpi-grid">
        {spec.metrics.map((m, idx) => {
          const rawVal = firstRow[m.value_column];
          const isRatioScale = detectColumnIsRatio(
            rows.map((r) => r[m.value_column]),
            m.value_column
          );
          const rawDelta = m.delta_column ? firstRow[m.delta_column] : undefined;
          const deltaVal =
            rawDelta !== null && rawDelta !== undefined && rawDelta !== ""
              ? Number(rawDelta)
              : undefined;
          const hasDelta = deltaVal !== undefined && Number.isFinite(deltaVal);
          const isIncrease = hasDelta && deltaVal >= 0;
          const adverse = isAdverseMetric(m.label, m.value_column);
          const isFavorable = adverse ? !isIncrease : isIncrease;
          const displayDelta =
            hasDelta && m.value_format === "percent" && isRatioScale && Math.abs(deltaVal) <= 1.0
              ? deltaVal * 100
              : deltaVal;

          return (
            <article key={`${m.value_column}-${idx}`} className="kpi-card">
              <span className="kpi-label">{m.label}</span>
              <strong
                className="kpi-value"
                data-testid={`kpi-value-${m.value_column}`}
              >
                {formatMetricValue(rawVal, m.value_format, isRatioScale)}
              </strong>
              <div className="kpi-footer">
                {hasDelta ? (
                  <span
                    className={`kpi-delta ${
                      isFavorable ? "kpi-delta-pos" : "kpi-delta-neg"
                    }`}
                  >
                    {isIncrease ? "+" : ""}
                    {m.value_format === "percent" && displayDelta !== undefined
                      ? `${displayDelta.toFixed(1)}%`
                      : formatMetricValue(deltaVal, m.value_format, false)}
                  </span>
                ) : null}
              </div>
            </article>
          );
        })}
      </div>
    </section>
  );
};
