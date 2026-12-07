"use client";

import { FormEvent, useState } from "react";

import { StripeRibbonBackground } from "@/components/StripeRibbonBackground";
import { VeriClaimLogo } from "@/components/VeriClaimLogo";
import { useAuth } from "@/context/AuthContext";

type AuthTab = "signin" | "register";

interface AuthViewProps {
  externalSubmitting?: boolean;
  externalError?: string | null;
  onDemoLogin?: (email: string, password: string) => Promise<void>;
}

const TECH_STACK_BADGES = [
  "Gemini 3.5",
  "LangGraph",
  "Qdrant",
  "Neo4j",
  "FastAPI",
  "PostgreSQL",
  "Redis",
] as const;

export function AuthView({
  externalSubmitting = false,
  externalError = null,
  onDemoLogin,
}: AuthViewProps) {
  const { login, register } = useAuth();
  const [activeTab, setActiveTab] = useState<AuthTab>("signin");
  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const isBusy = submitting || externalSubmitting;
  const visibleError = errorMsg ?? externalError;

  function switchTab(tab: AuthTab) {
    setActiveTab(tab);
    setErrorMsg(null);
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setErrorMsg(null);

    const trimmedEmail = email.trim();
    if (!trimmedEmail || !password) {
      setErrorMsg("Please enter both your email address and password.");
      return;
    }

    if (activeTab === "register") {
      if (!fullName.trim()) {
        setErrorMsg("Please enter your full name.");
        return;
      }
      if (password.length < 8) {
        setErrorMsg("Password must be at least 8 characters long.");
        return;
      }
    }

    setSubmitting(true);
    try {
      if (activeTab === "signin") {
        await login({ email: trimmedEmail, password });
      } else {
        await register({
          full_name: fullName.trim(),
          email: trimmedEmail,
          password,
        });
      }
    } catch (err) {
      setErrorMsg(
        err instanceof Error ? err.message : "Authentication failed. Please try again.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  async function triggerDemoLogin(demoEmail: string, demoPassword: string) {
    setErrorMsg(null);
    if (onDemoLogin) {
      await onDemoLogin(demoEmail, demoPassword);
      return;
    }
    setSubmitting(true);
    try {
      await login({ email: demoEmail, password: demoPassword });
    } catch (err) {
      setErrorMsg(
        err instanceof Error ? err.message : "Demo login failed. Check API connectivity.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main className="hero-stage">
      <StripeRibbonBackground />

      <div className="hero-inner">
        <div className="hero-grid">
          {/* Left Editorial Hero Column */}
          <div className="hero-editorial">
            <div className="hero-eyebrow mono tabular-nums">
              <span className="hero-eyebrow-dot" aria-hidden="true" />
              <span>
                Claims audited deterministically &middot; 4 Modalities &middot; 0% LLM Math Drift
              </span>
            </div>

            <h2 className="hero-headline">
              <span className="hero-headline-primary">
                Multimodal claim verification built for zero-trust auditing.
              </span>{" "}
              <span className="hero-headline-muted">
                Cross-check damage photos, invoices, voice notes, and policy contracts with Neo4j fraud graphs and Human-in-the-Loop checkpoints.
              </span>
            </h2>

            <div className="hero-cta-row">
              <button
                type="button"
                className="btn btn-primary hero-cta-primary"
                disabled={isBusy}
                onClick={() =>
                  void triggerDemoLogin("claimant@vericlaim.demo", "Claimant123!")
                }
              >
                Try Demo Claimant &rsaquo;
              </button>

              <button
                type="button"
                className="hero-cta-link"
                disabled={isBusy}
                onClick={() =>
                  void triggerDemoLogin("adjuster@vericlaim.demo", "Adjuster123!")
                }
              >
                Open Adjuster Workbench &rsaquo;
              </button>
            </div>
          </div>

          {/* Right Floating Frosted Auth Card */}
          <div className="hero-card-col">
            <section className="hero-auth-card" aria-labelledby="auth-heading">
              <div className="auth-header">
                <div className="auth-logo-wrap">
                  <VeriClaimLogo size={40} showWordmark={false} />
                </div>
                <h3 id="auth-heading" className="card-title auth-title">
                  Sign in to VeriClaim
                </h3>
                <p className="card-subtitle auth-subtitle">
                  Role-locked access for Claimants and Adjusters
                </p>
              </div>

              <div className="auth-tabs" role="tablist" aria-label="Authentication Mode">
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeTab === "signin"}
                  className={`auth-tab ${activeTab === "signin" ? "active" : ""}`}
                  onClick={() => switchTab("signin")}
                  disabled={isBusy}
                >
                  Sign In
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeTab === "register"}
                  className={`auth-tab ${activeTab === "register" ? "active" : ""}`}
                  onClick={() => switchTab("register")}
                  disabled={isBusy}
                >
                  Create Account
                </button>
              </div>

              {visibleError && (
                <div className="alert alert-danger" role="alert">
                  {visibleError}
                </div>
              )}

              <form onSubmit={handleSubmit}>
                {activeTab === "register" && (
                  <div className="form-group">
                    <label className="form-label" htmlFor="auth-full-name">
                      Full Name
                    </label>
                    <input
                      id="auth-full-name"
                      type="text"
                      className="input"
                      placeholder="Jordan Taylor"
                      value={fullName}
                      onChange={(e) => setFullName(e.target.value)}
                      autoComplete="name"
                      required
                      disabled={isBusy}
                    />
                  </div>
                )}

                <div className="form-group">
                  <label className="form-label" htmlFor="auth-email">
                    Email Address
                  </label>
                  <input
                    id="auth-email"
                    type="email"
                    className="input"
                    placeholder="name@example.com"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    autoComplete="email"
                    required
                    disabled={isBusy}
                  />
                </div>

                <div className="form-group">
                  <label className="form-label" htmlFor="auth-password">
                    Password
                  </label>
                  <input
                    id="auth-password"
                    type="password"
                    className="input"
                    placeholder={
                      activeTab === "register" ? "Minimum 8 characters" : "Enter password"
                    }
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    autoComplete={
                      activeTab === "register" ? "new-password" : "current-password"
                    }
                    required
                    disabled={isBusy}
                  />
                </div>

                <button
                  type="submit"
                  className="btn btn-primary auth-submit-btn"
                  disabled={isBusy}
                >
                  {isBusy
                    ? activeTab === "signin"
                      ? "Signing In..."
                      : "Creating Account..."
                    : activeTab === "signin"
                      ? "Sign In"
                      : "Create Account"}
                </button>
              </form>

              <div className="auth-divider">
                <span>Quick Demo Access</span>
              </div>

              <div className="demo-actions">
                <button
                  type="button"
                  className="btn btn-secondary demo-btn"
                  disabled={isBusy}
                  onClick={() =>
                    void triggerDemoLogin("claimant@vericlaim.demo", "Claimant123!")
                  }
                >
                  <span>Continue as Demo Claimant</span>
                  <span className="mono demo-hint">claimant@vericlaim.demo</span>
                </button>

                <button
                  type="button"
                  className="btn btn-secondary demo-btn"
                  disabled={isBusy}
                  onClick={() =>
                    void triggerDemoLogin("adjuster@vericlaim.demo", "Adjuster123!")
                  }
                >
                  <span>Continue as Demo Adjuster</span>
                  <span className="mono demo-hint">adjuster@vericlaim.demo</span>
                </button>
              </div>
            </section>
          </div>
        </div>

        {/* Bottom Tech-Stack Trust Strip */}
        <footer className="trust-strip" aria-label="VeriClaim Technology Stack">
          <span className="trust-strip-label">Powered by</span>
          <div className="trust-strip-items">
            {TECH_STACK_BADGES.map((tech, idx) => (
              <span key={tech} className="trust-badge-group">
                <span className="trust-badge">{tech}</span>
                {idx < TECH_STACK_BADGES.length - 1 && (
                  <span className="trust-sep" aria-hidden="true">
                    &middot;
                  </span>
                )}
              </span>
            ))}
          </div>
        </footer>
      </div>
    </main>
  );
}
