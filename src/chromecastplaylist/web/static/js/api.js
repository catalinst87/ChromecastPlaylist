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

/**
 * Send one request (`body`: a JSON value or a FormData). Resolves {status, data} for any HTTP answer (data: parsed JSON or null).
 * Rejects with Unreachable when no answer came (network down, server off).
 */
export async function request(method, path, body) {
  const headers = { Accept: "application/json" };
  const form = body instanceof FormData; // multipart (subtitle upload): the browser sets the type
  if (body !== undefined && !form) headers["Content-Type"] = "application/json";
  if (method !== "GET" && csrf) headers["X-CSRF-Token"] = csrf;
  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: body === undefined || form ? body : JSON.stringify(body),
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new Unreachable("no answer");
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (response.status === 401 && path !== "/api/login") {
    onSignedOut(data?.error?.code ?? "not_signed_in");
  }
  return { status: response.status, data };
}

/** Ask for the session's CSRF token: "ok", "signed-out" or throws Unreachable. */
export async function resumeSession() {
  const { status, data } = await request("GET", "/api/session");
  if (status === 200 && typeof data?.csrf_token === "string") {
    setCsrf(data.csrf_token);
    return "ok";
  }
  if (status === 401) return "signed-out";
  throw new Unreachable(`session check answered ${status}`);
}
