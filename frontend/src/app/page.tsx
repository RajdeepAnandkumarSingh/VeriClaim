"use client";

import { useCallback, useEffect, useState } from "react";

import { AdjusterWorkbench } from "@/components/AdjusterWorkbench";
import { AuthView } from "@/components/AuthView";
import { CustomerPortal } from "@/components/CustomerPortal";
import { StripeRibbonBackground } from "@/components/StripeRibbonBackground";
import { useAuth } from "@/context/AuthContext";
import { checkApiHealth } from "@/lib/api";

export default function HomePage() {
  const { user, initializing, login, logout } = useAuth();
  const [apiOnline, setApiOnline] = useState<boolean | null>(null);
  const [demoSubmitting, setDemoSubmitting] = useState(false);
  const [demoError, setDemoError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void checkApiHealth().then((ok) => {
      if (active) setApiOnline(ok);
    });
    return () => {
      active = false;
    };
  }, []);

  const handleDemoLogin = useCallback(
    async (demoEmail: string, demoPassword: string) => {
      setDemoError(null);
      setDemoSubmitting(true);
      try {
        await login({ email: demoEmail, password: demoPassword });
      } catch (err) {
        setDemoError(
          err instanceof Error
            ? err.message
            : "Demo login failed. Check API connectivity.",
        );
      } finally {
        setDemoSubmitting(false);
      }
    },
    [login],
  );

  const isLanding = !initializing && !user;

  return (
    <div className={isLanding ? "landing-viewport" : "workspace-viewport"}>
      {!isLanding && !initializing && user && (
        <StripeRibbonBackground variant="ambient" />
      )}
      <header className={`topbar ${isLanding ? "topbar-landing" : ""}`}>
        <div className="topbar-inner">
          <div className="topbar-left">
            <div className="brand">
              <div className="brand-mark">VC</div>
              <div>
                <h1 className="brand-title">VeriClaim</h1>
                {!isLanding && (
                  <p className="brand-subtitle">
                    Multimodal Claim Verification &amp; Fraud Audit
                  </p>
                )}
              </div>
            </div>

            {isLanding && (
              <nav className="landing-nav" aria-label="Platform Capabilities">
                <span className="landing-nav-item">Multimodal AI</span>
                <span className="landing-nav-item">Fraud Graph</span>
                <span className="landing-nav-item">HITL Audit</span>
              </nav>
            )}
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
                    user.role === "ADJUSTER" ? "badge-clean" : "badge-domain"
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

            {isLanding && (
              <>
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  disabled={demoSubmitting}
                  onClick={() =>
                    void handleDemoLogin("claimant@vericlaim.demo", "Claimant123!")
                  }
                >
                  Demo Claimant
                </button>
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  disabled={demoSubmitting}
                  onClick={() =>
                    void handleDemoLogin("adjuster@vericlaim.demo", "Adjuster123!")
                  }
                >
                  Demo Adjuster &rsaquo;
                </button>
              </>
            )}

            {user && (
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                onClick={logout}
              >
                Sign Out
              </button>
            )}
          </div>
        </div>
      </header>

      {initializing ? (
        <main className="main-container">
          <div className="auth-shell">
            <div className="card auth-card">
              <p className="card-subtitle" style={{ margin: 0, textAlign: "center" }}>
                Validating session...
              </p>
            </div>
          </div>
        </main>
      ) : !user ? (
        <AuthView
          externalSubmitting={demoSubmitting}
          externalError={demoError}
          onDemoLogin={handleDemoLogin}
        />
      ) : (
        <main className="main-container">
          {user.role === "ADJUSTER" ? (
            <AdjusterWorkbench />
          ) : (
            <CustomerPortal />
          )}
        </main>
      )}
    </div>
  );
}
