"use client";

import { useEffect, type ReactNode } from "react";

import { VeriClaimLogo } from "@/components/VeriClaimLogo";

interface AboutModalProps {
  open: boolean;
  onClose: () => void;
}

const PROBLEM_POINTS: ReadonlyArray<{
  title: string;
  description: ReactNode;
}> = [
  {
    title: "Cross-Modal Blind Spots",
    description:
      "Catching mismatches between damage photos, inflated repair/medical bills, and spoken claimant statements.",
  },
  {
    title: "Zero LLM Math Drift",
    description: (
      <>
        Eliminating hallucinated deductible, depreciation, and coverage-cap
        arithmetic via deterministic <code className="modal-code">Decimal</code>{" "}
        execution.
      </>
    ),
  },
  {
    title: "Adversarial Evidence Defense",
    description:
      "Neutralizing prompt injections hidden inside uploaded bills/documents before they reach reasoning nodes.",
  },
];

const CORE_PILLARS: ReadonlyArray<{
  badge: string;
  title: string;
  description: ReactNode;
}> = [
  {
    badge: "Pillar 1",
    title: "Multimodal Forensics & Schema Extraction",
    description: (
      <>
        Cross-verifies damage photos (<code className="modal-code">PIL.ExifTags</code>{" "}
        metadata &amp; perceptual <code className="modal-code">pHash</code>),
        layout-aware PDF/OCR bills (<code className="modal-code">pymupdf</code>{" "}
        + <code className="modal-code">pdfplumber</code>), and claimant voice
        notes (Gemini Audio / <code className="modal-code">faster-whisper</code>)
        into strict Pydantic v2 schemas. Missing EXIF metadata is surfaced
        transparently as a low-severity{" "}
        <code className="modal-code">EVIDENCE_QUALITY_WARNING</code> rather than
        inflating fraud risk.
      </>
    ),
  },
  {
    badge: "Pillar 2",
    title: "Page-Aware Hybrid Policy RAG & Semantic Cache",
    description: (
      <>
        Combines Qdrant dense vector search (
        <code className="modal-code">all-MiniLM-L6-v2</code>) with BM25 lexical
        retrieval via Reciprocal Rank Fusion (<code className="modal-code">k=60</code>)
        and cross-encoder reranking (<code className="modal-code">ms-marco-MiniLM-L-6-v2</code>)
        for exact page-level policy citations, fronted by a Redis cosine-similarity
        (<code className="modal-code">&gt;= 0.92</code>) semantic cache.
      </>
    ),
  },
  {
    badge: "Pillar 3",
    title: "Neo4j Fraud Graph, Velocity & OWASP LLM01 Security",
    description: (
      <>
        Queries shared-entity graphs and perceptual-hash clusters to flag reused
        photos (<code className="modal-code">Hamming distance &lt;= 5</code>),
        duplicate vendor invoices, repeat asset claims, vendor-claimant collusion,
        30-day early policy inception claims, and multi-claimant vendor velocity (
        <code className="modal-code">&gt;= 3</code> claimants). Separately, a local
        PII/PHI redactor masks emails, phones, and government IDs before external LLM
        prompts, while OWASP LLM01 <code className="modal-code">PromptInjectionGuard</code>{" "}
        raises a dedicated Security Review Flag without distorting fraud risk.
      </>
    ),
  },
  {
    badge: "Pillar 4",
    title: "ISO 4217 Payouts, OCC Concurrency & SHA-256 Audit PDF",
    description: (
      <>
        Enforces auditable <code className="modal-code">MCPServer</code> tool
        boundaries with pure Python <code className="modal-code">Decimal</code>{" "}
        ISO 4217 multi-currency math (<code className="modal-code">USD</code>,{" "}
        <code className="modal-code">INR</code>, <code className="modal-code">EUR</code>,{" "}
        <code className="modal-code">GBP</code>, <code className="modal-code">AED</code>,{" "}
        <code className="modal-code">JPY</code>, <code className="modal-code">KWD</code>)
        and regional profiles (<code className="modal-code">US/IN/EU/UK/AE</code>),
        PostgreSQL Optimistic Concurrency Control (<code className="modal-code">OCC</code>),
        supplemental evidence workflows, and downloadable SHA-256 Claim Audit &amp;
        Settlement Packet PDFs.
      </>
    ),
  },
];

const GUARDRAIL_HIGHLIGHTS: ReadonlyArray<{
  badge: string;
  title: string;
  description: ReactNode;
}> = [
  {
    badge: "Security & API",
    title: "Zero-Trust Auth, PII Redaction & OCC",
    description: (
      <>
        JWT <code className="modal-code">CLAIMANT</code>/
        <code className="modal-code">ADJUSTER</code> RBAC, local PII/PHI masking,
        Optimistic Concurrency Control (<code className="modal-code">409 Conflict</code>),
        and 24h <code className="modal-code">Idempotency-Key</code> deduplication.
      </>
    ),
  },
  {
    badge: "Eval & CI",
    title: "CI Regression Gate",
    description:
      "30-case Deterministic Regression Suite validating payout math, citation grounding, and prompt-injection defense.",
  },
  {
    badge: "Inference",
    title: "Flexible Model Routing",
    description: (
      <>
        <code className="modal-code">ModelRouter</code> abstraction running cloud
        Gemini 3.5 Flash-Lite in production with drop-in local SLM support.
      </>
    ),
  },
];

export function AboutModal({ open, onClose }: AboutModalProps) {
  useEffect(() => {
    if (!open) return;
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        onClose();
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="about-vericlaim-title"
      onClick={onClose}
    >
      <div
        className="modal-card modal-card-wide"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <VeriClaimLogo size={28} />
            <h2 id="about-vericlaim-title" className="modal-title">
              About VeriClaim
            </h2>
            <p className="modal-subtitle">
              Multimodal insurance claim decision-support and fraud-auditing platform across Auto, Health, Warranty, and Logistics claims.
            </p>
          </div>
          <button
            type="button"
            className="modal-close-btn"
            aria-label="Close About VeriClaim"
            onClick={onClose}
          >
            &times;
          </button>
        </div>

        <section className="modal-section" aria-labelledby="about-problem-heading">
          <div id="about-problem-heading" className="modal-section-label">
            The Problem We Solve
          </div>
          <div className="modal-three-col">
            {PROBLEM_POINTS.map((item) => (
              <div key={item.title} className="modal-mini-card">
                <h3 className="modal-mini-title">{item.title}</h3>
                <p className="modal-mini-desc">{item.description}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="modal-section" aria-labelledby="about-pillars-heading">
          <div id="about-pillars-heading" className="modal-section-label">
            Core Engineering Architecture
          </div>
          <div className="modal-steps">
            {CORE_PILLARS.map((pillar) => (
              <div key={pillar.badge} className="modal-step-card">
                <div className="modal-step-top">
                  <span className="badge badge-domain">{pillar.badge}</span>
                  <h3 className="modal-step-title">{pillar.title}</h3>
                </div>
                <p className="modal-step-desc">{pillar.description}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="modal-section" aria-labelledby="about-guardrails-heading">
          <div id="about-guardrails-heading" className="modal-section-label">
            Architecture &amp; Production Guardrails
          </div>
          <div className="modal-three-col">
            {GUARDRAIL_HIGHLIGHTS.map((item) => (
              <div key={item.title} className="modal-mini-card modal-mini-card-tint">
                <span className="modal-mini-badge">{item.badge}</span>
                <h3 className="modal-mini-title">{item.title}</h3>
                <p className="modal-mini-desc">{item.description}</p>
              </div>
            ))}
          </div>
        </section>

        <div className="modal-notice" role="note">
          <strong>Decision-Support Notice:</strong> All risk signals, policy citations, and estimated payout breakdowns generated by VeriClaim are{" "}
          <strong>decision-support recommendations for human adjusters</strong>—final settlement approvals, overrides, and rejections remain under human authority.
        </div>

        <div className="modal-footer modal-footer-between">
          <a
            href="https://github.com/RajdeepAnandkumarSingh/VeriClaim"
            target="_blank"
            rel="noreferrer"
            className="modal-footer-link"
          >
            View Source &amp; ADRs on GitHub &rsaquo;
          </a>
          <button type="button" className="btn btn-primary btn-sm" onClick={onClose}>
            Close
          </button>
        </div>
      </div>
    </div>
  );
}
