import type {
  AuthTokenResponse,
  AuthUser,
  LoginCredentials,
  RegisterPayload,
} from "@/types/auth";
import type {
  AdjusterDecisionRequest,
  AuditVerificationResult,
  ClaimStatusResponse,
  EvidenceInvestigationReport,
  ReviewQueueResponse,
} from "@/types/claims";

const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

export const ACCESS_TOKEN_STORAGE_KEY = "vericlaim_access_token";
export const AUTH_USER_STORAGE_KEY = "vericlaim_auth_user";

export const RATE_LIMIT_MESSAGE =
  "Rate limit reached — please wait a moment before submitting another claim.";

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

let unauthorizedHandler: (() => void) | null = null;

export function registerUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export function getStoredAccessToken(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage.getItem(ACCESS_TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

async function parseErrorDetail(resp: Response): Promise<string> {
  const raw = await resp.text();
  if (!raw) return `HTTP ${resp.status}`;
  try {
    const parsed = JSON.parse(raw) as { detail?: unknown; message?: unknown };
    if (typeof parsed.detail === "string" && parsed.detail.trim()) {
      return parsed.detail;
    }
    if (Array.isArray(parsed.detail) && parsed.detail.length > 0) {
      const first = parsed.detail[0] as { msg?: unknown };
      if (typeof first?.msg === "string") return first.msg;
    }
    if (typeof parsed.message === "string" && parsed.message.trim()) {
      return parsed.message;
    }
  } catch {
    // Use raw text if response is not JSON
  }
  return raw;
}

async function handleJsonResponse<T>(
  resp: Response,
  options?: { notifyOnUnauthorized?: boolean },
): Promise<T> {
  if (!resp.ok) {
    if (resp.status === 401 && options?.notifyOnUnauthorized !== false) {
      unauthorizedHandler?.();
    }
    if (resp.status === 429) {
      throw new ApiError(429, RATE_LIMIT_MESSAGE);
    }
    const detail = await parseErrorDetail(resp);
    throw new ApiError(resp.status, detail);
  }
  return (await resp.json()) as T;
}

function buildAuthHeaders(
  tokenOverride?: string | null,
  extraHeaders?: HeadersInit,
): Headers {
  const headers = new Headers(extraHeaders);
  const token = tokenOverride ?? getStoredAccessToken();
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  return headers;
}

export async function checkApiHealth(): Promise<boolean> {
  try {
    const resp = await fetch(`${API_BASE_URL}/health`, { cache: "no-store" });
    return resp.ok;
  } catch {
    return false;
  }
}

export async function loginUser(
  credentials: LoginCredentials,
): Promise<AuthTokenResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(credentials),
  });
  return handleJsonResponse<AuthTokenResponse>(resp, {
    notifyOnUnauthorized: false,
  });
}

export async function registerUser(
  payload: RegisterPayload,
): Promise<AuthTokenResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/auth/register`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return handleJsonResponse<AuthTokenResponse>(resp, {
    notifyOnUnauthorized: false,
  });
}

export async function fetchCurrentUser(
  tokenOverride?: string | null,
): Promise<AuthUser> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/auth/me`, {
    cache: "no-store",
    headers: buildAuthHeaders(tokenOverride),
  });
  return handleJsonResponse<AuthUser>(resp);
}

export async function submitClaim(
  formData: FormData,
  idempotencyKey?: string,
): Promise<ClaimStatusResponse> {
  const idemKey =
    idempotencyKey ??
    (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(36).slice(2)}`);

  const headers = buildAuthHeaders(undefined, {
    "Idempotency-Key": idemKey,
  });

  const resp = await fetch(`${API_BASE_URL}/api/v1/claims`, {
    method: "POST",
    headers,
    body: formData,
  });
  return handleJsonResponse<ClaimStatusResponse>(resp);
}

export async function uploadSupplementalEvidence(
  claimId: string,
  formData: FormData,
): Promise<ClaimStatusResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/${claimId}/evidence`, {
    method: "POST",
    headers: buildAuthHeaders(),
    body: formData,
  });
  return handleJsonResponse<ClaimStatusResponse>(resp);
}

export async function getClaimStatus(
  claimId: string,
): Promise<ClaimStatusResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/${claimId}`, {
    cache: "no-store",
    headers: buildAuthHeaders(),
  });
  return handleJsonResponse<ClaimStatusResponse>(resp);
}

export async function getReviewQueue(): Promise<ReviewQueueResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/review-queue`, {
    cache: "no-store",
    headers: buildAuthHeaders(),
  });
  return handleJsonResponse<ReviewQueueResponse>(resp);
}

export async function getAllClaims(): Promise<ReviewQueueResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims`, {
    cache: "no-store",
    headers: buildAuthHeaders(),
  });
  return handleJsonResponse<ReviewQueueResponse>(resp);
}

export async function submitAdjusterReview(
  claimId: string,
  payload: AdjusterDecisionRequest,
): Promise<EvidenceInvestigationReport> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/${claimId}/review`, {
    method: "POST",
    headers: buildAuthHeaders(undefined, {
      "Content-Type": "application/json",
    }),
    body: JSON.stringify(payload),
  });
  return handleJsonResponse<EvidenceInvestigationReport>(resp);
}

export async function verifyClaimAudit(
  claimId: string,
): Promise<AuditVerificationResult> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/${claimId}/verify-audit`, {
    cache: "no-store",
    headers: buildAuthHeaders(),
  });
  return handleJsonResponse<AuditVerificationResult>(resp);
}

export async function downloadClaimAuditPacket(claimId: string): Promise<void> {
  const resp = await fetch(`${API_BASE_URL}/api/v1/claims/${claimId}/audit-packet`, {
    cache: "no-store",
    headers: buildAuthHeaders(),
  });
  if (!resp.ok) {
    if (resp.status === 401) {
      unauthorizedHandler?.();
    }
    const detail = await parseErrorDetail(resp);
    throw new ApiError(resp.status, detail);
  }

  const blob = await resp.blob();
  const disposition = resp.headers.get("content-disposition") ?? "";
  const match = /filename="?([^"]+)"?/i.exec(disposition);
  const filename = match?.[1] ?? `vericlaim-audit-${claimId.slice(0, 8)}.pdf`;

  const objectUrl = window.URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = objectUrl;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(objectUrl);
}
