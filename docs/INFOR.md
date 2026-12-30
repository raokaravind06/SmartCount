# Infor OS / ION setup

## 1. Register the application in Infor
An authorized tenant administrator creates a Non-Infor application in Infor OS Portal → Applications → Add Application. Display name: SmartCount. URL: the Azure application HTTPS URL. Select New Window for first deployment; this remains an Infor application icon. Same Screen can be evaluated once tenant framing/SSO policies are verified. Do not pass identity through URL parameters.
Official guide: https://docs.infor.com/inforos/2024.x/en-us/useradminlib_cloud/inforospag/lsm1436532874794.html

## 2. Delegated Infor identity / OAuth
In API Gateway → Authorized Apps, create a Web application for SmartCount. Configure the **exact** callback:
`https://YOUR-APP.azurewebsites.net/auth/callback`.
Assign only the necessary API permissions and the agreed operator security role. Do not use a backend service account for interactive operators.

Configure Azure app settings using the approved tenant .ionapi metadata:
- `INFOR_CLIENT_ID`: ci
- `INFOR_CLIENT_SECRET`: cs (secret)
- `INFOR_AUTHORIZE_URL`: pu + oa
- `INFOR_TOKEN_URL`: pu + ot
- `INFOR_REVOKE_URL`: pu + or, optional; validate token revocation contract
- `INFOR_TENANT`: ti
- `INFOR_OPERATOR_ROLE`: exact authorized security role (required by default)
- `INFOR_ALLOW_ALL_AUTHENTICATED`: set `true` only for an approved same-tenant, same-warehouse pilot with no separate SmartCount role; the app ignores the operator role, verifies tenant and caller identity, and makes a delegated, read-only WMS task-list permission check at warehouse selection, before access to shared task data. The Pull button is unchanged. All authorized users must have access to the same complete warehouse task set; do not use this shared queue for different row-level access scopes.
- `SMARTCOUNT_ORIGIN`: public HTTPS app origin, no path
- `INFOR_SCOPE`: tenant-approved OAuth scope when required
- `INFOR_PKCE`: true by default; verify S256 support for the tenant's confidential Web app. Only if unsupported and approved, set false for the registered confidential code flow.

The app redirects to Infor's authorization server, exchanges an authorization code on the server, verifies browser-bound single-use state and PKCE (when enabled), and uses the delegated token. An existing Infor IdP session may avoid a second credential prompt, subject to consent, MFA and browser/tenant policy. When the access token expires, reconnect with Infor. There is no SmartCount username/password. App sign-out removes its session and attempts token revocation if configured; it is not a tenant-wide single logout.

**Identity endpoint (required in verified-identity mode).** Set `INFOR_IDENTITY_URL` to an approved HTTPS ION endpoint that returns the authenticated caller identity using the token validated by ION, including trusted tenant and, when role-based mode is enabled, role claims. It must never accept a caller-supplied username or return arbitrary user identities. Required normalized response:
```json
{
  "subject": "stable-infor-identity-guid",
  "username": "operator.name",
  "tenant": "YOUR-TENANT",
  "roles": ["SmartCount-Operator"]
}
```
An API mapping/adapter may be needed if your Infor service returns a different profile schema. This sample contract is NOT a claim that the tenant already exposes this endpoint. Confirm the actual profile/role endpoint and map to this contract. The app rejects a missing/wrong tenant and malformed identities in both modes. In role-based mode it also requires the configured role. In all-authenticated mode role claims are optional, but WMS must authorize the delegated read and every write.

Official references:
- https://docs.infor.com/inforos/2026.x/en-us/useradminlib_cloud/apigatewayag_cloud/lpa1489500371574.html
- https://docs.infor.com/inforos/2026.10/en-us/useradminlib_cloud/apigatewayag_cloud/yxr1513709459469.html
- https://docs.infor.com/inforos/2026.x/en-us/useradminlib_cloud/apigatewayag_cloud/yoo1513709963792.html

For an explicit inbound-only test with five fixed labels, configure `SMARTCOUNT_OPERATOR_SELECTION=true` and `SMARTCOUNT_READ_ONLY=true`. The identity endpoint is not called and can be left unset. The operator then selects Operator 1–5, then warehouse, using the OAuth session’s delegated token to check warehouse access. Only one active test operator is allowed; sign out before starting another. Labels are test display labels, not authenticated users; reservations belong to unique sessions and cannot resume after sign-out. The mode cannot send WMS results.

## 3. WMS task pull
The supplied SCE-WM-REST-API.json specifies `POST /{warehouse}/tasks/list`, returning TaskDetailDTO[]. Set `WMS_BASE_URL` to the approved gateway suite prefix, before the warehouse path. Typically the suffix is `/WM/wmwebservice_rest`. The previously used tenant URL and credentials are not included in this repository.
`WMS_WAREHOUSES=wmwhse5` is an example allowlist. Use a comma-separated list of approved actual codes. The user selects a warehouse after authentication. `WMS_WAREHOUSE` is a legacy single-code fallback. Task queues and reservations remain separate per warehouse. If the tenant requires a full database name such as `TENANT_SCE_PRD_0_wmwhse5` in the task-list URL, set `WMS_WAREHOUSE_API_PREFIX=TENANT_SCE_PRD_0_` (including the trailing underscore). Keep the allowlist and response `whseid` as short warehouse codes. Leave the prefix unset for endpoints that accept short codes. Verify the prefix against the tenant warehouse master and a successful API request.

Request:
```json
{"tasktype":"CC","status":"0"}
```
The app validates task key, pending status, CC type, warehouse, location and LPN. Rows with missing, null, empty or whitespace-only `fromid` (From LPN) are excluded on the server after the WMS response; location-only counts are not imported. The API must return the complete eligible list (not a silently truncated page); current tested cap is 5,000 task rows. Test pagination/limits with the tenant. The app does not make any WMS status change at pull.

## 4. Inbound-only testing (default)
Set `SMARTCOUNT_READ_ONLY=true`. `WMS_RESULT_URL` is unused and can be left empty. Count and recount results are simulated in RAM, clearly marked not posted. No WMS result is transmitted.

## 5. Matched-only outbound via approved receiver
After confirming the receiver contract in DEM, set `SMARTCOUNT_READ_ONLY=false`, `SMARTCOUNT_MATCHED_ONLY=true`, and `WMS_RESULT_URL` to the approved receiver. Exact membership of all eligible nonblank LPN tasks is required, including no missing/found/movements. A variance defers the whole location locally: no partial task submission, LOSTCASE adjustment, or unknown-LPN transaction. A fresh pull may fetch those tasks again. The receiver must revalidate current WMS tasks and the delegated operator.

## 6. WMS final submission via approved receiver
`WMS_RESULT_URL` must be an approved **location-level HTTPS receiver** via ION API Gateway/custom WMS endpoint. It must execute the actual WMS transaction under delegated operator authorization. The original receiver integration sent a location.completed event to a Postman mock. The optional direct DEM pilot in section 8 now supports the confirmed matched-task procedures, but those procedures are not evidence for missing/extra/unknown LPN movements. The app therefore does **not** guess those actions or call procedures with fabricated quantities.

Request example (fictional task IDs / LPNs):
```json
{
  "event": "location.completed",
  "event_id": "stable-sha256-event-id",
  "warehouse": "wmwhse5",
  "operator": {"subject":"stable-infor-identity-guid","username":"operator.name"},
  "count": 2,
  "tasks": [
    {"taskdetailkey":"T1","fromloc":"AR001","fromid":"L1","tasktype":"CC","status":"0","sku":"SK001","storerkey":"TEST","lot":"LOT1","uom":"6","packkey":"1-20","qty":"10","editdate":"","whseid":"wmwhse5"},
    {"taskdetailkey":"T2","fromloc":"AR001","fromid":"L2","tasktype":"CC","status":"0","sku":"SK001","storerkey":"TEST","lot":"LOT1","uom":"6","packkey":"1-20","qty":"10","editdate":"","whseid":"wmwhse5"}
  ],
  "location": "AR001",
  "attempts": 2,
  "counted": ["L1"],
  "missing": ["L2"],
  "found": {},
  "moves": [{"kind":"MISSING","id":"L2","source":"AR001","target":"LOSTCASE","locked":true}],
  "history": [
    {"scans":["L1"],"quantities":{},"missing":["L2"],"extra":[]},
    {"scans":["L1"],"quantities":{},"missing":["L2"],"extra":[]}
  ],
  "batch_ids": [1]
}
```
Source task qty is metadata only, not operator counted qty. The receiver must derive the correct WMS operation or reject the event if unsupported. It must verify the actual token identity against operator fields, enforce warehouse permissions, reconcile current task and LPN state including changed/new tasks, safely handle missing/extra/unknown/LOSTCASE, atomically complete the relevant location or support reliable reconciliation, and persist idempotency in WMS/integration infrastructure (not in SmartCount). Use `Idempotency-Key` header and matching `event_id`.

Only after the complete WMS transaction has committed, return:
```json
{"event_id":"stable-sha256-event-id","accepted":true}
```
An HTTP 200 alone is not accepted. If the outcome is unclear, retry using the same event ID and reconcile before counting again. Never point this at a generic REST API merely to make the app report success.

## 7. Pilot acceptance
Use DEM/test WMS only at first. Test with the real delegated operator, including permissions, expired session, 3 simultaneous claims, exact match, consecutive recounts, fourth-pass final, missing to LOSTCASE, recovered LPN, extra known, extra unknown, all-blank LPN response, mixed valid/blank LPN response, duplicate task pull, delayed acknowledgement, response lost after commit, and restart/recovery. Verify WMS task status/inventory/history after each. Avoid native RF on the same tasks during the pilot.

## 8. Direct DEM procedure pilot (optional, not production)
Manual DEM validation confirmed NSPRFTCC01 and NSPRFTCC02 with the same input shape. The direct adapter preserves the original task keys, lot, owner, SKU, location, LPN, pack key, UOM and quantity. Both procedures send an empty caller, as requested for the DEM pilot. They use the delegated OAuth token and must be authorized by the gateway and WMS. The display label is never sent as a caller; actual WMS audit user is not verified in label mode. There is no operator quantity field. Use this only with an approved LPN-presence-only procedure, and only in an isolated DEM warehouse with no simultaneous native RF or inventory changes.

Start with the existing inbound-only settings untouched. Before enabling the pilot, verify:
- Confirm the two procedures accept an empty caller and enforce the delegated OAuth permissions. Explicitly approve INFOR_ALLOW_ALL_AUTHENTICATED=true for this restricted DEM pilot. Fixed labels do not assert or verify actual WMS usernames. Outside label mode, the existing verified identity contract remains required.
- GET /{warehouse}/inventory/{lot}/{loc}/{id} returns the LotxLocxIDDTO fields lot, loc, id, sku, storerkey, whseid, qty matching the original task and verified current stock. Full database-name prefix applies to every warehouse endpoint.
- GET /{warehouse}/tasks/{taskdetailkey} returns the original pending task. After successful posting, verify the task is no longer pending. WMS_COMPLETED_TASK_STATUS is optional; if configured, the adapter additionally checks that exact status.
- NSPRFTCC01 resultSet matches documented sample fields loc/uom/PackKey/Qty; NSPRFTCC02 resultSet returns taskkey. Verify the Cycle Count and Cycle Count Detail records in WMS.

Only when the above checks are confirmed and approved, set SMARTCOUNT_DIRECT_WMS_PILOT=true, SMARTCOUNT_READ_ONLY=false, SMARTCOUNT_MATCHED_ONLY=true, SMARTCOUNT_OPERATOR_SELECTION=true and INFOR_ALLOW_ALL_AUTHENTICATED=true. INFOR_IDENTITY_URL and WMS_COMPLETED_TASK_STATUS are not required in this label mode. Only one label can be active, and the underlying OAuth session must have WMS permission. WMS_RESULT_URL is not used in direct mode. Keep previously configured warehouse prefix/allowlist unchanged.

The adapter re-pulls and compares the pending nonblank-LPN tasks at the location, checks current inventory quantity equals original positive task quantity, verifies task identity and inventory again before each write, verifies both procedure acknowledgements, ensures the posted task is no longer pending, optionally checks configured completed task status, and confirms inventory quantity remains unchanged. Missing/unknown/extra LPN variance never posts. Duplicate tasks for the same inventory identity or missing metadata are blocked. The two procedures do not provide a proven atomic, idempotent transaction across multiple tasks. The adapter stops on any ambiguous result after a write and does not repeat an attempted task in the current process. A partial location can have completed WMS tasks; review each task and count-detail record manually. Do not restart/redeploy or clear the queue until any unresolved result is reconciled. After a crash, reconcile the WMS task and CC records before restarting counting. These are DEM pilot limitations; production requires a server-side transactional/reconciliation design with durable idempotency, not a volatile set. No automatic LOSTCASE or unknown LPN action is added.
