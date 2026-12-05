"use client";

import { useCallback, useEffect, useState } from "react";

import { AdjusterWorkbench } from "@/components/AdjusterWorkbench";
import { AuthView } from "@/components/AuthView";
import { CustomerPortal } from "@/components/CustomerPortal";
import {
  HowItWorksModal,
  type HowItWorksStep,
} from "@/components/HowItWorksModal";
import { StripeRibbonBackground } from "@/components/StripeRibbonBackground";
import { VeriClaimLogo } from "@/components/VeriClaimLogo";
import { useAuth } from "@/context/AuthContext";
import { checkApiHealth } from "@/lib/api";

export default function HomePage() {
  const { user, initializing, login, logout } = useAuth();
  const [apiOnline, setApiOnline] = useState<boolean | null>(null);
  const [demoSubmitting, setDemoSubmitting] = useState(false);
  const [demoError, setDemoError] = useState<string | null>(null);
  const [howItWorksOpen, setHowItWorksOpen] = useState(false);
  const [highlightStep, setHighlightStep] = useState<HowItWorksStep | null>(
    null,
  );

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

  const openHowItWorks = useCallback((step: HowItWorksStep | null = null) => {
    setHighlightStep(step);
    setHowItWorksOpen(true);
  }, []);

  const isLanding = !initializing && !user;

  return (
    <div className={isLanding ? "landing-viewport" : "workspace-viewport"}>
      {!isLanding && !initializing && user && (
        <StripeRibbonBackground variant="ambient" />
      )}
      <header className={`topbar ${isLanding ? "topbar-landing" : ""}`}>
        <div className="topbar-inner">
          <div className="topbar-left">
            <VeriClaimLogo
              size={32}
              subtitle={
                isLanding
                  ? undefined
                  : "Multimodal Claim Verification & Fraud Audit"
              }
            />

            {isLanding && (
              <nav className="landing-nav" aria-label="Platform Capabilities">
                <button
                  type="button"
                  className="landing-nav-btn"
                  onClick={() => openHowItWorks(1)}
                >
                  Multimodal AI
                </button>
                <button
                  type="button"
                  className="landing-nav-btn"
                  onClick={() => openHowItWorks(2)}
                >
                  Fraud Graph
                </button>
                <button
                  type="button"
                  className="landing-nav-btn"
                  onClick={() => openHowItWorks(3)}
                >
                  HITL Audit
                </button>
              </nav>
            )}
          </div>

          <div className="topbar-actions">
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={() => openHowItWorks(null)}
            >
              How It Works
            </button>

            <a
              href="https://github.com/RajdeepAnandkumarSingh/VeriClaim"
              target="_blank"
              rel="noreferrer"
              className="nav-icon-link"
              aria-label="VeriClaim GitHub repository"
            >
              <svg
                width="16"
                height="16"
                viewBox="0 0 24 24"
                fill="currentColor"
                aria-hidden="true"
              >
                <path
                  fillRule="evenodd"
                  clipRule="evenodd"
                  d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.53 1.032 1.53 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0112 6.844c.85.004 1.705.115 2.504.337 1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0022 12.017C22 6.484 17.522 2 12 2z"
                />
              </svg>
              <span>GitHub</span>
            </a>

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

      <HowItWorksModal
        open={howItWorksOpen}
        highlightStep={highlightStep}
        onClose={() => setHowItWorksOpen(false)}
      />
    </div>
  );
}
