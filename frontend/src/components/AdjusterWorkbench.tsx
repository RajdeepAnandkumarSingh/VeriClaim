"use client";

import { useCallback, useEffect, useState } from "react";

import { useAuth } from "@/context/AuthContext";
import {
  ApiError,
  downloadClaimAuditPacket,
  getAllClaims,
  getClaimStatus,
  getReviewQueue,
  submitAdjusterReview,
  verifyClaimAudit,
} from "@/lib/api";
import { formatCurrency } from "@/lib/currency";
import type {
  AdjusterDecisionRequest,
  AuditVerificationResult,
  ClaimStatusResponse,
  DecisionTraceStage,
  EvidenceInvestigationReport,
  FraudScoreComponent,
  ReviewQueueItem,
} from "@/types/claims";

type QueueFilter = "ALL" | "REVIEW_QUEUE" | "FLAGGED_FRAUD" | "COMPLETED";

function deriveDisplayBadge(item: ReviewQueueItem): {
  label: string;
  className: string;
} {
  const hasSecurityFlag = Boolean(
    item.contradiction_report?.security_risk_flag ||
      (item.contradiction_report?.security_flags?.length ?? 0) > 0 ||
      item.contradictions.some((c) => c.contradiction_type === "PROMPT_INJECTION"),
  );
  if (item.fraud_score >= 0.65 || item.contradiction_report?.is_flagged) {
    return { label: "FLAGGED_FRAUD", className: "badge-fraud" };
  }
  if (hasSecurityFlag) {
    return { label: "SECURITY_REVIEW", className: "badge-security" };
  }
  if (item.status === "AWAITING_HUMAN_REVIEW") {
    return { label: "AWAITING_HUMAN_REVIEW", className: "badge-review" };
  }
  if (item.status === "COMPLETED") {
    return { label: "CLEAN", className: "badge-clean" };
  }
  return { label: item.status, className: "badge-domain" };
}

export function AdjusterWorkbench() {
  const { user } = useAuth();
  const [filter, setFilter] = useState<QueueFilter>("ALL");
  const [allClaims, setAllClaims] = useState<ReviewQueueItem[]>([]);
  const [reviewQueue, setReviewQueue] = useState<ReviewQueueItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const [overrideAmount, setOverrideAmount] = useState("");
  const [reviewerNotes, setReviewerNotes] = useState("");
  const [submittingDecision, setSubmittingDecision] = useState(false);
  const [conflictMsg, setConflictMsg] = useState<string | null>(null);
  const [downloadingPdf, setDownloadingPdf] = useState(false);
  const [selectedDetail, setSelectedDetail] = useState<ClaimStatusResponse | null>(null);
  const [verifyingAudit, setVerifyingAudit] = useState(false);
  const [auditVerification, setAuditVerification] =
    useState<AuditVerificationResult | null>(null);
  const [activeTraceSection, setActiveTraceSection] = useState<string | null>(null);
  const [decisionResult, setDecisionResult] =
    useState<EvidenceInvestigationReport | null>(null);

  const loadClaims = useCallback(async () => {
    setLoading(true);
    setErrorMsg(null);
    try {
      const [allResp, queueResp] = await Promise.all([
        getAllClaims(),
        getReviewQueue(),
      ]);
      setAllClaims(allResp.items);
      setReviewQueue(queueResp.items);
      if (!selectedId && allResp.items.length > 0) {
        setSelectedId(allResp.items[0].claim_id);
      }
    } catch (err) {
      setErrorMsg(
        err instanceof Error
          ? err.message
          : "Could not load claims from http://localhost:8000",
      );
    } finally {
      setLoading(false);
    }
  }, [selectedId]);

  useEffect(() => {
    void loadClaims();
  }, [loadClaims]);

  const visibleClaims = (() => {
    if (filter === "REVIEW_QUEUE") return reviewQueue;
    if (filter === "FLAGGED_FRAUD") {
      return allClaims.filter(
        (c) => c.fraud_score >= 0.65 || c.contradiction_report?.is_flagged,
      );
    }
    if (filter === "COMPLETED") {
      return allClaims.filter((c) => c.status === "COMPLETED");
    }
    return allClaims;
  })();

  const selectedClaim =
    visibleClaims.find((c) => c.claim_id === selectedId) ??
    allClaims.find((c) => c.claim_id === selectedId) ??
    visibleClaims[0] ??
    null;

  const activeClaimId = selectedClaim?.claim_id ?? null;
  const activeClaimUpdatedAt = selectedClaim?.updated_at ?? null;

  useEffect(() => {
    setAuditVerification(null);
    setActiveTraceSection(null);
    if (!activeClaimId) {
      setSelectedDetail(null);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const detail = await getClaimStatus(activeClaimId);
        if (!cancelled) {
          setSelectedDetail(detail);
        }
      } catch {
        if (!cancelled) {
          setSelectedDetail(null);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeClaimId, activeClaimUpdatedAt]);

  async function handleVerifyAudit(targetClaimId: string) {
    setVerifyingAudit(true);
    setErrorMsg(null);
    try {
      const result = await verifyClaimAudit(targetClaimId);
      setAuditVerification(result);
    } catch (err) {
      setErrorMsg(
        err instanceof Error ? err.message : "Failed to verify audit SHA-256 integrity.",
      );
    } finally {
      setVerifyingAudit(false);
    }
  }

  function resolveTraceSectionId(stageNumber: number): string {
    switch (stageNumber) {
      case 1:
        return "trace-section-evidence";
      case 2:
        return "trace-section-extracted";
      case 3:
        return "trace-section-contradictions";
      case 4:
        return "trace-section-recommended";
      default:
        return "trace-section-decision";
    }
  }

  function handleTraceStageClick(stageNumber: number) {
    const sectionId = resolveTraceSectionId(stageNumber);
    setActiveTraceSection(sectionId);
    const el = document.getElementById(sectionId);
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
    window.setTimeout(() => {
      setActiveTraceSection((prev) => (prev === sectionId ? null : prev));
    }, 1800);
  }

  async function handleDecision(decision: AdjusterDecisionRequest["decision"]) {
    if (!selectedClaim) return;
    setSubmittingDecision(true);
    setErrorMsg(null);
    setConflictMsg(null);
    setDecisionResult(null);
    try {
      const parsedOverride =
        decision === "OVERRIDDEN" ? Number.parseFloat(overrideAmount) : null;
      if (
        decision === "OVERRIDDEN" &&
        (parsedOverride === null || Number.isNaN(parsedOverride) || parsedOverride < 0)
      ) {
        setErrorMsg("Enter a valid non-negative override payout amount.");
        setSubmittingDecision(false);
        return;
      }
      if (decision === "NEEDS_ADDITIONAL_EVIDENCE" && !reviewerNotes.trim()) {
        setErrorMsg(
          "Enter instructions in Adjuster Audit Notes specifying what additional evidence is required.",
        );
        setSubmittingDecision(false);
        return;
      }

      const report = await submitAdjusterReview(selectedClaim.claim_id, {
        decision,
        adjusted_amount: parsedOverride,
        reviewer_notes: reviewerNotes.trim() || `Adjuster submitted ${decision}`,
        reviewer_id: user?.email ?? "adjuster-workbench-ui",
        requested_evidence_notes:
          decision === "NEEDS_ADDITIONAL_EVIDENCE" ? reviewerNotes.trim() : null,
        expected_version: selectedClaim.version ?? 1,
      });
      setDecisionResult(report);
      await loadClaims();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setConflictMsg(
          err.message ||
            "Claim was modified by another adjuster; refresh and retry.",
        );
      } else {
        setErrorMsg(err instanceof Error ? err.message : "Failed to submit decision.");
      }
    } finally {
      setSubmittingDecision(false);
    }
  }

  async function handleDownloadPdf(targetClaimId: string) {
    setDownloadingPdf(true);
    setErrorMsg(null);
    try {
      await downloadClaimAuditPacket(targetClaimId);
    } catch (err) {
      setErrorMsg(
        err instanceof Error ? err.message : "Failed to download audit packet PDF.",
      );
    } finally {
      setDownloadingPdf(false);
    }
  }

  const securityFindings = (selectedClaim?.contradictions ?? []).filter(
    (c) => c.contradiction_type === "PROMPT_INJECTION",
  );
  const evidenceQualityWarnings = (selectedClaim?.contradictions ?? []).filter(
    (c) => c.contradiction_type === "EVIDENCE_QUALITY_WARNING",
  );
  const fraudContradictions = (selectedClaim?.contradictions ?? []).filter(
    (c) =>
      c.contradiction_type !== "PROMPT_INJECTION" &&
      c.contradiction_type !== "EVIDENCE_QUALITY_WARNING",
  );
  const injectionFound = Boolean(
    selectedClaim?.contradiction_report?.security_risk_flag ||
      (selectedClaim?.contradiction_report?.security_flags?.length ?? 0) > 0 ||
      securityFindings.length > 0,
  );
  const dupMatches =
    selectedClaim?.contradiction_report?.graph_fraud_report?.duplicate_photo_matches ?? [];
  const collusionSignals =
    selectedClaim?.contradiction_report?.graph_fraud_report?.collusion_signals ?? [];
  const selectedCurrency =
    selectedClaim?.currency_code ??
    selectedClaim?.payout_breakdown?.currency_code ??
    "USD";
  const selectedRegion = selectedClaim?.region_code ?? "US";
  const activeFxSnapshot =
    selectedClaim?.fx_snapshot ?? selectedClaim?.unified_facts?.fx_snapshot ?? null;

  const traceStages: DecisionTraceStage[] = (() => {
    const backendStages = selectedDetail?.decision_trace ?? selectedClaim?.decision_trace;
    if (backendStages && backendStages.length > 0) {
      return backendStages;
    }
    if (!selectedClaim) return [];
    const artifactCount = selectedDetail?.artifacts?.length ?? 0;
    const hasExtracted = Boolean(
      selectedClaim.unified_facts?.damage_assessment ||
        selectedClaim.unified_facts?.invoice_extraction ||
        selectedClaim.unified_facts?.voice_transcript,
    );
    const hasFlags =
      (selectedClaim.contradictions?.length ?? 0) > 0 ||
      selectedClaim.fraud_score >= 0.45 ||
      injectionFound;
    return [
      {
        stage_number: 1,
        stage_key: "uploaded_evidence",
        title: "Uploaded Evidence",
        subtitle: "Photo · Invoice · Voice · Policy",
        status: artifactCount > 0 || hasExtracted ? "COMPLETED" : "PENDING",
        highlights:
          artifactCount > 0
            ? [`${artifactCount} artifact(s) hashed & stored`]
            : ["Evidence bundle received"],
      },
      {
        stage_number: 2,
        stage_key: "extracted_information",
        title: "Extracted Information",
        subtitle: "OCR · VLM · Transcription",
        status: hasExtracted ? "COMPLETED" : "PENDING",
        highlights: hasExtracted
          ? ["Structured UnifiedClaimFacts ready"]
          : ["Awaiting multimodal extraction"],
      },
      {
        stage_number: 3,
        stage_key: "verification_contradictions",
        title: "Verification & Contradictions",
        subtitle: "Cross-modal · Policy · Neo4j",
        status: hasFlags ? "FLAGGED" : hasExtracted ? "COMPLETED" : "PENDING",
        highlights: [
          `${fraudContradictions.length} fraud contradiction(s)`,
          `Fraud score ${(selectedClaim.fraud_score * 100).toFixed(0)}%`,
        ],
      },
      {
        stage_number: 4,
        stage_key: "recommended_decision",
        title: "Recommended Decision",
        subtitle: "Deterministic Decimal Payout",
        status: selectedClaim.payout_breakdown ? "COMPLETED" : "PENDING",
        highlights: selectedClaim.payout_breakdown
          ? [
              `Recommended: ${formatCurrency(
                selectedClaim.payout_breakdown.approved_payout,
                selectedCurrency,
              )}`,
            ]
          : ["Payout calculation pending"],
      },
      {
        stage_number: 5,
        stage_key: "human_adjuster_decision",
        title: "Human Adjuster Decision",
        subtitle: "HITL Sign-Off & Audit Trail",
        status:
          selectedClaim.status === "COMPLETED"
            ? "COMPLETED"
            : selectedClaim.status === "NEEDS_ADDITIONAL_EVIDENCE"
              ? "FLAGGED"
              : "PENDING",
        highlights:
          selectedClaim.status === "COMPLETED"
            ? ["Completed with adjuster sign-off"]
            : ["Awaiting adjuster review"],
      },
    ];
  })();

  const fraudAttribution: FraudScoreComponent[] =
    selectedDetail?.fraud_score_breakdown ?? selectedClaim?.fraud_score_breakdown ?? [];

  return (
    <div>
      <div
        className="card"
        style={{
          marginBottom: "1.25rem",
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          flexWrap: "wrap",
          gap: "0.75rem",
        }}
      >
        <div>
          <h2 className="card-title" style={{ marginBottom: "0.15rem" }}>
            Adjuster Review Workbench
          </h2>
          <p className="card-subtitle" style={{ marginBottom: 0 }}>
            Inspect multimodal contradictions, Neo4j relationship risk indicators, OWASP security flags, and resume LangGraph HITL checkpoints.
          </p>
        </div>

        <div className="filter-pills" role="group" aria-label="Claim Queue Filters">
          <button
            type="button"
            className={`pill-btn tabular-nums ${filter === "ALL" ? "active" : ""}`}
            onClick={() => setFilter("ALL")}
          >
            All Claims ({allClaims.length})
          </button>
          <button
            type="button"
            className={`pill-btn tabular-nums ${filter === "REVIEW_QUEUE" ? "active" : ""}`}
            onClick={() => setFilter("REVIEW_QUEUE")}
          >
            Review Queue ({reviewQueue.length})
          </button>
          <button
            type="button"
            className={`pill-btn ${filter === "FLAGGED_FRAUD" ? "active" : ""}`}
            onClick={() => setFilter("FLAGGED_FRAUD")}
          >
            Flagged Fraud
          </button>
          <button
            type="button"
            className={`pill-btn ${filter === "COMPLETED" ? "active" : ""}`}
            onClick={() => setFilter("COMPLETED")}
          >
            Completed
          </button>
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => void loadClaims()}>
            Refresh
          </button>
        </div>
      </div>

      {errorMsg && <div className="alert alert-danger">{errorMsg}</div>}
      {conflictMsg && (
        <div
          className="alert alert-warning"
          role="alert"
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: "0.75rem",
            flexWrap: "wrap",
          }}
        >
          <div>
            <strong>Version Conflict (409 OCC):</strong> {conflictMsg}
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => {
              setConflictMsg(null);
              void loadClaims();
            }}
          >
            Reload Latest Claim
          </button>
        </div>
      )}
      {decisionResult && (
        <div className="alert alert-success tabular-nums">
          <strong>Decision Finalized:</strong> {decisionResult.decision_status} — Approved Payout{" "}
          <strong>
            {formatCurrency(
              decisionResult.approved_payout,
              decisionResult.currency_code ?? selectedCurrency,
            )}
          </strong>
        </div>
      )}

      {selectedClaim && traceStages.length > 0 && (
        <section className="card trace-stepper-card" aria-label="Evidence-to-Decision Trace">
          <div className="trace-stepper-header">
            <div>
              <h3 className="card-title" style={{ margin: 0 }}>
                Evidence-to-Decision Trace
              </h3>
              <p className="subtitle" style={{ margin: "0.15rem 0 0 0", fontSize: "0.8rem" }}>
                Click any stage to jump directly to the supporting evidence, math, or adjuster control.
              </p>
            </div>
            <span className="badge badge-neutral mono">
              5-Stage Auditable Lineage
            </span>
          </div>
          <div className="trace-stepper-grid">
            {traceStages.map((stage) => {
              const stageStatusClass =
                stage.status === "COMPLETED"
                  ? "trace-stage-completed"
                  : stage.status === "FLAGGED"
                    ? "trace-stage-flagged"
                    : "trace-stage-pending";
              const pillStatusClass =
                stage.status === "COMPLETED"
                  ? "trace-pill-completed"
                  : stage.status === "FLAGGED"
                    ? "trace-pill-flagged"
                    : "trace-pill-pending";
              return (
                <button
                  key={stage.stage_key}
                  type="button"
                  className={`trace-stage-btn ${stageStatusClass}`}
                  onClick={() => handleTraceStageClick(stage.stage_number)}
                >
                  <div className="trace-stage-top">
                    <span className="trace-stage-num">Stage {stage.stage_number}</span>
                    <span className={`trace-status-pill ${pillStatusClass}`}>
                      {stage.status}
                    </span>
                  </div>
                  <div className="trace-stage-title">{stage.title}</div>
                  <div className="trace-stage-sub">{stage.subtitle}</div>
                  {stage.highlights.slice(0, 2).map((hl, idx) => (
                    <div key={`${stage.stage_key}-hl-${idx}`} className="trace-stage-highlight">
                      &bull; {hl}
                    </div>
                  ))}
                </button>
              );
            })}
          </div>
        </section>
      )}

      <div className="workbench-layout">
        <aside style={{ display: "flex", flexDirection: "column", gap: "0.65rem" }}>
          {loading ? (
            <div className="card">Loading claims...</div>
          ) : visibleClaims.length === 0 ? (
            <div className="card">No claims match this filter.</div>
          ) : (
            visibleClaims.map((item) => {
              const badge = deriveDisplayBadge(item);
              const isSelected = selectedClaim?.claim_id === item.claim_id;
              return (
                <button
                  key={item.claim_id}
                  type="button"
                  className={`claim-list-item ${isSelected ? "selected" : ""}`}
                  onClick={() => {
                    setSelectedId(item.claim_id);
                    setDecisionResult(null);
                    setConflictMsg(null);
                  }}
                >
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: "0.4rem",
                      marginBottom: "0.35rem",
                    }}
                  >
                    <span className="badge badge-domain">{item.domain}</span>
                    <span className={`badge ${badge.className}`}>{badge.label}</span>
                  </div>
                  <div className="mono" style={{ color: "var(--ink-secondary)" }}>
                    {item.claim_id.slice(0, 18)}...
                  </div>
                  <div
                    className="tabular-nums"
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      marginTop: "0.45rem",
                      fontSize: "0.8rem",
                      color: "var(--ink-muted)",
                    }}
                  >
                    <span>Risk: {(item.fraud_score * 100).toFixed(0)}%</span>
                    <span>
                      {item.status === "COMPLETED" ? "Final" : "Est."}:{" "}
                      {formatCurrency(
                        item.payout_breakdown?.approved_payout ?? 0,
                        item.currency_code ?? item.payout_breakdown?.currency_code ?? "USD",
                      )}
                    </span>
                  </div>
                </button>
              );
            })
          )}
        </aside>

        {selectedClaim && (
          <>
            {/* Column 2: Side-by-Side Extracted Damage vs. Billed Line Items */}
            <section
              id="trace-section-evidence"
              className={`card workbench-inspector-col ${
                activeTraceSection === "trace-section-evidence" ? "trace-section-active" : ""
              }`}
            >
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  marginBottom: "0.5rem",
                  gap: "0.5rem",
                  flexWrap: "wrap",
                }}
              >
                <h3 className="card-title" style={{ margin: 0 }}>
                  Evidence Investigation Inspector
                </h3>
                <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
                  <span className={`badge ${deriveDisplayBadge(selectedClaim).className}`}>
                    {selectedClaim.status}
                  </span>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    disabled={downloadingPdf}
                    onClick={() => void handleDownloadPdf(selectedClaim.claim_id)}
                  >
                    {downloadingPdf ? "Preparing PDF..." : "Download Audit Packet (PDF)"}
                  </button>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    disabled={verifyingAudit}
                    onClick={() => void handleVerifyAudit(selectedClaim.claim_id)}
                  >
                    {verifyingAudit ? "Verifying..." : "Verify SHA-256 Integrity"}
                  </button>
                  {auditVerification && (
                    <span
                      className={`verify-badge ${
                        auditVerification.verified ? "verify-badge-ok" : "verify-badge-fail"
                      }`}
                      title={`Algorithm: ${auditVerification.algorithm} | Digest: ${auditVerification.sha256_digest} | Verified at: ${auditVerification.verified_at}`}
                    >
                      {auditVerification.verified ? "VERIFIED" : "MISMATCH"} &bull;{" "}
                      {auditVerification.algorithm}{" "}
                      {auditVerification.sha256_digest.slice(0, 12)}...
                    </span>
                  )}
                </div>
              </div>
              <p className="mono" style={{ margin: "0 0 0.65rem 0", color: "var(--ink-muted)" }}>
                Claim ID: {selectedClaim.claim_id} &middot; v{selectedClaim.version ?? 1}
              </p>
              <div className="claim-meta-strip">
                <span className="badge badge-domain">
                  Region: {selectedRegion}
                </span>
                <span className="badge badge-domain">
                  Currency: {selectedCurrency}
                </span>
                {selectedClaim.asset_identifier && (
                  <span className="badge badge-neutral mono">
                    Asset: {selectedClaim.asset_identifier}
                  </span>
                )}
                {selectedDetail && selectedDetail.artifacts.length > 0 && (
                  <span className="badge badge-neutral tabular-nums">
                    Artifacts: {selectedDetail.artifacts.length}
                  </span>
                )}
                {activeFxSnapshot && (
                  <span className="badge badge-quality tabular-nums">
                    FX {activeFxSnapshot.from_currency} &rarr; {activeFxSnapshot.to_currency} @{" "}
                    {activeFxSnapshot.rate} ({activeFxSnapshot.source})
                  </span>
                )}
              </div>

              <div
                id="trace-section-extracted"
                className={
                  activeTraceSection === "trace-section-extracted" ? "trace-section-active" : ""
                }
                style={{ borderRadius: "var(--radius-md)" }}
              >
                <div className="grid-2" style={{ gap: "0.75rem", marginBottom: "1rem" }}>
                <div className="evidence-subcard">
                  <strong style={{ fontSize: "0.82rem", color: "var(--ink-primary)" }}>
                    Visual Damage (VLM + EXIF)
                  </strong>
                  <div style={{ fontSize: "0.84rem", marginTop: "0.35rem", color: "var(--ink-secondary)" }}>
                    {selectedClaim.unified_facts?.damage_assessment ? (
                      <>
                        <div>
                          Parts:{" "}
                          <strong style={{ color: "var(--ink-primary)" }}>
                            {selectedClaim.unified_facts.damage_assessment.damaged_parts.join(", ")}
                          </strong>
                        </div>
                        <div>
                          Severity: {selectedClaim.unified_facts.damage_assessment.severity}
                        </div>
                        <div>
                          EXIF:{" "}
                          {selectedClaim.unified_facts.damage_assessment.exif_report
                            ?.datetime_original ?? "Evidence Quality Warning: Missing EXIF"}
                        </div>
                      </>
                    ) : (
                      "No visual damage assessment"
                    )}
                  </div>
                </div>

                <div className="evidence-subcard">
                  <strong style={{ fontSize: "0.82rem", color: "var(--ink-primary)" }}>
                    Voice Statement
                  </strong>
                  <div style={{ fontSize: "0.84rem", marginTop: "0.35rem", color: "var(--ink-secondary)" }}>
                    {selectedClaim.unified_facts?.voice_transcript ? (
                      <>
                        <div>
                          &ldquo;{selectedClaim.unified_facts.voice_transcript.transcript_text}&rdquo;
                        </div>
                        <div style={{ color: "var(--ink-muted)", marginTop: "0.25rem" }}>
                          Claimed Date:{" "}
                          {selectedClaim.unified_facts.voice_transcript.claimed_incident_date ??
                            "N/A"}
                        </div>
                      </>
                    ) : (
                      "No voice transcript"
                    )}
                  </div>
                </div>
              </div>

              <h4 style={{ fontSize: "0.88rem", margin: "0 0 0.45rem 0" }}>
                Billed Invoice Line Items
              </h4>
              {selectedClaim.unified_facts?.invoice_extraction ? (
                <table className="table" style={{ marginBottom: "1rem" }}>
                  <thead>
                    <tr>
                      <th>Description</th>
                      <th>Qty</th>
                      <th style={{ textAlign: "right" }}>Unit</th>
                      <th style={{ textAlign: "right" }}>Total</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedClaim.unified_facts.invoice_extraction.line_items.map(
                      (li, idx) => (
                        <tr key={`${li.description}-${idx}`}>
                          <td>{li.description}</td>
                          <td>{li.quantity}</td>
                          <td style={{ textAlign: "right" }}>
                            {formatCurrency(li.unit_price, selectedCurrency)}
                          </td>
                          <td style={{ textAlign: "right" }}>
                            {formatCurrency(li.total, selectedCurrency)}
                          </td>
                        </tr>
                      ),
                    )}
                    <tr className="payout-total-row">
                      <th colSpan={3}>Grand Total</th>
                      <th style={{ textAlign: "right" }}>
                        {formatCurrency(
                          selectedClaim.unified_facts.invoice_extraction.grand_total,
                          selectedCurrency,
                        )}
                      </th>
                    </tr>
                  </tbody>
                </table>
              ) : (
                <p style={{ fontSize: "0.84rem", color: "var(--ink-muted)" }}>
                  No invoice line items extracted.
                </p>
              )}
              </div>

              {selectedClaim.unified_facts &&
                selectedClaim.unified_facts.policy_hits.length > 0 && (
                  <div>
                    <h4 style={{ fontSize: "0.88rem", margin: "0 0 0.45rem 0" }}>
                      Policy Clause Citations
                    </h4>
                    {selectedClaim.unified_facts.policy_hits.map((hit) => (
                      <div key={hit.clause_id} className="citation-card">
                        <strong>
                          Page {hit.page_number ?? "?"} — {hit.section_title}
                        </strong>
                        <div style={{ color: "var(--ink-secondary)", marginTop: "0.2rem" }}>
                          {hit.clause_text}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
            </section>

            {/* Column 3: Contradictions, Neo4j Indicators, Security & HITL Actions */}
            <section
              id="trace-section-contradictions"
              className={`card workbench-decision-col ${
                activeTraceSection === "trace-section-contradictions"
                  ? "trace-section-active"
                  : ""
              }`}
            >
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  marginBottom: "0.85rem",
                  gap: "0.5rem",
                  flexWrap: "wrap",
                }}
              >
                <h3 className="card-title" style={{ margin: 0 }}>
                  Risk Signals &amp; Adjuster Decision
                </h3>
                {injectionFound && (
                  <span className="badge badge-security">
                    Security Review Flag (OWASP LLM01)
                  </span>
                )}
              </div>

              <div
                style={{
                  display: "flex",
                  gap: "0.75rem",
                  marginBottom: "1rem",
                  flexWrap: "wrap",
                }}
              >
                <div className="metric-tile risk">
                  <div className="metric-label">Fraud Risk Score</div>
                  <div className="metric-value">
                    {(selectedClaim.fraud_score * 100).toFixed(0)}%
                  </div>
                </div>
                <div
                  id="trace-section-recommended"
                  className={`metric-tile emerald ${
                    activeTraceSection === "trace-section-recommended"
                      ? "trace-section-active"
                      : ""
                  }`}
                >
                  <div className="metric-label">
                    {selectedClaim.status === "COMPLETED"
                      ? "Final Approved Payout"
                      : "Estimated Payout (Pending Review)"}
                  </div>
                  <div className="metric-value">
                    {formatCurrency(
                      selectedClaim.payout_breakdown?.approved_payout ?? 0,
                      selectedCurrency,
                    )}
                  </div>
                </div>
              </div>

              {fraudAttribution.length > 0 && (
                <div className="attribution-panel">
                  <div className="attribution-header">
                    <span>Fraud Score Attribution</span>
                    <span className="mono tabular-nums" style={{ fontSize: "0.72rem", color: "var(--ink-muted)" }}>
                      Total: {(selectedClaim.fraud_score * 100).toFixed(0)}%
                    </span>
                  </div>
                  <div className="attribution-list">
                    {fraudAttribution.map((item, idx) => {
                      const catClass =
                        item.category === "SECURITY_GUARD"
                          ? "cat-security"
                          : item.category === "EVIDENCE_QUALITY"
                            ? "cat-quality"
                            : "cat-risk";
                      return (
                        <div key={`${item.signal}-${idx}`} className="attribution-row" title={item.detail}>
                          <div className="attribution-left">
                            <span className={`attribution-cat-pill ${catClass}`}>
                              {item.category.replace("_", " ")}
                            </span>
                            <span className="attribution-label">{item.label}</span>
                          </div>
                          <span className="attribution-weight">
                            {item.weight_delta >= 0 ? "+" : ""}
                            {item.weight_delta.toFixed(2)}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}

              {injectionFound && (
                <div className="alert alert-security">
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: "0.5rem",
                      marginBottom: "0.3rem",
                    }}
                  >
                    <strong>Security Review Flag (OWASP LLM01)</strong>
                    <span className="badge badge-security">ISOLATED FROM FRAUD SCORE</span>
                  </div>
                  {securityFindings.length > 0 ? (
                    securityFindings.map((sf, idx) => (
                      <div key={`sec-${idx}`} style={{ marginTop: "0.2rem" }}>
                        {sf.description}
                      </div>
                    ))
                  ) : (
                    <div>
                      Prompt-injection indicators detected in untrusted evidence; routed for mandatory human review independently of fraud score.
                    </div>
                  )}
                </div>
              )}

              {evidenceQualityWarnings.length > 0 && (
                <div style={{ marginBottom: "0.95rem" }}>
                  <h4 style={{ fontSize: "0.88rem", margin: "0 0 0.45rem 0" }}>
                    Evidence Quality Warning{" "}
                    <span className="tabular-nums">({evidenceQualityWarnings.length})</span>
                  </h4>
                  {evidenceQualityWarnings.map((warn, idx) => (
                    <div key={`eq-${idx}`} className="alert alert-neutral">
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                          gap: "0.5rem",
                        }}
                      >
                        <strong>Evidence Quality Warning</strong>
                        <span className="badge badge-quality">{warn.severity}</span>
                      </div>
                      <div style={{ marginTop: "0.25rem" }}>{warn.description}</div>
                    </div>
                  ))}
                </div>
              )}

              <h4 style={{ fontSize: "0.88rem", margin: "0 0 0.45rem 0" }}>
                Cross-Modal Contradictions{" "}
                <span className="tabular-nums">({fraudContradictions.length})</span>
              </h4>
              {fraudContradictions.length === 0 ? (
                <div className="alert alert-success">No cross-modal contradictions detected.</div>
              ) : (
                fraudContradictions.map((c, idx) => (
                  <div
                    key={`${c.contradiction_type}-${idx}`}
                    className={`alert ${
                      c.severity === "CRITICAL" || c.severity === "HIGH"
                        ? "alert-danger"
                        : "alert-warning"
                    }`}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between" }}>
                      <strong>{c.title}</strong>
                      <span>{c.severity}</span>
                    </div>
                    <div style={{ marginTop: "0.2rem" }}>{c.description}</div>
                  </div>
                ))
              )}

              {(dupMatches.length > 0 || collusionSignals.length > 0) && (
                <div className="alert alert-danger">
                  <strong>Neo4j Relationship Risk Indicators</strong>
                  {dupMatches.map((m) => (
                    <div key={m.matched_claim_id} style={{ marginTop: "0.3rem" }}>
                      Duplicate Photo Hash: matches claim{" "}
                      <span className="mono">{m.matched_claim_id.slice(0, 12)}...</span> (Hamming
                      distance <span className="tabular-nums">{m.hamming_distance}</span>)
                    </div>
                  ))}
                  {collusionSignals.map((sig) => {
                    const signalTitle =
                      sig.entity_type === "vendor_invoice"
                        ? "DUPLICATE_VENDOR_INVOICE"
                        : sig.entity_type === "asset_identifier"
                          ? "REPEAT_ASSET_CLAIM"
                          : sig.entity_type === "vendor_name"
                            ? "HIGH_VENDOR_VELOCITY"
                            : sig.entity_type;
                    return (
                      <div
                        key={`${sig.entity_type}-${sig.identifier}`}
                        style={{ marginTop: "0.3rem" }}
                      >
                        <strong>{signalTitle}</strong>: {sig.identifier} across{" "}
                        <span className="tabular-nums">{sig.claim_count}</span> claims
                      </div>
                    );
                  })}
                </div>
              )}

              <div
                id="trace-section-decision"
                className={
                  activeTraceSection === "trace-section-decision" ? "trace-section-active" : ""
                }
                style={{
                  borderTop: "1px solid var(--border-divider)",
                  paddingTop: "1rem",
                  marginTop: "1rem",
                  borderRadius: "var(--radius-md)",
                }}
              >
                <h4 style={{ fontSize: "0.88rem", margin: "0 0 0.55rem 0" }}>
                  HITL Adjuster Action Panel
                </h4>
                <div className="form-group">
                  <label className="form-label" htmlFor="override-amount">
                    Override Payout Amount (required for Override)
                  </label>
                  <input
                    id="override-amount"
                    type="number"
                    min="0"
                    step="0.01"
                    className="input tabular-nums"
                    placeholder="e.g. 1500.00"
                    value={overrideAmount}
                    onChange={(e) => setOverrideAmount(e.target.value)}
                  />
                </div>
                <div className="form-group">
                  <label className="form-label" htmlFor="reviewer-notes">
                    Adjuster Audit Notes
                  </label>
                  <textarea
                    id="reviewer-notes"
                    rows={2}
                    className="textarea"
                    placeholder="Document verification reasoning..."
                    value={reviewerNotes}
                    onChange={(e) => setReviewerNotes(e.target.value)}
                  />
                </div>

                <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
                  <button
                    type="button"
                    className="btn btn-emerald"
                    disabled={
                      submittingDecision || selectedClaim.status !== "AWAITING_HUMAN_REVIEW"
                    }
                    onClick={() => void handleDecision("APPROVED")}
                  >
                    Approve Payout
                  </button>
                  <button
                    type="button"
                    className="btn btn-outline-override"
                    disabled={
                      submittingDecision || selectedClaim.status !== "AWAITING_HUMAN_REVIEW"
                    }
                    onClick={() => void handleDecision("OVERRIDDEN")}
                  >
                    Override Payout
                  </button>
                  <button
                    type="button"
                    className="btn btn-soft-danger"
                    disabled={
                      submittingDecision || selectedClaim.status !== "AWAITING_HUMAN_REVIEW"
                    }
                    onClick={() => void handleDecision("REJECTED")}
                  >
                    Reject Claim
                  </button>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    disabled={
                      submittingDecision || selectedClaim.status !== "AWAITING_HUMAN_REVIEW"
                    }
                    onClick={() => void handleDecision("NEEDS_ADDITIONAL_EVIDENCE")}
                  >
                    Request More Info
                  </button>
                </div>
                {selectedClaim.status !== "AWAITING_HUMAN_REVIEW" && (
                  <p style={{ fontSize: "0.78rem", color: "var(--ink-muted)", marginTop: "0.55rem" }}>
                    Actions are enabled when claim status is AWAITING_HUMAN_REVIEW.
                  </p>
                )}
              </div>
            </section>
          </>
        )}
      </div>
    </div>
  );
}
