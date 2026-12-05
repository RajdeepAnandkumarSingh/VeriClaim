"use client";

import { useCallback, useEffect, useState } from "react";

import { useAuth } from "@/context/AuthContext";
import {
  getAllClaims,
  getReviewQueue,
  submitAdjusterReview,
} from "@/lib/api";
import type {
  EvidenceInvestigationReport,
  ReviewQueueItem,
} from "@/types/claims";

type QueueFilter = "ALL" | "REVIEW_QUEUE" | "FLAGGED_FRAUD" | "COMPLETED";

function deriveDisplayBadge(item: ReviewQueueItem): {
  label: string;
  className: string;
} {
  const hasInjection = item.contradictions.some(
    (c) => c.contradiction_type === "PROMPT_INJECTION",
  );
  if (hasInjection || item.fraud_score >= 0.65 || item.contradiction_report?.is_flagged) {
    return { label: "FLAGGED_FRAUD", className: "badge-fraud" };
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

  async function handleDecision(decision: "APPROVED" | "REJECTED" | "OVERRIDDEN") {
    if (!selectedClaim) return;
    setSubmittingDecision(true);
    setErrorMsg(null);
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

      const report = await submitAdjusterReview(selectedClaim.claim_id, {
        decision,
        adjusted_amount: parsedOverride,
        reviewer_notes: reviewerNotes.trim() || `Adjuster submitted ${decision}`,
        reviewer_id: user?.email ?? "adjuster-workbench-ui",
      });
      setDecisionResult(report);
      await loadClaims();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Failed to submit decision.");
    } finally {
      setSubmittingDecision(false);
    }
  }

  const injectionFound = Boolean(
    selectedClaim?.contradictions.some((c) => c.contradiction_type === "PROMPT_INJECTION"),
  );
  const dupMatches =
    selectedClaim?.contradiction_report?.graph_fraud_report?.duplicate_photo_matches ?? [];
  const collusionSignals =
    selectedClaim?.contradiction_report?.graph_fraud_report?.collusion_signals ?? [];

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
            Inspect multimodal contradictions, Neo4j graph alerts, OWASP security flags, and resume LangGraph HITL checkpoints.
          </p>
        </div>

        <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
          <button
            type="button"
            className={`btn ${filter === "ALL" ? "btn-primary" : "btn-secondary"}`}
            onClick={() => setFilter("ALL")}
          >
            All Claims ({allClaims.length})
          </button>
          <button
            type="button"
            className={`btn ${filter === "REVIEW_QUEUE" ? "btn-primary" : "btn-secondary"}`}
            onClick={() => setFilter("REVIEW_QUEUE")}
          >
            Review Queue ({reviewQueue.length})
          </button>
          <button
            type="button"
            className={`btn ${filter === "FLAGGED_FRAUD" ? "btn-primary" : "btn-secondary"}`}
            onClick={() => setFilter("FLAGGED_FRAUD")}
          >
            Flagged Fraud
          </button>
          <button
            type="button"
            className={`btn ${filter === "COMPLETED" ? "btn-primary" : "btn-secondary"}`}
            onClick={() => setFilter("COMPLETED")}
          >
            Completed
          </button>
          <button type="button" className="btn btn-secondary" onClick={() => void loadClaims()}>
            Refresh
          </button>
        </div>
      </div>

      {errorMsg && <div className="alert alert-danger">{errorMsg}</div>}
      {decisionResult && (
        <div className="alert alert-success">
          <strong>Decision Finalized:</strong> {decisionResult.decision_status} — Approved Payout{" "}
          <strong>${decisionResult.approved_payout.toFixed(2)}</strong>
        </div>
      )}

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "330px minmax(0, 1fr)",
          gap: "1.25rem",
          alignItems: "start",
        }}
      >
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
                  <div className="mono" style={{ color: "var(--text-secondary)" }}>
                    {item.claim_id.slice(0, 18)}...
                  </div>
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      marginTop: "0.4rem",
                      fontSize: "0.82rem",
                      color: "var(--text-muted)",
                    }}
                  >
                    <span>Fraud: {(item.fraud_score * 100).toFixed(0)}%</span>
                    <span>
                      Payout: ${(item.payout_breakdown?.approved_payout ?? 0).toFixed(2)}
                    </span>
                  </div>
                </button>
              );
            })
          )}
        </aside>

        {selectedClaim && (
          <div className="split-inspector">
            {/* Left Pane: Side-by-Side Extracted Damage vs. Billed Line Items */}
            <section className="card">
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  marginBottom: "0.75rem",
                }}
              >
                <h3 className="card-title" style={{ margin: 0 }}>
                  Evidence Investigation Inspector
                </h3>
                <span className={`badge ${deriveDisplayBadge(selectedClaim).className}`}>
                  {selectedClaim.status}
                </span>
              </div>
              <p className="mono" style={{ margin: "0 0 1rem 0", color: "var(--text-muted)" }}>
                Claim ID: {selectedClaim.claim_id}
              </p>

              <div className="grid-2" style={{ gap: "0.75rem", marginBottom: "1rem" }}>
                <div
                  style={{
                    border: "1px solid var(--border-light)",
                    borderRadius: "8px",
                    padding: "0.75rem",
                    background: "var(--bg-canvas)",
                  }}
                >
                  <strong style={{ fontSize: "0.84rem" }}>Visual Damage (VLM + EXIF)</strong>
                  <div style={{ fontSize: "0.85rem", marginTop: "0.35rem" }}>
                    {selectedClaim.unified_facts?.damage_assessment ? (
                      <>
                        <div>
                          Parts:{" "}
                          <strong>
                            {selectedClaim.unified_facts.damage_assessment.damaged_parts.join(", ")}
                          </strong>
                        </div>
                        <div>
                          Severity: {selectedClaim.unified_facts.damage_assessment.severity}
                        </div>
                        <div>
                          EXIF:{" "}
                          {selectedClaim.unified_facts.damage_assessment.exif_report
                            ?.datetime_original ?? "Stripped / Missing"}
                        </div>
                      </>
                    ) : (
                      "No visual damage assessment"
                    )}
                  </div>
                </div>

                <div
                  style={{
                    border: "1px solid var(--border-light)",
                    borderRadius: "8px",
                    padding: "0.75rem",
                    background: "var(--bg-canvas)",
                  }}
                >
                  <strong style={{ fontSize: "0.84rem" }}>Voice Statement</strong>
                  <div style={{ fontSize: "0.85rem", marginTop: "0.35rem" }}>
                    {selectedClaim.unified_facts?.voice_transcript ? (
                      <>
                        <div>
                          &ldquo;{selectedClaim.unified_facts.voice_transcript.transcript_text}&rdquo;
                        </div>
                        <div style={{ color: "var(--text-muted)", marginTop: "0.25rem" }}>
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

              <h4 style={{ fontSize: "0.9rem", margin: "0 0 0.4rem 0" }}>
                Billed Invoice Line Items
              </h4>
              {selectedClaim.unified_facts?.invoice_extraction ? (
                <table className="table" style={{ marginBottom: "1rem" }}>
                  <thead>
                    <tr>
                      <th>Description</th>
                      <th>Qty</th>
                      <th>Unit</th>
                      <th>Total</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedClaim.unified_facts.invoice_extraction.line_items.map(
                      (li, idx) => (
                        <tr key={`${li.description}-${idx}`}>
                          <td>{li.description}</td>
                          <td>{li.quantity}</td>
                          <td>${li.unit_price.toFixed(2)}</td>
                          <td>${li.total.toFixed(2)}</td>
                        </tr>
                      ),
                    )}
                    <tr>
                      <th colSpan={3}>Grand Total</th>
                      <th>
                        ${selectedClaim.unified_facts.invoice_extraction.grand_total.toFixed(2)}
                      </th>
                    </tr>
                  </tbody>
                </table>
              ) : (
                <p style={{ fontSize: "0.84rem", color: "var(--text-muted)" }}>
                  No invoice line items extracted.
                </p>
              )}

              {selectedClaim.unified_facts &&
                selectedClaim.unified_facts.policy_hits.length > 0 && (
                  <div>
                    <h4 style={{ fontSize: "0.9rem", margin: "0 0 0.4rem 0" }}>
                      Policy Clause Citations
                    </h4>
                    {selectedClaim.unified_facts.policy_hits.map((hit) => (
                      <div
                        key={hit.clause_id}
                        style={{
                          fontSize: "0.82rem",
                          padding: "0.5rem 0.65rem",
                          borderRadius: "6px",
                          border: "1px solid var(--border-light)",
                          marginBottom: "0.4rem",
                        }}
                      >
                        <strong>
                          Page {hit.page_number ?? "?"} — {hit.section_title}
                        </strong>
                        <div style={{ color: "var(--text-secondary)" }}>{hit.clause_text}</div>
                      </div>
                    ))}
                  </div>
                )}
            </section>

            {/* Right Pane: Contradictions, Neo4j Alerts, Prompt-Injection & HITL Actions */}
            <section className="card">
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  marginBottom: "0.75rem",
                }}
              >
                <h3 className="card-title" style={{ margin: 0 }}>
                  Fraud Signals &amp; Adjuster Decision
                </h3>
                {injectionFound && (
                  <span className="badge badge-fraud">OWASP LLM01: PROMPT INJECTION</span>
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
                <div className="alert alert-warning" style={{ flex: 1, marginBottom: 0 }}>
                  <div>Fraud Score</div>
                  <strong style={{ fontSize: "1.15rem" }}>
                    {(selectedClaim.fraud_score * 100).toFixed(0)}%
                  </strong>
                </div>
                <div className="alert alert-success" style={{ flex: 1, marginBottom: 0 }}>
                  <div>Provisional Payout</div>
                  <strong style={{ fontSize: "1.15rem" }}>
                    ${(selectedClaim.payout_breakdown?.approved_payout ?? 0).toFixed(2)}
                  </strong>
                </div>
              </div>

              <h4 style={{ fontSize: "0.9rem", margin: "0 0 0.45rem 0" }}>
                Cross-Modal Contradictions ({selectedClaim.contradictions.length})
              </h4>
              {selectedClaim.contradictions.length === 0 ? (
                <div className="alert alert-success">No cross-modal contradictions detected.</div>
              ) : (
                selectedClaim.contradictions.map((c, idx) => (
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
                  <strong>Neo4j Graph Fraud Alerts</strong>
                  {dupMatches.map((m) => (
                    <div key={m.matched_claim_id} style={{ marginTop: "0.25rem" }}>
                      Duplicate Photo Hash: matches claim{" "}
                      <span className="mono">{m.matched_claim_id.slice(0, 12)}...</span> (Hamming
                      distance {m.hamming_distance})
                    </div>
                  ))}
                  {collusionSignals.map((sig) => (
                    <div key={`${sig.entity_type}-${sig.identifier}`} style={{ marginTop: "0.25rem" }}>
                      Collusion ({sig.entity_type}): {sig.identifier} across {sig.claim_count} claims
                    </div>
                  ))}
                </div>
              )}

              <div
                style={{
                  borderTop: "1px solid var(--border-light)",
                  paddingTop: "1rem",
                  marginTop: "1rem",
                }}
              >
                <h4 style={{ fontSize: "0.9rem", margin: "0 0 0.5rem 0" }}>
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
                    className="input"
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
                    className="btn btn-primary"
                    disabled={
                      submittingDecision || selectedClaim.status !== "AWAITING_HUMAN_REVIEW"
                    }
                    onClick={() => void handleDecision("APPROVED")}
                  >
                    Approve Payout
                  </button>
                  <button
                    type="button"
                    className="btn btn-warning"
                    disabled={
                      submittingDecision || selectedClaim.status !== "AWAITING_HUMAN_REVIEW"
                    }
                    onClick={() => void handleDecision("OVERRIDDEN")}
                  >
                    Override Payout
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger"
                    disabled={
                      submittingDecision || selectedClaim.status !== "AWAITING_HUMAN_REVIEW"
                    }
                    onClick={() => void handleDecision("REJECTED")}
                  >
                    Reject Claim
                  </button>
                </div>
                {selectedClaim.status !== "AWAITING_HUMAN_REVIEW" && (
                  <p style={{ fontSize: "0.78rem", color: "var(--text-muted)", marginTop: "0.5rem" }}>
                    Actions are enabled when claim status is AWAITING_HUMAN_REVIEW.
                  </p>
                )}
              </div>
            </section>
          </div>
        )}
      </div>
    </div>
  );
}
