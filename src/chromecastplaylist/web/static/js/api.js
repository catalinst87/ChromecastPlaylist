// fetch wrapper for /api (api.md 3, 4): JSON bodies, the CSRF header on writes, 401 -> sign-in.
// The CSRF token lives in memory only (never localStorage); after a reload GET /api/session
// gives it again.

let csrf = null;
let onSignedOut = () => {};

export function setCsrf(token) {
  csrf = token;
}

/** handler(code) runs when a request (other than login) answers 401. */
export function onUnauthorized(handler) {
  onSignedOut = handler;
}

export class Unreachable extends Error {}

export const SESSION_TIMEOUT_MS = 5000;

/**
 * Send one request (`body`: a JSON value or a FormData). Resolves {status, data} for any HTTP answer (data: parsed JSON or null).
 * Rejects with Unreachable when no answer came (network down, server off, timeout, or aborted).
 */
export async function request(method, path, body, { timeoutMs, signal } = {}) {
  const headers = { Accept: "application/json" };
  const form = body instanceof FormData; // multipart (subtitle upload): the browser sets the type
  if (body !== undefined && !form) headers["Content-Type"] = "application/json";
  if (method !== "GET" && csrf) headers["X-CSRF-Token"] = csrf;
  const controller = timeoutMs > 0 || signal ? new AbortController() : null;
  const onAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", onAbort, { once: true });
  }
  const timer = timeoutMs > 0 ? setTimeout(onAbort, timeoutMs) : null;
  let response;
  let data = null;
  try {
    try {
      response = await fetch(path, {
        method,
        headers,
        body: body === undefined || form ? body : JSON.stringify(body),
        credentials: "same-origin",
        cache: "no-store",
        signal: controller?.signal,
      });
    } catch {
      throw new Unreachable("no answer");
    }
    try {
      data = await response.json();
    } catch {
      if (controller?.signal.aborted) throw new Unreachable("no answer");
      data = null;
    }
  } finally {
    if (timer !== null) clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", onAbort);
  }
  if (response.status === 401 && path !== "/api/login") {
    onSignedOut(data?.error?.code ?? "not_signed_in");
  }
  return { status: response.status, data };
}

/** Ask for the session's CSRF token: "ok", "signed-out" or throws Unreachable. */
export async function resumeSession(options) {
  let timeoutMs = SESSION_TIMEOUT_MS;
  let signal;
  if (typeof options === "number") timeoutMs = options;
  else if (typeof AbortSignal !== "undefined" && options instanceof AbortSignal) signal = options;
  else if (options && typeof options === "object") ({ timeoutMs = SESSION_TIMEOUT_MS, signal } = options);
  const { status, data } = await request("GET", "/api/session", undefined, { timeoutMs, signal });
  if (status === 200 && typeof data?.csrf_token === "string") {
    setCsrf(data.csrf_token);
    return "ok";
  }
  if (status === 401) return "signed-out";
  throw new Unreachable(`session check answered ${status}`);
}
