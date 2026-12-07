from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from typing import Self
from uuid import uuid4

import pymupdf
import pytest
from langgraph.checkpoint.memory import MemorySaver
from PIL import ExifTags, Image
from qdrant_client import AsyncQdrantClient

from app.core.config import Settings
from app.models.claim import Claim, EvidenceItem
from app.schemas.claim import ArtifactType, ClaimDomain, ClaimStatus
from app.schemas.extraction import (
    CollusionSignal,
    ContradictionReport,
    ContradictionSeverity,
    ContradictionType,
    DamageAssessment,
    DamageSeverity,
    DuplicatePhotoMatch,
    ExifMetadataReport,
    GraphFraudReport,
    InvoiceExtraction,
    InvoiceLineItem,
    UnifiedClaimFacts,
    VoiceTranscript,
)
from app.services.contradiction_engine import ContradictionEngine
from app.services.evidence_graph import (
    DETECT_CLAIMANT_COLLUSION_CYPHER,
    DETECT_DUPLICATE_VENDOR_INVOICE_CYPHER,
    DETECT_REPEAT_ASSET_CLAIM_CYPHER,
    DETECT_VENDOR_PHONE_COLLUSION_CYPHER,
    DETECT_VENDOR_TAX_COLLUSION_CYPHER,
    DETECT_VENDOR_VELOCITY_CYPHER,
    FIND_IMAGE_HASH_CANDIDATES_CYPHER,
    INGEST_CLAIM_CYPHER,
    EvidenceGraphService,
    _build_graph_parameters,
    phash_hamming_distance,
)
from app.services.extractors.audio_extractor import AudioExtractor
from app.services.extractors.document_extractor import DocumentExtractor
from app.services.extractors.vision_extractor import VisionExtractor
from app.services.policy_rag import PolicyRagService
from app.workers.tasks import execute_claim_packet_pipeline


def _make_jpeg_with_exif(*, datetime_original: str) -> bytes:
    """Create an in-memory JPEG containing EXIF capture timestamps."""
    img = Image.new("RGB", (64, 64), color=(180, 40, 40))
    exif = Image.Exif()
    exif[ExifTags.Base.Make] = "Canon"
    exif[ExifTags.Base.Model] = "EOS R6"
    exif[ExifTags.Base.DateTime] = datetime_original
    sub_ifd = exif.get_ifd(0x8769)
    sub_ifd[ExifTags.Base.DateTimeOriginal] = datetime_original
    sub_ifd[ExifTags.Base.DateTimeDigitized] = datetime_original
    buf = BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _make_fraud_invoice_pdf() -> bytes:
    """Create a bordered PDF invoice billing 'Front Axle Replacement' dated 2026-11-10."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((40, 50), "Vendor: Shady Axle Garage", fontsize=12)
    page.insert_text((40, 70), "Phone: +1-555-019-9999", fontsize=10)
    page.insert_text((40, 88), "GSTIN: 27SHADY9999R1Z1", fontsize=10)
    page.insert_text((40, 106), "Invoice Date: 2026-11-10", fontsize=10)

    col_x = [40, 280, 350, 445, 540]
    row_y = [140, 168, 196]
    rows = [
        ["Description", "Qty", "Unit Price", "Total"],
        ["Front Axle Replacement", "1", "$1,200.00", "$1,200.00"],
    ]
    for y in row_y:
        page.draw_line((col_x[0], y), (col_x[-1], y))
    for x in col_x:
        page.draw_line((x, row_y[0]), (x, row_y[-1]))
    for r_idx, row in enumerate(rows):
        text_y = row_y[r_idx] + 19
        for c_idx, cell in enumerate(row):
            page.insert_text((col_x[c_idx] + 6, text_y), cell, fontsize=10)

    page.insert_text((40, 230), "Grand Total: $1,200.00", fontsize=12)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _make_sample_policy_pdf() -> bytes:
    """Create a multi-page sample POLICY_PDF for end-to-end worker testing."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((40, 55), "Policy Number: POL-FRAUD-TEST-01", fontsize=12)
    p1.insert_text((40, 75), "Policy Start Date: 2026-11-01", fontsize=10)
    p1.insert_text(
        (40, 105),
        "Section 1 Collision Coverage\nCovers front bumper and rear bumper impact damage up to $20,000.",
        fontsize=10,
    )
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text(
        (40, 60),
        "Section 2 Mechanical Exclusions\nExclusion Code EX-501: Unrelated front axle wear is excluded.",
        fontsize=10,
    )
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


class _InMemoryCypherResult:
    """Async Neo4j Result test double."""

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    async def data(self) -> list[dict[str, object]]:
        return list(self._rows)

    async def consume(self) -> None:
        return None


class _InMemoryNeo4jGraph:
    """In-memory graph state backing the Cypher queries in EvidenceGraphService."""

    def __init__(self) -> None:
        self.claims: dict[str, dict[str, object]] = {}

    def apply_ingest(self, params: Mapping[str, object]) -> None:
        claim_id = str(params["claim_id"])
        self.claims[claim_id] = {
            "claim_id": claim_id,
            "domain": params.get("domain"),
            "status": params.get("status"),
            "claimant_id": params.get("claimant_id"),
            "vendor": params.get("vendor"),
            "image_hashes": list(params.get("image_hashes") or []),  # type: ignore[arg-type]
            "visual_parts": list(params.get("visual_parts") or []),  # type: ignore[arg-type]
            "claimed_parts": list(params.get("claimed_parts") or []),  # type: ignore[arg-type]
            "invoice_items": list(params.get("invoice_items") or []),  # type: ignore[arg-type]
            "policy_clauses": list(params.get("policy_clauses") or []),  # type: ignore[arg-type]
        }

    def query(self, cypher: str, params: Mapping[str, object]) -> list[dict[str, object]]:
        if "exclude_claim_id" in params:
            exclude_id = str(params["exclude_claim_id"])
            rows: list[dict[str, object]] = []
            for other_id, node in self.claims.items():
                if other_id == exclude_id:
                    continue
                for img in node["image_hashes"]:  # type: ignore[attr-defined]
                    rows.append(
                        {
                            "matched_claim_id": other_id,
                            "matched_phash": img["phash"],
                            "matched_sha256": img.get("sha256"),
                        }
                    )
            return rows

        if "lookup" in params:
            lookup = str(params.get("lookup") or "")
            lookup_upper = str(params.get("lookup_upper") or "").upper()
            norm_phone = str(params.get("norm_phone") or "")
            rows = []
            for cid, node in self.claims.items():
                vendor = node.get("vendor")
                if not isinstance(vendor, dict):
                    continue
                v_key = str(vendor.get("vendor_key") or "")
                v_tax = str(vendor.get("gst_or_tax_id") or "").upper()
                v_phone = str(vendor.get("phone") or "")
                if (
                    (lookup and v_key == lookup)
                    or (lookup_upper and v_tax == lookup_upper)
                    or (norm_phone and (v_phone == norm_phone or v_key == norm_phone))
                ):
                    rows.append(
                        {
                            "claim_id": cid,
                            "status": node.get("status"),
                            "vendor_name": vendor.get("name"),
                            "claimant_id": node.get("claimant_id"),
                        }
                    )
            return rows

        claim_id = str(params["claim_id"])
        if cypher == FIND_IMAGE_HASH_CANDIDATES_CYPHER:
            rows: list[dict[str, object]] = []
            for other_id, node in self.claims.items():
                if other_id == claim_id:
                    continue
                for img in node["image_hashes"]:  # type: ignore[attr-defined]
                    rows.append(
                        {
                            "matched_claim_id": other_id,
                            "matched_phash": img["phash"],
                            "matched_sha256": img.get("sha256"),
                        }
                    )
            return rows

        current = self.claims.get(claim_id)
        if current is None:
            return []

        if cypher == DETECT_VENDOR_PHONE_COLLUSION_CYPHER:
            vendor = current.get("vendor") or {}
            phone = vendor.get("phone") if isinstance(vendor, dict) else None
            if not phone:
                return []
            related = [
                oid
                for oid, node in self.claims.items()
                if oid != claim_id
                and isinstance(node.get("vendor"), dict)
                and node["vendor"].get("phone") == phone  # type: ignore[union-attr]
            ]
            return (
                [{"entity_type": "vendor_phone", "identifier": phone, "related_claim_ids": related}]
                if related
                else []
            )

        if cypher == DETECT_VENDOR_TAX_COLLUSION_CYPHER:
            vendor = current.get("vendor") or {}
            tax = vendor.get("gst_or_tax_id") if isinstance(vendor, dict) else None
            if not tax:
                return []
            related = [
                oid
                for oid, node in self.claims.items()
                if oid != claim_id
                and isinstance(node.get("vendor"), dict)
                and node["vendor"].get("gst_or_tax_id") == tax  # type: ignore[union-attr]
            ]
            return (
                [{"entity_type": "vendor_tax_id", "identifier": tax, "related_claim_ids": related}]
                if related
                else []
            )

        if cypher == DETECT_CLAIMANT_COLLUSION_CYPHER:
            claimant_id = current.get("claimant_id")
            if not claimant_id:
                return []
            related = [
                oid
                for oid, node in self.claims.items()
                if oid != claim_id and node.get("claimant_id") == claimant_id
            ]
            return (
                [{"entity_type": "claimant", "identifier": claimant_id, "related_claim_ids": related}]
                if related
                else []
            )

        if cypher == DETECT_VENDOR_VELOCITY_CYPHER:
            vendor = current.get("vendor") or {}
            vendor_name = vendor.get("name") if isinstance(vendor, dict) else None
            if not isinstance(vendor_name, str) or not vendor_name.strip():
                return []
            target_norm = vendor_name.strip().lower()
            matching_claims: list[str] = []
            distinct_claimants: set[str] = set()
            for oid, node in self.claims.items():
                nv = node.get("vendor")
                if not isinstance(nv, dict):
                    continue
                nv_name = nv.get("name")
                if isinstance(nv_name, str) and nv_name.strip().lower() == target_norm:
                    matching_claims.append(oid)
                    cid_val = node.get("claimant_id")
                    if isinstance(cid_val, str) and cid_val.strip():
                        distinct_claimants.add(cid_val.strip())
            if len(distinct_claimants) >= 3:
                return [
                    {
                        "entity_type": "vendor_name",
                        "identifier": vendor_name.strip(),
                        "related_claim_ids": matching_claims,
                        "distinct_claimant_count": len(distinct_claimants),
                    }
                ]
            return []

        if cypher == DETECT_DUPLICATE_VENDOR_INVOICE_CYPHER:
            inv_num = current.get("invoice_number")
            vendor = current.get("vendor") or {}
            if not isinstance(inv_num, str) or not inv_num.strip() or not isinstance(vendor, dict):
                return []
            target_inv = inv_num.strip().upper()
            v_tax = str(vendor.get("gst_or_tax_id") or "").strip().upper()
            v_name = str(vendor.get("name") or "").strip().lower()
            related = [
                oid
                for oid, node in self.claims.items()
                if oid != claim_id
                and str(node.get("invoice_number") or "").strip().upper() == target_inv
                and isinstance(node.get("vendor"), dict)
                and (
                    (
                        v_tax
                        and str(node["vendor"].get("gst_or_tax_id") or "").strip().upper() == v_tax  # type: ignore[union-attr]
                    )
                    or (
                        v_name
                        and str(node["vendor"].get("name") or "").strip().lower() == v_name  # type: ignore[union-attr]
                    )
                )
            ]
            ident = f"{vendor.get('gst_or_tax_id') or vendor.get('name') or 'vendor'}:{inv_num.strip()}"
            return (
                [{"entity_type": "vendor_invoice", "identifier": ident, "related_claim_ids": related}]
                if related
                else []
            )

        if cypher == DETECT_REPEAT_ASSET_CLAIM_CYPHER:
            asset_id = current.get("asset_identifier")
            if not isinstance(asset_id, str) or not asset_id.strip():
                return []
            target_asset = asset_id.strip().upper()
            related = [
                oid
                for oid, node in self.claims.items()
                if oid != claim_id
                and str(node.get("asset_identifier") or "").strip().upper() == target_asset
            ]
            return (
                [
                    {
                        "entity_type": "asset_identifier",
                        "identifier": asset_id.strip(),
                        "related_claim_ids": related,
                    }
                ]
                if related
                else []
            )

        raise AssertionError(f"Unexpected Cypher query: {cypher}")


class _InMemoryNeo4jTx:
    def __init__(self, graph: _InMemoryNeo4jGraph) -> None:
        self._graph = graph

    async def run(
        self,
        query: str,
        parameters: Mapping[str, object] | None = None,
    ) -> _InMemoryCypherResult:
        params = parameters or {}
        if query == INGEST_CLAIM_CYPHER:
            self._graph.apply_ingest(params)
            return _InMemoryCypherResult([{"claim_id": params.get("claim_id")}])
        return _InMemoryCypherResult(self._graph.query(query, params))


class _InMemoryNeo4jSession:
    def __init__(self, graph: _InMemoryNeo4jGraph) -> None:
        self._graph = graph

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def execute_write(
        self,
        transaction_function: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        return await transaction_function(_InMemoryNeo4jTx(self._graph), *args, **kwargs)

    async def execute_read(
        self,
        transaction_function: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        return await transaction_function(_InMemoryNeo4jTx(self._graph), *args, **kwargs)


class _InMemoryNeo4jDriver:
    def __init__(self) -> None:
        self.graph = _InMemoryNeo4jGraph()

    def session(self, **_kwargs: object) -> _InMemoryNeo4jSession:
        return _InMemoryNeo4jSession(self.graph)

    async def close(self) -> None:
        return None


class _DeterministicEmbedder:
    """Offline dense embedding double for worker end-to-end integration testing."""

    _TERMS: tuple[str, ...] = ("bumper", "collision", "axle", "exclusion", "20000")

    def encode(
        self,
        sentences: list[str] | str,
        *,
        normalize_embeddings: bool = True,
    ) -> list[list[float]]:
        texts = [sentences] if isinstance(sentences, str) else list(sentences)
        vectors: list[list[float]] = []
        for text in texts:
            lowered = text.lower()
            vec = [1.0 if term in lowered else 0.1 for term in self._TERMS]
            vectors.append(vec)
        return vectors


class _DeterministicReranker:
    """Offline cross-encoder double scoring query-clause lexical overlap."""

    def predict(self, sentences: list[tuple[str, str]]) -> Sequence[float]:
        scores: list[float] = []
        for query, doc in sentences:
            q_words = set(query.lower().split())
            d_words = set(doc.lower().split())
            scores.append(float(len(q_words & d_words)))
        return scores


def test_phash_hamming_distance_and_graph_payload() -> None:
    """Verify perceptual hash Hamming distance calculation and Neo4j node/edge payload building."""
    assert phash_hamming_distance("f0f0f0f0f0f0f0f0", "f0f0f0f0f0f0f0f0") == 0
    assert phash_hamming_distance("f0f0f0f0f0f0f0f0", "f0f0f0f0f0f0f0f3") == 2
    assert phash_hamming_distance("f0f0f0f0f0f0f0f0", "0f0f0f0f0f0f0f0f") == 64

    facts = UnifiedClaimFacts(
        claim_id=uuid4(),
        damage_assessment=DamageAssessment(
            damaged_parts=["front bumper"],
            severity=DamageSeverity.MODERATE,
            incident_type="collision_impact",
            visual_anomalies=[],
            confidence=0.85,
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Apex Auto",
            vendor_phone="+1-555-010-2000",
            vendor_gst_or_tax_id="27APEX1234",
            invoice_date="2026-11-15",
            line_items=[
                InvoiceLineItem(
                    description="Front Axle Replacement",
                    quantity=1.0,
                    unit_price=1200.0,
                    total=1200.0,
                )
            ],
            grand_total=1200.0,
        ),
        voice_transcript=VoiceTranscript(
            transcript_text="Rear bumper hit.",
            claimed_incident_date="2026-11-14",
            claimed_damaged_parts=["rear bumper"],
            incident_summary="Rear bumper hit.",
        ),
    )

    params, nodes_count, rels_count = _build_graph_parameters(
        claim_id=str(facts.claim_id),
        domain="AUTO",
        status="EXTRACTED",
        facts=facts,
        claimant_id="claimant-001",
        image_artifacts=[("f0f0f0f0f0f0f0f0", "a" * 64, "claims/test/photo.jpg")],
    )
    assert params["claimant_id"] == "claimant-001"
    assert params["visual_parts"] == ["front bumper"]
    assert params["claimed_parts"] == ["rear bumper"]
    assert len(params["image_hashes"]) == 1  # type: ignore[arg-type]
    assert nodes_count >= 6
    assert rels_count >= 6


def test_contradiction_engine_catches_fraudulent_claim_signals() -> None:
    """Verify ContradictionEngine flags visual-invoice, audio-doc, EXIF/timeline, and graph fraud."""
    engine = ContradictionEngine()
    claim_id = uuid4()

    damage = DamageAssessment(
        damaged_parts=["front bumper"],
        severity=DamageSeverity.MODERATE,
        incident_type="collision_impact",
        visual_anomalies=[],
        confidence=0.82,
        exif_report=ExifMetadataReport(
            has_exif=True,
            has_timestamp=True,
            datetime_original="2026:11:18 11:00:00",
            datetime_digitized="2026:11:18 11:00:00",
            modify_date="2026:11:18 11:00:00",
            is_stripped=False,
            is_edited_timestamp=False,
            flags=[],
        ),
    )
    invoice = InvoiceExtraction(
        vendor_name="Shady Axle Garage",
        vendor_phone="+1-555-019-9999",
        vendor_gst_or_tax_id="27SHADY9999R1Z1",
        invoice_date="2026-11-10",
        line_items=[
            InvoiceLineItem(
                description="Front Axle Replacement",
                quantity=1.0,
                unit_price=1200.0,
                total=1200.0,
            )
        ],
        grand_total=1200.0,
    )
    voice = VoiceTranscript(
        transcript_text="My rear bumper was hit on 2026-11-15 in a parking lot.",
        claimed_incident_date="2026-11-15",
        claimed_damaged_parts=["rear bumper"],
        incident_summary="Rear bumper hit on 2026-11-15.",
    )
    graph_report = GraphFraudReport(
        claim_id=str(claim_id),
        nodes_ingested=7,
        relationships_ingested=6,
        duplicate_photo_matches=[
            DuplicatePhotoMatch(
                matched_claim_id="older-claim-001",
                current_phash="f0f0f0f0f0f0f0f3",
                matched_phash="f0f0f0f0f0f0f0f0",
                hamming_distance=2,
            )
        ],
        collusion_signals=[
            CollusionSignal(
                entity_type="vendor_phone",
                identifier="15550199999",
                related_claim_ids=["older-claim-001"],
                claim_count=2,
            )
        ],
    )

    report = engine.evaluate(
        claim_id=claim_id,
        damage_assessment=damage,
        invoice_extraction=invoice,
        voice_transcript=voice,
        policy_start_date="2026-11-19",
        graph_fraud_report=graph_report,
    )

    found_types = {finding.contradiction_type for finding in report.contradictions}
    assert report.is_flagged is True
    assert report.overall_severity_score >= 0.90
    assert ContradictionType.VISUAL_INVOICE_MISMATCH in found_types
    assert ContradictionType.AUDIO_DOCUMENT_MISMATCH in found_types
    assert ContradictionType.TIMELINE_EXIF_ANOMALY in found_types
    assert ContradictionType.DUPLICATE_PHOTO_HASH in found_types
    assert ContradictionType.VENDOR_CLAIMANT_COLLUSION in found_types


def test_contradiction_engine_clean_claim_not_flagged() -> None:
    """Verify consistent multimodal evidence produces a clean unflagged report."""
    engine = ContradictionEngine()
    report = engine.evaluate(
        claim_id=uuid4(),
        damage_assessment=DamageAssessment(
            damaged_parts=["front bumper"],
            severity=DamageSeverity.MINOR,
            incident_type="collision_impact",
            visual_anomalies=[],
            confidence=0.90,
            exif_report=ExifMetadataReport(
                has_exif=True,
                has_timestamp=True,
                datetime_original="2026:11:12 10:00:00",
                datetime_digitized="2026:11:12 10:00:00",
                modify_date="2026:11:12 10:00:00",
                is_stripped=False,
                is_edited_timestamp=False,
                flags=[],
            ),
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Trusted Body Shop",
            invoice_date="2026-11-15",
            line_items=[
                InvoiceLineItem(
                    description="Front Bumper Replacement",
                    quantity=1.0,
                    unit_price=450.0,
                    total=450.0,
                ),
                InvoiceLineItem(
                    description="Paint & Labor",
                    quantity=1.0,
                    unit_price=150.0,
                    total=150.0,
                ),
            ],
            grand_total=600.0,
        ),
        voice_transcript=VoiceTranscript(
            transcript_text="My front bumper was scratched on 2026-11-12.",
            claimed_incident_date="2026-11-12",
            claimed_damaged_parts=["front bumper"],
            incident_summary="Front bumper scratched on 2026-11-12.",
        ),
        policy_start_date="2026-01-01",
    )

    assert report.is_flagged is False
    assert report.contradictions == []
    assert report.overall_severity_score == 0.0


def test_early_policy_inception_velocity_rule() -> None:
    """Verify claims within 30 days of policy inception emit MEDIUM EARLY_POLICY_INCEPTION_CLAIM."""
    engine = ContradictionEngine()
    report = engine.evaluate(
        claim_id=uuid4(),
        damage_assessment=DamageAssessment(
            damaged_parts=["front bumper"],
            severity=DamageSeverity.MINOR,
            incident_type="collision_impact",
            confidence=0.90,
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Trusted Body Shop",
            invoice_date="2026-11-15",
            line_items=[
                InvoiceLineItem(
                    description="Front Bumper Replacement",
                    quantity=1.0,
                    unit_price=450.0,
                    total=450.0,
                ),
            ],
            grand_total=450.0,
        ),
        voice_transcript=VoiceTranscript(
            transcript_text="My front bumper was scratched on 2026-11-12.",
            claimed_incident_date="2026-11-12",
            claimed_damaged_parts=["front bumper"],
            incident_summary="Front bumper scratched on 2026-11-12.",
        ),
        policy_start_date="2026-11-01",
    )

    early = [
        c
        for c in report.contradictions
        if c.contradiction_type == ContradictionType.EARLY_POLICY_INCEPTION_CLAIM
    ]
    assert len(early) == 1
    assert early[0].severity == ContradictionSeverity.MEDIUM
    assert early[0].evidence["days_since_policy_start"] == "11"
    assert "11 day(s)" in early[0].description


@pytest.mark.asyncio
async def test_neo4j_vendor_velocity_and_graceful_fallback() -> None:
    """Verify HIGH_VENDOR_VELOCITY triggers at >= 3 distinct claimants and fails gracefully on Neo4j errors."""
    driver = _InMemoryNeo4jDriver()
    service = EvidenceGraphService(driver=driver)  # type: ignore[arg-type]

    for idx in range(3):
        cid = uuid4()
        report = await service.ingest_and_analyze(
            claim_id=str(cid),
            domain="AUTO",
            status="EXTRACTED",
            facts=UnifiedClaimFacts(
                claim_id=cid,
                invoice_extraction=InvoiceExtraction(
                    vendor_name="Metro Fast Collision",
                    vendor_phone=f"+1-555-700-000{idx}",
                    vendor_gst_or_tax_id=f"TAXVEL00{idx}",
                    invoice_date="2026-11-10",
                ),
            ),
            claimant_id=f"claimant-vel-{idx}",
        )

    vel_signals = [s for s in report.collusion_signals if s.entity_type == "vendor_name"]
    assert len(vel_signals) == 1
    assert vel_signals[0].identifier == "Metro Fast Collision"
    assert vel_signals[0].distinct_claimant_count == 3

    engine_report = ContradictionEngine().evaluate(
        claim_id=uuid4(),
        graph_fraud_report=report,
    )
    vel_findings = [
        f
        for f in engine_report.contradictions
        if f.contradiction_type == ContradictionType.HIGH_VENDOR_VELOCITY
    ]
    assert len(vel_findings) == 1
    assert "Relationship Risk Indicator" in vel_findings[0].description

    class _FailingDriver:
        def session(self, **_kwargs: object) -> object:
            raise OSError("Neo4j AuraDB unreachable")

        async def close(self) -> None:
            return None

    broken_service = EvidenceGraphService(driver=_FailingDriver())  # type: ignore[arg-type]
    assert await broken_service.detect_collusion(claim_id="missing-id") == []


def test_missing_exif_downgraded_to_evidence_quality_warning() -> None:
    """Verify stripped EXIF produces a LOW evidence-quality warning with 0.0 fraud weight."""
    engine = ContradictionEngine()
    report = engine.evaluate(
        claim_id=uuid4(),
        damage_assessment=DamageAssessment(
            damaged_parts=["front bumper"],
            severity=DamageSeverity.MINOR,
            incident_type="collision_impact",
            visual_anomalies=["EXIF_METADATA_STRIPPED"],
            confidence=0.90,
            exif_report=ExifMetadataReport(
                has_exif=False,
                has_timestamp=False,
                is_stripped=True,
                is_edited_timestamp=False,
                flags=["EXIF_METADATA_STRIPPED"],
            ),
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Trusted Body Shop",
            invoice_date="2026-11-15",
            line_items=[
                InvoiceLineItem(
                    description="Front Bumper Replacement",
                    quantity=1.0,
                    unit_price=450.0,
                    total=450.0,
                ),
            ],
            grand_total=450.0,
        ),
        voice_transcript=VoiceTranscript(
            transcript_text="My front bumper was scratched on 2026-11-12.",
            claimed_incident_date="2026-11-12",
            claimed_damaged_parts=["front bumper"],
            incident_summary="Front bumper scratched on 2026-11-12.",
        ),
        policy_start_date="2026-01-01",
    )

    assert report.is_flagged is False
    assert report.overall_severity_score == 0.0
    assert len(report.contradictions) == 1
    warning = report.contradictions[0]
    assert warning.contradiction_type == ContradictionType.EVIDENCE_QUALITY_WARNING
    assert warning.severity == ContradictionSeverity.LOW
    assert warning.severity_score == 0.0
    assert "messaging apps or screenshots" in warning.description.lower()


@pytest.mark.asyncio
async def test_evidence_graph_cypher_ingestion_and_fraud_queries() -> None:
    """Verify Neo4j graph ingestion and cross-claim duplicate photo & collusion detection."""
    driver = _InMemoryNeo4jDriver()
    service = EvidenceGraphService(driver=driver)  # type: ignore[arg-type]

    old_facts = UnifiedClaimFacts(
        claim_id=uuid4(),
        damage_assessment=DamageAssessment(
            damaged_parts=["rear bumper"],
            severity=DamageSeverity.MODERATE,
            incident_type="collision_impact",
            confidence=0.80,
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Shady Axle Garage",
            vendor_phone="+1-555-019-9999",
            vendor_gst_or_tax_id="27SHADY9999R1Z1",
            invoice_date="2026-10-05",
            line_items=[
                InvoiceLineItem(
                    description="Rear Bumper Repair",
                    quantity=1.0,
                    unit_price=500.0,
                    total=500.0,
                )
            ],
            grand_total=500.0,
        ),
    )
    await service.ingest_and_analyze(
        claim_id="claim-old-001",
        domain="AUTO",
        status="EXTRACTED",
        facts=old_facts,
        claimant_id="claimant-repeat-77",
        image_artifacts=[("f0f0f0f0f0f0f0f0", "1" * 64, "claims/old/photo.jpg")],
    )

    new_facts = UnifiedClaimFacts(
        claim_id=uuid4(),
        damage_assessment=DamageAssessment(
            damaged_parts=["front bumper"],
            severity=DamageSeverity.SEVERE,
            incident_type="collision_impact",
            confidence=0.85,
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Shady Axle Garage",
            vendor_phone="+1-555-019-9999",
            vendor_gst_or_tax_id="27SHADY9999R1Z1",
            invoice_date="2026-11-10",
            line_items=[
                InvoiceLineItem(
                    description="Front Axle Replacement",
                    quantity=1.0,
                    unit_price=1200.0,
                    total=1200.0,
                )
            ],
            grand_total=1200.0,
        ),
        voice_transcript=VoiceTranscript(
            transcript_text="Rear bumper hit on 2026-11-15",
            claimed_incident_date="2026-11-15",
            claimed_damaged_parts=["rear bumper"],
            incident_summary="Rear bumper hit",
        ),
    )
    fraud_report = await service.ingest_and_analyze(
        claim_id="claim-new-002",
        domain="AUTO",
        status="EXTRACTED",
        facts=new_facts,
        claimant_id="claimant-repeat-77",
        image_artifacts=[("f0f0f0f0f0f0f0f3", "2" * 64, "claims/new/photo.jpg")],
    )

    assert len(fraud_report.duplicate_photo_matches) == 1
    assert fraud_report.duplicate_photo_matches[0].matched_claim_id == "claim-old-001"
    assert fraud_report.duplicate_photo_matches[0].hamming_distance == 2

    collusion_types = {sig.entity_type for sig in fraud_report.collusion_signals}
    assert {"vendor_phone", "vendor_tax_id", "claimant"} <= collusion_types


@pytest.mark.asyncio
async def test_worker_pipeline_end_to_end_persists_facts_and_contradictions() -> None:
    """Simulate full fraudulent claim through execute_claim_packet_pipeline and verify persisted JSON."""
    claim_id = uuid4()
    older_claim_id = uuid4()

    photo_bytes = _make_jpeg_with_exif(datetime_original="2026:11:18 14:20:00")
    invoice_bytes = _make_fraud_invoice_pdf()
    policy_bytes = _make_sample_policy_pdf()
    voice_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "

    objects: dict[str, bytes] = {
        "claims/fraud/rear_bumper_photo.jpg": photo_bytes,
        "claims/fraud/invoice.pdf": invoice_bytes,
        "claims/fraud/voice.wav": voice_bytes,
        "claims/fraud/policy.pdf": policy_bytes,
    }

    class _MemoryStorage:
        async def get_object_bytes(self, object_key: str) -> bytes:
            return objects[object_key]

    claim_record = Claim(
        id=claim_id,
        domain=ClaimDomain.AUTO,
        status=ClaimStatus.PENDING,
        claimant_id="claimant-fraud-99",
        artifacts=[
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.DAMAGE_PHOTO,
                original_filename="front_bumper_damage.jpg",
                content_type="image/jpeg",
                size_bytes=len(photo_bytes),
                bucket="vericlaim-evidence",
                object_key="claims/fraud/rear_bumper_photo.jpg",
                sha256_checksum="a" * 64,
                perceptual_hash="f0f0f0f0f0f0f0f3",
            ),
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.INVOICE_BILL,
                original_filename="invoice.pdf",
                content_type="application/pdf",
                size_bytes=len(invoice_bytes),
                bucket="vericlaim-evidence",
                object_key="claims/fraud/invoice.pdf",
                sha256_checksum="b" * 64,
                perceptual_hash=None,
            ),
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.VOICE_NOTE,
                original_filename="voice.wav",
                content_type="audio/wav",
                size_bytes=len(voice_bytes),
                bucket="vericlaim-evidence",
                object_key="claims/fraud/voice.wav",
                sha256_checksum="c" * 64,
                perceptual_hash=None,
            ),
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.POLICY_PDF,
                original_filename="policy.pdf",
                content_type="application/pdf",
                size_bytes=len(policy_bytes),
                bucket="vericlaim-evidence",
                object_key="claims/fraud/policy.pdf",
                sha256_checksum="d" * 64,
                perceptual_hash=None,
            ),
        ],
    )

    class _FakeSession:
        def __init__(self, record: Claim) -> None:
            self._record = record
            self.commits = 0

        async def scalar(self, _stmt: object) -> Claim | None:
            return self._record

        async def scalars(self, _stmt: object) -> list[Claim]:
            return [self._record]

        def add(self, _obj: object) -> None:
            return None

        async def commit(self) -> None:
            self.commits += 1

    fake_session = _FakeSession(claim_record)

    @asynccontextmanager
    async def _fake_scope() -> AsyncIterator[_FakeSession]:
        yield fake_session

    class _FakeWhisperModel:
        def transcribe(
            self,
            _audio_path: str,
            beam_size: int = 1,
            vad_filter: bool = True,
        ) -> tuple[list[SimpleNamespace], SimpleNamespace]:
            return (
                [
                    SimpleNamespace(
                        text="My rear bumper was hit on 2026-11-15 in a parking lot."
                    )
                ],
                SimpleNamespace(language="en"),
            )

    settings = Settings(_env_file=None, gemini_api_key="")
    qdrant_client = AsyncQdrantClient(location=":memory:")
    policy_rag = PolicyRagService(
        settings=settings,
        qdrant_client=qdrant_client,
        embedding_model=_DeterministicEmbedder(),
        reranker_model=_DeterministicReranker(),
    )

    neo4j_driver = _InMemoryNeo4jDriver()
    evidence_graph = EvidenceGraphService(
        settings=settings,
        driver=neo4j_driver,  # type: ignore[arg-type]
    )
    # Seed an older claim with matching photo hash (Hamming distance 2) & same vendor phone.
    await evidence_graph.ingest_claim(
        claim_id=str(older_claim_id),
        domain="AUTO",
        status="EXTRACTED",
        facts=UnifiedClaimFacts(
            claim_id=older_claim_id,
            invoice_extraction=InvoiceExtraction(
                vendor_name="Shady Axle Garage",
                vendor_phone="+1-555-019-9999",
                vendor_gst_or_tax_id="27SHADY9999R1Z1",
            ),
        ),
        claimant_id="claimant-fraud-99",
        image_artifacts=[("f0f0f0f0f0f0f0f0", "e" * 64, "claims/older/photo.jpg")],
    )

    try:
        result = await execute_claim_packet_pipeline(
            str(claim_id),
            session_scope_factory=_fake_scope,  # type: ignore[arg-type]
            storage_service=_MemoryStorage(),  # type: ignore[arg-type]
            vision_extractor=VisionExtractor(settings=settings),
            document_extractor=DocumentExtractor(settings=settings),
            audio_extractor=AudioExtractor(
                settings=settings,
                model_factory=lambda _s, _d, _c: _FakeWhisperModel(),  # type: ignore[arg-type,return-value]
            ),
            policy_rag_service=policy_rag,
            evidence_graph_service=evidence_graph,
            contradiction_engine=ContradictionEngine(),
            checkpointer=MemorySaver(),
            strict_mode=True,
        )
    finally:
        await qdrant_client.close()

    assert result.warnings == []
    assert result.claim_id == claim_id
    assert result.status == ClaimStatus.AWAITING_HUMAN_REVIEW
    assert result.requires_human_review is True
    assert result.transitions == [
        ClaimStatus.PENDING,
        ClaimStatus.EXTRACTING,
        ClaimStatus.EXTRACTED,
        ClaimStatus.AWAITING_HUMAN_REVIEW,
    ]
    assert fake_session.commits == 3
    assert claim_record.unified_facts is not None
    assert claim_record.contradiction_report is not None

    persisted_facts = UnifiedClaimFacts.model_validate(claim_record.unified_facts)
    persisted_report = ContradictionReport.model_validate(claim_record.contradiction_report)

    assert persisted_facts.claim_id == claim_id
    assert persisted_facts.damage_assessment is not None
    assert "front bumper" in persisted_facts.damage_assessment.damaged_parts
    assert persisted_facts.invoice_extraction is not None
    assert persisted_facts.invoice_extraction.line_items[0].description == "Front Axle Replacement"
    assert persisted_facts.voice_transcript is not None
    assert "rear bumper" in persisted_facts.voice_transcript.claimed_damaged_parts
    assert len(persisted_facts.policy_hits) >= 1

    contradiction_types = {c.contradiction_type for c in persisted_report.contradictions}
    assert persisted_report.is_flagged is True
    assert ContradictionType.VISUAL_INVOICE_MISMATCH in contradiction_types
    assert ContradictionType.AUDIO_DOCUMENT_MISMATCH in contradiction_types
    assert ContradictionType.TIMELINE_EXIF_ANOMALY in contradiction_types
    assert ContradictionType.DUPLICATE_PHOTO_HASH in contradiction_types
    assert ContradictionType.VENDOR_CLAIMANT_COLLUSION in contradiction_types
