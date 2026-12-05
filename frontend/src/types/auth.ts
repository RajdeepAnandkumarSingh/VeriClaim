export type UserRole = "CLAIMANT" | "ADJUSTER";

export interface AuthUser {
  id: string;
  email: string;
  full_name: string;
  role: UserRole;
  claimant_id: string | null;
  created_at?: string | null;
}

export interface AuthTokenResponse {
  access_token: string;
  token_type: "bearer";
  user: AuthUser;
}

export interface LoginCredentials {
  email: string;
  password: string;
}

export interface RegisterPayload {
  full_name: string;
  email: string;
  password: string;
}
