import { apiClient } from "./client";

export async function fetchServiceHealth() {
  const response = await apiClient.get("/api/health/");
  return response.data;
}

export async function fetchDatabaseReadiness() {
  const response = await apiClient.get("/api/health/ready/");
  return response.data;
}

export async function fetchReconciliationSummary() {
  const response = await apiClient.get("/api/reports/reconciliation-summary/");
  return response.data;
}

export async function fetchFinancialSummary(currency = "") {
  const params = currency ? { currency } : undefined;
  const response = await apiClient.get("/api/reports/financial-summary/", { params });
  return response.data;
}

export async function fetchExceptionSummary() {
  const response = await apiClient.get("/api/reports/exception-summary/");
  return response.data;
}

export async function fetchImportSummary() {
  const response = await apiClient.get("/api/reports/import-summary/");
  return response.data;
}

export async function fetchWorkerHealth() {
  const response = await apiClient.get("/api/imports/worker-health/");
  return response.data;
}

export async function fetchReconciliationRuns(page = 1) {
  const response = await apiClient.get("/api/reconciliation/runs/", {
    params: { page },
  });
  return response.data;
}
