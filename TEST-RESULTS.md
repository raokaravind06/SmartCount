# Verification
- 56 offline Python regression tests passed (mock Infor/ION/WMS; no live WMS calls).
- Original apply() comparison: only Admin-related message/exception helper and local-completion wording changed; counting and recount algorithms unchanged.
- JavaScript syntax check passed with node --check.
- No SQLite imports or database creation in runtime source.
- A real-browser test could not be run because the available Chromium executable was incomplete. Visual/interaction acceptance on the actual device is outstanding.
- Live Infor SSO, real ION identity profile, actual WMS LPN submission and Azure deployment must be tested in the tenant.

- Non-blank LPN update: mixed valid/blank/missing/null/whitespace tasks and all-blank responses tested; blank-only locations excluded.

- Optional role update: explicit opt-in, same-tenant identity enforcement, denied WMS read access blocks login, and successful read check never imports tasks.

- Inbound-only and warehouse selection: no result API call, simulated recount, isolated queues, server-validated warehouse allowlist and delegated read access, stale warehouse actions blocked.

- Matched-only outbound: mocked acknowledgement with delegated token and idempotency header, exact final match after recount, missing/known extra/unknown/fourth-pass variance deferral, no speculative LOSTCASE moves, fresh pull of deferred work, outbound gateway independently rejects variance payloads.

- Fixed operator test mode: five labels tested sequentially, all concurrent and arbitrary selections rejected, selection before any warehouse read, unique locations reserved, sign-out makes the next test operator available, identity API not required, outbound mode rejected.

- Warehouse API mapping: optional database-name prefix validated; full API paths tested with mock responses for two warehouse codes, short whseid preserved, blank LPN exclusion retained; legacy short-code path remains supported. Live tenant retest pending.

- Optional direct DEM procedure path: offline mocked tests for exact original task key, blank caller, unchanged per-task inbound quantity, full database path, inventory/task revalidation, procedure order, failure/no replay, partial outcome hold, task acknowledgement/pending-list verification, optional status check, and approved delegated OAuth login before operator label selection. Live blank-caller procedure acceptance, inventory response and end-to-end acceptance remain outstanding.
