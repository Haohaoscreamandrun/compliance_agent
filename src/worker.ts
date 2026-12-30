import { Container } from '@cloudflare/containers';
import {
  buildLogoutRedirectUrl,
  checkGeminiRateLimit,
  extractCloudflareAccessJwt,
  isGeminiPostRoute,
  isSameOriginWrite,
  prepareContainerRequest,
  VerifiedAccessIdentity,
  verifyCloudflareAccessJwt,
} from './accessAuth';

export interface Env {
  ASSETS: Fetcher;
  PAGES_BUCKET: R2Bucket;
  COMPLIANCE_BACKEND: DurableObjectNamespace<ComplianceBackend>;
  WRITE_ACCESS_TOKEN?: string;
  REQUIRE_CF_ACCESS?: string;
  CF_ACCESS_TEAM_DOMAIN?: string;
  CF_ACCESS_AUD?: string;
  PUBLIC_BASE_URL?: string;
  NEWEBPAY_MERCHANT_ID?: string;
  NEWEBPAY_HASH_KEY?: string;
  NEWEBPAY_HASH_IV?: string;
  NEWEBPAY_MPG_URL?: string;
  GEMINI_API_KEY?: string;
  GEMINI_RATE_LIMITER?: RateLimit;
  DATABASE_URL?: string;
  POSTGRES_HOST?: string;
  POSTGRES_PORT?: string;
  POSTGRES_USER?: string;
  POSTGRES_PASSWORD?: string;
  POSTGRES_DB?: string;
  POSTGRES_SSL?: string;
  R2_ENDPOINT_URL?: string;
  R2_BUCKET?: string;
  R2_ACCESS_KEY_ID?: string;
  R2_SECRET_ACCESS_KEY?: string;
}

const PAGE_IMAGE_RE = /^\/api\/documents\/([A-Za-z0-9_-]{1,64})\/pages\/([1-9]\d*)\/image$/;
const SAFE_READ_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

export class ComplianceBackend extends Container<Env> {
  override defaultPort = 8000;
  override sleepAfter = '10m';

  constructor(ctx: DurableObjectState<{}>, env: Env) {
    super(ctx, env);
    this.envVars = {
      BACKEND_HOST: '0.0.0.0',
      BACKEND_PORT: '8000',
      REQUIRE_CF_ACCESS: env.REQUIRE_CF_ACCESS ?? 'false',
      GEMINI_API_KEY: env.GEMINI_API_KEY ?? '',
      DATABASE_URL: env.DATABASE_URL ?? '',
      POSTGRES_HOST: env.POSTGRES_HOST ?? '',
      POSTGRES_PORT: env.POSTGRES_PORT ?? '5432',
      POSTGRES_USER: env.POSTGRES_USER ?? '',
      POSTGRES_PASSWORD: env.POSTGRES_PASSWORD ?? '',
      POSTGRES_DB: env.POSTGRES_DB ?? '',
      POSTGRES_SSL: env.POSTGRES_SSL ?? 'true',
      R2_ENDPOINT_URL: env.R2_ENDPOINT_URL ?? '',
      R2_BUCKET: env.R2_BUCKET ?? '',
      R2_ACCESS_KEY_ID: env.R2_ACCESS_KEY_ID ?? '',
      R2_SECRET_ACCESS_KEY: env.R2_SECRET_ACCESS_KEY ?? '',
      PUBLIC_BASE_URL: env.PUBLIC_BASE_URL ?? '',
      NEWEBPAY_MERCHANT_ID: env.NEWEBPAY_MERCHANT_ID ?? '',
      NEWEBPAY_HASH_KEY: env.NEWEBPAY_HASH_KEY ?? '',
      NEWEBPAY_HASH_IV: env.NEWEBPAY_HASH_IV ?? '',
      NEWEBPAY_MPG_URL: env.NEWEBPAY_MPG_URL ?? 'https://ccore.newebpay.com/MPG/mpg_gateway',
    };
  }
}

async function constantTimeEqual(a: string, b: string): Promise<boolean> {
  const enc = new TextEncoder();
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest('SHA-256', enc.encode(a)),
    crypto.subtle.digest('SHA-256', enc.encode(b)),
  ]);
  const va = new Uint8Array(ha);
  const vb = new Uint8Array(hb);
  let diff = 0;
  for (let i = 0; i < va.length; i++) {
    diff |= va[i] ^ vb[i];
  }
  return diff === 0;
}

async function resolveVerifiedIdentity(
  request: Request,
  env: Env,
): Promise<VerifiedAccessIdentity | null> {
  if (env.REQUIRE_CF_ACCESS !== 'true') {
    return null;
  }
  const extracted = extractCloudflareAccessJwt(request);
  const teamDomain = env.CF_ACCESS_TEAM_DOMAIN?.trim();
  if (!extracted || !teamDomain) {
    return null;
  }
  return verifyCloudflareAccessJwt(extracted.token, teamDomain, env.CF_ACCESS_AUD);
}

const PUBLIC_WEBHOOK_PATHS = new Set([
  '/api/billing/newebpay/notify',
  '/api/billing/newebpay/return',
]);

async function isAuthorizedWrite(
  request: Request,
  env: Env,
  verifiedIdentity: VerifiedAccessIdentity | null,
): Promise<boolean> {
  const expected = env.WRITE_ACCESS_TOKEN?.trim();
  if (expected) {
    const headerToken = request.headers.get('x-write-token')?.trim() ?? '';
    const bearer = request.headers.get('authorization')?.replace(/^Bearer\s+/i, '').trim() ?? '';
    if (headerToken && (await constantTimeEqual(headerToken, expected))) {
      return true;
    }
    if (bearer && (await constantTimeEqual(bearer, expected))) {
      return true;
    }
    return false;
  }
  if (env.REQUIRE_CF_ACCESS === 'true') {
    return verifiedIdentity !== null;
  }
  return true;
}

function withSecurityHeaders(response: Response): Response {
  const headers = new Headers(response.headers);
  headers.set('X-Content-Type-Options', 'nosniff');
  headers.set('X-Frame-Options', 'DENY');
  headers.set('Referrer-Policy', 'strict-origin-when-cross-origin');
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const method = request.method.toUpperCase();

    if (url.pathname.startsWith('/api/')) {
      if (method === 'GET' && url.pathname === '/api/auth/logout') {
        const location =
          env.REQUIRE_CF_ACCESS === 'true'
            ? buildLogoutRedirectUrl(url, env.CF_ACCESS_TEAM_DOMAIN)
            : '/';
        return withSecurityHeaders(
          new Response(null, {
            status: 302,
            headers: {
              Location: location,
              'Set-Cookie':
                'CF_Authorization=; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; Secure; SameSite=Lax',
              'Cache-Control': 'no-store',
            },
          }),
        );
      }

      const isPublicWebhook = method === 'POST' && PUBLIC_WEBHOOK_PATHS.has(url.pathname);
      const verifiedIdentity = isPublicWebhook ? null : await resolveVerifiedIdentity(request, env);
      if (
        !isPublicWebhook &&
        !SAFE_READ_METHODS.has(method) &&
        !isSameOriginWrite(request, url)
      ) {
        return withSecurityHeaders(
          Response.json(
            { detail: 'Cross-origin write requests are forbidden.' },
            { status: 403 },
          ),
        );
      }
      if (
        !isPublicWebhook &&
        !SAFE_READ_METHODS.has(method) &&
        !(await isAuthorizedWrite(request, env, verifiedIdentity))
      ) {
        return withSecurityHeaders(
          Response.json(
            { detail: 'Write access requires authentication (X-Write-Token or Zero Trust Access).' },
            { status: 401 },
          ),
        );
      }

      if (
        isGeminiPostRoute(method, url.pathname) &&
        !(await checkGeminiRateLimit(request, env.GEMINI_RATE_LIMITER, verifiedIdentity))
      ) {
        return withSecurityHeaders(
          Response.json(
            { detail: 'Rate limit exceeded for Gemini requests. Please retry shortly.' },
            { status: 429, headers: { 'Retry-After': '60' } },
          ),
        );
      }

      const container = env.COMPLIANCE_BACKEND.getByName('primary');
      const containerRequest = prepareContainerRequest(request, verifiedIdentity);
      return withSecurityHeaders(await container.fetch(containerRequest));
    }

    return withSecurityHeaders(await env.ASSETS.fetch(request));
  },
};
