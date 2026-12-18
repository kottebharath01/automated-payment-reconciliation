import { NavLink, Outlet, useNavigate } from "react-router-dom";
import { getConfiguredApiBaseDisplay } from "../api/client";
import { useAuth } from "../context/AuthContext";
import { StatusBadge } from "./StatusBadge";

export function AppLayout() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();

  async function handleLogout() {
    await logout();
    navigate("/login", { replace: true });
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand-group">
            <span className="brand-mark" aria-hidden="true">
              PR
            </span>
            <div>
              <div className="brand-title">Payment Reconciliation</div>
              <div className="brand-subtitle">API: {getConfiguredApiBaseDisplay()}</div>
            </div>
          </div>

          <nav className="topbar-nav" aria-label="Primary navigation">
            <NavLink
              to="/dashboard"
              className={({ isActive }) => (isActive ? "nav-link nav-link-active" : "nav-link")}
            >
              Dashboard
            </NavLink>
          </nav>

          <div className="user-controls">
            <div className="user-meta">
              <span className="user-name">{user?.username || "Operator"}</span>
              <StatusBadge status="active" label={user?.role || "USER"} />
            </div>
            <button type="button" className="btn btn-secondary" onClick={handleLogout}>
              Sign out
            </button>
          </div>
        </div>
      </header>

      <main className="main-content">
        <Outlet />
      </main>
    </div>
  );
}
