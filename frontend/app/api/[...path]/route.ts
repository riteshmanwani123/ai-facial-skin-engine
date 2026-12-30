import http from "node:http";
import https from "node:https";
import { NextRequest, NextResponse } from "next/server";

// =============================================================================
// Clarity API gateway — a thin, honest reverse proxy from this site (/api/*) to the FastAPI backend.
//
// The backend (FastAPI + PostgreSQL) is the ONLY source of truth: accounts, sessions, scans, cases, appointments.
// This file never invents data. Earlier versions answered from in-memory copies whenever the backend was slow, which
// made two different "truths" (one per serverless instance) and caused the intermittent errors in live demos.
//
// What it does instead:
//   * wakes a sleeping backend (free hosts spin down) by polling /health before the real request, within a time budget;
//   * retries ONLY when that is safe: reads (GET/HEAD) any time, writes only when the request provably never reached
//     the app (connection refused, or an error page from the host's edge) — so nothing is ever done twice;
//   * answers with clean JSON errors (never HTML/plain text, which breaks `response.json()` in Safari) and tells the
//     browser whether retrying is safe (`x-clarity-retry`);
//   * forwards cookies/headers untouched, so the backend's own signed session is what the browser holds.
// =============================================================================

export const runtime = "nodejs";
export const dynamic = "force-dynamic";
export const maxDuration = 60; // seconds — a 5-angle scan can take ~40 s on a small backend

// The backend runs on Railway. CLARITY_API_BASE overrides it (local development, CI); a setting still pointing at the retired
// Render service is ignored.
const RAILWAY_BACKEND = "https://ai-facial-skin-engine-production.up.railway.app";
const configured = process.env.CLARITY_API_BASE;
const API_BASE = (configured && !configured.includes("ai-facial-skin-engine.onrender.com") ? configured : RAILWAY_BACKEND)
  .replace(/\/+$/, "");
const TOTAL_BUDGET_MS = 57_000;      // stay under maxDuration so we can still answer cleanly
const WAKE_BUDGET_MS = 30_000;       // how long we are willing to wait for a sleeping backend before the real call
const WARM_FOR_MS = 45_000;          // after a healthy answer, skip the wake check for this long
const EDGE_STATUSES = new Set([429, 502, 503, 504]);
const CONNECT_ERRORS = new Set(["ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "ETIMEDOUT", "EHOSTUNREACH", "ENETUNREACH", "UND_ERR_CONNECT_TIMEOUT"]);
const HOP_BY_HOP = new Set(["host", "connection", "keep-alive", "transfer-encoding", "te", "upgrade", "proxy-authorization",
  "proxy-authenticate", "content-length", "content-encoding", "accept-encoding", "x-forwarded-host", "x-forwarded-proto",
  "x-forwarded-port", "x-forwarded-for", "x-real-ip", "x-vercel-id", "x-vercel-forwarded-for", "x-vercel-ip-city",
  "x-vercel-ip-country", "x-vercel-ip-country-region", "x-vercel-ip-latitude", "x-vercel-ip-longitude",
  "x-vercel-ip-timezone", "x-vercel-deployment-url", "x-vercel-proxied-for", "x-vercel-sc-headers", "x-vercel-sc-host",
  "forwarded", "via"]);

let lastHealthyAt = 0; // per warm serverless instance; only an optimisation, never a source of truth

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function problem(status: number, detail: string, code: string, retry: "safe" | "unsafe", extra: Record<string, unknown> = {}) {
  return NextResponse.json({ detail, code, ...extra }, {
    status,
    headers: { "cache-control": "no-store", "x-clarity-retry": retry, "retry-after": "5" },
  });
}

/**
 * One HTTP request to the backend over a FRESH connection (no keep-alive pool).
 * Node's fetch re-uses pooled sockets; when the backend or its proxy has already closed an idle one, a POST dies with "other
 * side closed" and cannot be retried safely — which is exactly the intermittent 504 a patient saw mid-flow. A new connection per
 * call costs a TLS handshake (~100-300 ms) and removes that failure mode entirely: any error now means this request really failed.
 */
function timedFetch(url: string, init: { method?: string; headers?: Headers; body?: ArrayBuffer }, ms: number): Promise<Response> {
  const u = new URL(url);
  const lib = u.protocol === "https:" ? https : http;
  return new Promise<Response>((resolve, reject) => {
    const headers: Record<string, string> = {};
    init.headers?.forEach((v, k) => { headers[k] = v; });
    const body = init.body ? Buffer.from(init.body) : undefined;
    if (body) headers["content-length"] = String(body.length);
    headers["connection"] = "close";
    const req = lib.request({
      protocol: u.protocol, hostname: u.hostname, port: u.port || undefined, path: u.pathname + u.search,
      method: init.method || "GET", headers, agent: false,
    }, (res) => {
      const chunks: Buffer[] = [];
      res.on("data", (c: Buffer) => chunks.push(c));
      res.on("error", reject);
      res.on("aborted", () => reject(Object.assign(new Error("response aborted"), { code: "ECONNRESET" })));
      res.on("end", () => {
        const h = new Headers();
        for (let i = 0; i + 1 < res.rawHeaders.length; i += 2) h.append(res.rawHeaders[i], res.rawHeaders[i + 1]); // keeps every Set-Cookie
        const status = res.statusCode || 502;
        const noBody = status === 204 || status === 304 || (init.method || "GET") === "HEAD";
        resolve(new Response(noBody ? null : Buffer.concat(chunks), { status, statusText: res.statusMessage, headers: h }));
      });
    });
    req.setTimeout(Math.max(1_000, ms), () => req.destroy(Object.assign(new Error("backend did not answer in time"), { code: "BACKEND_TIMEOUT" })));
    req.on("error", reject);
    if (body) req.write(body);
    req.end();
  });
}

function errorCode(e: unknown): string {
  const err = e as { cause?: { code?: string }; code?: string; name?: string };
  return err?.cause?.code || err?.code || err?.name || "UNKNOWN";
}

// An error page produced by the host's edge/router (service down, deploy in progress) rather than by our application, so the
// request never reached the app. Railway marks its own pages with x-railway-fallback; Render marks the application's
// responses with x-render-origin-server. On any other host nothing is assumed, so a write is never repeated by guesswork.
function isEdgeError(resp: Response): boolean {
  if (!EDGE_STATUSES.has(resp.status)) return false;
  if (API_BASE.includes(".onrender.com")) return !resp.headers.get("x-render-origin-server");
  return !!resp.headers.get("x-railway-fallback");
}

/** Polls the backend's /health until it reports healthy (or the budget runs out). */
async function wakeBackend(until: number): Promise<{ ok: boolean; health: Record<string, unknown> | null; waitedMs: number }> {
  const t0 = Date.now();
  if (t0 - lastHealthyAt < WARM_FOR_MS) return { ok: true, health: null, waitedMs: 0 };
  let delay = 1_200;
  let health: Record<string, unknown> | null = null;
  while (Date.now() < until) {
    try {
      const r = await timedFetch(`${API_BASE}/health`, { headers: new Headers({ accept: "application/json" }) }, Math.min(12_000, until - Date.now()));
      if (r.ok && !isEdgeError(r)) {
        health = (await r.json().catch(() => null)) as Record<string, unknown> | null;
        if (health && health.status === "healthy") {
          lastHealthyAt = Date.now();
          return { ok: true, health, waitedMs: Date.now() - t0 };
        }
      }
    } catch {
      /* still asleep or restarting — keep polling */
    }
    await sleep(delay);
    delay = Math.min(Math.round(delay * 1.6), 5_000);
  }
  return { ok: false, health, waitedMs: Date.now() - t0 };
}

function forwardHeaders(req: NextRequest): Headers {
  const h = new Headers();
  req.headers.forEach((value, key) => {
    if (!HOP_BY_HOP.has(key.toLowerCase())) h.set(key, value);
  });
  h.set("accept-encoding", "identity"); // we hand the body on as-is; no compression to undo
  return h;
}

function toClientResponse(resp: Response, body: ArrayBuffer, ms: number): NextResponse {
  const headers = new Headers();
  resp.headers.forEach((value, key) => {
    const k = key.toLowerCase();
    if (!HOP_BY_HOP.has(k) && k !== "set-cookie") headers.set(key, value);
  });
  const cookies = (resp.headers as unknown as { getSetCookie?: () => string[] }).getSetCookie?.() ?? [];
  for (const c of cookies) headers.append("set-cookie", c);
  if (!headers.has("cache-control")) headers.set("cache-control", "no-store");
  headers.set("x-clarity-upstream-ms", String(ms));
  const noBody = resp.status === 204 || resp.status === 304;
  return new NextResponse(noBody ? null : body, { status: resp.status, statusText: resp.statusText, headers });
}

async function health(): Promise<NextResponse> {
  const t0 = Date.now();
  const w = await wakeBackend(t0 + 20_000);
  const gateway = {
    commit: (process.env.VERCEL_GIT_COMMIT_SHA || "").slice(0, 12) || null,
    region: process.env.VERCEL_REGION || null,
    backend: API_BASE.replace(/^https?:\/\//, ""),
  };
  let backend = w.health;
  if (w.ok && !backend) {
    try {
      const r = await timedFetch(`${API_BASE}/health`, { headers: new Headers({ accept: "application/json" }) }, 8_000);
      backend = (await r.json().catch(() => null)) as Record<string, unknown> | null;
    } catch { /* reported below */ }
  }
  const healthy = !!backend && backend.status === "healthy";
  const body = {
    status: healthy ? "healthy" : "degraded",
    database: backend?.database ?? "unknown",
    engine: backend?.engine ?? "unknown",
    model_version: backend?.model_version ?? null,
    backend,
    gateway,
    checked_in_ms: Date.now() - t0,
    timestamp: new Date().toISOString(),
  };
  return NextResponse.json(body, { status: healthy ? 200 : 503, headers: { "cache-control": "no-store" } });
}

async function proxy(req: NextRequest, segments: string[]): Promise<NextResponse> {
  const started = Date.now();
  const deadline = started + TOTAL_BUDGET_MS;
  const method = req.method.toUpperCase();

  if (segments.some((s) => s === ".." || s === "." || s.includes("\\") || s === "")) {
    return problem(400, "Bad request path.", "bad_path", "unsafe");
  }
  if (method === "GET" && segments.length === 1 && segments[0] === "health") return health();

  const url = `${API_BASE}/api/${segments.map(encodeURIComponent).join("/")}${req.nextUrl.search}`;
  const idempotent = method === "GET" || method === "HEAD";
  const body = idempotent ? undefined : await req.arrayBuffer();
  const headers = forwardHeaders(req);

  const wake = await wakeBackend(Math.min(deadline - 5_000, started + WAKE_BUDGET_MS));
  if (!wake.ok) {
    return problem(503, "The clinic server is starting up. This can take up to a minute the first time — please wait a moment.",
      "backend_waking", "safe", { waited_ms: wake.waitedMs });
  }

  // Any failed attempt sends us back to waiting for the backend to be healthy (it may have gone to sleep or restarted
  // since the last request) before the next try. `lastFailure` decides which message the patient finally sees.
  let lastFailure: "waking" | "busy" = "busy";
  for (let attempt = 0; attempt < 5; attempt++) {
    const remaining = deadline - Date.now();
    if (remaining < 2_500) break;
    let resp: Response;
    try {
      resp = await timedFetch(url, { method, headers, body }, remaining);
    } catch (e) {
      const code = errorCode(e);
      console.error(`[gateway] ${method} /api/${segments.join("/")} -> backend error ${code}: ${(e as Error)?.message}`);   // visible in Vercel logs
      if (idempotent || CONNECT_ERRORS.has(code)) {   // a read, or the request never left: nothing was done, so retrying is safe
        lastHealthyAt = 0;
        const again = await wakeBackend(Math.min(deadline - 2_500, Date.now() + WAKE_BUDGET_MS));
        if (!again.ok) { lastFailure = "waking"; break; }
        continue;
      }
      // A write that may or may not have been applied. Never repeat it blindly: tell the browser to check, not retry.
      return problem(504, "The clinic server took too long to answer. Please check your page and try again.", "backend_timeout", "unsafe");
    }
    if (isEdgeError(resp)) {                           // the host's router answered, not our app: the request was not processed
      lastHealthyAt = 0;
      await resp.arrayBuffer().catch(() => null);
      const again = await wakeBackend(Math.min(deadline - 2_500, Date.now() + WAKE_BUDGET_MS));
      if (!again.ok) { lastFailure = "waking"; break; }
      continue;
    }
    return toClientResponse(resp, await resp.arrayBuffer(), Date.now() - started);
  }
  return lastFailure === "waking"
    ? problem(503, "The clinic server is starting up. This can take up to a minute the first time — please wait a moment.", "backend_waking", "safe")
    : problem(503, "The clinic server is busy right now. Please try again in a few seconds.", "backend_unavailable", "safe");
}

type Ctx = { params: Promise<{ path: string[] }> };
const handle = async (req: NextRequest, ctx: Ctx) => proxy(req, (await ctx.params).path || []);

export const GET = handle;
export const POST = handle;
export const PUT = handle;
export const PATCH = handle;
export const DELETE = handle;
export const HEAD = handle;
export async function OPTIONS() {
  return new NextResponse(null, { status: 204, headers: { allow: "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS" } });
}
