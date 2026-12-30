# Azure App Service deployment

1. Create a Linux Azure App Service using Python 3.12, with exactly **one** running instance. Use a private GitHub repo and approved Azure subscription.
2. In App Service → Deployment Center, select GitHub, authorize the organization/repository, choose main, and configure deployment. Review the generated workflow; credentials belong in GitHub secrets or preferably Azure federated identity (OIDC), never the repo. CI workflow included in this package is tests only.
3. Set build automation `SCM_DO_BUILD_DURING_DEPLOYMENT=true` when using source deployment so requirements are installed (or use a workflow that builds the artifact).
4. App Service configuration → Startup Command:
   ```sh
   sh startup.sh
   ```
   It starts uvicorn with one worker, host 0.0.0.0, port 8000 by default, and disables application access logs.
5. Add environment variables listed in `.env.example` with actual tenant-specific values. Inbound-only testing is the default: set SMARTCOUNT_READ_ONLY=true and omit WMS_RESULT_URL. Set WMS_WAREHOUSES to a comma-separated approved warehouse-code list. If your WMS API requires a full database name, also configure the optional WMS_WAREHOUSE_API_PREFIX including its trailing underscore. Missing setting names are logged privately at startup; health deliberately exposes no configuration details. Set `INFOR_CLIENT_SECRET` through a protected App Service setting or Key Vault reference. Never commit a filled .env or .ionapi file.
6. Enable HTTPS Only. Ensure all operator traffic reaches the same single worker; disable autoscaling, overlapping production slots, and multiple instances. Do not configure App Service Authentication in a way that blocks the delegated Infor auth callback. Application implements its own authorized OAuth flow.
7. Restart when no active counts exist. Visit `/health`; 200 means configuration fields have been supplied, not that live SSO or WMS has been certified. Then open the application from Infor OS and execute the test plan.
8. For in-portal embedding, set `INFOR_PORTAL_ORIGIN` to exactly your approved HTTPS Infor portal origin and review iframe/browser third-party cookie policy with your tenant administrator. New Window is the supported initial setup; no arbitrary URL identities. SSO callbacks and secure SameSite=Lax cookies are designed for top-level navigation.
9. Avoid logging credentials, authorization codes, session identifiers or count payloads in Azure diagnostics. Platform access logging and retention require separate review. No business records are written to files or database by the app.

Microsoft reference: https://learn.microsoft.com/azure/app-service/quickstart-python and https://learn.microsoft.com/azure/developer/python/configure-python-web-app-on-app-service

## Availability limitations
Server RAM is not durable. Azure deployments, infrastructure maintenance or a restart can terminate active user sessions and lose unsubmitted counts. An uncertain WMS submission after restart must be reconciled against authoritative WMS before counting again. Without WMS-side task reservation/idempotency, scaling or parallel native RF is unsafe. A running instance count of one reduces app collisions, but cannot prevent all overlapping instances during infrastructure events; production requires WMS-side concurrency enforcement.

No database, storage account, SQL connection string, Redis, or Azure resources are required/created by this source.

For the optional direct DEM outbound pilot, follow the prerequisites and explicit opt-in in docs/INFOR.md section 8. Keep it disabled until all pilot checks are satisfied. Do not configure a generic receiver URL for direct mode.
