export async function api<T>(path: string, method = 'GET', body?: unknown, csrf?: string): Promise<T> {
  const response = await fetch(path, {
    method,
    credentials: 'same-origin',
    headers: {
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
      ...(csrf ? { 'X-CSRF-Token': csrf } : {}),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!response.ok) {
    let detail = `Request failed (${response.status})`
    try {
      const data = await response.json() as { detail?: string; message?: string }
      detail = data.detail ?? data.message ?? detail
    } catch { /* A plain response still has a useful status. */ }
    throw new Error(detail)
  }
  return response.json() as Promise<T>
}

export function message(error: unknown) { return error instanceof Error ? error.message : 'Something went wrong.' }
