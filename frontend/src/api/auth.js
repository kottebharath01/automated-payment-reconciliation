import { apiClient } from "./client";

export async function loginRequest({ username, password }) {
  const response = await apiClient.post("/api/auth/login/", {
    username,
    password,
  });
  return response.data;
}

export async function logoutRequest() {
  const response = await apiClient.post("/api/auth/logout/", {});
  return response.data;
}

export async function fetchCurrentUser() {
  const response = await apiClient.get("/api/auth/me/");
  return response.data;
}
