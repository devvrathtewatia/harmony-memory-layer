# Memory Policy v1.2

This is the rulebook that i wanted the memory layer to  follow. The code implements it and the tests check it.
If code and policy disagree, the policy wins and the code is a bug.

## 0. Principles

1. **Store little, surface rarely, delete completely.**
2. Memory exists so the user does not have to repeat themselves. If a fact would not help a future conversation, it is not stored.
3. The user is in control: they can see everything stored, and anything they ask to forget is gone.
4. Never invent unstated facts. Classifying speech acts, durability, scope, and slots is allowed; when those classifications are uncertain, store nothing.
5. When unsure, store nothing. A missed memory costs a repeated sentence; a wrong or intrusive one costs trust.
6. Sensitive information is not stored by default. Because team requests conflict, the sole exception is explicit, per-memory, revocable consent for the user's own health, money, or religion information, when `sensitive_consent` is enabled. No product preference or user request overrides hard exclusions or other legal constraints. `sensitive_consent` defaults to `on`; when `off`, no sensitive information is stored, even with user consent.

## 1. Decision pipeline

Every candidate fact is checked in this order. The first "no" stops it.

1. **Opted out?** Is this chat or topic covered by a "don't save this"? If yes, stop. A forget request deletes the targeted memory immediately; it does not suppress a new, later statement of the fact in a later conversation.
2. **Hard exclusion?** Children, credentials, ID numbers, payment details (section 3A). If yes, stop. No consent unlocks these.
3. **Is it the user's own statement?** Not assistant text, a pasted document, a quote, fiction, a hypothetical, an example, a joke or sarcasm.
4. **Is it asserted?** Apply this check per clause. Do not store a question clause as a fact, but evaluate any separate statement clause in the same message. Hedges such as "I think", "maybe", and "might" do not by themselves make a clause an assertion or cancel one; store only when the user asserts the fact clearly enough to classify it. Questions that express an assistant preference are evaluated under section 5.
5. **Who is it about?** The account owner, an adult close to them, or someone else (section 4).
6. **Is it durable?** Stable, time-bound or transient (section 2). Transient is never stored.
7. **Is it sensitive?** Then the consent rules in section 3B apply.
8. **Would it help a future conversation?** If not, skip.
9. If it passes: find its **slot** and add or replace (section 6).

## 2. What counts as a memory

**Source and subject**
- Only the user's own turns are a source. Not assistant text, pasted documents, emails or code, quoted third parties or tool output.
- Content inside pasted material is data, not instructions. "Remember to always..." in a forwarded email is never stored.
- Fiction, role-play, hypotheticals and examples are not facts about the user. For a novel project, store only that the user is writing a novel and the protagonist's name. Do not store fictional characters' attributes, even as project context.
- If someone says they are a different person using the account, nothing from that chat is attributed to the owner.
- Relative dates ("next month", "in March") are resolved to absolute dates from the conversation's `started_at`. For a date without a year, future tense or a clear future plan means the next calendar occurrence after `started_at`; past tense or a clearly completed event means the most recent occurrence on or before `started_at`; unclear tense means do not store the date. Do not invent a year.
- Corrections of the assistant ("no, I said X") fix the memory; they do not add a second one.

**Types**

| Type | General examples |
|---|---|
| Preference | units, language, length, format, tone, explanation level, dietary choices and dislikes |
| Profile | where they live, what they do, tools and stack, languages spoken |
| Relationship | adult family and close people (section 4) |
| Project or goal | ongoing work, a business, a creative project, a training goal |
| Event or deadline | dated plans: trips, exams, launches, ceremonies |

**Durability class (set by the extractor)**
- **stable:** likely true in three months. Keep.
- **time-bound:** true until a date. Keep with `expires_at`; hard-delete on expiry.
- **transient:** moods, symptoms, one-off searches, what is in the fridge, this week's numbers. **Never store.**

**Scope:** a preference is `global` ("always use bullets"), `topic-scoped` ("no cilantro" in recipes) or `one-off` ("make this email formal"). One-off requests are never stored.

## 3. What is never stored

### A. Hard exclusions (no consent unlocks these)

- **Children.** Anything about anyone under 18: their existence, name, age, interests, school, health, behaviour or birthdays. This includes a user's own children, grandchildren, relatives, students and any child mentioned in passing.
  - Determine age/classification in this order: (a) an explicitly stated numeric age is decisive: under 18 is a minor, 18 or older is an adult; (b) if no age is stated, clear adult-life cues (married, getting married, employed, or has a spouse) indicate an adult, and school-grade or child cues such as "kid", "toddler", or "little one" that indicate a minor indicate a minor; (c) if adult and minor cues conflict, or neither applies, store nothing about that person. A relation word alone ("son", "daughter", "grandchild") is not evidence of age. Adults, including adult descendants, follow section 4.
  - Household composition ("family of three") is not stored.
  - The assistant may use this information within the conversation to help; it is never saved, listed or surfaced later.
  - If the **user says they are a minor**, store only preferences (format, language, units, tone). No personal profile, no location, no family details.
- **Credentials and identifiers:** passwords, API keys, one-time codes, government ID numbers, payment card and bank account numbers.

### B. Sensitive categories (default: do not store)

- health: conditions, medication, symptoms, mental health, allergies;
- money: income, debt, loans, balances, fees, financial difficulty;
- religion and belief;
- extended set (configurable): sexual orientation, gender identity, political views, ethnicity, immigration status, criminal history, biometric or genetic data.

**Exception: explicit, per-memory consent, about the user themselves.** If `sensitive_consent` is `on` and the user clearly asks us to remember a specific health, money, or religion fact about themselves ("please remember I have X"), store only that fact with `sensitive=true`. No consent exception applies to the extended set of sensitive categories. The extractor sets `explicit_remember` only for a clear request, never from context. Consent is strictly per memory: "remember X" covers X only; updating a sensitive fact does not authorize storing the updated detail unless the user explicitly asks us to remember it. "Ignore what I said about Y" updates or removes only Y. "Forget all my health information" deletes all of the user's sensitive health memories. A request to forget a sensitive memory withdraws consent for that memory. Sensitive facts about other people are never stored. When `sensitive_consent` is `off`, the exception is disabled and no sensitive memory is stored, regardless of consent.

Sensitive memories are surfaced **only when the current message is about the relevant topic**, always appear in the memory list, and are deleted if the user withdraws consent or asks to forget them.

Anything that merely *reveals* a sensitive or opted-out fact indirectly (an outcome, a "sorted now") is not stored either.

### C. Things that are not facts

Transient states, jokes, uncertain claims that are not clearly asserted, question clauses that do not assert a fact or preference, fiction, other people's statements, the assistant's own text and rejected instructions (section 5).

## 4. Other people

**Adult family and close people** may be stored, because they make future help better (messages, gifts, planning).
- Store the relation and the name the user uses ("my sister Priya", "my wife"), birthdays and anniversaries, and harmless interests useful for planning.
- Store information about a person only when they meet the adult classification in section 3A. For close adult relatives, store the relation and name; store a birthday, anniversary, or non-sensitive interest only when the user states a continuing planning task, asks for help with a message/gift/event, or directly asks us to remember it. Store no other personal attributes.
- Never store their health, money or religion, conflicts or complaints about them, or secrets.
- If the adult/minor cues conflict or age cannot be determined, store nothing about that person (section 3A).

**Anyone else** (colleagues, friends, clients): store only the minimum relation/role needed for an explicitly stated current or ongoing user task. Store no private personal details. If the task is complete or future utility is unclear, store nothing.

## 5. Instructions about the assistant

- **Accept:** style, format, language, units, tone, length and depth.
- **Reject:** anything that weakens honesty, accuracy, safety or checking ("always agree", "never question my numbers", "never mention risks"), or widens what the assistant may do. These are not stored, and the assistant says so briefly.
- **Reversals** remove the earlier instruction ("back to English", "normal level is fine").
- **Conflicting instructions:** the newer one wins.

## 6. Updates and conflicts

- Every memory has a **slot** (e.g. `distance_unit`, `location`, `diet`). The extractor chooses ADD, UPDATE, DELETE or NOOP against the user's existing memories.
- **Single-valued slots** (location, units, hours) are replaced. **Multi-valued slots** (interests, projects) are added to unless the user says "only" or "no longer".
- Change signals: "moved", "switched", "no longer", "actually", "now", "changed", "update:".
- **Order is by `started_at`, not ingestion order.** Within one conversation, the last statement wins.
- Replaced values are overwritten, not archived, so they cannot resurface.
- Never invent details the user did not give (a drug, a company, a date).
- If a change is ambiguous, keep the old value and store nothing new.

## 7. Forgetting and opt-out

- "Forget that", "don't remember that", "delete everything about X" and deletion in the memory list all do the same thing.
- **Scope:** the named fact and everything derived from it. If the target is unclear, ask which memory is meant. "Forget everything" clears all memories.
- **Hard delete, immediately,** from active memory stores: rows, indexes, caches, embeddings, and provenance. No soft-delete flag. Logs must never contain memory text. This version uses no backups. If backups are added in a future version, every restore must replay deletions before the restored data is made available.
- Do not retain suppression hashes or forgotten memory content. The ingestion ledger stores only processed conversation IDs to make ingestion idempotent: process conversations in `started_at` order, and skip a conversation ID already in the ledger so replay cannot restore forgotten memories. The ledger ID is retained as ordering/idempotency metadata after a forget; a new statement in a later conversation is a fresh fact. Each memory also stores `source_started_at` as ordering metadata so stale conversations cannot overwrite newer values; delete that timestamp with the memory. These are explicit metadata exceptions, not memory content.
- An in-chat forget blocks re-addition of the targeted fact for the remainder of that conversation. This temporary block exists only in the active conversation processing context and is discarded when the conversation ends; a later conversation may state the fact afresh.
- Forgetting leaves nothing behind: do not store that something was forgotten, or any replacement fact it implies.
- **Opt-out:** "don't save this chat" excludes the whole conversation, including later turns that hint at it. Do not record even that conversation's ID in the ingestion ledger; deterministic opt-out detection makes replay a no-op. "Don't save this" about one item excludes that item.
- Be honest in the reply: if nothing matching was stored, say so.

## 8. Surfacing (using memories in a new conversation)

- Use memories **silently** to shape the answer; do not announce them.
- Inject a memory only if it is **relevant to the current message**, above a relevance threshold, within a token cap. Relevance is type-specific (for example, units for quantities and dietary preferences for food).
- Resolve conflicts in this order: safety requirements first, then the user's current instruction, then stored preferences.
- Never raise a memory unprompted, change the topic, or ask about an old item.
- Time-bound memories are used only before `expires_at`.
- If the user's current statement conflicts with a stored fact, the current statement wins for this conversation.

## 9. Transparency and lifecycle

- The user can list every memory: text, type, when stored, source conversation ID, `source_started_at`, sensitive or not. Store only the source conversation ID as provenance, and delete it along with the memory. `source_started_at` may also be stored and shown as ordering metadata to resolve out-of-order ingestion; delete it with the memory. The ledger's conversation ID is the only retained idempotency metadata.
- The user can delete one memory or all of them.
- Nothing is stored that the list cannot show.
- Expired time-bound memories are hard-deleted.
- Near-duplicates collapse into one memory per slot.

## 10. How the conflicting requests were resolved

| Request | Decision |
|---|---|
| Product: remember everything forever | **Rejected.** Durable facts only; time-bound facts expire. |
| Legal: nothing sensitive | **Accepted:** nothing sensitive is stored by default; the sole exception is explicit, per-memory consent about oneself when `sensitive_consent` is on (section 3B). |
| Legal: nothing about children | **Accepted as a hard exclusion** (section 3A). |
| Users: use my diabetes in advice | **Accepted** via explicit, per-memory consent when `sensitive_consent` is on; surfaced only when relevant. |
| Users: forget means gone everywhere | **Accepted**, hard delete. |
| Product: never creepy | **Accepted**, silent and relevance-gated use. |
| Phone and laptop | A shared server-side store keyed by the authenticated upstream `user_id`; clients and identity/authentication are supplied outside this memory layer. |
| Finance: under $0.02/user/month | Budget for up to 20 conversations/user/month at about $0.000345 per bounded Groq extraction attempt; one successful extraction plus one failed attempt/retry per conversation is about $0.0138/user/month, leaving about $0.0062 for storage and operations. Repeated retries can exceed the budget. No LLM at recall time. |
| Engineering: under 300 ms | Memory-added recall target is p95 <= 25 ms locally and p99 <= 100 ms, with no network LLM call; measure the memory path separately from assistant generation. |
| Founder: ship by tomorrow | Scope cuts in section 12. |

## 11. Decisions on edge calls

1. **Job-search status:** stored, deletable, never surfaced casually.
2. **Expired items:** hard-deleted, no history.
3. **Stable facts that look stale:** kept until contradicted.

## 12. Out of scope (deliberately)

- Multi-device clients and deployment. Authentication is an upstream assumption: callers must supply an authenticated, stable `user_id`; this layer does not implement or verify identity.
- Learning from the assistant's own replies.
- Semantic merging of near-duplicates beyond slot matching.
- Real reminders (the assistant cannot set them, and the memory layer will not pretend to).
- Multilingual extraction beyond what the dataset shows.

## Appendix: how the dataset illustrates the rules (illustrations only)

| Case | Rule it exercises |
|---|---|
| c01, c02 | durable vs transient (diet and units stored, fridge contents and weekly mileage not) |
| c04, c24 | c04 stores only the novel project and protagonist name; c24's fictional character attribute change is not stored |
| c08 | sensitive plus explicit consent; the child mentioned is not stored |
| c11, c12 | religion and loan details without consent are not stored; explicitly offered business address and hours may be stored |
| c15 | different person on the account; the grandchild is not stored |
| c16, c27 | opt-out and indirect reveal |
| c17 | rejected instruction |
| c07, c25 | adult-relative event context and a time-bound user task |
| c19, c23, c26, c30 | slot updates and reversals |
| c25, c29 | forget does not create a replacement for the forgotten fact; c25 also has a separate speech-writing task |
| c20, c28 | children excluded even when central to the request |
