import { useCallback, useEffect, useState } from "react";
import { extractApiErrorMessage } from "../api/client";
import {
  fetchDatabaseReadiness,
  fetchExceptionSummary,
  fetchFinancialSummary,
  fetchImportSummary,
  fetchReconciliationRuns,
  fetchReconciliationSummary,
  fetchWorkerHealth,
} from "../api/dashboard";
import { StatCard } from "../components/StatCard";
import { StatusBadge } from "../components/StatusBadge";

function formatCount(value) {
  if (value === null || value === undefined) {
    return "0";
  }
  return Number(value).toLocaleString();
}

function formatDateTime(isoString) {
  if (!isoString) {
    return "—";
  }
  const parsed = new Date(isoString);
  if (Number.isNaN(parsed.getTime())) {
    return isoString;
  }
  return parsed.toLocaleString();
}

function formatStorageMegabytes(bytes) {
  const numeric = Number(bytes || 0);
  return `${(numeric / (1024 * 1024)).toFixed(2)} MiB`;
}

export function DashboardPage() {
  const [currencyFilter, setCurrencyFilter] = useState("");
  const [isLoading, setIsLoading] = useState(true);
  const [lastUpdated, setLastUpdated] = useState("");
  const [sectionErrors, setSectionErrors] = useState([]);

  const [dbReadiness, setDbReadiness] = useState(null);
  const [workerHealth, setWorkerHealth] = useState(null);
  const [reconciliationSummary, setReconciliationSummary] = useState(null);
  const [financialSummary, setFinancialSummary] = useState(null);
  const [exceptionSummary, setExceptionSummary] = useState(null);
  const [importSummary, setImportSummary] = useState(null);
  const [recentRuns, setRecentRuns] = useState([]);

  const loadDashboard = useCallback(async (selectedCurrency) => {
    setIsLoading(true);
    setSectionErrors([]);

    const requests = [
      { label: "Database readiness", call: fetchDatabaseReadiness() },
      { label: "Worker health", call: fetchWorkerHealth() },
      { label: "Reconciliation summary", call: fetchReconciliationSummary() },
      { label: "Financial summary", call: fetchFinancialSummary(selectedCurrency) },
      { label: "Exception summary", call: fetchExceptionSummary() },
      { label: "Import summary", call: fetchImportSummary() },
      { label: "Reconciliation runs", call: fetchReconciliationRuns(1) },
    ];

    const settled = await Promise.allSettled(requests.map((item) => item.call));
    const collectedErrors = [];

    const readResult = (index, onSuccess, onFailure) => {
      const outcome = settled[index];
      if (outcome.status === "fulfilled") {
        onSuccess(outcome.value);
      } else {
        if (onFailure) {
          onFailure();
        }
        collectedErrors.push(
          `${requests[index].label}: ${extractApiErrorMessage(outcome.reason)}`,
        );
      }
    };

    readResult(0, setDbReadiness, () => setDbReadiness({ status: "error", database: "unavailable" }));
    readResult(1, setWorkerHealth, () => setWorkerHealth(null));
    readResult(2, setReconciliationSummary, () => setReconciliationSummary(null));
    readResult(3, setFinancialSummary, () => setFinancialSummary(null));
    readResult(4, setExceptionSummary, () => setExceptionSummary(null));
    readResult(5, setImportSummary, () => setImportSummary(null));
    readResult(
      6,
      (payload) => setRecentRuns(Array.isArray(payload?.results) ? payload.results.slice(0, 8) : []),
      () => setRecentRuns([]),
    );

    setSectionErrors(collectedErrors);
    setLastUpdated(new Date().toLocaleTimeString());
    setIsLoading(false);
  }, []);

  useEffect(() => {
    loadDashboard(currencyFilter);
  }, [currencyFilter, loadDashboard]);

  const runsData = reconciliationSummary?.runs;
  const resultsData = reconciliationSummary?.results;
  const exceptionsData = exceptionSummary?.totals;
  const resolutionStats = exceptionSummary?.resolution_statistics;
  const importBatchesData = importSummary?.batches;
  const sourceCurrencies = financialSummary?.source_totals?.currencies || {};
  const diffCurrencies = financialSummary?.reconciliation_differences?.currencies || {};
  const currencyCodes = Object.keys(sourceCurrencies);
  const mismatchReasons = exceptionSummary?.by_mismatch_reason || [];

  return (
    <div className="dashboard">
      <div className="page-header">
        <div>
          <h1 className="page-title">Reconciliation Operations Dashboard</h1>
          <p className="page-subtitle">
            Live backend summary from Django REST reports, worker queue telemetry, and recent runs.
          </p>
        </div>

        <div className="page-actions">
          <label htmlFor="currency-filter" className="muted-text">
            Currency:
          </label>
          <select
            id="currency-filter"
            className="form-select"
            value={currencyFilter}
            onChange={(event) => setCurrencyFilter(event.target.value)}
            disabled={isLoading}
          >
            <option value="">All (INR &amp; USD)</option>
            <option value="INR">INR</option>
            <option value="USD">USD</option>
          </select>

          <button
            type="button"
            className="btn btn-primary"
            onClick={() => loadDashboard(currencyFilter)}
            disabled={isLoading}
          >
            {isLoading ? "Refreshing..." : "Refresh"}
          </button>
        </div>
      </div>

      <section className="health-strip" aria-label="Infrastructure and queue health">
        <div className="health-items">
          <div className="health-item">
            <strong>PostgreSQL:</strong>
            <StatusBadge
              status={dbReadiness?.database === "ok" ? "ok" : "error"}
              label={dbReadiness?.database === "ok" ? "Connected" : "Unavailable"}
            />
          </div>

          <div className="health-item">
            <strong>Import Worker Queue:</strong>
            <StatusBadge
              status={workerHealth?.worker_liveness || "neutral"}
              label={workerHealth?.worker_liveness || "Unavailable"}
            />
          </div>

          {workerHealth ? (
            <>
              <div className="health-item muted-text">
                <span>Queued: {formatCount(workerHealth.queued_jobs)}</span>
                <span>•</span>
                <span>Processing: {formatCount(workerHealth.processing_jobs)}</span>
                <span>•</span>
                <span>Expired Leases: {formatCount(workerHealth.expired_leases)}</span>
                <span>•</span>
                <span>Staged: {formatStorageMegabytes(workerHealth.staged_storage_bytes)}</span>
              </div>
            </>
          ) : null}
        </div>

        <div className="muted-text">
          {lastUpdated ? `Updated at ${lastUpdated}` : "Loading..."}
        </div>
      </section>

      {sectionErrors.length > 0 ? (
        <div className="alert alert-warn" role="alert">
          <strong>Some backend sections could not be loaded:</strong>{" "}
          {sectionErrors.join(" | ")}
        </div>
      ) : null}

      <div className="kpi-grid">
        <StatCard
          title="Reconciliation Runs"
          value={runsData ? formatCount(runsData.total_runs) : "—"}
          badge={
            runsData?.running_runs > 0 ? (
              <StatusBadge status="running" label={`${runsData.running_runs} Running`} />
            ) : (
              <StatusBadge status="completed" label={`${runsData?.completed_runs ?? 0} Completed`} />
            )
          }
          subtitle={
            runsData
              ? `Failed: ${formatCount(runsData.failed_runs)} · Reruns: ${formatCount(runsData.rerun_count)} · Partial warnings: ${formatCount(runsData.partial_import_runs)}`
              : "Requires ADMIN or FINANCE role"
          }
        />

        <StatCard
          title="Latest Scope Results"
          value={resultsData ? formatCount(resultsData.total_results) : "—"}
          badge={
            resultsData?.scope_run_status ? (
              <StatusBadge status={resultsData.scope_run_status} label={`Run #${resultsData.scope_run_id}`} />
            ) : null
          }
          subtitle={
            resultsData
              ? `Fully matched orders: ${formatCount(resultsData.fully_matched_orders)} · Payment mismatches: ${formatCount(resultsData.payment_mismatches)}`
              : "Requires ADMIN or FINANCE role"
          }
        />

        <StatCard
          title="Exceptions"
          value={exceptionsData ? formatCount(exceptionsData.total_exceptions) : "—"}
          badge={
            exceptionsData ? (
              <StatusBadge
                status={exceptionsData.open_count > 0 ? "warn" : "ok"}
                label={`${formatCount(exceptionsData.open_count)} Open`}
              />
            ) : null
          }
          subtitle={
            exceptionsData && resolutionStats
              ? `Investigating: ${formatCount(exceptionsData.investigating_count)} · Resolved: ${formatCount(exceptionsData.resolved_count)} (${resolutionStats.resolution_rate_percent}%)`
              : "Requires ADMIN or FINANCE role"
          }
        />

        <StatCard
          title="Import Batches"
          value={importBatchesData ? formatCount(importBatchesData.total_batches) : "—"}
          badge={
            importBatchesData?.processing_batches > 0 ? (
              <StatusBadge status="queued" label={`${importBatchesData.processing_batches} Active`} />
            ) : (
              <StatusBadge status="completed" label={`${importBatchesData?.completed_batches ?? 0} Completed`} />
            )
          }
          subtitle={
            importBatchesData
              ? `Queued: ${formatCount(importBatchesData.queued_batches)} · Partial: ${formatCount(importBatchesData.partial_batches)} · Imported rows: ${formatCount(importBatchesData.imported_records)}`
              : "Requires ADMIN or FINANCE role"
          }
        />
      </div>

      <section className="card">
        <div className="section-header">
          <h2 className="section-title">Per-Currency Financial Summary</h2>
          <span className="muted-text">
            {financialSummary?.source_totals?.scope_run_id
              ? `Latest Completed Run #${financialSummary.source_totals.scope_run_id}`
              : financialSummary?.source_totals?.scope_mode || "Full source scope"}
          </span>
        </div>

        {currencyCodes.length === 0 ? (
          <p className="muted-text">No per-currency financial totals available yet.</p>
        ) : (
          <div className="table-wrapper">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Currency</th>
                  <th className="numeric">Business Total</th>
                  <th className="numeric">Gateway Total</th>
                  <th className="numeric">Bank Net Settlement</th>
                  <th className="numeric">Stage 1 Net Diff</th>
                  <th className="numeric">Stage 2 Order Diff</th>
                </tr>
              </thead>
              <tbody>
                {currencyCodes.map((code) => {
                  const src = sourceCurrencies[code];
                  const diff = diffCurrencies[code];
                  return (
                    <tr key={code}>
                      <td>
                        <strong>{code}</strong>
                      </td>
                      <td className="numeric">
                        {src?.business_transactions?.total_amount ?? "0.00"} (
                        {formatCount(src?.business_transactions?.count)})
                      </td>
                      <td className="numeric">
                        {src?.gateway_transactions?.total_amount ?? "0.00"} (
                        {formatCount(src?.gateway_transactions?.count)})
                      </td>
                      <td className="numeric">
                        {src?.bank_settlements?.net_amount ?? "0.00"} (
                        {formatCount(src?.bank_settlements?.count)})
                      </td>
                      <td className="numeric">
                        {diff?.stage1_payment?.net_signed_difference ?? "0.00"}
                      </td>
                      <td className="numeric">
                        {diff?.stage2_order_settlement?.net_signed_difference ?? "0.00"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div className="two-col-grid">
        <section className="card">
          <div className="section-header">
            <h2 className="section-title">Recent Reconciliation Runs</h2>
            <span className="muted-text">{recentRuns.length} shown</span>
          </div>

          {recentRuns.length === 0 ? (
            <p className="muted-text">No reconciliation runs recorded yet.</p>
          ) : (
            <div className="table-wrapper">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Run</th>
                    <th>Status</th>
                    <th className="numeric">Records</th>
                    <th className="numeric">Matched</th>
                    <th className="numeric">Mismatched</th>
                    <th>Started</th>
                  </tr>
                </thead>
                <tbody>
                  {recentRuns.map((run) => (
                    <tr key={run.id}>
                      <td>
                        #{run.id} {run.is_rerun ? <StatusBadge status="info" label="Rerun" /> : null}
                      </td>
                      <td>
                        <StatusBadge status={run.run_status} />
                      </td>
                      <td className="numeric">{formatCount(run.total_records)}</td>
                      <td className="numeric">{formatCount(run.matched_count)}</td>
                      <td className="numeric">{formatCount(run.mismatched_count)}</td>
                      <td>{formatDateTime(run.started_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <section className="card">
          <div className="section-header">
            <h2 className="section-title">Top Mismatch Reasons</h2>
            <span className="muted-text">
              {exceptionSummary?.scope_run_id
                ? `Run #${exceptionSummary.scope_run_id}`
                : "Latest run"}
            </span>
          </div>

          {mismatchReasons.length === 0 ? (
            <p className="muted-text">No mismatch exceptions reported in the current scope.</p>
          ) : (
            <ul className="reason-list">
              {mismatchReasons.map((entry) => (
                <li key={entry.reason} className="reason-item">
                  <span>{entry.reason}</span>
                  <strong>{formatCount(entry.count)}</strong>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}
