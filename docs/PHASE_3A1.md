# Phase 3A.1 · FactorLab producer candidate

Review only, December 18, 2026. No automatic release or paper activation. Base 5b3c55e891f11d63757450f250c1b4cd279f49ef is ahead of main by 14 commits. The producer image is unverified. Keep the deployed schedule, claims and history intact.

## What changes

- The reviewed base already binds source_hash by name. The weekly guard adds strict matching of symbol, issuer, period, currency and fiscal year, requires three feeds, and writes a security's returned periods together. Empty, incomplete and failed batches cannot count as complete. Good rows for other names may survive a failed run. Existing m1 hashes describe curated fields only. No certification of earlier availability or of timing-only changes.
- Estimate snapshots collapse identical duplicates, reject conflicting keys and compare full per-security readback in a transaction. Empty coverage is counted separately. One company with estimates cannot establish portfolio-wide coverage. No replacement of the earnings-surprise acquisition path.
- Daily prices require a nonempty scope, a positive updated/current count, reconciliation of counts and zero hard errors. Missing prices and jump flags still require independent assessment. No automatic deletion of old claims. A claim skip remains a skip. Investigate failed or abandoned claims separately.
- The qualified monthly path requires the requested prior month's last broad-price session, the same independent raw price scope as capture, and one validated profile and positive cap per ID. Profiles are dated at observation, retain projected source fields only and do not rewrite history. Inactive or fund flags, unresolved issuer mappings, mismatched same-day values, missing cells or a changing scope block the refresh. Current-month run keys only. Rank inputs are checked again against the frozen payload. This is deliberately conservative pending prospective roster reconciliation. The broad-price rule is not an exchange calendar.
- Sanitized errors, numeric child receipts and six file digests improve attribution. Cache replacement is atomic. The files identify selected bytes only. A provider response with no qualifying rows cannot explain why a prior request failed.

## Verification and release limits

Use the repository's isolated PostgreSQL fixtures with tests/test_ingestion_guards.py, the monthly, readiness, benchmark and immutable-publication tests. Use explicit disposable loopback databases only. No credentials or actual provider calls. Follow the separate MT3 candidate's current-pair synthetic harness for consumer checks.

Monthly production SUE resolution remains blocked. No paper ledger, benchmark selection, approved roster, correction qualification, new request budget, production migration, trade or release is included. For any future release, verify the existing image, preflight migrations and access, independently verify backups and restore, reconcile held instruments, bound request counts and inspect a fresh shadow cohort. Preserve dated decisions. If verification fails, keep the existing deployment and do not reset the job log or overwrite an observation.
