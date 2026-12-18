import { Link } from "react-router-dom";

export function NotFoundPage() {
  return (
    <div className="centered-state">
      <div className="card not-found-card">
        <h1>Page Not Found</h1>
        <p className="muted-text">The requested route does not exist in this frontend.</p>
        <Link to="/dashboard" className="btn btn-primary">
          Return to Dashboard
        </Link>
      </div>
    </div>
  );
}
