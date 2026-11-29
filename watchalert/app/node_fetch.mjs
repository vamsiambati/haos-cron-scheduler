// Minimal HTTP(S) fetcher run by the scheduler for jobs with http_client = "node".
// Uses Node's built-in http/https stack (the same runtime Postman is built on).
// stdin:  {"url", "method", "headers", "body", "timeout_ms", "max_redirects"}
// stdout: {"status", "headers": [[name, value], ...], "body_b64", "url"}
import http from "node:http";
import https from "node:https";
import zlib from "node:zlib";

function readStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    process.stdin.on("data", (c) => chunks.push(c));
    process.stdin.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    process.stdin.on("error", reject);
  });
}

// Headers that must not follow a redirect to a different origin (matches httpx/browser behaviour).
const CROSS_ORIGIN_STRIP = new Set(["authorization", "cookie", "proxy-authorization"]);

function decompress(buf, encoding) {
  const enc = (encoding || "").trim().toLowerCase();
  if (buf.length === 0) return buf;
  if (enc === "gzip" || enc === "x-gzip") return zlib.gunzipSync(buf);
  if (enc === "deflate") {
    try { return zlib.inflateSync(buf); } catch { return zlib.inflateRawSync(buf); }
  }
  if (enc === "br") return zlib.brotliDecompressSync(buf);
  return buf;
}

function requestOnce(url, method, headers, body, timeoutMs) {
  return new Promise((resolve, reject) => {
    const mod = url.protocol === "http:" ? http : https;
    const req = mod.request(url, { method, headers, timeout: timeoutMs }, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => resolve({ res, raw: Buffer.concat(chunks) }));
      res.on("error", reject);
    });
    req.on("timeout", () => req.destroy(new Error(`request timed out after ${timeoutMs}ms`)));
    req.on("error", reject);
    if (body) req.write(body);
    req.end();
  });
}

async function main() {
  const opts = JSON.parse(await readStdin());
  let url = new URL(opts.url);
  let method = (opts.method || "GET").toUpperCase();
  let body = opts.body || null;
  const timeoutMs = opts.timeout_ms || 25000;
  const maxRedirects = opts.max_redirects ?? 10;
  let baseHeaders = {
    "Accept-Encoding": "gzip, deflate, br",
    Connection: "keep-alive",
    ...(opts.headers || {}),
  };

  for (let hop = 0; ; hop++) {
    const headers = { ...baseHeaders, Host: url.host };
    const { res, raw } = await requestOnce(url, method, headers, body, timeoutMs);
    const location = res.headers.location;
    if (location && [301, 302, 303, 307, 308].includes(res.statusCode) && hop < maxRedirects) {
      const next = new URL(location, url);
      if (next.origin !== url.origin) {
        baseHeaders = Object.fromEntries(
          Object.entries(baseHeaders).filter(([name]) => !CROSS_ORIGIN_STRIP.has(name.toLowerCase())),
        );
      }
      url = next;
      if (res.statusCode === 303 || ((res.statusCode === 301 || res.statusCode === 302) && method === "POST")) {
        method = "GET";
        body = null;
      }
      continue;
    }
    let decoded = raw;
    if (method !== "HEAD") {
      try {
        decoded = decompress(raw, res.headers["content-encoding"]);
      } catch {
        decoded = raw; // mislabelled/truncated encoding: hand back the bytes as received
      }
    }
    const pairs = [];
    for (let i = 0; i < res.rawHeaders.length; i += 2) pairs.push([res.rawHeaders[i], res.rawHeaders[i + 1]]);
    process.stdout.write(JSON.stringify({
      status: res.statusCode,
      headers: pairs,
      body_b64: decoded.toString("base64"),
      url: url.toString(),
    }));
    return;
  }
}

main().catch((err) => {
  process.stderr.write(String(err && err.message ? err.message : err));
  process.exit(1);
});
