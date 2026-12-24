import { NextRequest, NextResponse } from "next/server";
import { createHash, timingSafeEqual } from "node:crypto";

export const dynamic = "force-dynamic";
export const maxDuration = 300;

const API_URL = (
  process.env.API_INTERNAL_URL || "http://127.0.0.1:5001/api/v1"
).replace(/\/+$/, "");
const API_KEY = process.env.DASHBOARD_API_KEY?.trim();
const HEADER = "x-midvox-diag";
const MAX_BODY_BYTES = 4 * 1024;

// One probe at a time: each call makes YouTube requests from the bot's egress,
// so a burst would only make the rate limiting worse for real downloads.
let lastRunAt = 0;
const MIN_INTERVAL_MS = 20_000;

function secretMatches(candidate: string): boolean {
  if (!candidate) return false;
  // Accept the dashboard key or the bot token so an operator holding either
  // deployment secret can probe without extra Render configuration.
  const secrets = [API_KEY, (process.env.TOKEN || "").trim()].filter(
    (value): value is string => Boolean(value),
  );
  const digest = (value: string) =>
    createHash("sha256").update(value, "utf8").digest();
  const candidateDigest = digest(candidate);
  return secrets.some((secret) =>
    timingSafeEqual(candidateDigest, digest(secret)),
  );
}

/**
 * Operator-only probe for the live download stack.
 *
 * Sends one link through the exact InstaDownloader path inside the deployed
 * container and returns every attempt's error, so a datacenter-only failure
 * (cookies, PoToken, proxy) can be diagnosed without waiting for a Discord
 * message. Authenticated with the dashboard API key; it is not part of the
 * browser-facing proxy allowlist.
 */
export async function POST(req: NextRequest) {
  if (!API_KEY) {
    return NextResponse.json(
      { detail: "Dashboard API key is not configured" },
      { status: 500 },
    );
  }

  if (!secretMatches((req.headers.get(HEADER) || "").trim())) {
    return NextResponse.json({ detail: "Not found" }, { status: 404 });
  }

  const declared = Number(req.headers.get("content-length") || "0");
  if (Number.isFinite(declared) && declared > MAX_BODY_BYTES) {
    return NextResponse.json({ detail: "Request body is too large" }, { status: 413 });
  }

  let payload: unknown;
  try {
    payload = await req.json();
  } catch {
    return NextResponse.json({ detail: "Body must be JSON" }, { status: 400 });
  }

  const body = (payload || {}) as Record<string, unknown>;
  if (typeof body.url !== "string" || !body.url.trim()) {
    return NextResponse.json({ detail: "url is required" }, { status: 400 });
  }

  const now = Date.now();
  if (now - lastRunAt < MIN_INTERVAL_MS) {
    const retryAfter = Math.ceil((MIN_INTERVAL_MS - (now - lastRunAt)) / 1000);
    return NextResponse.json(
      { detail: "A probe just ran; wait a moment" },
      { status: 429, headers: { "Retry-After": String(retryAfter) } },
    );
  }
  lastRunAt = now;

  const request: Record<string, unknown> = {
    url: body.url.trim(),
    source: body.source === "instagram" ? "instagram" : "youtube",
  };
  if (typeof body.limit === "number") request.limit = body.limit;
  if (typeof body.budget === "number") request.budget = body.budget;
  request.mode =
    body.mode === "download" ||
    body.mode === "history" ||
    body.mode === "routes"
      ? body.mode
      : "extract";
  if (typeof body.cookies === "boolean") request.cookies = body.cookies;
  if (Array.isArray(body.clients)) {
    request.clients = body.clients
      .filter((name): name is string => typeof name === "string")
      .slice(0, 8)
      .map((name) => name.trim())
      .filter((name) => /^[A-Za-z0-9_]+$/.test(name));
  }

  try {
    const response = await fetch(`${API_URL}/admin/media-diagnose`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${API_KEY}`,
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify(request),
      cache: "no-store",
      signal: AbortSignal.timeout(285_000),
    });
    const text = await response.text();
    return new NextResponse(text, {
      status: response.status,
      headers: {
        "Content-Type": response.headers.get("content-type") || "application/json",
        "Cache-Control": "no-store",
      },
    });
  } catch (error: any) {
    const timedOut =
      error?.name === "TimeoutError" || error?.name === "AbortError";
    return NextResponse.json(
      { detail: timedOut ? "Probe timed out" : "Failed to reach the bot API" },
      { status: 504 },
    );
  }
}
