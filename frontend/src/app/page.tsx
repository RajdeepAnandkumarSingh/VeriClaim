"use client";

import { useEffect, useState } from "react";

import { AdjusterWorkbench } from "@/components/AdjusterWorkbench";
import { AuthView } from "@/components/AuthView";
import { CustomerPortal } from "@/components/CustomerPortal";
import { useAuth } from "@/context/AuthContext";
import { checkApiHealth } from "@/lib/api";

export default function HomePage() {
  const { user, initializing, logout } = useAuth();
  const [apiOnline, setApiOnline] = useState<boolean | null>(null);

  useEffect(() => {
    let active = true;
    void checkApiHealth().then((ok) => {
      if (active) setApiOnline(ok);
    });
    return () => {
      active = false;
    };
  }, []);

  return (
    <div>
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <div className="brand-mark">VC</div>
            <div>
              <h1 className="brand-title">VeriClaim</h1>
              <p className="brand-subtitle">
                Multimodal Claim Verification &amp; Fraud Audit
              </p>
            </div>
          </div>

          <div className="topbar-actions">
            {user && (
              <div className="user-identity" aria-label="Signed-in user">
                <div className="user-identity-text">
                  <span className="user-name">{user.full_name}</span>
                  <span className="user-email mono">{user.email}</span>
                </div>
                <span
                  className={`badge ${
                    user.role === "ADJUSTER" ? "badge-domain" : "badge-clean"
                  }`}
                >
                  {user.role}
                </span>
              </div>
            )}

            <div className="health-pill">
              <span
                className={`dot ${apiOnline ? "online" : "offline"}`}
                aria-hidden="true"
              />
              <span>
                {apiOnline === null
                  ? "Checking API..."
                  : apiOnline
                    ? "FastAPI Connected"
                    : "API Offline"}
              </span>
            </div>

            {user && (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={logout}
              >
                Sign Out
              </button>
            )}
          </div>
        </div>
      </header>

      <main className="main-container">
        {initializing ? (
          <div className="auth-shell">
            <div className="card auth-card">
              <p className="card-subtitle" style={{ margin: 0, textAlign: "center" }}>
                Validating session...
              </p>
            </div>
          </div>
        ) : !user ? (
          <AuthView />
        ) : user.role === "ADJUSTER" ? (
          <AdjusterWorkbench />
        ) : (
          <CustomerPortal />
        )}
      </main>
    </div>
  );
}
