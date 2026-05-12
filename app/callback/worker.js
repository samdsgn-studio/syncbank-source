const STATE_PREFIX = "bbcb1.";
const FALLBACK_RETURN_URL = "http://localhost:3030/oauth/bank/callback";

function decodeStatePayload(rawState) {
  const value = String(rawState || "").trim();
  if (!value.startsWith(STATE_PREFIX)) return null;
  const encoded = value.slice(STATE_PREFIX.length);
  if (!encoded) return null;

  const pad = "=".repeat((4 - (encoded.length % 4 || 4)) % 4);
  const normalized = (encoded + pad).replace(/-/g, "+").replace(/_/g, "/");
  try {
    const json = atob(normalized);
    return JSON.parse(json);
  } catch {
    return null;
  }
}

function isAllowedReturnUrl(rawUrl) {
  try {
    const url = new URL(String(rawUrl || "").trim());
    if (!(url.protocol === "http:" || url.protocol === "https:")) return false;
    const host = url.hostname.toLowerCase();
    if (host !== "localhost" && host !== "127.0.0.1") return false;
    return url.pathname.startsWith("/oauth/bank/callback");
  } catch {
    return false;
  }
}

function textResponse(status, message) {
  return new Response(String(message || ""), {
    status,
    headers: { "content-type": "text/plain; charset=UTF-8" },
  });
}

export default {
  async fetch(request, env) {
    const reqUrl = new URL(request.url);
    if (reqUrl.pathname !== "/callback") {
      return new Response("Not found", { status: 404 });
    }

    const code = reqUrl.searchParams.get("code");
    const state = reqUrl.searchParams.get("state");
    const error = reqUrl.searchParams.get("error");

    if (!code && !error) {
      return textResponse(400, "Missing code/state");
    }

    const payload = decodeStatePayload(state);
    const envDefault = String(env.DEFAULT_RETURN_URL || "").trim();
    let returnUrl = payload?.return_url || envDefault || FALLBACK_RETURN_URL;
    if (!isAllowedReturnUrl(returnUrl)) {
      returnUrl = envDefault || FALLBACK_RETURN_URL;
    }

    if (!isAllowedReturnUrl(returnUrl)) {
      return textResponse(400, "Missing customer URL in state");
    }

    const target = new URL(returnUrl);
    if (code) target.searchParams.set("code", code);
    if (state) target.searchParams.set("state", state);
    if (error) target.searchParams.set("error", error);

    // Browser-to-browser redirect back to the user's local wizard.
    return Response.redirect(target.toString(), 302);
  },
};
