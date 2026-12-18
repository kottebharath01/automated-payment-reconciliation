const VARIANT_CLASSES = {
  ok: "badge badge-ok",
  completed: "badge badge-ok",
  active: "badge badge-info",
  idle: "badge badge-neutral",
  running: "badge badge-info",
  queued: "badge badge-info",
  partial: "badge badge-warn",
  stalled: "badge badge-warn",
  degraded: "badge badge-warn",
  warn: "badge badge-warn",
  failed: "badge badge-error",
  error: "badge badge-error",
};

export function StatusBadge({ status, label }) {
  const normalized = String(status || "").trim().toLowerCase();
  const className = VARIANT_CLASSES[normalized] || "badge badge-neutral";
  return <span className={className}>{label || status || "UNKNOWN"}</span>;
}
