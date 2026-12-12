import type { ChunkOverview, Continuation, ReviewProjectCatalog, ReviewView, EditorialState } from '../app/types';

const API_BASE = '/api';

export async function requestJson<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: {
      Accept: 'application/json',
      ...(options?.headers || {}),
    },
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    const error = new Error(payload?.message || payload?.error || `Request failed (${response.status})`) as Error & { status: number };
    error.status = response.status;
    throw error;
  }
  return payload as T;
}

export interface ReviewSelection {
  projectId: string;
  book: number;
}

function selectionQuery(selection: ReviewSelection): string {
  return `?project=${encodeURIComponent(selection.projectId)}&book=${encodeURIComponent(String(selection.book))}`;
}

export async function getProjects(): Promise<ReviewProjectCatalog> {
  return requestJson<ReviewProjectCatalog>('/projects');
}

export async function getOverview(selection: ReviewSelection): Promise<ChunkOverview> {
  return requestJson<ChunkOverview>(`/chunks${selectionQuery(selection)}`);
}

export async function getContinuation(selection: ReviewSelection): Promise<Continuation> {
  return requestJson<Continuation>(`/continue${selectionQuery(selection)}`);
}

export async function getChunk(chunkId: string, selection: ReviewSelection): Promise<ReviewView> {
  return requestJson<ReviewView>(`/chunks/${encodeURIComponent(chunkId)}${selectionQuery(selection)}`);
}

export async function saveRevision(
  chunkId: string,
  payload: Record<string, unknown>,
  selection: ReviewSelection,
): Promise<{ saved: boolean; revision: Record<string, unknown>; editorial: EditorialState }> {
  return requestJson(`/chunks/${encodeURIComponent(chunkId)}/editorial/revisions${selectionQuery(selection)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function exportEditorial(selection: ReviewSelection): Promise<Record<string, unknown>> {
  return requestJson<Record<string, unknown>>(`/editorial/export${selectionQuery(selection)}`);
}

export async function importEditorial(
  selection: ReviewSelection,
  packageBody: Record<string, unknown>,
): Promise<{ imported: number; skipped: number; errors: Record<string, unknown>[] }> {
  return requestJson(`/editorial/import${selectionQuery(selection)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(packageBody),
  });
}

export async function checkHealth(): Promise<{ status: string; mode: string; book: string }> {
  return requestJson<{ status: string; mode: string; book: string }>('/health');
}
