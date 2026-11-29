"use client";

import { FormEvent, useEffect, useState } from "react";

import { getClaimStatus, submitClaim } from "@/lib/api";
import type { ClaimDomain, ClaimStatusResponse } from "@/types/claims";

const DOMAINS: ClaimDomain[] = ["AUTO", "HEALTH", "WARRANTY", "LOGISTICS"];

const TERMINAL_STATUSES = new Set(["COMPLETED", "AWAITING_HUMAN_REVIEW", "FAILED"]);

export function CustomerPortal() {
  const [domain, setDomain] = useState<ClaimDomain>("AUTO");
  const [claimantId, setClaimantId] = useState("claimant-web-01");
  const [policyStartDate, setPolicyStartDate] = useState("2026-01-01");
  const [damagePhoto, setDamagePhoto] = useState<File | null>(null);
  const [invoiceBill, setInvoiceBill] = useState<File | null>(null);
  const [voiceNote, setVoiceNote] = useState<File | null>(null);
  const [policyPdf, setPolicyPdf] = useState<File | null>(null);

  const [lookupId, setLookupId] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [claimStatus, setClaimStatus] = useState<ClaimStatusResponse | null>(null);

  const missingArtifacts: string[] = [];
  if (!damagePhoto) missingArtifacts.push("Damage Photo (DAMAGE_PHOTO)");
  if (!invoiceBill) missingArtifacts.push("Invoice / Repair Bill (INVOICE_BILL)");
  if (!voiceNote) missingArtifacts.push("Voice Statement (VOICE_NOTE)");
  if (!policyPdf) missingArtifacts.push("Policy Document (POLICY_PDF)");

  const readinessScore = Math.round(((4 - missingArtifacts.length) / 4) * 100);

  useEffect(() => {
    if (!claimStatus || TERMINAL_STATUSES.has(claimStatus.status)) {
      return;
    }
    const timer = setInterval(async () => {
      try {
        const refreshed = await getClaimStatus(claimStatus.claim_id);
        setClaimStatus(refreshed);
      } catch {
        // Ignore transient polling errors
      }
    }, 2000);
    return () => clearInterval(timer);
  }, [claimStatus]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (missingArtifacts.length === 4) {
      setErrorMsg("Please attach at least one evidence artifact before submitting.");
      return;
    }
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const formData = new FormData();
      formData.append("domain", domain);
      if (claimantId.trim()) formData.append("claimant_id", claimantId.trim());
      if (policyStartDate.trim()) formData.append("policy_start_date", policyStartDate.trim());
      if (damagePhoto) formData.append("damage_photo", damagePhoto);
      if (invoiceBill) formData.append("invoice_bill", invoiceBill);
      if (voiceNote) formData.append("voice_note", voiceNote);
      if (policyPdf) formData.append("policy_pdf", policyPdf);

      const created = await submitClaim(formData);
      setClaimStatus(created);
      setLookupId(created.claim_id);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Failed to submit claim.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleLookup() {
    if (!lookupId.trim()) return;
    setErrorMsg(null);
    try {
      const fetched = await getClaimStatus(lookupId.trim());
      setClaimStatus(fetched);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Claim not found.");
    }
  }

  const uploadedTypes = new Set(claimStatus?.artifacts.map((a) => a.artifact_type) ?? []);
  const postSubmitMissing: string[] = [];
  if (claimStatus) {
    if (!uploadedTypes.has("DAMAGE_PHOTO")) postSubmitMissing.push("Missing DAMAGE_PHOTO");
    if (!uploadedTypes.has("INVOICE_BILL")) postSubmitMissing.push("Missing INVOICE_BILL");
    if (!uploadedTypes.has("VOICE_NOTE")) postSubmitMissing.push("Missing VOICE_NOTE");
    if (!uploadedTypes.has("POLICY_PDF")) postSubmitMissing.push("Missing POLICY_PDF");
  }

  return (
    <div className="grid-2">
      <section className="card">
        <h2 className="card-title">Guided Claim Submission</h2>
        <p className="card-subtitle">
          Upload multimodal evidence packets to MinIO and trigger automated AI verification.
        </p>

        {errorMsg && <div className="alert alert-danger">{errorMsg}</div>}

        <form onSubmit={handleSubmit}>
          <div className="form-group">
            <label className="form-label" htmlFor="claim-domain">
              Claim Domain
            </label>
            <select
              id="claim-domain"
              className="select"
              value={domain}
              onChange={(e) => setDomain(e.target.value as ClaimDomain)}
            >
              {DOMAINS.map((d) => (
                <option key={d} value={d}>
                  {d}
                </option>
              ))}
            </select>
          </div>

          <div className="grid-2" style={{ gap: "0.75rem" }}>
            <div className="form-group">
              <label className="form-label" htmlFor="claimant-id">
                Claimant ID
              </label>
              <input
                id="claimant-id"
                className="input"
                value={claimantId}
                onChange={(e) => setClaimantId(e.target.value)}
                placeholder="claimant-01"
              />
            </div>
            <div className="form-group">
              <label className="form-label" htmlFor="policy-start">
                Policy Start Date
              </label>
              <input
                id="policy-start"
                type="date"
                className="input"
                value={policyStartDate}
                onChange={(e) => setPolicyStartDate(e.target.value)}
              />
            </div>
          </div>

          <div className="form-group">
            <label className="form-label">1. Damage Photo (JPEG / PNG)</label>
            <div className="file-box">
              <input
                type="file"
                accept="image/*"
                onChange={(e) => setDamagePhoto(e.target.files?.[0] ?? null)}
              />
              <span className="mono">{damagePhoto ? damagePhoto.name : "Not attached"}</span>
            </div>
          </div>

          <div className="form-group">
            <label className="form-label">2. Invoice / Repair Bill (PDF / Image)</label>
            <div className="file-box">
              <input
                type="file"
                accept=".pdf,image/*"
                onChange={(e) => setInvoiceBill(e.target.files?.[0] ?? null)}
              />
              <span className="mono">{invoiceBill ? invoiceBill.name : "Not attached"}</span>
            </div>
          </div>

          <div className="form-group">
            <label className="form-label">3. Voice Note Statement (WAV / MP3)</label>
            <div className="file-box">
              <input
                type="file"
                accept="audio/*"
                onChange={(e) => setVoiceNote(e.target.files?.[0] ?? null)}
              />
              <span className="mono">{voiceNote ? voiceNote.name : "Not attached"}</span>
            </div>
          </div>

          <div className="form-group">
            <label className="form-label">4. Policy Schedule (PDF)</label>
            <div className="file-box">
              <input
                type="file"
                accept=".pdf"
                onChange={(e) => setPolicyPdf(e.target.files?.[0] ?? null)}
              />
              <span className="mono">{policyPdf ? policyPdf.name : "Not attached"}</span>
            </div>
          </div>

          <div className="alert alert-warning">
            <strong>Pre-Submission Readiness: {readinessScore}%</strong>
            {missingArtifacts.length > 0 ? (
              <ul style={{ margin: "0.35rem 0 0 1.1rem", padding: 0 }}>
                {missingArtifacts.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            ) : (
              <div>All 4 multimodal evidence artifacts are attached.</div>
            )}
          </div>

          <button type="submit" className="btn btn-primary" disabled={submitting}>
            {submitting ? "Uploading & Dispatching..." : "Submit Claim Packet"}
          </button>
        </form>
      </section>

      <section className="card">
        <h2 className="card-title">Claim Readiness &amp; Live Status Tracker</h2>
        <p className="card-subtitle">
          Polls <span className="mono">GET /api/v1/claims/&#123;claim_id&#125;</span> for extracted facts, policy citations, and payout math.
        </p>

        <div style={{ display: "flex", gap: "0.5rem", marginBottom: "1rem" }}>
          <input
            className="input mono"
            placeholder="Paste Claim UUID to inspect..."
            value={lookupId}
            onChange={(e) => setLookupId(e.target.value)}
          />
          <button type="button" className="btn btn-secondary" onClick={handleLookup}>
            Fetch Status
          </button>
        </div>

        {!claimStatus ? (
          <div className="alert alert-success">
            Submit a new claim or paste a seeded Claim UUID (e.g. from <span className="mono">seed_demo_claims.py</span>) to view live extraction and deterministic payout results.
          </div>
        ) : (
          <div>
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                marginBottom: "0.75rem",
                flexWrap: "wrap",
                gap: "0.5rem",
              }}
            >
              <div>
                <span className="badge badge-domain">{claimStatus.domain}</span>{" "}
                <span
                  className={`badge ${
                    claimStatus.status === "COMPLETED"
                      ? "badge-clean"
                      : claimStatus.status === "FAILED"
                        ? "badge-fraud"
                        : "badge-review"
                  }`}
                >
                  {claimStatus.status}
                </span>
              </div>
              <span className="mono">{claimStatus.claim_id}</span>
            </div>

            {postSubmitMissing.length > 0 && (
              <div className="alert alert-warning">
                <strong>Missing Evidence Warnings:</strong> {postSubmitMissing.join(" | ")}
              </div>
            )}

            {claimStatus.unified_facts && (
              <div style={{ marginBottom: "1rem" }}>
                <h3 style={{ fontSize: "0.92rem", margin: "0 0 0.4rem 0" }}>
                  Extracted Multimodal Facts
                </h3>
                <table className="table">
                  <tbody>
                    <tr>
                      <th>Visual Damage</th>
                      <td>
                        {claimStatus.unified_facts.damage_assessment
                          ? `${claimStatus.unified_facts.damage_assessment.damaged_parts.join(", ")} (${claimStatus.unified_facts.damage_assessment.severity})`
                          : "Pending / Not available"}
                      </td>
                    </tr>
                    <tr>
                      <th>Invoice Vendor &amp; Total</th>
                      <td>
                        {claimStatus.unified_facts.invoice_extraction
                          ? `${claimStatus.unified_facts.invoice_extraction.vendor_name ?? "Unknown"} — $${claimStatus.unified_facts.invoice_extraction.grand_total.toFixed(2)}`
                          : "Pending / Not available"}
                      </td>
                    </tr>
                    <tr>
                      <th>Voice Transcript</th>
                      <td>
                        {claimStatus.unified_facts.voice_transcript
                          ? claimStatus.unified_facts.voice_transcript.transcript_text
                          : "Pending / Not available"}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            )}

            {claimStatus.unified_facts && claimStatus.unified_facts.policy_hits.length > 0 && (
              <div style={{ marginBottom: "1rem" }}>
                <h3 style={{ fontSize: "0.92rem", margin: "0 0 0.4rem 0" }}>
                  Exact Policy Page Citations
                </h3>
                {claimStatus.unified_facts.policy_hits.map((hit) => (
                  <div
                    key={hit.clause_id}
                    style={{
                      padding: "0.55rem 0.75rem",
                      border: "1px solid var(--border-light)",
                      borderRadius: "8px",
                      marginBottom: "0.45rem",
                      background: "var(--bg-canvas)",
                      fontSize: "0.83rem",
                    }}
                  >
                    <strong>
                      Page {hit.page_number ?? "?"} — {hit.section_title}
                    </strong>{" "}
                    <span className="badge badge-domain">
                      score {(hit.relevance_score * 100).toFixed(0)}%
                    </span>
                    <div style={{ color: "var(--text-secondary)", marginTop: "0.2rem" }}>
                      {hit.clause_text}
                    </div>
                  </div>
                ))}
              </div>
            )}

            {claimStatus.payout_breakdown && (
              <div>
                <h3 style={{ fontSize: "0.92rem", margin: "0 0 0.4rem 0" }}>
                  Deterministic Payout Breakdown
                </h3>
                <table className="table">
                  <tbody>
                    <tr>
                      <th>Claimed Amount</th>
                      <td>${(claimStatus.payout_breakdown.claimed_amount ?? 0).toFixed(2)}</td>
                    </tr>
                    <tr>
                      <th>Excluded / Contradicted Items</th>
                      <td>-${(claimStatus.payout_breakdown.excluded_items_total ?? 0).toFixed(2)}</td>
                    </tr>
                    <tr>
                      <th>Deductible Applied</th>
                      <td>-${(claimStatus.payout_breakdown.deductible_applied ?? 0).toFixed(2)}</td>
                    </tr>
                    <tr>
                      <th>Eligible Approved Payout</th>
                      <td>
                        <strong style={{ color: "var(--emerald-700)", fontSize: "1rem" }}>
                          ${claimStatus.payout_breakdown.approved_payout.toFixed(2)}
                        </strong>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
