import re
from datetime import date, datetime
from uuid import UUID

from app.schemas.extraction import (
    ContradictionFinding,
    ContradictionReport,
    ContradictionSeverity,
    ContradictionType,
    DamageAssessment,
    GraphFraudReport,
    InvoiceExtraction,
    VoiceTranscript,
)

_CANONICAL_PART_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("front bumper", ("front bumper", "front-bumper", "front fascia")),
    ("rear bumper", ("rear bumper", "rear-bumper", "back bumper", "rear fascia")),
    ("front axle", ("front axle", "front-axle", "axle assembly", "front suspension axle")),
    ("rear axle", ("rear axle", "rear-axle")),
    ("headlight", ("headlight", "headlamp", "head light")),
    ("taillight", ("taillight", "tail light", "tail lamp")),
    ("windshield", ("windshield", "windscreen", "front glass")),
    ("rear window", ("rear window", "rear glass", "back glass")),
    ("fender", ("fender", "wing panel", "quarter panel")),
    ("hood", ("hood", "bonnet")),
    ("trunk", ("trunk", "boot lid", "tailgate")),
    ("door panel", ("door panel", "front door", "rear door", "door")),
    ("side mirror", ("side mirror", "wing mirror", "mirror")),
    ("radiator", ("radiator", "cooling core")),
    ("wheel", ("wheel", "rim", "alloy", "tire", "tyre")),
    ("roof", ("roof", "sunroof")),
    ("display screen", ("display screen", "screen", "lcd", "oled")),
    ("battery", ("battery", "battery pack")),
    ("engine", ("engine", "alternator", "transmission", "gearbox")),
    ("cooling fan", ("cooling fan", "fan assembly")),
    ("motherboard", ("motherboard", "logic board")),
    ("keyboard", ("keyboard", "keycap")),
    ("charging port", ("charging port", "usb port")),
    ("laptop hinge", ("laptop hinge", "hinge")),
    ("tablet glass", ("tablet glass", "digitizer")),
    ("speaker module", ("speaker module", "speaker")),
    ("knee fracture", ("knee fracture", "knee")),
    ("appendectomy", ("appendectomy", "appendix")),
    ("ankle sprain", ("ankle sprain", "ankle")),
    ("cardiac stent", ("cardiac stent", "stent")),
    ("wrist cast", ("wrist cast", "wrist")),
    ("elbow splint", ("elbow splint", "elbow")),
    ("dental crown", ("dental crown", "crown")),
    ("pallet crate", ("pallet crate", "pallet", "pallet wrap")),
    ("cold container", ("cold container", "refrigeration compressor", "container")),
    ("cargo seal", ("cargo seal", "latch")),
    ("cardboard carton", ("cardboard carton", "carton")),
    ("cargo crate", ("cargo crate", "crate")),
)
_NON_PART_FEE_KEYWORDS: tuple[str, ...] = (
    "labor",
    "labour",
    "shop supplies",
    "environmental fee",
    "disposal fee",
    "diagnostic",
    "calibration",
    "tax",
    "gst",
    "vat",
    "paint",
    "refinish",
    "towing",
    "storage",
    "alignment",
)
_EXIF_DATE_PREFIX = re.compile(r"^(\d{4})[:\-](\d{2})[:\-](\d{2})")


def _parse_iso_or_exif_date(raw: str | None) -> date | None:
    """Parse YYYY-MM-DD or EXIF YYYY:MM:DD HH:MM:SS into a date object."""
    if not raw:
        return None
    text = raw.strip()
    match = _EXIF_DATE_PREFIX.match(text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None

    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def canonicalize_part_terms(text: str) -> set[str]:
    """Extract canonical physical part identifiers from free-form descriptions."""
    lowered = " ".join(text.lower().split())
    matched: set[str] = set()
    for canonical, aliases in _CANONICAL_PART_ALIASES:
        if any(alias in lowered for alias in aliases):
            matched.add(canonical)
    if not matched and "bumper" in lowered:
        matched.add("bumper")
    return matched


def _is_non_part_fee(description: str) -> bool:
    """Return True when an invoice line item represents labor/fees rather than a spare part."""
    lowered = description.lower()
    if canonicalize_part_terms(lowered):
        return False
    return any(keyword in lowered for keyword in _NON_PART_FEE_KEYWORDS)


def _parts_compatible(billed_parts: set[str], reference_parts: set[str]) -> bool:
    """Return True if billed canonical parts align with reference visual or claimed parts."""
    if not billed_parts or not reference_parts:
        return True
    if billed_parts & reference_parts:
        return True
    # Allow generic "bumper" to match front/rear bumper when directional qualifier is absent.
    if "bumper" in billed_parts and any("bumper" in ref for ref in reference_parts):
        return True
    return "bumper" in reference_parts and any("bumper" in billed for billed in billed_parts)


def _score_to_severity(score: float) -> ContradictionSeverity:
    """Map normalized severity score in [0, 1] to ContradictionSeverity."""
    if score >= 0.85:
        return ContradictionSeverity.CRITICAL
    if score >= 0.65:
        return ContradictionSeverity.HIGH
    if score >= 0.4:
        return ContradictionSeverity.MEDIUM
    return ContradictionSeverity.LOW


class ContradictionEngine:
    """Cross-modal contradiction and fraud rule engine over extracted claim evidence."""

    def evaluate(
        self,
        *,
        claim_id: UUID | None = None,
        damage_assessment: DamageAssessment | None = None,
        invoice_extraction: InvoiceExtraction | None = None,
        voice_transcript: VoiceTranscript | None = None,
        policy_start_date: str | None = None,
        claim_created_at: datetime | date | None = None,
        graph_fraud_report: GraphFraudReport | None = None,
    ) -> ContradictionReport:
        """Detect visual-invoice, audio-document, EXIF/timeline, and graph fraud contradictions."""
        findings: list[ContradictionFinding] = []

        visual_parts: set[str] = set()
        if damage_assessment is not None:
            for part in damage_assessment.damaged_parts:
                visual_parts |= canonicalize_part_terms(part)
                if not canonicalize_part_terms(part) and part.strip():
                    visual_parts.add(part.strip().lower())

        claimed_parts: set[str] = set()
        if voice_transcript is not None:
            for part in voice_transcript.claimed_damaged_parts:
                claimed_parts |= canonicalize_part_terms(part)
                if not canonicalize_part_terms(part) and part.strip():
                    claimed_parts.add(part.strip().lower())
            if not claimed_parts:
                claimed_parts |= canonicalize_part_terms(voice_transcript.transcript_text)

        # 1. Visual-to-Invoice Mismatch
        if damage_assessment is not None and invoice_extraction is not None and visual_parts:
            mismatched_items: list[str] = []
            for item in invoice_extraction.line_items:
                if _is_non_part_fee(item.description):
                    continue
                item_parts = canonicalize_part_terms(item.description)
                if item_parts and not _parts_compatible(item_parts, visual_parts):
                    mismatched_items.append(
                        f"{item.description} (${item.total:.2f})"
                    )
                elif not item_parts and item.description.strip():
                    desc_norm = item.description.strip().lower()
                    if not any(vp in desc_norm or desc_norm in vp for vp in visual_parts):
                        mismatched_items.append(f"{item.description} (${item.total:.2f})")

            if mismatched_items:
                score = 0.88 if len(mismatched_items) > 1 else 0.82
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.VISUAL_INVOICE_MISMATCH,
                        severity=_score_to_severity(score),
                        severity_score=score,
                        title="Billed items not visible in damage photo",
                        description=(
                            "Invoice bills spare parts or repairs not observed in DAMAGE_PHOTO "
                            f"({sorted(visual_parts)}): {', '.join(mismatched_items)}."
                        ),
                        modalities=["DAMAGE_PHOTO", "INVOICE_BILL"],
                        evidence={
                            "visual_damaged_parts": ", ".join(sorted(visual_parts)),
                            "mismatched_invoice_items": "; ".join(mismatched_items),
                        },
                    )
                )

        # 2. Audio-to-Document Mismatch (damaged area and incident date)
        if voice_transcript is not None and invoice_extraction is not None:
            invoice_parts: set[str] = set()
            for item in invoice_extraction.line_items:
                if _is_non_part_fee(item.description):
                    continue
                item_parts = canonicalize_part_terms(item.description)
                if item_parts:
                    invoice_parts |= item_parts
                elif item.description.strip():
                    invoice_parts.add(item.description.strip().lower())

            if claimed_parts and invoice_parts and not _parts_compatible(invoice_parts, claimed_parts):
                score = 0.86
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.AUDIO_DOCUMENT_MISMATCH,
                        severity=_score_to_severity(score),
                        severity_score=score,
                        title="Voice statement conflicts with billed invoice parts",
                        description=(
                            f"Claimant voice note reports {sorted(claimed_parts)}, whereas "
                            f"invoice bills {sorted(invoice_parts)}."
                        ),
                        modalities=["VOICE_NOTE", "INVOICE_BILL"],
                        evidence={
                            "claimed_damaged_parts": ", ".join(sorted(claimed_parts)),
                            "invoice_billed_parts": ", ".join(sorted(invoice_parts)),
                        },
                    )
                )

            spoken_date = _parse_iso_or_exif_date(voice_transcript.claimed_incident_date)
            invoice_date = _parse_iso_or_exif_date(invoice_extraction.invoice_date)
            if spoken_date is not None and invoice_date is not None:
                if invoice_date < spoken_date:
                    score = 0.92
                    findings.append(
                        ContradictionFinding(
                            contradiction_type=ContradictionType.AUDIO_DOCUMENT_MISMATCH,
                            severity=_score_to_severity(score),
                            severity_score=score,
                            title="Invoice predates spoken incident date",
                            description=(
                                f"Invoice date ({invoice_date.isoformat()}) precedes the "
                                f"incident date stated in VOICE_NOTE ({spoken_date.isoformat()})."
                            ),
                            modalities=["VOICE_NOTE", "INVOICE_BILL"],
                            evidence={
                                "claimed_incident_date": spoken_date.isoformat(),
                                "invoice_date": invoice_date.isoformat(),
                            },
                        )
                    )
                elif (invoice_date - spoken_date).days > 180:
                    score = 0.65
                    findings.append(
                        ContradictionFinding(
                            contradiction_type=ContradictionType.AUDIO_DOCUMENT_MISMATCH,
                            severity=_score_to_severity(score),
                            severity_score=score,
                            title="Large gap between spoken incident date and invoice date",
                            description=(
                                f"Invoice date ({invoice_date.isoformat()}) is "
                                f"{(invoice_date - spoken_date).days} days after spoken incident date "
                                f"({spoken_date.isoformat()})."
                            ),
                            modalities=["VOICE_NOTE", "INVOICE_BILL"],
                            evidence={
                                "claimed_incident_date": spoken_date.isoformat(),
                                "invoice_date": invoice_date.isoformat(),
                            },
                        )
                    )

        if (
            voice_transcript is not None
            and damage_assessment is not None
            and claimed_parts
            and visual_parts
            and not _parts_compatible(claimed_parts, visual_parts)
        ):
                score = 0.80
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.AUDIO_DOCUMENT_MISMATCH,
                        severity=_score_to_severity(score),
                        severity_score=score,
                        title="Voice statement conflicts with visual damage photo",
                        description=(
                            f"Claimant voice note reports {sorted(claimed_parts)}, whereas "
                            f"DAMAGE_PHOTO shows {sorted(visual_parts)}."
                        ),
                        modalities=["VOICE_NOTE", "DAMAGE_PHOTO"],
                        evidence={
                            "claimed_damaged_parts": ", ".join(sorted(claimed_parts)),
                            "visual_damaged_parts": ", ".join(sorted(visual_parts)),
                        },
                    )
                )

        # 3. Timeline / EXIF Anomalies & Early-Inception Velocity
        policy_start = _parse_iso_or_exif_date(policy_start_date)
        spoken_incident_date = (
            _parse_iso_or_exif_date(voice_transcript.claimed_incident_date)
            if voice_transcript is not None
            else None
        )
        submission_date = (
            claim_created_at.date()
            if isinstance(claim_created_at, datetime)
            else claim_created_at
        )
        inception_ref_date = spoken_incident_date or submission_date
        if policy_start is not None and inception_ref_date is not None:
            days_since_inception = (inception_ref_date - policy_start).days
            if 0 <= days_since_inception <= 30:
                score = 0.55
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.EARLY_POLICY_INCEPTION_CLAIM,
                        severity=ContradictionSeverity.MEDIUM,
                        severity_score=score,
                        title="Early policy inception claim velocity indicator",
                        description=(
                            f"Claim incident/submission date ({inception_ref_date.isoformat()}) occurred "
                            f"{days_since_inception} day(s) after policy start date "
                            f"({policy_start.isoformat()}), within the 30-day early-inception window."
                        ),
                        modalities=[
                            "POLICY_PDF",
                            "VOICE_NOTE" if spoken_incident_date is not None else "CLAIM_SUBMISSION",
                        ],
                        evidence={
                            "policy_start_date": policy_start.isoformat(),
                            "reference_date": inception_ref_date.isoformat(),
                            "days_since_policy_start": str(days_since_inception),
                        },
                    )
                )

        invoice_date_val = (
            _parse_iso_or_exif_date(invoice_extraction.invoice_date)
            if invoice_extraction is not None
            else None
        )
        if damage_assessment is not None and damage_assessment.exif_report is not None:
            exif = damage_assessment.exif_report
            capture_date = _parse_iso_or_exif_date(exif.datetime_original or exif.datetime_digitized)

            if capture_date is not None and invoice_date_val is not None and capture_date > invoice_date_val:
                score = 0.90
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.TIMELINE_EXIF_ANOMALY,
                        severity=_score_to_severity(score),
                        severity_score=score,
                        title="Photo EXIF capture date occurs after invoice date",
                        description=(
                            f"DAMAGE_PHOTO EXIF capture date ({capture_date.isoformat()}) is after "
                            f"INVOICE_BILL date ({invoice_date_val.isoformat()})."
                        ),
                        modalities=["DAMAGE_PHOTO", "INVOICE_BILL"],
                        evidence={
                            "exif_capture_date": capture_date.isoformat(),
                            "invoice_date": invoice_date_val.isoformat(),
                        },
                    )
                )

            if capture_date is not None and policy_start is not None and capture_date < policy_start:
                score = 0.95
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.TIMELINE_EXIF_ANOMALY,
                        severity=_score_to_severity(score),
                        severity_score=score,
                        title="Photo EXIF capture date precedes policy start date",
                        description=(
                            f"DAMAGE_PHOTO EXIF capture date ({capture_date.isoformat()}) is before "
                            f"policy start date ({policy_start.isoformat()}), indicating pre-existing damage."
                        ),
                        modalities=["DAMAGE_PHOTO", "POLICY_PDF"],
                        evidence={
                            "exif_capture_date": capture_date.isoformat(),
                            "policy_start_date": policy_start.isoformat(),
                        },
                    )
                )

            if exif.is_edited_timestamp:
                score = 0.78
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.TIMELINE_EXIF_ANOMALY,
                        severity=_score_to_severity(score),
                        severity_score=score,
                        title="EXIF timestamp or editing software anomaly detected",
                        description=(
                            "DAMAGE_PHOTO metadata contains timestamp mismatch or image-editing "
                            f"software markers: {', '.join(exif.flags)}."
                        ),
                        modalities=["DAMAGE_PHOTO"],
                        evidence={"exif_flags": ", ".join(exif.flags)},
                    )
                )
            elif exif.is_stripped:
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.EVIDENCE_QUALITY_WARNING,
                        severity=ContradictionSeverity.LOW,
                        severity_score=0.0,
                        title="Evidence quality warning: missing EXIF metadata",
                        description=(
                            "Missing EXIF metadata is an evidence-quality warning "
                            "(commonly stripped by messaging apps or screenshots) "
                            "rather than proof of image manipulation."
                        ),
                        modalities=["DAMAGE_PHOTO"],
                        evidence={
                            "exif_flags": ", ".join(exif.flags),
                            "warning_category": "evidence_quality",
                        },
                    )
                )

        # 4. Graph Cross-Claim Fraud Signals
        if graph_fraud_report is not None:
            for match in graph_fraud_report.duplicate_photo_matches:
                score = 0.96 if match.hamming_distance == 0 else max(0.82, 0.95 - match.hamming_distance * 0.02)
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.DUPLICATE_PHOTO_HASH,
                        severity=_score_to_severity(score),
                        severity_score=round(score, 4),
                        title="Reused damage photo detected across claims",
                        description=(
                            f"Damage photo perceptual hash ({match.current_phash}) matches prior claim "
                            f"{match.matched_claim_id} ({match.matched_phash}) with Hamming distance "
                            f"{match.hamming_distance} (<= 5)."
                        ),
                        modalities=["DAMAGE_PHOTO", "EVIDENCE_GRAPH"],
                        evidence={
                            "matched_claim_id": match.matched_claim_id,
                            "current_phash": match.current_phash,
                            "matched_phash": match.matched_phash,
                            "hamming_distance": str(match.hamming_distance),
                        },
                    )
                )

            for signal in graph_fraud_report.collusion_signals:
                if signal.entity_type == "vendor_invoice":
                    score = 0.88
                    findings.append(
                        ContradictionFinding(
                            contradiction_type=ContradictionType.DUPLICATE_VENDOR_INVOICE,
                            severity=_score_to_severity(score),
                            severity_score=score,
                            title="Duplicate vendor invoice number across claims",
                            description=(
                                f"Vendor invoice '{signal.identifier}' appears across "
                                f"{signal.claim_count} claims ({', '.join(signal.related_claim_ids)})."
                            ),
                            modalities=["INVOICE_BILL", "EVIDENCE_GRAPH"],
                            evidence={
                                "entity_type": signal.entity_type,
                                "identifier": signal.identifier,
                                "related_claim_ids": ", ".join(signal.related_claim_ids),
                                "claim_count": str(signal.claim_count),
                            },
                        )
                    )
                    continue
                if signal.entity_type == "asset_identifier":
                    score = 0.58
                    findings.append(
                        ContradictionFinding(
                            contradiction_type=ContradictionType.REPEAT_ASSET_CLAIM,
                            severity=_score_to_severity(score),
                            severity_score=score,
                            title="Repeat claim detected for same asset identifier",
                            description=(
                                f"Asset identifier '{signal.identifier}' has prior claim history "
                                f"across {signal.claim_count} claims ({', '.join(signal.related_claim_ids)})."
                            ),
                            modalities=["EVIDENCE_GRAPH"],
                            evidence={
                                "entity_type": signal.entity_type,
                                "identifier": signal.identifier,
                                "related_claim_ids": ", ".join(signal.related_claim_ids),
                                "claim_count": str(signal.claim_count),
                            },
                        )
                    )
                    continue
                if signal.entity_type == "vendor_name":
                    distinct_cnt = signal.distinct_claimant_count or signal.claim_count
                    score = 0.72
                    findings.append(
                        ContradictionFinding(
                            contradiction_type=ContradictionType.HIGH_VENDOR_VELOCITY,
                            severity=_score_to_severity(score),
                            severity_score=score,
                            title=f"Relationship Risk Indicator: high vendor velocity ({distinct_cnt} claimants)",
                            description=(
                                f"Relationship Risk Indicator (HIGH_VENDOR_VELOCITY): Vendor '{signal.identifier}' "
                                f"appears across {distinct_cnt} distinct claimants "
                                f"(claims: {', '.join(signal.related_claim_ids)})."
                            ),
                            modalities=["EVIDENCE_GRAPH", "INVOICE_BILL"],
                            evidence={
                                "entity_type": signal.entity_type,
                                "identifier": signal.identifier,
                                "distinct_claimant_count": str(distinct_cnt),
                                "related_claim_ids": ", ".join(signal.related_claim_ids),
                            },
                        )
                    )
                    continue

                score = 0.85 if signal.claim_count >= 3 else 0.72
                findings.append(
                    ContradictionFinding(
                        contradiction_type=ContradictionType.VENDOR_CLAIMANT_COLLUSION,
                        severity=_score_to_severity(score),
                        severity_score=score,
                        title=f"Cross-claim {signal.entity_type} overlap detected",
                        description=(
                            f"Shared {signal.entity_type} '{signal.identifier}' appears across "
                            f"{signal.claim_count} claims including {', '.join(signal.related_claim_ids)}."
                        ),
                        modalities=["EVIDENCE_GRAPH", "INVOICE_BILL"],
                        evidence={
                            "entity_type": signal.entity_type,
                            "identifier": signal.identifier,
                            "related_claim_ids": ", ".join(signal.related_claim_ids),
                        },
                    )
                )

        fraud_findings = [
            finding
            for finding in findings
            if finding.contradiction_type
            not in {
                ContradictionType.EVIDENCE_QUALITY_WARNING,
                ContradictionType.PROMPT_INJECTION,
            }
        ]
        overall_score = max((finding.severity_score for finding in fraud_findings), default=0.0)
        is_flagged = any(finding.severity_score >= 0.65 for finding in fraud_findings) or len(fraud_findings) >= 2
        if not findings:
            summary = "No cross-modal contradictions or graph fraud anomalies detected."
        elif not fraud_findings:
            summary = "Evidence-quality warning(s) noted; no cross-modal fraud contradictions detected."
        else:
            summary = f"Detected {len(fraud_findings)} contradiction/fraud signal(s): " + "; ".join(
                finding.title for finding in fraud_findings
            )

        return ContradictionReport(
            claim_id=claim_id,
            contradictions=findings,
            overall_severity_score=round(overall_score, 4),
            is_flagged=is_flagged,
            graph_fraud_report=graph_fraud_report,
            summary=summary,
        )
