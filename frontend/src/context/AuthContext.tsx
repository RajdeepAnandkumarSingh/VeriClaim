"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

import {
  ACCESS_TOKEN_STORAGE_KEY,
  AUTH_USER_STORAGE_KEY,
  ApiError,
  fetchCurrentUser,
  loginUser,
  registerUnauthorizedHandler,
  registerUser,
} from "@/lib/api";
import type {
  AuthTokenResponse,
  AuthUser,
  LoginCredentials,
  RegisterPayload,
} from "@/types/auth";

interface AuthContextValue {
  user: AuthUser | null;
  token: string | null;
  initializing: boolean;
  login: (credentials: LoginCredentials) => Promise<AuthUser>;
  register: (payload: RegisterPayload) => Promise<AuthUser>;
  logout: () => void;
}

const AuthContext = createContext<AuthContextValue | undefined>(undefined);

function persistAuthSession(token: string, user: AuthUser): void {
  try {
    window.localStorage.setItem(ACCESS_TOKEN_STORAGE_KEY, token);
    window.localStorage.setItem(AUTH_USER_STORAGE_KEY, JSON.stringify(user));
  } catch {
    // Ignore storage quota / private mode failures
  }
}

function clearAuthSession(): void {
  try {
    window.localStorage.removeItem(ACCESS_TOKEN_STORAGE_KEY);
    window.localStorage.removeItem(AUTH_USER_STORAGE_KEY);
  } catch {
    // Ignore storage access errors
  }
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [token, setToken] = useState<string | null>(null);
  const [initializing, setInitializing] = useState(true);

  const logout = useCallback(() => {
    clearAuthSession();
    setToken(null);
    setUser(null);
  }, []);

  const applySession = useCallback((authResp: AuthTokenResponse): AuthUser => {
    persistAuthSession(authResp.access_token, authResp.user);
    setToken(authResp.access_token);
    setUser(authResp.user);
    return authResp.user;
  }, []);

  useEffect(() => {
    registerUnauthorizedHandler(logout);
    return () => {
      registerUnauthorizedHandler(null);
    };
  }, [logout]);

  useEffect(() => {
    let active = true;

    async function validateStoredSession() {
      let storedToken: string | null = null;
      let storedUser: AuthUser | null = null;

      try {
        storedToken = window.localStorage.getItem(ACCESS_TOKEN_STORAGE_KEY);
        const rawUser = window.localStorage.getItem(AUTH_USER_STORAGE_KEY);
        if (rawUser) {
          storedUser = JSON.parse(rawUser) as AuthUser;
        }
      } catch {
        storedToken = null;
        storedUser = null;
      }

      if (!storedToken) {
        if (active) setInitializing(false);
        return;
      }

      if (active) {
        setToken(storedToken);
        if (storedUser) setUser(storedUser);
      }

      try {
        const verifiedUser = await fetchCurrentUser(storedToken);
        if (!active) return;
        persistAuthSession(storedToken, verifiedUser);
        setUser(verifiedUser);
      } catch (err) {
        if (!active) return;
        if (err instanceof ApiError && err.status === 401) {
          clearAuthSession();
          setToken(null);
          setUser(null);
        } else if (!storedUser) {
          clearAuthSession();
          setToken(null);
          setUser(null);
        }
      } finally {
        if (active) setInitializing(false);
      }
    }

    void validateStoredSession();
    return () => {
      active = false;
    };
  }, []);

  const login = useCallback(
    async (credentials: LoginCredentials): Promise<AuthUser> => {
      const resp = await loginUser(credentials);
      return applySession(resp);
    },
    [applySession],
  );

  const register = useCallback(
    async (payload: RegisterPayload): Promise<AuthUser> => {
      const resp = await registerUser(payload);
      return applySession(resp);
    },
    [applySession],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      user,
      token,
      initializing,
      login,
      register,
      logout,
    }),
    [user, token, initializing, login, register, logout],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used within an AuthProvider.");
  }
  return ctx;
}
