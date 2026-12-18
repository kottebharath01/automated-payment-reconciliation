import { Link, Navigate } from "react-router-dom";
import { useAuth } from "../context/AuthContext";

export function ForgotPasswordPage() {
  const { isAuthenticated, isInitializing } = useAuth();

  if (!isInitializing && isAuthenticated) {
    return <Navigate to="/dashboard" replace />;
  }

  return (
    <div className="login-page">
      <div className="login-card">
        <div className="login-header">
          <div className="login-badge">Automated Payment Reconciliation System</div>
          <h1 className="login-title">Password Recovery</h1>
        </div>

        <div className="recovery-notice" role="status">
          <p className="recovery-notice-title">Administrator Assistance Required</p>
          <p className="recovery-notice-body">
            Self-service password reset via email is not enabled for this environment. Please
            contact your system administrator to reset your account credentials.
          </p>
        </div>

        <Link to="/login" className="btn btn-primary btn-full">
          Back to Sign In
        </Link>
      </div>
    </div>
  );
}
