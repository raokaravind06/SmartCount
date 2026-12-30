# SmartCount — Infor OS / Azure
Operator-only cycle count execution app. Based on SmartCount-MultiOperator-Fix. The original count engine and RF appearance are retained. No app database, local batch reports, admin module, user setup, local login, CSV import, or Postman delivery configuration.

**Status: integration-ready development build; NOT live-certified.** Automated tests use simulated Infor and WMS responses. Two tenant-specific integration contracts (identity and final LPN result receiver) must be configured and validated before deployment to production. See [Infor setup](docs/INFOR.md).

## Application flow
Infor OS application tray → authorization-code flow with existing Infor identity → Select Operator 1–5 (optional display labels) → Select Warehouse → Pull Cycle Count Tasks → Forward/Reverse → scan location → scan LPNs → original four-attempt count rules → WMS acknowledgement → summary → next location.

The browser never receives delegated ION tokens or client secrets. The server uses the operator's delegated access token for both pull and submission. Identity and tenant are checked from the approved authenticated identity endpoint, not a URL parameter. By default, the configured role is required; with explicit INFOR_ALLOW_ALL_AUTHENTICATED=true, the custom role is not required and the delegated WMS task-list API must succeed when selecting a warehouse (read-only, discarded; the Pull button still starts the queue). Within each warehouse, all operators must be authorized for the same full warehouse task set, and WMS must enforce permissions on every transaction.

## Local regression checks (Windows)
Open CMD in this folder:
```bat
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```
There is deliberately no password or test login exposed by the running app. Tests inject a fake gateway; no WMS changes occur.

## Publish a private GitHub repository
1. Create an **empty private** repository called `SmartCount` in your approved company GitHub organization/account. Do not initialize with a README, license, or .gitignore.
2. In CMD from the extracted `SmartCount` directory:
```bat
git init -b main
git add .
git commit -m "SmartCount Infor SSO and database-free cycle count"
git remote add origin https://github.com/YOUR-ORG/SmartCount.git
git push -u origin main
```
Use normal GitHub authentication (GitHub Desktop or Git Credential Manager). No access tokens or .ionapi credentials should be committed. Developer tools may need `git config user.name` and `git config user.email` first.

The included GitHub Actions workflow runs regression tests. Azure Deployment Center can set up its own deployment workflow after you choose your resource and repository; no cloud resources or GitHub secrets are provisioned by this ZIP. See [Azure setup](docs/AZURE.md).

## Fixed test operator mode
Set SMARTCOUNT_OPERATOR_SELECTION=true and SMARTCOUNT_READ_ONLY=true. OAuth remains required. Select Operator 1 through Operator 5, then a warehouse. No separate identity URL/user directory is needed in this mode. Only one selected test operator is allowed at a time; the active operator must sign out before another test operator can start. Labels are not verified Infor usernames. Reservations use a unique server-generated session identifier. Explicit sign-out releases test reservations; an expired/replaced session cannot resume a reservation and its abandoned lease expires normally. The inbound-only mode cannot post. For the separate direct DEM pilot, labels may be retained with explicit approved all-authenticated access and delegated OAuth WMS authorization; the caller field is blank. See the pilot section below. For an approved custom receiver, switch operator selection off and configure verified identity and the approved result endpoint.

## Operational rules
- Azure: exactly **one instance and one worker**, no autoscaling or overlapping deployment slots while counting. Configure an exclusive SmartCount warehouse pilot; local reservations do not lock tasks for WMS native RF or another app.
- Active tasks, sessions, local movement positions, batch IDs, and retry events live in process RAM only. Successful history is not persisted. Server restart/redeployment loses unfinished counts and sessions. A new pull reads current pending tasks from WMS.
- After 30 minutes of inactivity an unfinished unsubmitted reservation is released; the old operator cannot scan or release it using a stale revision. A pending/uncertain WMS submission is never automatically released; reconnect as the same Infor subject and retry. If abandoned, an authorized WMS support person must reconcile before restarting; no SmartCount admin recovery screen.
- In the default inbound-only mode (SMARTCOUNT_READ_ONLY=true), count results are simulations in RAM, clearly marked NOT posted to WMS. WMS_RESULT_URL is not required, and submission is blocked in both queue and gateway. Switch to false only after the approved result mapping and a restart.
- For an authorized outbound pilot, set SMARTCOUNT_READ_ONLY=false and SMARTCOUNT_MATCHED_ONLY=true (default) with a verified WMS_RESULT_URL. Only locations whose final LPN set equals every eligible nonblank-LPN task in the pulled snapshot, without missing/found/movement differences, are sent. Variance locations are deferred; no WMS call, no speculative inventory movement, and a fresh pull can retry them. The WMS receiver still must revalidate the current WMS snapshot, task scope, rights and idempotency.
- In the live-write mode, a result is complete only when the approved WMS receiver confirms the matching event ID and accepted=true. The receiver must ensure a commit has actually succeeded and support idempotency (stable event ID).
- New tasks for active/already completed locations are held until the current route is finished; then pull again to fetch the current WMS snapshot. Duplicate task keys are skipped; incompatible changes fail closed.
- Select an approved warehouse from WMS_WAREHOUSES (comma-separated codes); WMS_WAREHOUSE is a single-code fallback. If the tenant uses full database names in its WMS task-list API, set WMS_WAREHOUSE_API_PREFIX to the common database-name prefix (including its trailing underscore). Keep the warehouse allowlist as short codes; the prefix affects API paths only. Warehouse queues and reservations are isolated. A user must release or finish an active location before switching. WMS permissions are checked with a delegated read on selection. Each warehouse must have a common task access scope among participating users.
- Only pending CC tasks with a non-blank From LPN (`fromid`) are imported; blank-only locations are not queued.
- Count results are LPN presence only, not operator-entered item quantity. Inventory units must not be guessed.
- No application data is persisted on disk. Azure/Infor platform diagnostics or transaction records can still exist; do not enable request/response body capture.

## Direct WMS outbound pilot (DEM only)
The direct adapter is implemented and disabled by default. See docs/INFOR.md for opt-in and acceptance steps. It reuses the original inbound task key, LPN and quantity, checks the complete current task snapshot and inventory identity/quantity, and invokes NSPRFTCC01 then NSPRFTCC02 per task. Validate posting acknowledgement for the original task key, confirm the task is no longer pending and inventory quantity is unchanged. Operator 1–5 remain display labels; both procedures receive a blank caller and are authorized using the delegated token. A completed status code is optional. This label mode does not identify the real WMS username for audit purposes. An uncertain/partial result blocks retry and requires WMS reconciliation. Two separate WMS procedures are not atomic across the location, and in-memory guards disappear on restart; do not use this mode for production without durable WMS-side reconciliation/idempotency.
