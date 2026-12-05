"use client";

import { FormEvent, useState } from "react";

import { useAuth } from "@/context/AuthContext";

type AuthTab = "signin" | "register";

export function AuthView() {
  const { login, register } = useAuth();
  const [activeTab, setActiveTab] = useState<AuthTab>("signin");
  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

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

  async function handleDemoLogin(demoEmail: string, demoPassword: string) {
    setErrorMsg(null);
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
    <div className="auth-shell">
      <section className="card auth-card" aria-labelledby="auth-heading">
        <div className="auth-header">
          <div className="brand-mark auth-brand-mark">VC</div>
          <h2 id="auth-heading" className="card-title auth-title">
            Sign in to VeriClaim
          </h2>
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
            disabled={submitting}
          >
            Sign In
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "register"}
            className={`auth-tab ${activeTab === "register" ? "active" : ""}`}
            onClick={() => switchTab("register")}
            disabled={submitting}
          >
            Create Claimant Account
          </button>
        </div>

        {errorMsg && (
          <div className="alert alert-danger" role="alert">
            {errorMsg}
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
                disabled={submitting}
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
              disabled={submitting}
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
              placeholder={activeTab === "register" ? "Minimum 8 characters" : "Enter password"}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete={activeTab === "register" ? "new-password" : "current-password"}
              required
              disabled={submitting}
            />
          </div>

          <button
            type="submit"
            className="btn btn-primary auth-submit-btn"
            disabled={submitting}
          >
            {submitting
              ? activeTab === "signin"
                ? "Signing In..."
                : "Creating Account..."
              : activeTab === "signin"
                ? "Sign In"
                : "Create Claimant Account"}
          </button>
        </form>

        <div className="auth-divider">
          <span>Quick Demo Access</span>
        </div>

        <div className="demo-actions">
          <button
            type="button"
            className="btn btn-secondary demo-btn"
            disabled={submitting}
            onClick={() =>
              void handleDemoLogin("claimant@vericlaim.demo", "Claimant123!")
            }
          >
            <span>Continue as Demo Claimant</span>
            <span className="mono demo-hint">claimant@vericlaim.demo</span>
          </button>

          <button
            type="button"
            className="btn btn-secondary demo-btn"
            disabled={submitting}
            onClick={() =>
              void handleDemoLogin("adjuster@vericlaim.demo", "Adjuster123!")
            }
          >
            <span>Continue as Demo Adjuster</span>
            <span className="mono demo-hint">adjuster@vericlaim.demo</span>
          </button>
        </div>
      </section>
    </div>
  );
}
