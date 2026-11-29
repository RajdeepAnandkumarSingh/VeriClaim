import type {
  AdjusterDecisionRequest,
  ClaimStatusResponse,
  EvidenceInvestigationReport,
  ReviewQueueResponse,
} from "@/types/claims";

const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

async function handleJsonResponse<T>(resp: Response): Promise<T> {
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(detail || `HTTP ${resp.status}`);
  }
  return (await resp.json()) as T;
}

export async function checkApiHealth(): Promise<boolean> {
  try {
    const resp = await fetch(`${API_BASE_URL}/health`, { cache: "no-store" });
    return resp.ok;
  } catch {
    return false;
  }
}

export async function submitClaim(formData: FormData): Promise<ClaimStatusResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims`, {
    method: "POST",
    body: formData,
  });
  return handleJsonResponse<ClaimStatusResponse>(resp);
}

export async function getClaimStatus(claimId: string): Promise<ClaimStatusResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/${claimId}`, {
    cache: "no-store",
  });
  return handleJsonResponse<ClaimStatusResponse>(resp);
}

export async function getReviewQueue(): Promise<ReviewQueueResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/review-queue`, {
    cache: "no-store",
  });
  return handleJsonResponse<ReviewQueueResponse>(resp);
}

export async function getAllClaims(): Promise<ReviewQueueResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims`, {
    cache: "no-store",
  });
  return handleJsonResponse<ReviewQueueResponse>(resp);
}

export async function submitAdjusterReview(
  claimId: string,
  payload: AdjusterDecisionRequest,
): Promise<EvidenceInvestigationReport> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/${claimId}/review`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return handleJsonResponse<EvidenceInvestigationReport>(resp);
}
