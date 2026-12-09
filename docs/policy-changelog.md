# Policy changelog

| Finding ID | Section edited | Summary |
|---|---|---|
| F1 | 0, 3B, 10 | Set sensitive storage to default-deny, with explicit, per-memory consent as the sole allowed exception and a `sensitive_consent` flag that defaults on. |
| F2 | 3B | Defined consent as per-memory, specified grant/update/delete scope, and prohibited storing an updated sensitive detail without renewed explicit consent. |
| F3 | 1, 7, 9 | Removed suppression hashes, specified processed-conversation idempotency, named active stores and provenance for deletion, prohibited memory text in logs, and disclosed a 30-day maximum backup retention window. |
| F4 | 3A, 4 | Limited descendant exclusion to minors, defined age-cue precedence, and made clear that relation words alone do not establish minority. |
| F5 | 0, 1, 2, 3C | Clarified that “never infer” prohibits inventing facts; made assertion evaluation clause-level and distinguished questions from preference requests. |
| F6 | 2 | Resolved dates without a year to the next calendar occurrence after `started_at`. |
| F8 | 8 | Made relevance type-specific and set precedence to safety, current user instruction, then stored preference. |
| F12 | 9 | Limited provenance to source conversation ID and required its deletion with the memory. |

## Contradictions found on reread

- **F3 / section 7:** The policy says forgetting deletes immediately from every active store, but permits deleted data to remain in backups for up to 30 days. “Gone everywhere, straight away” therefore applies only to active stores; backup copies persist temporarily. The backup window should be reconciled with that promise before implementation.
- **F3 / section 7:** The policy prohibits retaining user-derived memory data after forget while retaining processed conversation IDs as ingestion metadata. These IDs may still be linkable to a user or a forgotten conversation; if they count as user-derived data, this exception conflicts with the no-retention rule. The distinction needs a storage/data model definition.
- **F6 / section 2:** Resolving a date without a year to its next calendar occurrence can select a date after the actual intended event when the user meant a past occurrence. The policy now directs this resolution as requested, but this remains an ambiguity in user intent.
- **F1 / sections 0 and 3B:** Principle 6 says no request overrides “other legal constraints,” while the sensitive exception is expressly a response to a conflict with the Legal request. This is consistent only if that request is understood as a team constraint that permits the stated exception, rather than an independently binding legal obligation.
