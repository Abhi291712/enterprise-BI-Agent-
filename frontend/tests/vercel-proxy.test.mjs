import { test } from "node:test";
import assert from "node:assert/strict";
import { proxy } from "../api/proxy.js";
const env = { BI_AGENT_DEMO_ENABLED: "true", BI_AGENT_API_ORIGIN: "https://demo.example.com" };
const req = (path, opts = {}) => new Request("https://preview.example.com" + path, opts);
const deny = () => { throw Error("must not reach upstream"); };
test("disabled by default", async () => {
  assert.equal((await proxy(req("/health"), {}, deny)).status, 503);
});
test("rejects invalid upstream and non-API routes", async () => {
  assert.equal((await proxy(req("/health"), {...env, BI_AGENT_API_ORIGIN:"http://demo.example.com"}, deny)).status, 503);
  assert.equal((await proxy(req("/api/proxy?__bi_path=v1%2F..%2Fadmin"), env, deny)).status, 404);
  assert.equal((await proxy(req("/idp/admin"), env, deny)).status, 404);
});
test("requires bearer for API", async () => {
  assert.equal((await proxy(req("/v1/conversations"), env, deny)).status, 401);
});
test("forwards stream and resume headers without cookie or caching", async () => {
  const response = await proxy(req("/api/proxy?__bi_path=v1/runs/abc/events&after=2", {
    headers: {authorization:"Bearer test", "last-event-id":"2", cookie:"secret"}
  }), env, async (url, init) => {
    assert.equal(url.href, "https://demo.example.com/v1/runs/abc/events?after=2");
    assert.equal(init.headers.get("authorization"), "Bearer test");
    assert.equal(init.headers.get("last-event-id"), "2");
    assert.equal(init.headers.get("cookie"), null);
    assert.equal(init.redirect, "error");
    return new Response("id: 3\n\ndata: ok\n\n", {headers:{"content-type":"text/event-stream"}});
  });
  assert.match(response.headers.get("cache-control"), /no-store/);
  assert.equal(response.headers.get("content-type"), "text/event-stream");
  assert.match(await response.text(), /data: ok/);
});
test("demo login and mutation forward only once", async () => {
  let calls=0;
  const response = await proxy(req("/idp/token", {method:"POST",headers:{"content-type":"application/json"},body:'{"username":"cfo"}'}), env, async (url,init) => {
    calls++;
    assert.equal(url.pathname,"/idp/token");
    assert.equal(new TextDecoder().decode(init.body),'{"username":"cfo"}');
    return Response.json({access_token:"test"});
  });
  assert.equal(calls,1);
  assert.equal(response.status,200);
});
