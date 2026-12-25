"""ES module deployed both before and after attaching private assets."""

WORKER_JS = r"""
const headers = {
  'Cache-Control': 'private, no-store',
  'X-Robots-Tag': 'noindex, nofollow',
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'no-referrer',
  'X-Frame-Options': 'DENY',
  'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; " +
    "font-src 'self'; connect-src 'self'; manifest-src 'self'; " +
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
};

function decode(value) {
  if (!/^[A-Za-z0-9_-]+$/.test(value)) throw Error();
  return Uint8Array.from(atob(value.replace(/-/g,'+').replace(/_/g,'/')), c => c.charCodeAt(0));
}

const algorithm = {name:'RSASSA-PKCS1-v1_5', hash:'SHA-256'};
let cache;
let retryAfter = 0;

async function publicKey(issuer, kid) {
  for (let attempt = 0; attempt < 2; attempt++) {
    if (cache?.issuer !== issuer || Date.now() >= cache.expires || attempt) {
      // Bound both failed fetches and refreshes triggered by invented key IDs.
      if (Date.now() < retryAfter) throw Error();
      retryAfter = Date.now() + 30000;
      const res = await fetch(issuer + '/cdn-cgi/access/certs', {redirect:'error'});
      if (!res.ok) throw Error();
      const {keys} = await res.json();
      if (!Array.isArray(keys)) throw Error();
      cache = {issuer, keys, expires:Date.now() + 300000};
      if (!attempt) retryAfter = 0;
    }
    const key = cache.keys.find(k => k.kid === kid && k.kty === 'RSA' && (!k.alg || k.alg === 'RS256'));
    if (key) return crypto.subtle.importKey('jwk', key, algorithm, false, ['verify']);
  }
  throw Error();
}

async function authorized(request, {TEAM_DOMAIN, POLICY_AUD, OWNER_EMAIL}) {
  if (![TEAM_DOMAIN, POLICY_AUD, OWNER_EMAIL].every(v => typeof v === 'string' && v.trim())) return false;
  if (!/^[a-z0-9-]+\.cloudflareaccess\.com$/.test(TEAM_DOMAIN)) return false;
  const jwt = request.headers.get('Cf-Access-Jwt-Assertion');
  if (!jwt || jwt.length > 16384) return false;
  const parts = jwt.split('.');
  if (parts.length !== 3) return false;
  const [header, payload, signature] = parts;
  const parse = part => JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(decode(part)));
  const {alg,kid,crit} = parse(header);
  if (alg !== 'RS256' || typeof kid !== 'string' || !kid || crit !== undefined) return false;
  const issuer = 'https://' + TEAM_DOMAIN;
  const key = await publicKey(issuer, kid);
  const data = new TextEncoder().encode(header + '.' + payload);
  if (!await crypto.subtle.verify(algorithm, key, decode(signature), data)) return false;
  const {iss,aud,exp,nbf,email} = parse(payload);
  const now = Date.now()/1000;
  return iss === issuer && Array.isArray(aud) && aud.every(a => typeof a === 'string') && aud.includes(POLICY_AUD)
    && Number.isFinite(exp) && now < exp && Number.isFinite(nbf) && nbf <= now
    // Unicode case folding maps U+212A to k, which would admit a lookalike address.
    && typeof email === 'string' && /^[\x21-\x7e]+$/.test(email) && email.toLowerCase() === OWNER_EMAIL.toLowerCase();
}

export default {
  async fetch(request, env) {
    try {
      if (['GET','HEAD'].includes(request.method) && await authorized(request, env)) {
        const asset = await env.ASSETS.fetch(request);
        const response = new Response(asset.body, asset);
        for (const [name,value] of Object.entries(headers)) response.headers.set(name,value);
        return response;
      }
    } catch {}
    return new Response(null,{status:403, headers});
  }
};
"""
