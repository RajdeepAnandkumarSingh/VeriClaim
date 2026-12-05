"use client";

import { useEffect } from "react";

import { VeriClaimLogo } from "@/components/VeriClaimLogo";

export type HowItWorksStep = 1 | 2 | 3;

interface HowItWorksModalProps {
  open: boolean;
  highlightStep?: HowItWorksStep | null;
  onClose: () => void;
}

const STEPS: ReadonlyArray<{
  step: HowItWorksStep;
  badge: string;
  title: string;
  description: string;
}> = [
  {
    step: 1,
    badge: "Step 1",
    title: "Multimodal Intake (Claimant)",
    description:
      "Upload damage photo, PDF invoice, voice note, and policy schedule.",
  },
  {
    step: 2,
    badge: "Step 2",
    title: "Zero-Trust AI Audit",
    description:
      "Gemini 3.5 extracts structured facts, Qdrant CRAG cites exact policy pages, and Neo4j + pHash flag cross-claim anomalies.",
  },
  {
    step: 3,
    badge: "Step 3",
    title: "Deterministic HITL (Adjuster)",
    description:
      "High-risk claims pause at a PostgreSQL LangGraph checkpoint for Approve / Override / Reject.",
  },
];

export function HowItWorksModal({
  open,
  highlightStep = null,
  onClose,
}: HowItWorksModalProps) {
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
      aria-labelledby="how-it-works-title"
      onClick={onClose}
    >
      <div
        className="modal-card"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <VeriClaimLogo size={28} />
            <h2 id="how-it-works-title" className="modal-title">
              How VeriClaim Works
            </h2>
            <p className="modal-subtitle">
              End-to-end deterministic multimodal verification and human-in-the-loop settlement auditing.
            </p>
          </div>
          <button
            type="button"
            className="modal-close-btn"
            aria-label="Close How It Works"
            onClick={onClose}
          >
            &times;
          </button>
        </div>

        <div className="modal-steps">
          {STEPS.map((item) => {
            const isHighlighted = highlightStep === item.step;
            return (
              <div
                key={item.step}
                className={`modal-step-card ${isHighlighted ? "highlighted" : ""}`}
              >
                <div className="modal-step-top">
                  <span className="badge badge-domain">{item.badge}</span>
                  <h3 className="modal-step-title">{item.title}</h3>
                </div>
                <p className="modal-step-desc">{item.description}</p>
              </div>
            );
          })}
        </div>

        <div className="modal-footer">
          <button type="button" className="btn btn-primary btn-sm" onClick={onClose}>
            Got it
          </button>
        </div>
      </div>
    </div>
  );
}
