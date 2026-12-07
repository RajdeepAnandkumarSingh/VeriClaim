import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal, Protocol, Self

from neo4j import AsyncDriver, AsyncGraphDatabase

from app.core.config import Settings, get_settings
from app.schemas.extraction import (
    CollusionSignal,
    DuplicatePhotoMatch,
    GraphFraudReport,
    UnifiedClaimFacts,
)

logger = logging.getLogger(__name__)

INGEST_CLAIM_CYPHER = """
MERGE (c:Claim {claim_id: $claim_id})
SET c.domain = $domain,
    c.status = $status,
    c.invoice_number = $invoice_number,
    c.asset_identifier = $asset_identifier,
    c.created_at = coalesce(c.created_at, $created_at),
    c.updated_at = $created_at
WITH c
FOREACH (cl IN CASE WHEN $claimant_id IS NOT NULL AND $claimant_id <> '' THEN [1] ELSE [] END |
    MERGE (claimant:Claimant {claimant_id: $claimant_id})
    ON CREATE SET claimant.created_at = $created_at
    MERGE (c)-[:SUBMITTED_BY]->(claimant)
)
WITH c
FOREACH (a_row IN CASE WHEN $asset_identifier IS NOT NULL AND $asset_identifier <> '' THEN [$asset_identifier] ELSE [] END |
    MERGE (asset:Asset {asset_identifier: a_row})
    ON CREATE SET asset.created_at = $created_at
    MERGE (c)-[:FOR_ASSET]->(asset)
)
WITH c
FOREACH (v_row IN CASE WHEN $vendor IS NOT NULL THEN [$vendor] ELSE [] END |
    MERGE (v:Vendor {vendor_key: v_row.vendor_key})
    SET v.name = v_row.name,
        v.phone = v_row.phone,
        v.gst_or_tax_id = v_row.gst_or_tax_id
    MERGE (c)-[:BILLED_BY]->(v)
)
WITH c
UNWIND CASE WHEN size($image_hashes) > 0 THEN $image_hashes ELSE [null] END AS img
FOREACH (_ IN CASE WHEN img IS NOT NULL THEN [1] ELSE [] END |
    MERGE (h:ImageHash {phash: img.phash})
    ON CREATE SET h.sha256 = img.sha256,
                  h.object_key = img.object_key
    MERGE (c)-[:HAS_IMAGE_HASH]->(h)
)
WITH c
UNWIND CASE WHEN size($visual_parts) > 0 THEN $visual_parts ELSE [null] END AS v_part
FOREACH (_ IN CASE WHEN v_part IS NOT NULL THEN [1] ELSE [] END |
    MERGE (dp:DamagedPart {name: v_part})
    MERGE (c)-[:SHOWS_DAMAGE]->(dp)
)
WITH c
UNWIND CASE WHEN size($claimed_parts) > 0 THEN $claimed_parts ELSE [null] END AS c_part
FOREACH (_ IN CASE WHEN c_part IS NOT NULL THEN [1] ELSE [] END |
    MERGE (dp:DamagedPart {name: c_part})
    MERGE (c)-[:CLAIMS_PART]->(dp)
)
WITH c
UNWIND CASE WHEN size($invoice_items) > 0 THEN $invoice_items ELSE [null] END AS inv_item
FOREACH (_ IN CASE WHEN inv_item IS NOT NULL THEN [1] ELSE [] END |
    MERGE (ii:InvoiceItem {item_key: inv_item.item_key})
    SET ii.description = inv_item.description,
        ii.quantity = inv_item.quantity,
        ii.unit_price = inv_item.unit_price,
        ii.total = inv_item.total
    MERGE (c)-[:INCLUDES_ITEM]->(ii)
)
WITH c
UNWIND CASE WHEN size($policy_clauses) > 0 THEN $policy_clauses ELSE [null] END AS clause
FOREACH (_ IN CASE WHEN clause IS NOT NULL THEN [1] ELSE [] END |
    MERGE (pc:PolicyClause {clause_id: clause.clause_id})
    SET pc.policy_id = clause.policy_id,
        pc.page_number = clause.page_number,
        pc.section_title = clause.section_title,
        pc.is_exclusion = clause.is_exclusion
    MERGE (c)-[:EVALUATED_AGAINST]->(pc)
)
RETURN c.claim_id AS claim_id
"""

FIND_IMAGE_HASH_CANDIDATES_CYPHER = """
MATCH (other:Claim)-[:HAS_IMAGE_HASH]->(h:ImageHash)
WHERE other.claim_id <> $claim_id
  AND h.phash IS NOT NULL
  AND h.phash <> ''
RETURN DISTINCT other.claim_id AS matched_claim_id,
       h.phash AS matched_phash,
       h.sha256 AS matched_sha256
"""

DETECT_VENDOR_PHONE_COLLUSION_CYPHER = """
MATCH (c:Claim {claim_id: $claim_id})-[:BILLED_BY]->(v:Vendor)
WHERE v.phone IS NOT NULL AND v.phone <> ''
MATCH (other:Claim)-[:BILLED_BY]->(v2:Vendor)
WHERE other.claim_id <> $claim_id AND v2.phone = v.phone
RETURN 'vendor_phone' AS entity_type,
       v.phone AS identifier,
       collect(DISTINCT other.claim_id) AS related_claim_ids
"""

DETECT_VENDOR_TAX_COLLUSION_CYPHER = """
MATCH (c:Claim {claim_id: $claim_id})-[:BILLED_BY]->(v:Vendor)
WHERE v.gst_or_tax_id IS NOT NULL AND v.gst_or_tax_id <> ''
MATCH (other:Claim)-[:BILLED_BY]->(v2:Vendor)
WHERE other.claim_id <> $claim_id AND v2.gst_or_tax_id = v.gst_or_tax_id
RETURN 'vendor_tax_id' AS entity_type,
       v.gst_or_tax_id AS identifier,
       collect(DISTINCT other.claim_id) AS related_claim_ids
"""

DETECT_CLAIMANT_COLLUSION_CYPHER = """
MATCH (c:Claim {claim_id: $claim_id})-[:SUBMITTED_BY]->(cl:Claimant)
WHERE cl.claimant_id IS NOT NULL AND cl.claimant_id <> ''
MATCH (other:Claim)-[:SUBMITTED_BY]->(cl2:Claimant)
WHERE other.claim_id <> $claim_id AND cl2.claimant_id = cl.claimant_id
RETURN 'claimant' AS entity_type,
       cl.claimant_id AS identifier,
       collect(DISTINCT other.claim_id) AS related_claim_ids
"""

DETECT_VENDOR_VELOCITY_CYPHER = """
MATCH (c:Claim {claim_id: $claim_id})-[:BILLED_BY]->(v:Vendor)
WHERE v.name IS NOT NULL AND trim(v.name) <> ''
MATCH (other:Claim)-[:BILLED_BY]->(v2:Vendor)
WHERE toLower(trim(v2.name)) = toLower(trim(v.name))
OPTIONAL MATCH (other)-[:SUBMITTED_BY]->(cl:Claimant)
WITH v.name AS identifier,
     collect(DISTINCT other.claim_id) AS all_claim_ids,
     collect(DISTINCT cl.claimant_id) AS raw_claimant_ids
WITH identifier,
     all_claim_ids,
     [cid IN raw_claimant_ids WHERE cid IS NOT NULL AND trim(cid) <> ''] AS distinct_claimants
WHERE size(distinct_claimants) >= 3
RETURN 'vendor_name' AS entity_type,
       identifier AS identifier,
       all_claim_ids AS related_claim_ids,
       size(distinct_claimants) AS distinct_claimant_count
"""

DETECT_DUPLICATE_VENDOR_INVOICE_CYPHER = """
MATCH (c:Claim {claim_id: $claim_id})-[:BILLED_BY]->(v:Vendor)
WHERE c.invoice_number IS NOT NULL AND trim(c.invoice_number) <> ''
MATCH (other:Claim)-[:BILLED_BY]->(v2:Vendor)
WHERE other.claim_id <> $claim_id
  AND other.invoice_number IS NOT NULL
  AND toUpper(trim(other.invoice_number)) = toUpper(trim(c.invoice_number))
  AND (
      (v.gst_or_tax_id IS NOT NULL AND trim(v.gst_or_tax_id) <> ''
       AND toUpper(trim(v2.gst_or_tax_id)) = toUpper(trim(v.gst_or_tax_id)))
      OR (v.name IS NOT NULL AND trim(v.name) <> ''
          AND toLower(trim(v2.name)) = toLower(trim(v.name)))
  )
RETURN 'vendor_invoice' AS entity_type,
       coalesce(v.gst_or_tax_id, v.name, v.vendor_key) + ':' + c.invoice_number AS identifier,
       collect(DISTINCT other.claim_id) AS related_claim_ids
"""

DETECT_REPEAT_ASSET_CLAIM_CYPHER = """
MATCH (c:Claim {claim_id: $claim_id})-[:FOR_ASSET]->(asset:Asset)
WHERE asset.asset_identifier IS NOT NULL AND trim(asset.asset_identifier) <> ''
MATCH (other:Claim)-[:FOR_ASSET]->(asset2:Asset)
WHERE other.claim_id <> $claim_id
  AND toUpper(trim(asset2.asset_identifier)) = toUpper(trim(asset.asset_identifier))
RETURN 'asset_identifier' AS entity_type,
       asset.asset_identifier AS identifier,
       collect(DISTINCT other.claim_id) AS related_claim_ids
"""


class CypherTransactionProtocol(Protocol):
    """Minimal protocol for an async Neo4j transaction."""

    async def run(
        self,
        query: str,
        parameters: Mapping[str, object] | None = None,
    ) -> object:
        """Execute a Cypher query inside the transaction."""
        ...


class CypherSessionProtocol(Protocol):
    """Minimal protocol for an async Neo4j session."""

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None: ...

    async def execute_write(
        self,
        transaction_function: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        """Execute an async write unit of work."""
        ...

    async def execute_read(
        self,
        transaction_function: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        """Execute an async read unit of work."""
        ...


class CypherDriverProtocol(Protocol):
    """Minimal protocol for an async Neo4j driver."""

    def session(self, **kwargs: object) -> CypherSessionProtocol:
        """Open a Neo4j async session."""
        ...

    async def close(self) -> None:
        """Close driver resources."""
        ...


def phash_hamming_distance(hash_a: str, hash_b: str) -> int:
    """Compute bitwise Hamming distance between two hexadecimal perceptual hashes."""
    clean_a = hash_a.strip().lower().removeprefix("0x")
    clean_b = hash_b.strip().lower().removeprefix("0x")
    if not clean_a or not clean_b:
        raise ValueError("Perceptual hashes must be non-empty hex strings.")
    int_a = int(clean_a, 16)
    int_b = int(clean_b, 16)
    return (int_a ^ int_b).bit_count()


def _normalize_part_name(part: str) -> str:
    """Normalize a damaged part name for consistent graph nodes."""
    return " ".join(part.strip().lower().split())


def _normalize_phone(phone: str | None) -> str | None:
    """Normalize a phone string while keeping country/digit structure."""
    if not phone:
        return None
    digits = "".join(ch for ch in phone if ch.isdigit())
    return digits if len(digits) >= 7 else phone.strip()


def _build_vendor_payload(facts: UnifiedClaimFacts) -> dict[str, str | None] | None:
    """Build normalized Vendor node payload from InvoiceExtraction."""
    inv = facts.invoice_extraction
    if inv is None:
        return None
    if not any([inv.vendor_name, inv.vendor_phone, inv.vendor_gst_or_tax_id]):
        return None

    norm_tax = inv.vendor_gst_or_tax_id.strip().upper() if inv.vendor_gst_or_tax_id else None
    norm_phone = _normalize_phone(inv.vendor_phone)
    norm_name = inv.vendor_name.strip() if inv.vendor_name else None
    vendor_key = norm_tax or norm_phone or (norm_name.lower() if norm_name else "unknown-vendor")
    return {
        "vendor_key": vendor_key,
        "name": norm_name,
        "phone": norm_phone,
        "gst_or_tax_id": norm_tax,
    }


def _build_graph_parameters(
    *,
    claim_id: str,
    domain: str,
    status: str,
    facts: UnifiedClaimFacts,
    claimant_id: str | None,
    image_artifacts: Sequence[tuple[str, str | None, str]],
    asset_identifier: str | None = None,
) -> tuple[dict[str, object], int, int]:
    """Build parameterized Neo4j ingestion payload plus node/relationship counts."""
    vendor_payload = _build_vendor_payload(facts)
    invoice_number = (
        facts.invoice_extraction.invoice_number.strip()
        if facts.invoice_extraction and facts.invoice_extraction.invoice_number
        else None
    )
    resolved_asset_id = (
        asset_identifier.strip()
        if asset_identifier and asset_identifier.strip()
        else (
            facts.asset_identifier.strip()
            if facts.asset_identifier and facts.asset_identifier.strip()
            else None
        )
    )

    image_hashes = [
        {
            "phash": phash.strip().lower(),
            "sha256": (sha256 or "").strip().lower(),
            "object_key": object_key,
        }
        for phash, sha256, object_key in image_artifacts
        if phash and phash.strip()
    ]

    visual_parts: list[str] = []
    if facts.damage_assessment is not None:
        visual_parts = list(
            dict.fromkeys(
                _normalize_part_name(part)
                for part in facts.damage_assessment.damaged_parts
                if part.strip()
            )
        )

    claimed_parts: list[str] = []
    if facts.voice_transcript is not None:
        claimed_parts = list(
            dict.fromkeys(
                _normalize_part_name(part)
                for part in facts.voice_transcript.claimed_damaged_parts
                if part.strip()
            )
        )

    invoice_items: list[dict[str, object]] = []
    if facts.invoice_extraction is not None:
        for idx, item in enumerate(facts.invoice_extraction.line_items):
            desc = item.description.strip()
            if not desc:
                continue
            invoice_items.append(
                {
                    "item_key": f"{claim_id}:item:{idx}:{desc.lower()}",
                    "description": desc,
                    "quantity": float(item.quantity),
                    "unit_price": float(item.unit_price),
                    "total": float(item.total),
                }
            )

    policy_clauses = [
        {
            "clause_id": hit.clause_id,
            "policy_id": hit.policy_id,
            "page_number": hit.page_number,
            "section_title": hit.section_title,
            "is_exclusion": bool(hit.is_exclusion),
        }
        for hit in facts.policy_hits
    ]

    distinct_parts = set(visual_parts) | set(claimed_parts)
    nodes_count = (
        1
        + (1 if claimant_id else 0)
        + (1 if resolved_asset_id else 0)
        + (1 if vendor_payload is not None else 0)
        + len(image_hashes)
        + len(distinct_parts)
        + len(invoice_items)
        + len(policy_clauses)
    )
    rels_count = (
        (1 if claimant_id else 0)
        + (1 if resolved_asset_id else 0)
        + (1 if vendor_payload is not None else 0)
        + len(image_hashes)
        + len(visual_parts)
        + len(claimed_parts)
        + len(invoice_items)
        + len(policy_clauses)
    )

    params: dict[str, object] = {
        "claim_id": claim_id,
        "domain": domain,
        "status": status,
        "created_at": datetime.now(UTC).isoformat(),
        "claimant_id": claimant_id.strip() if claimant_id else None,
        "invoice_number": invoice_number,
        "asset_identifier": resolved_asset_id,
        "vendor": vendor_payload,
        "image_hashes": image_hashes,
        "visual_parts": visual_parts,
        "claimed_parts": claimed_parts,
        "invoice_items": invoice_items,
        "policy_clauses": policy_clauses,
    }
    return params, nodes_count, rels_count


class EvidenceGraphService:
    """Async Neo4j Universal Evidence Graph ingestion and cross-claim fraud detector.

    Prefers ``NEO4J_URI`` when set (supports ``neo4j+s://`` for AuraDB),
    falling back to ``bolt://{NEO4J_HOST}:{NEO4J_BOLT_PORT}`` for local Docker.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        driver: CypherDriverProtocol | AsyncDriver | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._owns_driver = driver is None
        self._driver: CypherDriverProtocol | AsyncDriver = driver or AsyncGraphDatabase.driver(
            self._settings.neo4j_bolt_url,
            auth=(self._settings.neo4j_user, self._settings.neo4j_password),
        )

    async def close(self) -> None:
        """Close the managed Neo4j async driver if owned by this service."""
        if self._owns_driver:
            await self._driver.close()

    async def ingest_claim(
        self,
        *,
        claim_id: str,
        domain: str,
        status: str,
        facts: UnifiedClaimFacts,
        claimant_id: str | None = None,
        asset_identifier: str | None = None,
        image_artifacts: Sequence[tuple[str | None, str | None, str]] = (),
    ) -> tuple[int, int]:
        """Persist a claim and its connected entities/relationships into Neo4j."""
        normalized_images: list[tuple[str, str | None, str]] = [
            (phash, sha256, object_key)
            for phash, sha256, object_key in image_artifacts
            if phash is not None and phash.strip()
        ]
        params, nodes_count, rels_count = _build_graph_parameters(
            claim_id=claim_id,
            domain=domain,
            status=status,
            facts=facts,
            claimant_id=claimant_id,
            asset_identifier=asset_identifier,
            image_artifacts=normalized_images,
        )

        async def _write_tx(tx: CypherTransactionProtocol) -> None:
            result = await tx.run(INGEST_CLAIM_CYPHER, params)
            consume = getattr(result, "consume", None)
            if callable(consume):
                await consume()

        async with self._driver.session() as session:
            await session.execute_write(_write_tx)

        return nodes_count, rels_count

    async def detect_duplicate_damage_photos(
        self,
        *,
        claim_id: str,
        current_phashes: Sequence[str],
        max_hamming_distance: int = 5,
    ) -> list[DuplicatePhotoMatch]:
        """Run Cypher query to find prior claims with perceptual hash Hamming distance <= 5."""
        clean_phashes = [p.strip().lower() for p in current_phashes if p and p.strip()]
        if not clean_phashes:
            return []

        async def _read_tx(tx: CypherTransactionProtocol) -> list[dict[str, object]]:
            result = await tx.run(
                FIND_IMAGE_HASH_CANDIDATES_CYPHER,
                {"claim_id": claim_id},
            )
            data_fn = getattr(result, "data", None)
            if callable(data_fn):
                rows = await data_fn()
                return [dict(row) for row in rows]
            return []

        async with self._driver.session() as session:
            candidate_rows = await session.execute_read(_read_tx)

        matches: list[DuplicatePhotoMatch] = []
        seen_pairs: set[tuple[str, str, str]] = set()
        for current_phash in clean_phashes:
            for row in candidate_rows:
                matched_claim_id = str(row.get("matched_claim_id", "")).strip()
                matched_phash = str(row.get("matched_phash", "")).strip().lower()
                raw_sha = row.get("matched_sha256")
                matched_sha = str(raw_sha) if raw_sha else None
                if not matched_claim_id or not matched_phash:
                    continue
                try:
                    distance = phash_hamming_distance(current_phash, matched_phash)
                except ValueError:
                    continue
                if distance <= max_hamming_distance:
                    key = (matched_claim_id, current_phash, matched_phash)
                    if key not in seen_pairs:
                        seen_pairs.add(key)
                        matches.append(
                            DuplicatePhotoMatch(
                                matched_claim_id=matched_claim_id,
                                current_phash=current_phash,
                                matched_phash=matched_phash,
                                hamming_distance=distance,
                                matched_sha256=matched_sha,
                            )
                        )

        matches.sort(key=lambda item: (item.hamming_distance, item.matched_claim_id))
        return matches

    async def detect_collusion(self, *, claim_id: str) -> list[CollusionSignal]:
        """Run Cypher relationship queries for collusion, velocity, duplicate invoices, and repeat assets."""
        queries: tuple[
            tuple[
                Literal[
                    "vendor_phone",
                    "vendor_tax_id",
                    "vendor_name",
                    "claimant",
                    "vendor_invoice",
                    "asset_identifier",
                ],
                str,
            ],
            ...,
        ] = (
            ("vendor_phone", DETECT_VENDOR_PHONE_COLLUSION_CYPHER),
            ("vendor_tax_id", DETECT_VENDOR_TAX_COLLUSION_CYPHER),
            ("claimant", DETECT_CLAIMANT_COLLUSION_CYPHER),
            ("vendor_name", DETECT_VENDOR_VELOCITY_CYPHER),
            ("vendor_invoice", DETECT_DUPLICATE_VENDOR_INVOICE_CYPHER),
            ("asset_identifier", DETECT_REPEAT_ASSET_CLAIM_CYPHER),
        )

        async def _read_tx(tx: CypherTransactionProtocol) -> list[CollusionSignal]:
            signals: list[CollusionSignal] = []
            for entity_type, cypher_query in queries:
                try:
                    result = await tx.run(cypher_query, {"claim_id": claim_id})
                    data_fn = getattr(result, "data", None)
                    rows = await data_fn() if callable(data_fn) else []
                except Exception as exc:
                    if entity_type in {"vendor_name", "vendor_invoice", "asset_identifier"}:
                        logger.warning(
                            "Neo4j %s check failed for claim %s; skipping: %s",
                            entity_type,
                            claim_id,
                            exc,
                        )
                        continue
                    raise

                for row in rows:
                    identifier = str(row.get("identifier", "")).strip()
                    raw_related = row.get("related_claim_ids") or []
                    related_ids = sorted(
                        {
                            str(cid).strip()
                            for cid in raw_related  # type: ignore[union-attr]
                            if str(cid).strip() and str(cid).strip() != claim_id
                        }
                    )
                    raw_distinct = row.get("distinct_claimant_count")
                    distinct_claimants = (
                        int(raw_distinct) if isinstance(raw_distinct, (int, float)) else None
                    )
                    if entity_type == "vendor_name":
                        if identifier and (distinct_claimants or 0) >= 3:
                            signals.append(
                                CollusionSignal(
                                    entity_type=entity_type,
                                    identifier=identifier,
                                    related_claim_ids=related_ids,
                                    claim_count=len(related_ids) + 1,
                                    distinct_claimant_count=distinct_claimants,
                                )
                            )
                    elif identifier and related_ids:
                        signals.append(
                            CollusionSignal(
                                entity_type=entity_type,
                                identifier=identifier,
                                related_claim_ids=related_ids,
                                claim_count=len(related_ids) + 1,
                            )
                        )
            return signals

        try:
            async with self._driver.session() as session:
                result = await session.execute_read(_read_tx)
            return list(result)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Neo4j relationship risk query failed for claim %s; failing gracefully: %s",
                claim_id,
                exc,
            )
            return []

    async def ingest_and_analyze(
        self,
        *,
        claim_id: str,
        domain: str,
        status: str,
        facts: UnifiedClaimFacts,
        claimant_id: str | None = None,
        asset_identifier: str | None = None,
        image_artifacts: Sequence[tuple[str | None, str | None, str]] = (),
        max_hamming_distance: int = 5,
    ) -> GraphFraudReport:
        """Ingest claim graph into Neo4j and run cross-claim photo & collusion checks."""
        nodes_count, rels_count = await self.ingest_claim(
            claim_id=claim_id,
            domain=domain,
            status=status,
            facts=facts,
            claimant_id=claimant_id,
            asset_identifier=asset_identifier,
            image_artifacts=image_artifacts,
        )

        current_phashes = [
            phash for phash, _sha, _key in image_artifacts if phash is not None and phash.strip()
        ]
        duplicate_matches = await self.detect_duplicate_damage_photos(
            claim_id=claim_id,
            current_phashes=current_phashes,
            max_hamming_distance=max_hamming_distance,
        )
        collusion_signals = await self.detect_collusion(claim_id=claim_id)

        return GraphFraudReport(
            claim_id=claim_id,
            nodes_ingested=nodes_count,
            relationships_ingested=rels_count,
            duplicate_photo_matches=duplicate_matches,
            collusion_signals=collusion_signals,
        )
