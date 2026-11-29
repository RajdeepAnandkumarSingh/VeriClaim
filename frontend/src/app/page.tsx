"use client";

import { useEffect, useState } from "react";

import { AdjusterWorkbench } from "@/components/AdjusterWorkbench";
import { CustomerPortal } from "@/components/CustomerPortal";
import { checkApiHealth } from "@/lib/api";

type Workspace = "customer" | "adjuster";

export default function HomePage() {
  const [workspace, setWorkspace] = useState<Workspace>("customer");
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

          <nav className="nav-tabs" aria-label="Workspace Switcher">
            <button
              type="button"
              className={`nav-tab ${workspace === "customer" ? "active" : ""}`}
              onClick={() => setWorkspace("customer")}
            >
              Customer Portal
            </button>
            <button
              type="button"
              className={`nav-tab ${workspace === "adjuster" ? "active" : ""}`}
              onClick={() => setWorkspace("adjuster")}
            >
              Adjuster Review Workbench
            </button>
          </nav>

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
                  : "API Offline (localhost:8000)"}
            </span>
          </div>
        </div>
      </header>

      <main className="main-container">
        {workspace === "customer" ? <CustomerPortal /> : <AdjusterWorkbench />}
      </main>
    </div>
  );
}
