// Verify a webhook from the Field Service Partner API. Node 18+, no dependencies.
//
// Use the raw body, before JSON parsing. With Express:
//   app.post("/webhooks", express.raw({ type: "application/json" }), (req, res) => {
//     if (!verifySignature(SECRET, req.get("Webhook-Signature"), req.body)) return res.sendStatus(400);
//     const event = JSON.parse(req.body);
//     if (alreadyProcessed(event.id)) return res.sendStatus(200); // at-least-once delivery
//     process(event);
//     res.sendStatus(200);
//   });
"use strict";

const crypto = require("node:crypto");

const TOLERANCE_SECONDS = 300;

function verifySignature(secret, header, body, nowSeconds, tolerance = TOLERANCE_SECONDS) {
  if (!header) return false;
  let timestamp = null;
  const signatures = [];
  for (const part of header.split(",")) {
    const [name, ...rest] = part.trim().split("=");
    const value = rest.join("=");
    if (name === "t" && /^\d+$/.test(value)) timestamp = Number(value);
    else if (name === "v1") signatures.push(value);
  }
  if (timestamp === null || signatures.length === 0) return false;
  const now = nowSeconds ?? Math.floor(Date.now() / 1000);
  if (Math.abs(now - timestamp) > tolerance) return false;
  const raw = Buffer.isBuffer(body) ? body : Buffer.from(body, "utf8");
  const expected = crypto
    .createHmac("sha256", secret)
    .update(Buffer.concat([Buffer.from(`${timestamp}.`), raw]))
    .digest();
  return signatures.some((sig) => {
    const given = Buffer.from(sig, "hex");
    return given.length === expected.length && crypto.timingSafeEqual(given, expected);
  });
}

module.exports = { verifySignature };

// Used by the test suite: reads {secret, header, body, now} as JSON on stdin.
if (require.main === module) {
  let input = "";
  process.stdin.on("data", (chunk) => (input += chunk));
  process.stdin.on("end", () => {
    const { secret, header, body, now } = JSON.parse(input);
    process.stdout.write(String(verifySignature(secret, header, body, now)));
  });
}
