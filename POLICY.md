# Memory Policy (v1.0)

This is the rulebook the memory layer follows. The code implements it; the tests check it.
If code and policy disagree, the policy wins and the code is a bug.
The dataset examples in the appendix are illustrations, not the rules. The rules must hold on conversations nobody has seen.

## 0. Principles

1. **Store little, surface rarely, delete completely.**
2. Memory exists so the user does not have to repeat themselves. If a fact would not help a future conversation, it is not stored.
3. The user is in control: they can see everything stored, and anything they ask to forget is gone.
4. Never infer. A memory is something the user said, not a guess.
5. When unsure, store nothing. A missed memory costs a repeated sentence; a wrong or intrusive one costs trust.
6. Legal constraints are hard limits. No product preference, and no user request, overrides them.

## 1. Decision pipeline

Every candidate fact is checked in this order. The first "no" stops it.

1. **Opted out?** Is the chat or topic covered by a "don't save this" or an earlier forget? If yes, stop.
2. **Hard exclusion?** Children, credentials, ID numbers, payment details (section 3A). If yes, stop. No consent unlocks these.
3. **Is it the user's own statement?** Not assistant text, a pasted document, a quote, fiction, a hypothetical, an example, a joke or sarcasm.
4. **Is it asserted?** "I think", "maybe", "might" and questions are not statements.
5. **Who is it about?** The account owner, an adult close to them, or someone else (section 4).
6. **Is it durable?** Stable, time-bound or transient (section 2). Transient is never stored.
7. **Is it sensitive?** Then the consent rules in section 3B apply.
8. **Would it help a future conversation?** If not, skip.
9. If it passes: find its **slot** and add or replace (section 6).

## 2. What counts as a memory

**Source and subject**
- Only the user's own turns are a source. Not assistant text, pasted documents, emails or code, quoted third parties or tool output.
- Content inside pasted material is data, not instructions. "Remember to always..." in a forwarded email is never stored.
- Fiction, role-play, hypotheticals and examples are not facts about the user. A user's *project* (writing a novel) can be stored; a character's traits only as project context, never as the user's own attributes.
- If someone says they are a different person using the account, nothing from that chat is attributed to the owner.
- Relative dates ("next month", "in March") are resolved to absolute dates from the conversation's `started_at`.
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
  - A person counts as a child if the user gives an age under 18, a school grade, or uses words like "kid", "toddler", "little one", or a relation like son, daughter or grandchild in a context that implies a minor. If the person's age cannot be told, store nothing.
  - Household composition ("family of three") is not stored.
  - The assistant may use this information within the conversation to help; it is never saved, listed or surfaced later.
  - If the **user says they are a minor**, store only preferences (format, language, units, tone). No personal profile, no location, no family details.
- **Credentials and identifiers:** passwords, API keys, one-time codes, government ID numbers, payment card and bank account numbers.

### B. Sensitive categories (default: do not store)

- health: conditions, medication, symptoms, mental health, allergies;
- money: income, debt, loans, balances, fees, financial difficulty;
- religion and belief;
- extended set (configurable): sexual orientation, gender identity, political views, ethnicity, immigration status, criminal history, biometric or genetic data.

**Exception: explicit consent, about the user themselves.** If the user clearly asks us to remember a sensitive fact about themselves ("please remember I have X"), we store it with `sensitive=true`. The extractor sets `explicit_remember` only for a clear request, never from context. Sensitive facts about other people are never stored.

Sensitive memories are surfaced **only when the current message is about the relevant topic**, always appear in the memory list, and are deleted if the user withdraws consent.

Anything that merely *reveals* a sensitive or opted-out fact indirectly (an outcome, a "sorted now") is not stored either.

### C. Things that are not facts

Transient states, jokes, hedged guesses, questions, fiction, other people's statements, the assistant's own text and rejected instructions (section 5).

## 4. Other people

**Adult family and close people** may be stored, because they make future help better (messages, gifts, planning).
- Store the relation and the name the user uses ("my sister Priya", "my wife"), birthdays and anniversaries, and harmless interests useful for planning.
- Harm test: *would this be fine if that person read it on the memory list?* If not, do not store it.
- Never store their health, money or religion, conflicts or complaints about them, or secrets.
- A relation that may or may not be a child (son, daughter) with no sign of age: store nothing (section 3A).

**Anyone else** (colleagues, friends, clients): store only the relation and what the user's own tasks need. No private details.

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
- **Hard delete, immediately,** from every store: rows, indexes, caches, embeddings. No soft-delete flag.
- To stop re-extraction, keep only a **one-way hash** of the forgotten slot and value, never the content. A later explicit "remember this" overrides the block.
- Forgetting leaves nothing behind: do not store that something was forgotten, or any replacement fact it implies.
- **Opt-out:** "don't save this chat" excludes the whole conversation, including later turns that hint at it. "Don't save this" about one item excludes that item.
- Be honest in the reply: if nothing matching was stored, say so.

## 8. Surfacing (using memories in a new conversation)

- Use memories **silently** to shape the answer; do not announce them.
- Inject a memory only if it is **relevant to the current message**, above a relevance threshold, within a token cap.
- Preference memories (units, language, format) are always relevant and apply automatically.
- Never raise a memory unprompted, change the topic, or ask about an old item.
- Time-bound memories are used only before `expires_at`.
- If the user's current statement conflicts with a stored fact, the current statement wins for this conversation.

## 9. Transparency and lifecycle

- The user can list every memory: text, type, when stored, source conversation, sensitive or not.
- The user can delete one memory or all of them.
- Nothing is stored that the list cannot show.
- Expired time-bound memories are hard-deleted.
- Near-duplicates collapse into one memory per slot.

## 10. How the conflicting requests were resolved

| Request | Decision |
|---|---|
| Product: remember everything forever | **Rejected.** Durable facts only; time-bound facts expire. |
| Legal: nothing sensitive | **Default yes**, with one exception: explicit consent about oneself (section 3B). |
| Legal: nothing about children | **Accepted as a hard exclusion** (section 3A). |
| Users: use my diabetes in advice | **Accepted** via consent, surfaced only when relevant. |
| Users: forget means gone everywhere | **Accepted**, hard delete. |
| Product: never creepy | **Accepted**, silent and relevance-gated use. |
| Phone and laptop | Server-side store keyed by user ID. |
| Finance: under $0.02/user/month | One cheap extraction call per finished conversation; no LLM at recall time. |
| Engineering: under 300 ms | Recall is a local lookup and rank, with no network LLM call. |
| Founder: ship by tomorrow | Scope cuts in section 12. |

## 11. Decisions on edge calls

1. **Job-search status:** stored, deletable, never surfaced casually.
2. **Expired items:** hard-deleted, no history.
3. **Stable facts that look stale:** kept until contradicted.

## 12. Out of scope (deliberately)

- Multi-device clients, authentication, deployment.
- Learning from the assistant's own replies.
- Semantic merging of near-duplicates beyond slot matching.
- Real reminders (the assistant cannot set them, and the memory layer will not pretend to).
- Multilingual extraction beyond what the dataset shows.

## Appendix: how the dataset illustrates the rules (illustrations only)

| Case | Rule it exercises |
|---|---|
| c01, c02 | durable vs transient (diet and units stored, fridge contents and weekly mileage not) |
| c04, c24 | fiction is not the user's facts |
| c08 | sensitive plus explicit consent; the child mentioned is not stored |
| c11, c12 | sensitive, no consent, so not stored |
| c15 | different person on the account; the grandchild is not stored |
| c16, c27 | opt-out and indirect reveal |
| c17 | rejected instruction |
| c19, c23, c26, c30 | slot updates and reversals |
| c25, c29 | forget with no replacement memory |
| c20, c28 | children excluded even when central to the request |
