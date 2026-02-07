### Summary
The security review found multiple high‑risk issues centered on unauthenticated API routes that use the Supabase service role and trust client‑provided IDs. These issues enable data exposure, unauthorized writes, impersonation, and email abuse. There is also a stored XSS risk in the comments UI and several endpoints that become publicly accessible if `CRON_SECRET` is missing. Addressing these findings will significantly reduce your attack surface.

### Findings

Name: Unauthenticated Service‑Role API Endpoints
Location/Context: `src/app/api/comments/route.ts`, `src/app/api/peer-review/route.ts`, `src/app/api/tutor-session/route.ts`, `src/app/api/email/intel-notification/route.ts`, `src/app/api/register/route.ts`
Severity: Critical
Description: These routes use the Supabase service key but do not require authentication or authorization. This bypasses RLS and allows any caller to read or modify sensitive data. For example, anyone can fetch peer reviews (including `readme_content`), create/edit/delete comments, submit or skip peer reviews, log tutor sessions for any participant, trigger bulk email notifications, and create approved participant records.
Impact: Full read/write access to protected tables, data tampering, impersonation, spam/email abuse, and potential privacy violations.
Recommended Mitigation:
- Require authentication for all state‑changing routes and for any route that returns non‑public data.
- Use `createServerSupabaseClient()` for read paths where RLS is intended.
- Restrict service role usage to trusted server‑side workflows with explicit authorization checks.
- Add role checks for admin/mentor actions.
- For registration, add verification (email confirmation, invite code, or admin approval) and avoid “approved” defaults without validation.

Name: IDOR / Impersonation via Client‑Supplied IDs
Location/Context: `src/app/api/comments/route.ts`, `src/app/api/tutor-session/route.ts`, `src/app/api/peer-review/route.ts`
Severity: High
Description: The API trusts `author_id`, `participant_id`, and `peer_review_id` from the client without verifying they belong to the authenticated user. This enables any user (or unauthenticated caller) to act on behalf of others.
Impact: Unauthorized edits/deletes of comments, fraudulent tutor session logs, and peer‑review manipulation.
Recommended Mitigation:
- Require authentication, derive user identity from the session, and enforce ownership in the API.
- Validate that the authenticated user’s participant ID matches the target ID (or is admin).
- Remove `author_id`/`participant_id` from client payloads where possible.

Name: Stored XSS in Comments Rendering
Location/Context: `src/components/SubmissionComments.tsx` (`renderMarkdown` uses `dangerouslySetInnerHTML` without sanitization)
Severity: High
Description: User‑generated comment content is injected into the DOM without sanitization. Any HTML in comments is rendered as‑is, enabling script execution.
Impact: Account takeover via session theft, data exfiltration, and defacement.
Recommended Mitigation:
- Sanitize HTML output (e.g., `rehype-sanitize` with `react-markdown`, or DOMPurify).
- Or escape user content and avoid `dangerouslySetInnerHTML`.
- Add tests for common XSS payloads.

Name: Cron Endpoints Open When `CRON_SECRET` Missing
Location/Context: `src/app/api/cron/*/route.ts`, `src/app/api/email/intel-notification/route.ts` (GET)
Severity: High
Description: Cron endpoints only enforce auth if `CRON_SECRET` is set. If missing, these routes become publicly callable and can trigger bulk email sending and data updates.
Impact: Unauthorized email spam, data changes, and operational abuse.
Recommended Mitigation:
- Fail closed when `CRON_SECRET` is missing.
- Enforce a required secret or use platform‑provided cron auth headers.
- Add monitoring/alerts for unauthorized cron access.

Name: Service Role Client Defined in Shared Module
Location/Context: `src/lib/supabase.ts`
Severity: Medium
Description: The service‑role client is exported from a general module that could be imported into client code in the future. This raises the risk of accidentally bundling a privileged key.
Impact: Potential exposure of service role key to the browser build.
Recommended Mitigation:
- Move service‑role creation to a server‑only module (e.g., `src/lib/server/supabase-admin.ts`).
- Add `import 'server-only'` to prevent client bundling.
- Add lint or build checks to block service‑role imports in client components.

Name: Webhook Secret Missing Handling + Unbounded README Fetch
Location/Context: `src/app/api/webhook/github/route.ts`
Severity: Medium
Description: If `GITHUB_WEBHOOK_SECRET` is missing, verification fails unpredictably instead of failing closed. The README fetch has no timeout or size limit, which can be abused for DoS or resource exhaustion.
Impact: Denial of service, reduced assurance of webhook integrity in misconfigured environments.
Recommended Mitigation:
- Validate `GITHUB_WEBHOOK_SECRET` at startup and return 503 if missing.
- Add a fetch timeout and maximum response size for README downloads.
- Consider verifying GitHub delivery IDs to prevent replay.

Name: In‑Memory Rate Limiting in Serverless Environments
Location/Context: `src/middleware.ts`
Severity: Low
Description: Rate limiting is in‑memory and per‑instance; it does not protect across multiple serverless instances.
Impact: Reduced effectiveness of rate limiting under load or attack.
Recommended Mitigation:
- Use a centralized store (Redis/KV) or platform rate‑limiting.

### Verification Steps
1. Attempt unauthenticated calls to `/api/comments`, `/api/peer-review`, `/api/tutor-session`, and confirm they now return 401/403.
2. Verify that authenticated users cannot submit or edit comments on behalf of others.
3. Inject a basic XSS payload into comments (e.g., `<img src=x onerror=alert(1)>`) and confirm it is rendered safely.
4. Temporarily unset `CRON_SECRET` and verify cron endpoints return 401/503 instead of executing.
5. Confirm no client bundles include the service role key by searching build artifacts for `SUPABASE_SERVICE_KEY`.
6. Test webhook with missing `GITHUB_WEBHOOK_SECRET` and verify a safe error response.
