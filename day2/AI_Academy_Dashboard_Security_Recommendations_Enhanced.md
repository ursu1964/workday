AI Academy Dashboard – Security Review (Enhanced)
====================================================

Summary
-------
This report reviews the AI Academy Dashboard codebase against the AI security vulnerability analysis guidance, focusing on secure-by-default controls, data handling, authorization boundaries, and AI-specific risk areas.

Findings
--------
1. Path traversal risk via unsanitized role when reading local content  [High]
   Location/Context: src/app/api/content/day/[id]/route.ts (getLocalContent)
   Evidence: line ~144
   Snippet:
       } else if (phase === 'role-specific') {
         // Role-specific: 02-Role-Tracks/{Role}/Week-XX/Day-XX/
         const role = userRole || 'FDE'; // Default to FDE if no role specified
         const week = getWeekForDay(day);
         const dayFolder = `Day-${formatDay(day)}`;
   Description: The API builds filesystem paths using a role string derived from the participant record. If an attacker can influence the stored role value (or if future code allows user-controlled roles), the constructed path could escape the intended directory via '../' sequences.
   Impact: Potential unauthorized file read from the server filesystem in development/self-hosted deployments; may expose secrets, source code, or system files.
   Recommended Mitigation: Validate/normalize role against a strict allowlist (enum) before using it in path.join. Additionally, enforce that the resolved path stays within the intended base directory (path containment check).
   Code-level fix example:
     // Define an allowlist for roles used in filesystem paths
     const ALLOWED_ROLES = new Set(['AI-PM','FDE','AI-SE','AI-DA','AI-DS','AI-SEC','AI-FE']);
     
     function safeRole(input: unknown): string {
       const role = typeof input === 'string' ? input : '';
       return ALLOWED_ROLES.has(role) ? role : 'FDE';
     }
     
     // After building rolePath, enforce containment
     import path from 'path';
     function assertContained(baseDir: string, candidate: string) {
       const resolvedBase = path.resolve(baseDir) + path.sep;
       const resolvedCandidate = path.resolve(candidate);
       if (!resolvedCandidate.startsWith(resolvedBase)) {
         throw new Error('Invalid path');
       }
     }
     
     const role = safeRole(userRole);
     const rolePath = path.join(basePath, role, `Week-${formatDay(week)}`, dayFolder);
     assertContained(basePath, rolePath);
   Verification steps:
     1) Try setting a participant role to '../..' in a test DB and call the endpoint; it should reject.
     2) Add unit tests covering role allowlist and containment.
     3) Confirm endpoint still serves valid content for legitimate roles.

2. Webhook secret non-null assertion can cause 500s and reduce security clarity  [Medium]
   Location/Context: src/app/api/webhook/github/route.ts (verifySignature)
   Evidence: line ~7
   Snippet:
     // Verify GitHub webhook signature
     function verifySignature(payload: string, signature: string): boolean {
       const secret = process.env.GITHUB_WEBHOOK_SECRET!;
       const hmac = crypto.createHmac('sha256', secret);
       const digest = 'sha256=' + hmac.update(payload).digest('hex');
   Description: The code uses a non-null assertion for GITHUB_WEBHOOK_SECRET. If misconfigured, the route may crash or behave unpredictably instead of failing closed with a clear 503/401.
   Impact: Operational instability; could lead to misconfigured environments where webhook verification is effectively broken or errors leak stack traces depending on runtime settings.
   Recommended Mitigation: Fail closed explicitly when the secret is missing; return 503 with minimal info. Also validate required headers are present and reject when absent.
   Code-level fix example:
     function getWebhookSecret(): string | null {
       const s = process.env.GITHUB_WEBHOOK_SECRET;
       return typeof s === 'string' && s.length >= 16 ? s : null;
     }
     
     function verifySignature(payload: string, signature: string): boolean {
       const secret = getWebhookSecret();
       if (!secret) return false; // fail closed
       const hmac = crypto.createHmac('sha256', secret);
       const digest = 'sha256=' + hmac.update(payload).digest('hex');
       try {
         return crypto.timingSafeEqual(Buffer.from(digest), Buffer.from(signature));
       } catch {
         return false;
       }
     }
     
     // In handler:
     const sig = request.headers.get('x-hub-signature-256');
     if (!sig || !verifySignature(rawBody, sig)) {
       return NextResponse.json({ error: 'Invalid signature' }, { status: 401 });
     }
   Verification steps:
     1) Remove GITHUB_WEBHOOK_SECRET in a staging env; webhook should return 401 (or 503 if you choose).
     2) Send a webhook without x-hub-signature-256; it should return 401.
     3) Send a valid signed webhook; it should process normally.

3. Rate limiting uses in-memory store (bypass across instances / restart)  [Medium]
   Location/Context: src/middleware.ts
   Evidence: line ~29
   Snippet:
     
     // ============================================================================
     // In-Memory Rate Limit Store
     // NOTE: In production with multiple instances, use Redis instead
     // ============================================================================
   Description: Rate limiting is implemented in middleware, but it relies on an in-memory Map. In multi-instance deployments (e.g., Vercel), limits can be bypassed by load balancing; restarts also reset counters.
   Impact: Reduced protection against brute force, credential stuffing, and abuse of sensitive endpoints.
   Recommended Mitigation: Use a shared store (Redis/Upstash) keyed by IP+route, or an edge rate limit service. For Vercel, consider Upstash Redis or Vercel KV, and include user ID in key when authenticated.
   Code-level fix example:
     // Example using Upstash Redis (pseudo-code)
     import { Redis } from '@upstash/redis';
     const redis = Redis.fromEnv();
     
     async function checkRateLimit(key: string, windowSec: number, max: number) {
       const now = Date.now();
       const bucket = Math.floor(now / (windowSec * 1000));
       const redisKey = `rl:${key}:${bucket}`;
       const count = await redis.incr(redisKey);
       if (count === 1) await redis.expire(redisKey, windowSec + 5);
       return count <= max;
     }
   Verification steps:
     1) Deploy with 2+ instances; confirm requests are limited consistently.
     2) Restart instance; ensure counters persist within the window.
     3) Validate different endpoints enforce their configured thresholds.

4. Production safety: default APP_URL falls back to http://localhost:3000  [Low]
   Location/Context: src/lib/email.ts
   Evidence: line ~18
   Snippet:
     // Email configuration
     const FROM_EMAIL = process.env.EMAIL_FROM || 'AI Academy <notifications@ai-academy.dev>';
     const APP_URL = process.env.NEXT_PUBLIC_APP_URL || 'http://localhost:3000';
     
     // Email types
   Description: Email templates use NEXT_PUBLIC_APP_URL with a localhost HTTP fallback. If misconfigured in production, emails may contain incorrect or insecure links.
   Impact: Broken links or user confusion; in worst case, could train users to trust non-production URLs.
   Recommended Mitigation: Require NEXT_PUBLIC_APP_URL in production and enforce https scheme. Fail fast at startup or during email send if not set correctly.
   Code-level fix example:
     const isProd = process.env.NODE_ENV === 'production';
     const APP_URL = process.env.NEXT_PUBLIC_APP_URL;
     
     function requireHttpsAppUrl(url?: string) {
       if (!url) {
         if (isProd) throw new Error('NEXT_PUBLIC_APP_URL is required in production');
         return 'http://localhost:3000';
       }
       const u = new URL(url);
       if (isProd && u.protocol !== 'https:') throw new Error('APP URL must be https in production');
       return url;
     }
     
     const SAFE_APP_URL = requireHttpsAppUrl(APP_URL);
   Verification steps:
     1) Run production build without NEXT_PUBLIC_APP_URL → should fail clearly.
     2) Set APP_URL to http://... in prod → should fail.
     3) Confirm emails render correct https links.

STRIDE Threat Modeling
---------------------
System/Assets:
  - Participant accounts and profiles (Supabase Auth + participants table)
  - Admin/mentor panel (review/bulk-review endpoints)
  - GitHub webhook ingestion pipeline
  - Cron routes (deadline reminders, intel release, mastery updates, recognitions)
  - Email notifications (Resend)
  - Content delivery endpoint (day content from local/GitHub/DB)
  - Realtime feeds/leaderboards

Spoofing:
  - Forged admin/mentor requests if JWT/session validation is bypassed or cookies stolen
  - Forged GitHub webhooks if signature verification misconfigured

Tampering:
  - Manipulating submission metadata/ratings via insufficient authorization checks
  - Webhook payload tampering without strong signature validation + replay protection

Repudiation:
  - Insufficient audit logs for admin actions (reviews, role changes, bulk updates)
  - Missing correlation IDs propagated end-to-end

Information Disclosure:
  - Over-broad data returned by API endpoints to unauthenticated users
  - Filesystem reads in content endpoint exposing unintended files (dev/self-hosted)
  - Email/logging containing personal data or internal notes

Denial of Service:
  - API abuse if rate limiting is bypassed in multi-instance deployments
  - Webhook flooding without IP filtering/replay limits

Elevation of Privilege:
  - Broken RBAC allowing non-admin to access admin routes
  - Privilege escalation via role assignment flows or insecure defaults

Deeper AI-Specific Review
-----------------------
- Prompt injection: If/when an AI Tutor or review agent is introduced, enforce system prompt boundaries, tool allowlists, and never allow model outputs to execute code or DB writes without validation/human approval.
- Agent autonomy: Avoid granting the tutor agent direct filesystem/network access; if tools exist, scope them to least privilege and require explicit user confirmation for high-impact actions.
- Tool access: Implement a strict allowlist for tools/actions and validate all tool parameters server-side. Log tool calls with redaction.
- Data leakage: Do not send participant PII, mentor notes, or internal-only content to third-party models unless approved and anonymized. Prefer enterprise accounts and data processing agreements.
- Hallucinations: Never treat model output as authoritative for grading, access control, or policy decisions; keep deterministic rules server-side.
- Model abuse: Add rate limiting and anomaly detection for AI endpoints (prompt length, cost spikes, repeated failures).
