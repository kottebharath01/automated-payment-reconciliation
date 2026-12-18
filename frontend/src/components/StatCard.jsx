export function StatCard({ title, value, subtitle, badge }) {
  return (
    <section className="card stat-card">
      <div className="stat-card-header">
        <span className="stat-card-title">{title}</span>
        {badge}
      </div>
      <div className="stat-card-value">{value}</div>
      {subtitle ? <div className="stat-card-subtitle">{subtitle}</div> : null}
    </section>
  );
}
