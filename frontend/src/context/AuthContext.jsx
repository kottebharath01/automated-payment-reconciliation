import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { fetchCurrentUser, loginRequest, logoutRequest } from "../api/auth";
import {
  clearAuthSession,
  getStoredToken,
  getStoredUser,
  persistAuthSession,
  registerUnauthorizedHandler,
} from "../api/client";

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [token, setToken] = useState(() => getStoredToken());
  const [user, setUser] = useState(() => getStoredUser());
  const [isInitializing, setIsInitializing] = useState(() => Boolean(getStoredToken()));

  const clearSessionState = useCallback(() => {
    clearAuthSession();
    setToken("");
    setUser(null);
  }, []);

  useEffect(() => {
    registerUnauthorizedHandler(() => {
      setToken("");
      setUser(null);
    });
    return () => registerUnauthorizedHandler(null);
  }, []);

  useEffect(() => {
    let active = true;

    async function validateExistingSession() {
      const existingToken = getStoredToken();
      if (!existingToken) {
        if (active) {
          setIsInitializing(false);
        }
        return;
      }

      try {
        const currentUser = await fetchCurrentUser();
        if (active) {
          persistAuthSession(existingToken, currentUser);
          setToken(existingToken);
          setUser(currentUser);
        }
      } catch {
        if (active) {
          clearSessionState();
        }
      } finally {
        if (active) {
          setIsInitializing(false);
        }
      }
    }

    validateExistingSession();
    return () => {
      active = false;
    };
  }, [clearSessionState]);

  const login = useCallback(async ({ username, password }) => {
    const payload = await loginRequest({ username, password });
    persistAuthSession(payload.token, payload.user);
    setToken(payload.token);
    setUser(payload.user);
    return payload;
  }, []);

  const logout = useCallback(async () => {
    try {
      if (getStoredToken()) {
        await logoutRequest();
      }
    } catch {
      // Clear local session even if backend token already expired or was revoked.
    } finally {
      clearSessionState();
    }
  }, [clearSessionState]);

  const value = useMemo(
    () => ({
      token,
      user,
      isAuthenticated: Boolean(token && user),
      isInitializing,
      login,
      logout,
    }),
    [token, user, isInitializing, login, logout],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error("useAuth must be used within an AuthProvider.");
  }
  return context;
}
