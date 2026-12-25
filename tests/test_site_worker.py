import shutil
import subprocess

import pytest

from ai_config.site_worker import WORKER_JS

_SCRIPT = r"""
import assert from 'node:assert/strict';
import {webcrypto, generateKeyPairSync, sign, createHmac} from 'node:crypto';
const crypto = webcrypto;
const pair = generateKeyPairSync('rsa', {modulusLength:2048});
let calls=0, reads=0;
const fetch = async (url, opts) => {
  assert.equal(url,'https://team.cloudflareaccess.com/cdn-cgi/access/certs');
  assert.equal(opts.redirect, 'error');
  calls++;
  return Response.json({keys:[{...pair.publicKey.export({format:'jwk'}),kid:'one'}]});
};
const env={TEAM_DOMAIN:'team.cloudflareaccess.com',OWNER_EMAIL:'owner@example.org',POLICY_AUD:'A',
  ASSETS:{fetch(){reads++; return new Response('ok')}}};
const now=Math.floor(Date.now()/1000);
const claims={email:'Owner@example.org',iss:'https://'+env.TEAM_DOMAIN,aud:['A'],nbf:now-5,exp:now+60};
const encode=x=>Buffer.from(JSON.stringify(x)).toString('base64url');
function token(change={},alg='RS256',kid='one'){
  const body=encode({alg,kid})+'.'+encode({...claims,...change});
  const signature=alg==='none'?'':alg==='HS256'?
    createHmac('sha256',pair.publicKey.export({type:'spki',format:'pem'})).update(body).digest('base64url'):
    sign('sha256',Buffer.from(body),pair.privateKey).toString('base64url');
  return body+'.'+signature;
}
async function check(jwt,status=403,method='GET',config=env){
  const headers=jwt?{'Cf-Access-Jwt-Assertion':jwt}:{};
  const before=reads;
  const r=await worker.fetch(new Request('https://example.org/data/index.json',{headers,method}),config);
  assert.equal(r.status,status);
  assert.equal(reads-before,status===200?1:0);
  assert.equal(r.headers.get('cache-control'),'private, no-store');
  assert.equal(r.headers.get('x-frame-options'),'DENY');
  assert.equal(r.headers.get('x-content-type-options'),'nosniff');
  assert.equal(r.headers.get('x-robots-tag'),'noindex, nofollow');
  assert.equal(r.headers.get('referrer-policy'),'no-referrer');
  assert.match(r.headers.get('content-security-policy'),/frame-ancestors 'none'/);
}
const valid=token();
await check(null);
await check(valid,200);
await check(valid,200,'HEAD');
assert.equal(calls,1);
await check(valid,403,'POST');
for(const k of Object.keys(env)) await check(valid,403,'GET',{...env,[k]:undefined});
for(const c of [{exp:now},{exp:'never'},{nbf:now+60},{nbf:null},{aud:['B']},{aud:'A'},
  {iss:'https://example.org'},{email:'other@example.org'}]) await check(token(c));
await check(token({email:'\u212Aeeper@example.org'}),403,'GET',{...env,OWNER_EMAIL:'keeper@example.org'});
await check(token({email:'Keeper@example.org'}),200,'GET',{...env,OWNER_EMAIL:'keeper@example.org'});
await check(token({},'none'));
await check(token({},'HS256'));
await check(valid.replace(encode(claims),encode({...claims,exp:now+200})));
for(let i=0;i<6;i++) await check(token({},'RS256','two'));
assert.equal(calls,2);
"""


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node")
def test_worker():
    script = WORKER_JS.replace("export default", "const worker =") + "\n" + _SCRIPT
    subprocess.run(["node", "--input-type=module"], input=script, encoding="utf-8", check=True, timeout=20)
