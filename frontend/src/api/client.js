import axios from "axios";

const TOKEN_STORAGE_KEY = "prs_auth_token";
const USER_STORAGE_KEY = "prs_auth_user";

/**
 * Normalize VITE_API_BASE_URL cleanly so request paths starting with `/api/...`
 * work whether the env variable specifies an origin (`http://127.0.0.1:8000`),
 * a `/api`-suffixed URL (`http://127.0.0.1:8000/api`), or Vite's `/api` proxy.
 */
export function resolveApiBaseUrl(rawValue = import.meta.env.VITE_API_BASE_URL) {
  const trimmed = (rawValue || "").trim().replace(/\/+$/, "");
  if (!trimmed || trimmed === "/api") {
    return "";
  }
  if (trimmed.endsWith("/api")) {
    return trimmed.slice(0, -4);
  }
  return trimmed;
}

export function getConfiguredApiBaseDisplay() {
  const raw = (import.meta.env.VITE_API_BASE_URL || "").trim();
  if (raw) {
    return raw;
  }
  return import.meta.env.DEV ? "/api (Vite dev proxy)" : "/api (same-origin)";
}

export function getStoredToken() {
  try {
    return window.localStorage.getItem(TOKEN_STORAGE_KEY) || "";
  } catch {
    return "";
  }
}

export function getStoredUser() {
  try {
    const raw = window.localStorage.getItem(USER_STORAGE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

export function persistAuthSession(token, user) {
  try {
    if (token) {
      window.localStorage.setItem(TOKEN_STORAGE_KEY, token);
    }
    if (user) {
      window.localStorage.setItem(USER_STORAGE_KEY, JSON.stringify(user));
    }
  } catch {
    // Ignore storage failures in restricted browser contexts.
  }
}

export function clearAuthSession() {
  try {
    window.localStorage.removeItem(TOKEN_STORAGE_KEY);
    window.localStorage.removeItem(USER_STORAGE_KEY);
  } catch {
    // Ignore storage cleanup failures.
  }
}

let unauthorizedHandler = null;

export function registerUnauthorizedHandler(handler) {
  unauthorizedHandler = handler;
}

export const apiClient = axios.create({
  baseURL: resolveApiBaseUrl(),
  timeout: 15000,
  headers: {
    Accept: "application/json",
    "Content-Type": "application/json",
  },
});

apiClient.interceptors.request.use((config) => {
  const token = getStoredToken();
  if (token) {
    config.headers = config.headers || {};
    config.headers.Authorization = `Token ${token}`;
  }
  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  (error) => {
    const status = error?.response?.status;
    const requestUrl = error?.config?.url || "";
    const isLoginRequest = requestUrl.includes("/api/auth/login/");

    if (status === 401 && !isLoginRequest) {
      clearAuthSession();
      if (typeof unauthorizedHandler === "function") {
        unauthorizedHandler();
      }
    }
    return Promise.reject(error);
  },
);

export function extractApiErrorMessage(error, fallback = "Unable to complete the request.") {
  const data = error?.response?.data;
  if (typeof data === "string" && data.trim()) {
    return data.trim();
  }
  if (data && typeof data === "object") {
    if (typeof data.detail === "string" && data.detail.trim()) {
      return data.detail.trim();
    }
    if (Array.isArray(data.non_field_errors) && data.non_field_errors.length > 0) {
      return String(data.non_field_errors[0]);
    }
    for (const value of Object.values(data)) {
      if (Array.isArray(value) && value.length > 0) {
        return String(value[0]);
      }
      if (typeof value === "string" && value.trim()) {
        return value.trim();
      }
    }
  }
  if (error?.message) {
    return error.message;
  }
  return fallback;
}
