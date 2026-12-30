export interface VerifiedAccessIdentity {
  email: string;
  sub?: string;
}

interface JwksCacheEntry {
  fetchedAtMs: number;
  expiresAtMs: number;
  keysByKid: Map<string, CryptoKey>;
}

const JWKS_TTL_MS = 5 * 60 * 1000;
const JWKS_MIN_REFRESH_INTERVAL_MS = 30 * 1000;
const jwksCache = new Map<string, JwksCacheEntry>();

export function clearJwksCacheForTests(): void {
  jwksCache.clear();
}

function decodeBase64UrlToBytes(input: string): Uint8Array {
  const normalized = input.replace(/-/g, '+').replace(/_/g, '/');
  const padded = normalized + '='.repeat((4 - (normalized.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function decodeBase64UrlJson<T>(input: string): T | null {
  try {
    const text = new TextDecoder().decode(decodeBase64UrlToBytes(input));
    return JSON.parse(text) as T;
  } catch {
    return null;
  }
}

function normalizeTeamOrigin(teamDomain: string): string | null {
  const cleaned = teamDomain.trim().replace(/^https?:\/\//i, '').replace(/\/+$/, '');
  if (!cleaned || /[^a-z0-9.-]/i.test(cleaned)) {
    return null;
  }
  return `https://${cleaned}`;
}

async function getVerificationKey(
  teamOrigin: string,
  kid: string,
  fetchFn: typeof fetch,
): Promise<CryptoKey | null> {
  const now = Date.now();
  const cached = jwksCache.get(teamOrigin);
  if (cached && cached.expiresAtMs > now) {
    const hit = cached.keysByKid.get(kid);
    if (hit) return hit;
    if (now - cached.fetchedAtMs < JWKS_MIN_REFRESH_INTERVAL_MS) {
      return null;
    }
  }

  const resp = await fetchFn(`${teamOrigin}/cdn-cgi/access/certs`, {
    headers: { accept: 'application/json' },
  });
  if (!resp.ok) return null;

  const body = (await resp.json()) as { keys?: Array<Record<string, unknown>> };
  if (!Array.isArray(body.keys)) return null;

  const keysByKid = new Map<string, CryptoKey>();
  for (const rawJwk of body.keys) {
    const keyId = typeof rawJwk.kid === 'string' ? rawJwk.kid : '';
    if (!keyId || rawJwk.kty !== 'RSA') continue;
    try {
      const cryptoKey = await crypto.subtle.importKey(
        'jwk',
        rawJwk,
        { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' },
        false,
        ['verify'],
      );
      keysByKid.set(keyId, cryptoKey);
    } catch {
      // Skip malformed JWKs rather than failing all keys.
    }
  }

  jwksCache.set(teamOrigin, { fetchedAtMs: now, expiresAtMs: now + JWKS_TTL_MS, keysByKid });
  return keysByKid.get(kid) ?? null;
}

export function extractCloudflareAccessJwt(
  request: Request,
): { token: string; source: 'header' | 'cookie' } | null {
  const headerToken = request.headers.get('cf-access-jwt-assertion')?.trim();
  if (headerToken) {
    return { token: headerToken, source: 'header' };
  }
  const cookieHeader = request.headers.get('cookie');
  if (!cookieHeader) {
    return null;
  }
  for (const segment of cookieHeader.split(';')) {
    const trimmed = segment.trim();
    if (!trimmed) continue;
    const eqIdx = trimmed.indexOf('=');
    if (eqIdx === -1) continue;
    const name = trimmed.slice(0, eqIdx).trim();
    if (name !== 'CF_Authorization') continue;
    const value = trimmed.slice(eqIdx + 1).trim();
    if (value) {
      return { token: value, source: 'cookie' };
    }
  }
  return null;
}

export function buildLogoutRedirectUrl(url: URL, teamDomain?: string): string {
  const teamOrigin = normalizeTeamOrigin(teamDomain ?? '');
  if (!teamOrigin) {
    return '/';
  }
  return `${teamOrigin}/cdn-cgi/access/logout?returnTo=${encodeURIComponent(`${url.origin}/`)}`;
}

export function isSameOriginWrite(request: Request, url: URL): boolean {
  const secFetchSite = request.headers.get('sec-fetch-site')?.trim().toLowerCase();
  if (secFetchSite === 'cross-site') {
    return false;
  }
  const origin = request.headers.get('origin')?.trim();
  if (origin && origin !== url.origin) {
    return false;
  }
  return true;
}

export async function verifyCloudflareAccessJwt(
  token: string,
  teamDomain: string,
  expectedAud?: string,
  fetchFn: typeof fetch = fetch,
): Promise<VerifiedAccessIdentity | null> {
  const parts = token.trim().split('.');
  if (parts.length !== 3) return null;

  const [headerB64, payloadB64, sigB64] = parts;
  const header = decodeBase64UrlJson<{ alg?: unknown; kid?: unknown }>(headerB64);
  const payload = decodeBase64UrlJson<{
    email?: unknown;
    sub?: unknown;
    iss?: unknown;
    aud?: unknown;
    exp?: unknown;
    nbf?: unknown;
  }>(payloadB64);
  if (!header || !payload) return null;

  if (header.alg !== 'RS256' || typeof header.kid !== 'string' || !header.kid) {
    return null;
  }

  const teamOrigin = normalizeTeamOrigin(teamDomain);
  if (!teamOrigin) return null;

  if (typeof payload.iss === 'string' && payload.iss.replace(/\/+$/, '') !== teamOrigin) {
    return null;
  }

  const nowSec = Math.floor(Date.now() / 1000);
  if (typeof payload.exp !== 'number' || payload.exp <= nowSec) {
    return null;
  }
  if (typeof payload.nbf === 'number' && payload.nbf > nowSec) {
    return null;
  }

  const expectedAuds = (expectedAud ?? '')
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean);
  if (expectedAuds.length === 0) {
    return null;
  }
  const audList = Array.isArray(payload.aud)
    ? payload.aud
    : typeof payload.aud === 'string'
      ? [payload.aud]
      : [];
  if (!audList.some((aud) => typeof aud === 'string' && expectedAuds.includes(aud))) {
    return null;
  }

  if (typeof payload.email !== 'string' || !payload.email.trim()) {
    return null;
  }

  try {
    const key = await getVerificationKey(teamOrigin, header.kid, fetchFn);
    if (!key) return null;

    const signingInput = new TextEncoder().encode(`${headerB64}.${payloadB64}`);
    const signature = decodeBase64UrlToBytes(sigB64);
    const valid = await crypto.subtle.verify(
      'RSASSA-PKCS1-v1_5',
      key,
      signature as BufferSource,
      signingInput,
    );
    if (!valid) return null;
  } catch {
    return null;
  }

  return {
    email: payload.email.trim().toLowerCase(),
    ...(typeof payload.sub === 'string' && payload.sub.trim() ? { sub: payload.sub.trim() } : {}),
  };
}

export function prepareContainerRequest(
  request: Request,
  identity: VerifiedAccessIdentity | null,
): Request {
  const headers = new Headers(request.headers);
  // Never trust client-supplied identity headers; only inject after JWT verification.
  headers.delete('x-auth-user-email');
  if (identity) {
    headers.set('x-auth-user-email', identity.email);
  }
  return new Request(request, { headers });
}

export interface RateLimiterBinding {
  limit(options: { key: string }): Promise<{ success: boolean }>;
}

export function isGeminiPostRoute(method: string, pathname: string): boolean {
  if (method.toUpperCase() !== 'POST') {
    return false;
  }
  return pathname === '/api/documents/upload' || pathname.startsWith('/api/copilot/audit/');
}

export async function checkGeminiRateLimit(
  request: Request,
  limiter: RateLimiterBinding | undefined,
  identity: VerifiedAccessIdentity | null,
): Promise<boolean> {
  if (!limiter) {
    return true;
  }
  const clientIp = request.headers.get('cf-connecting-ip')?.trim() || 'anonymous';
  const key = identity?.email ?? `ip:${clientIp}`;
  const { success } = await limiter.limit({ key });
  return success;
}
