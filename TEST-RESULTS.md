# Verification
- 25 offline Python regression tests passed (mock Infor/ION/WMS; no live WMS calls).
- Original apply() comparison: only Admin-related message/exception helper and local-completion wording changed; counting and recount algorithms unchanged.
- JavaScript syntax check passed with node --check.
- No SQLite imports or database creation in runtime source.
- A real-browser test could not be run because the available Chromium executable was incomplete. Visual/interaction acceptance on the actual device is outstanding.
- Live Infor SSO, real ION identity profile, actual WMS LPN submission and Azure deployment must be tested in the tenant.

- Non-blank LPN update: mixed valid/blank/missing/null/whitespace tasks and all-blank responses tested; blank-only locations excluded.

- Optional role update: explicit opt-in, same-tenant identity enforcement, denied WMS read access blocks login, and successful read check never imports tasks.
