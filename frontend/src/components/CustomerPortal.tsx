"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";

import { useAuth } from "@/context/AuthContext";
import {
  ApiError,
  RATE_LIMIT_MESSAGE,
  downloadClaimAuditPacket,
  getAllClaims,
  getClaimStatus,
  submitClaim,
  uploadSupplementalEvidence,
} from "@/lib/api";
import {
  REGION_CURRENCY_OPTIONS,
  formatCurrency,
  type RegionCode,
} from "@/lib/currency";
import type {
  ClaimDomain,
  ClaimStatusResponse,
  ReviewQueueItem,
} from "@/types/claims";

const DOMAINS: ClaimDomain[] = ["AUTO", "HEALTH", "WARRANTY", "LOGISTICS"];

const TERMINAL_STATUSES = new Set([
  "COMPLETED",
  "AWAITING_HUMAN_REVIEW",
  "NEEDS_ADDITIONAL_EVIDENCE",
  "FAILED",
  "FAILED_MANUAL_TRIAGE",
]);

export function CustomerPortal() {
  const { user } = useAuth();
  const lockedClaimantId =
    (user?.claimant_id && user.claimant_id.trim()) || user?.email || "";

  const [domain, setDomain] = useState<ClaimDomain>("AUTO");
  const [regionCode, setRegionCode] = useState<RegionCode>("US");
  const [currencyCode, setCurrencyCode] = useState("USD");
  const [assetIdentifier, setAssetIdentifier] = useState("");
  const [policyStartDate, setPolicyStartDate] = useState("2026-01-01");
  const [damagePhoto, setDamagePhoto] = useState<File | null>(null);
  const [invoiceBill, setInvoiceBill] = useState<File | null>(null);
  const [voiceNote, setVoiceNote] = useState<File | null>(null);
  const [policyPdf, setPolicyPdf] = useState<File | null>(null);

  const [suppPhoto, setSuppPhoto] = useState<File | null>(null);
  const [suppInvoice, setSuppInvoice] = useState<File | null>(null);
  const [suppVoice, setSuppVoice] = useState<File | null>(null);
  const [suppPolicy, setSuppPolicy] = useState<File | null>(null);
  const [uploadingSupp, setUploadingSupp] = useState(false);

  const [lookupId, setLookupId] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [rateLimitBanner, setRateLimitBanner] = useState<string | null>(null);
  const [claimStatus, setClaimStatus] = useState<ClaimStatusResponse | null>(null);

  const [myClaims, setMyClaims] = useState<ReviewQueueItem[]>([]);
  const [loadingMyClaims, setLoadingMyClaims] = useState(true);
  const [downloadingPdf, setDownloadingPdf] = useState(false);

  const missingArtifacts: string[] = [];
  if (!damagePhoto) missingArtifacts.push("Damage Photo (DAMAGE_PHOTO)");
  if (!invoiceBill) missingArtifacts.push("Invoice / Repair Bill (INVOICE_BILL)");
  if (!voiceNote) missingArtifacts.push("Voice Statement (VOICE_NOTE)");
  if (!policyPdf) missingArtifacts.push("Policy Document (POLICY_PDF)");

  const readinessScore = Math.round(((4 - missingArtifacts.length) / 4) * 100);

  const loadMyClaims = useCallback(async () => {
    setLoadingMyClaims(true);
    try {
      const resp = await getAllClaims();
      setMyClaims(resp.items);
    } catch {
      // Leave existing list intact on transient errors; 401 is handled globally
    } finally {
      setLoadingMyClaims(false);
    }
  }, []);

  useEffect(() => {
    void loadMyClaims();
  }, [loadMyClaims]);

  useEffect(() => {
    if (!claimStatus || TERMINAL_STATUSES.has(claimStatus.status)) {
      return;
    }
    const timer = setInterval(async () => {
      try {
        const refreshed = await getClaimStatus(claimStatus.claim_id);
        setClaimStatus(refreshed);
        if (TERMINAL_STATUSES.has(refreshed.status)) {
          void loadMyClaims();
        }
      } catch {
        // Ignore transient polling errors; 401 triggers global sign-out
      }
    }, 2000);
    return () => clearInterval(timer);
  }, [claimStatus, loadMyClaims]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;

    if (missingArtifacts.length === 4) {
      setErrorMsg("Please attach at least one evidence artifact before submitting.");
      return;
    }

    setSubmitting(true);
    setErrorMsg(null);
    setRateLimitBanner(null);

    try {
      const idempotencyKey =
        typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
          ? crypto.randomUUID()
          : `${Date.now()}-${Math.random().toString(36).slice(2)}`;

      const formData = new FormData();
      formData.append("domain", domain);
      formData.append("region_code", regionCode);
      formData.append("currency_code", currencyCode);
      if (assetIdentifier.trim()) formData.append("asset_identifier", assetIdentifier.trim());
      if (lockedClaimantId) formData.append("claimant_id", lockedClaimantId);
      if (policyStartDate.trim()) formData.append("policy_start_date", policyStartDate.trim());
      if (damagePhoto) formData.append("damage_photo", damagePhoto);
      if (invoiceBill) formData.append("invoice_bill", invoiceBill);
      if (voiceNote) formData.append("voice_note", voiceNote);
      if (policyPdf) formData.append("policy_pdf", policyPdf);

      const created = await submitClaim(formData, idempotencyKey);
      setClaimStatus(created);
      setLookupId(created.claim_id);
      void loadMyClaims();
    } catch (err) {
      if (err instanceof ApiError && err.status === 429) {
        setRateLimitBanner(RATE_LIMIT_MESSAGE);
      } else {
        setErrorMsg(err instanceof Error ? err.message : "Failed to submit claim.");
      }
    } finally {
      setSubmitting(false);
    }
  }

  async function handleLookup(targetId?: string) {
    const idToFetch = (targetId ?? lookupId).trim();
    if (!idToFetch) return;
    setErrorMsg(null);
    setRateLimitBanner(null);
    try {
      const fetched = await getClaimStatus(idToFetch);
      setClaimStatus(fetched);
      setLookupId(fetched.claim_id);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Claim not found.");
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

  async function handleSupplementalSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!claimStatus || uploadingSupp) return;
    if (!suppPhoto && !suppInvoice && !suppVoice && !suppPolicy) {
      setErrorMsg("Attach at least one supplemental evidence file to upload.");
      return;
    }
    setUploadingSupp(true);
    setErrorMsg(null);
    try {
      const formData = new FormData();
      if (suppPhoto) formData.append("damage_photo", suppPhoto);
      if (suppInvoice) formData.append("invoice_bill", suppInvoice);
      if (suppVoice) formData.append("voice_note", suppVoice);
      if (suppPolicy) formData.append("policy_pdf", suppPolicy);
      const updated = await uploadSupplementalEvidence(claimStatus.claim_id, formData);
      setClaimStatus(updated);
      setSuppPhoto(null);
      setSuppInvoice(null);
      setSuppVoice(null);
      setSuppPolicy(null);
      void loadMyClaims();
    } catch (err) {
      setErrorMsg(
        err instanceof Error ? err.message : "Failed to upload supplemental evidence.",
      );
    } finally {
      setUploadingSupp(false);
    }
  }

  const activeCurrency =
    claimStatus?.currency_code ??
    claimStatus?.payout_breakdown?.currency_code ??
    "USD";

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
          Upload multimodal evidence packets to Supabase Storage and trigger automated AI verification.
        </p>

        {rateLimitBanner && (
          <div className="alert alert-warning" role="alert">
            <strong>Submission Paused:</strong> {rateLimitBanner}
          </div>
        )}

        {errorMsg && (
          <div className="alert alert-danger" role="alert">
            {errorMsg}
          </div>
        )}

        <form onSubmit={handleSubmit}>
          <div className="grid-2" style={{ gap: "0.75rem" }}>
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

            <div className="form-group">
              <label className="form-label" htmlFor="region-currency">
                Region &amp; Currency
              </label>
              <select
                id="region-currency"
                className="select"
                value={regionCode}
                onChange={(e) => {
                  const selectedRegion = e.target.value as RegionCode;
                  setRegionCode(selectedRegion);
                  const matched = REGION_CURRENCY_OPTIONS.find(
                    (opt) => opt.regionCode === selectedRegion,
                  );
                  if (matched) setCurrencyCode(matched.currencyCode);
                }}
              >
                {REGION_CURRENCY_OPTIONS.map((opt) => (
                  <option key={opt.regionCode} value={opt.regionCode}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div className="form-group">
            <label className="form-label" htmlFor="asset-identifier">
              Asset / Vehicle / Member ID (Optional)
            </label>
            <input
              id="asset-identifier"
              type="text"
              className="input mono"
              placeholder="e.g. VIN-1HGCM82633A, KA01AB1234, or MEM-9042"
              value={assetIdentifier}
              onChange={(e) => setAssetIdentifier(e.target.value)}
            />
          </div>

          <div className="grid-2" style={{ gap: "0.75rem" }}>
            <div className="form-group">
              <label className="form-label" htmlFor="claimant-id">
                Claimant ID (Verified Account)
              </label>
              <input
                id="claimant-id"
                className="input input-locked mono"
                value={lockedClaimantId}
                readOnly
                aria-readonly="true"
                title="Locked to your signed-in claimant identity"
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
            <div className={`file-box ${damagePhoto ? "attached" : ""}`}>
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
            <div className={`file-box ${invoiceBill ? "attached" : ""}`}>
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
            <div className={`file-box ${voiceNote ? "attached" : ""}`}>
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
            <div className={`file-box ${policyPdf ? "attached" : ""}`}>
              <input
                type="file"
                accept=".pdf"
                onChange={(e) => setPolicyPdf(e.target.files?.[0] ?? null)}
              />
              <span className="mono">{policyPdf ? policyPdf.name : "Not attached"}</span>
            </div>
          </div>

          <div className="readiness-card">
            <div className="readiness-header">
              <span className="readiness-title">
                Pre-Submission Readiness{" "}
                <span className="tabular-nums">({readinessScore}%)</span>
              </span>
              <span
                className={`badge ${
                  readinessScore === 100 ? "badge-clean" : "badge-domain"
                }`}
              >
                {readinessScore === 100
                  ? "Packet Complete"
                  : `${4 - missingArtifacts.length} of 4 attached`}
              </span>
            </div>
            <div className="readiness-bar-track" aria-hidden="true">
              <div
                className={`readiness-bar-fill ${
                  readinessScore === 100 ? "complete" : ""
                }`}
                style={{ width: `${readinessScore}%` }}
              />
            </div>
            {missingArtifacts.length > 0 && (
              <ul className="readiness-missing">
                {missingArtifacts.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            )}
          </div>

          <button type="submit" className="btn btn-primary" disabled={submitting}>
            {submitting ? "Uploading & Dispatching..." : "Submit Claim Packet"}
          </button>
        </form>
      </section>

      <div style={{ display: "flex", flexDirection: "column", gap: "1.25rem" }}>
        <section className="card">
          <div className="section-header-row">
            <div>
              <h2 className="card-title">My Submitted Claims</h2>
              <p className="card-subtitle" style={{ marginBottom: 0 }}>
                Scoped to <span className="mono">{lockedClaimantId}</span>
              </p>
            </div>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => void loadMyClaims()}
              disabled={loadingMyClaims}
            >
              {loadingMyClaims ? "Refreshing..." : "Refresh"}
            </button>
          </div>

          {loadingMyClaims && myClaims.length === 0 ? (
            <p className="card-subtitle" style={{ marginTop: "0.75rem", marginBottom: 0 }}>
              Loading your claims...
            </p>
          ) : myClaims.length === 0 ? (
            <div className="alert alert-neutral" style={{ marginTop: "0.75rem", marginBottom: 0 }}>
              You have not submitted any claims under this account yet.
            </div>
          ) : (
            <div className="my-claims-list">
              {myClaims.map((item) => {
                const isActive = claimStatus?.claim_id === item.claim_id;
                return (
                  <button
                    key={item.claim_id}
                    type="button"
                    className={`claim-list-item ${isActive ? "selected" : ""}`}
                    onClick={() => void handleLookup(item.claim_id)}
                  >
                    <div className="my-claim-row-top">
                      <span className="badge badge-domain">{item.domain}</span>
                      <span
                        className={`badge ${
                          item.status === "COMPLETED"
                            ? "badge-clean"
                            : item.status === "FAILED"
                              ? "badge-fraud"
                              : "badge-review"
                        }`}
                      >
                        {item.status}
                      </span>
                    </div>
                    <div className="mono" style={{ color: "var(--text-secondary)" }}>
                      {item.claim_id}
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>

        <section className="card">
          <h2 className="card-title">Claim Readiness &amp; Live Status Tracker</h2>
          <p className="card-subtitle">
            Polls <span className="mono">GET /api/v1/claims/&#123;claim_id&#125;</span> for extracted facts, policy citations, and payout math.
          </p>

          <div style={{ display: "flex", gap: "0.5rem", marginBottom: "1rem" }}>
            <input
              className="input mono"
              placeholder="Paste one of your Claim UUIDs to inspect..."
              value={lookupId}
              onChange={(e) => setLookupId(e.target.value)}
            />
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => void handleLookup()}
            >
              Fetch Status
            </button>
          </div>

          {!claimStatus ? (
            <div className="alert alert-neutral">
              Submit a new claim or select one from <strong>My Submitted Claims</strong> above to view live extraction and deterministic payout results.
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
                  <span className="badge badge-domain">
                    {claimStatus.region_code ?? "US"} &middot; {activeCurrency}
                  </span>{" "}
                  <span
                    className={`badge ${
                      claimStatus.status === "COMPLETED"
                        ? "badge-clean"
                        : claimStatus.status === "FAILED" ||
                            claimStatus.status === "FAILED_MANUAL_TRIAGE"
                          ? "badge-fraud"
                          : "badge-review"
                    }`}
                  >
                    {claimStatus.status}
                  </span>
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
                  <span className="mono">{claimStatus.claim_id}</span>
                  {claimStatus.status === "COMPLETED" && (
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      disabled={downloadingPdf}
                      onClick={() => void handleDownloadPdf(claimStatus.claim_id)}
                    >
                      {downloadingPdf ? "Preparing PDF..." : "Download Audit Packet (PDF)"}
                    </button>
                  )}
                </div>
              </div>

              {claimStatus.status === "NEEDS_ADDITIONAL_EVIDENCE" && (
                <div className="supplemental-panel" role="region" aria-label="Additional Evidence Requested">
                  <div className="alert alert-warning" style={{ marginBottom: "0.75rem" }}>
                    <strong>Adjuster Requested Additional Evidence:</strong>{" "}
                    {claimStatus.requested_evidence_notes ||
                      "Please upload the requested supplemental documentation so review can continue."}
                  </div>
                  <form onSubmit={handleSupplementalSubmit} className="supplemental-form">
                    <div className="grid-2" style={{ gap: "0.6rem" }}>
                      <label className="supplemental-file-label">
                        <span>Supplemental Photo</span>
                        <input
                          type="file"
                          accept="image/*"
                          onChange={(e) => setSuppPhoto(e.target.files?.[0] ?? null)}
                        />
                      </label>
                      <label className="supplemental-file-label">
                        <span>Supplemental Invoice / Bill</span>
                        <input
                          type="file"
                          accept=".pdf,image/*"
                          onChange={(e) => setSuppInvoice(e.target.files?.[0] ?? null)}
                        />
                      </label>
                      <label className="supplemental-file-label">
                        <span>Supplemental Voice Note</span>
                        <input
                          type="file"
                          accept="audio/*"
                          onChange={(e) => setSuppVoice(e.target.files?.[0] ?? null)}
                        />
                      </label>
                      <label className="supplemental-file-label">
                        <span>Updated Policy PDF</span>
                        <input
                          type="file"
                          accept=".pdf"
                          onChange={(e) => setSuppPolicy(e.target.files?.[0] ?? null)}
                        />
                      </label>
                    </div>
                    <div style={{ marginTop: "0.65rem", display: "flex", justifyContent: "flex-end" }}>
                      <button
                        type="submit"
                        className="btn btn-primary btn-sm"
                        disabled={uploadingSupp}
                      >
                        {uploadingSupp ? "Uploading & Reprocessing..." : "Upload Supplemental Evidence"}
                      </button>
                    </div>
                  </form>
                </div>
              )}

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
                            ? `${claimStatus.unified_facts.invoice_extraction.vendor_name ?? "Unknown"} — ${formatCurrency(claimStatus.unified_facts.invoice_extraction.grand_total, activeCurrency)}`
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
                    <div key={hit.clause_id} className="citation-card">
                      <strong>
                        Page {hit.page_number ?? "?"} — {hit.section_title}
                      </strong>{" "}
                      <span className="badge badge-domain tabular-nums">
                        score {(hit.relevance_score * 100).toFixed(0)}%
                      </span>
                      <div style={{ color: "var(--ink-secondary)", marginTop: "0.25rem" }}>
                        {hit.clause_text}
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {claimStatus.payout_breakdown && (
                <div>
                  <h3 style={{ fontSize: "0.92rem", margin: "0 0 0.45rem 0" }}>
                    Deterministic Payout Breakdown
                  </h3>
                  <table className="table">
                    <thead>
                      <tr>
                        <th>Line Component</th>
                        <th style={{ textAlign: "right" }}>Amount</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr>
                        <th>Claimed Amount</th>
                        <td style={{ textAlign: "right" }}>
                          {formatCurrency(claimStatus.payout_breakdown.claimed_amount ?? 0, activeCurrency)}
                        </td>
                      </tr>
                      <tr>
                        <th>Excluded / Contradicted Items</th>
                        <td style={{ textAlign: "right" }}>
                          -{formatCurrency(claimStatus.payout_breakdown.excluded_items_total ?? 0, activeCurrency)}
                        </td>
                      </tr>
                      {(claimStatus.payout_breakdown.sub_limit_reduction ?? 0) > 0 && (
                        <tr>
                          <th>Category Sub-Limit Reduction</th>
                          <td style={{ textAlign: "right" }}>
                            -{formatCurrency(claimStatus.payout_breakdown.sub_limit_reduction ?? 0, activeCurrency)}
                          </td>
                        </tr>
                      )}
                      <tr>
                        <th>Deductible Applied</th>
                        <td style={{ textAlign: "right" }}>
                          -{formatCurrency(claimStatus.payout_breakdown.deductible_applied ?? 0, activeCurrency)}
                        </td>
                      </tr>
                      {(claimStatus.payout_breakdown.voluntary_deductible_applied ?? 0) > 0 && (
                        <tr>
                          <th>Voluntary Deductible</th>
                          <td style={{ textAlign: "right" }}>
                            -{formatCurrency(claimStatus.payout_breakdown.voluntary_deductible_applied ?? 0, activeCurrency)}
                          </td>
                        </tr>
                      )}
                      {(claimStatus.payout_breakdown.copay_amount ?? 0) > 0 && (
                        <tr>
                          <th>Co-pay Applied ({claimStatus.payout_breakdown.copay_pct ?? 0}%)</th>
                          <td style={{ textAlign: "right" }}>
                            -{formatCurrency(claimStatus.payout_breakdown.copay_amount ?? 0, activeCurrency)}
                          </td>
                        </tr>
                      )}
                      <tr className="payout-total-row">
                        <th>
                          {claimStatus.status === "COMPLETED"
                            ? "Final Approved Payout"
                            : "Estimated Payout (Pending Review)"}
                        </th>
                        <td style={{ textAlign: "right", fontSize: "0.98rem" }}>
                          {formatCurrency(claimStatus.payout_breakdown.approved_payout, activeCurrency)}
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
    </div>
  );
}
