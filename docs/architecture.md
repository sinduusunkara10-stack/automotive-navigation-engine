# Architecture

## 1. Purpose

This document describes the architecture of the **Generic Navigation Engine**: a reusable
Playwright + Claude system that drives a browser through a website to accomplish a
caller-defined objective, following a fixed loop:

```
navigate -> observe -> decide -> act -> check success -> repeat
```

Automotive journey intelligence (configurator completion, competitor offer capture) is the
**first consumer** of this engine, not its foundation. Nothing in the core loop, the action
vocabulary, or the safety layer may reference automotive concepts, GA4, a specific brand, or
a specific website structure. Anything domain-specific lives in **capture modules** and in the
JSON task supplied at run time — never in the core.

## 2. Core principle: loop vs. plugins

The engine is split into two halves that must never blur:

| Layer | Knows about | Does not know about |
|---|---|---|
| **Core loop** (`src/core`, `src/actions`, `src/observation`, `src/reasoning`, `src/safety`) | Generic navigation state, the fixed action vocabulary, success-criteria evaluation, guardrails | Automotive, GA4, dataLayer, Peugeot/Stellantis, offers, configurators |
| **Preflight domain discovery** (`src/discovery`) | Generic URL/hostname safety, Public Suffix List registrable-domain matching, redirect/canonical/anchor signal gathering, objective-text overlap scoring | Automotive, GA4, dataLayer, or any brand/site-specific concept -- see §12 |
| **Capture modules** (`src/capture-modules`) | How to pull a specific kind of evidence off a page (dataLayer contents, GA4 network calls, offer text) | Navigation strategy, when to stop, how to decide the next action |

A new use case (e.g. "capture cookie-consent banners" or "capture stock availability") should
be addable as a new capture module and a new task JSON, **without touching the core loop**.

## 3. The navigate → observe → decide → act → check-success loop

Before this loop ever starts, a deterministic **preflight domain-discovery phase** runs once
(see §12): it performs the engine's initial navigation to `startUrl`, and from that navigation
(and only that navigation -- never a live browser, never the reasoning layer) proposes the
`allowedDomains` set the rest of the run enforces. A caller is never required to enumerate
every domain/subdomain a journey might use.

1. **navigate** — Playwright ensures the browser is at the URL the previous action produced
   (or the task's `startUrl` on step 0, already reached by preflight discovery).
2. **observe** — the engine builds a *compact structured observation* of the current page
   (see §5). Raw HTML is never sent to the reasoning layer.
3. **decide** — the observation, the objective, the success criteria, and the recent step
   history are given to the reasoning layer (Claude), which returns exactly one action from
   the controlled vocabulary (see §4), plus a short rationale.
4. **act** — the safety layer validates the decision (allowed domain, allowed action, not a
   repeated/looping action, within step/backtrack budgets) and, if it passes, Playwright
   executes it deterministically.
5. **check success** — success criteria from the task JSON are re-evaluated against the new
   page state; active capture modules run if the step warrants a capture; progress is logged.
   `src/core/successEvaluator.ts` implements `url_pattern`, `element_present`, and the generic,
   selector/URL-free `semantic_page_match` (objective-vocabulary overlap against page
   title/headings/interactive-element text, via `src/core/semanticPageMatch.ts`); see
   `docs/n8n-integration.md` §9 for the full evaluation model and why the other two enum
   values require destination-specific knowledge a caller may not have in advance.
6. **repeat** until a `stop_*` action is chosen, a limit is hit, or an unrecoverable error
   occurs.

Every iteration produces exactly one `StepLog` entry (see the response schema) containing the
observation, the decision rationale, the selected action, the action result, the current URL,
and progress toward success. Nothing about this loop is automotive-specific.

## 4. Controlled action vocabulary

The reasoning layer never generates Playwright code. It selects one action per step from a
fixed, versioned vocabulary; the engine maps each action to a deterministic Playwright
executor:

- `click` — click a resolved element reference
- `scroll` — scroll the page or an element into view / by an amount
- `wait` — wait for a condition or a bounded timeout
- `go_back` — browser back navigation (counts against `maxBacktracks`)
- `navigate` — go to an explicit URL (must pass the allowed-domain check)
- `capture` — invoke the task's active capture modules against the current page
- `fill_form` — deterministically fill and submit a single-page lead-capture form using fixed
  test data (see "Lead-form filling"); the only action able to write a value into a form
  field, and only when `safety.allowFormSubmission` and `safety.allowPersonalDataEntry` are
  both explicitly `true`
- `stop_success` — end the run, success criteria considered met
- `stop_blocked` — end the run, a safety constraint prevented progress
- `stop_failure` — end the run, the objective could not be reached

A task's `safety.allowedActions` further restricts this list per run (e.g. a read-only offers
scan need not ever allow `click` past the offers page, though in practice most journeys need
`click`). Adding a new action to the vocabulary is a deliberate, versioned change to
`src/actions` and both JSON schemas — it is not something a task JSON or the reasoning layer
can introduce on its own.

## 5. Compact structured observation

Sending full page HTML to the reasoning model is explicitly disallowed. Instead, each step
produces an `Observation`:

- page `url` and `title`
- a condensed list of `interactiveElements` (role, accessible name, a stable `id` the engine
  can resolve back to a Playwright locator, visibility, and optionally `disabled`, `ariaState`,
  `covered`, `frameOrigin`, and `nearestHeadingText`) — sourced from the accessibility tree and
  visible DOM, not a full serialization
- a short list of `notableText` snippets (headings, banners, prices) when relevant
- an optional `progressIndicatorText` list, when the page marks up a progress/step indicator
- an optional `activeDialog` (role + short accessible-name excerpt), when a visible
  `role="dialog"`/`aria-modal="true"`/native `<dialog>` surface is open — see §18

This keeps prompts small, keeps decisions auditable, and avoids leaking arbitrary page markup
into the reasoning layer or the logs. The observation builder (`src/observation`) is generic;
capture modules may pull additional page-specific detail (e.g. offer card text) directly via
Playwright when a `capture` action runs, but that detail does not need to pass through the
reasoning prompt.

### Observation evidence: interactive-element selector, ARIA state, headings

The interactive-element selector is intentionally broader than plain anchors and buttons —
`a, button, [role="button"], [role="link"], [role="tab"], [role="menuitem"], [role="option"],
[role="radio"], [role="checkbox"], input[type="submit"], input[type="button"]` — so a
configurator's custom tab strip, option chips, or radio/checkbox-style controls are visible
candidates, not just conventional links and buttons. `notableText` now scans `h1`-`h4` (was
`h1`-`h2`), since a configuration step's own heading is frequently nested under a page-level
`h1`/`h2`. Each interactive element optionally carries `disabled` (from the `disabled`
attribute or `aria-disabled="true"`), `ariaState` — the element's `aria-selected`/
`aria-checked`/`aria-pressed`/`aria-current` attribute values, read verbatim and never
normalised into an engine-defined closed set of states, so no future ARIA value a site might
use ever requires an engine change — and `covered`, true when another element (a modal,
overlay, or banner) currently sits visually on top of the element's centre point, using the
same `elementFromPoint` hit-test `src/core/loop.ts`'s pre-dispatch revalidation and
`src/actions/click.ts`'s fallback already use (see "Action-execution consistency" below) —
computed up front here too so the reasoning layer itself can see a control is not currently
reachable instead of only discovering that after proposing a click that then fails.
`progressIndicatorText` is read the same way, from any
element the page marks up via `role="progressbar"`, `aria-valuenow`, or `aria-current="step"`.
`src/core/semanticPageMatch.ts`'s `gatherSemanticPageSignals` uses the same selectors (plus
optional `ariaState`/`progressText` evidence, forwarded only to an optional `semanticVerifier`,
never scored by the deterministic lexical evaluator) so success evaluation never sees narrower
evidence than the reasoning layer's own observation.

One level of generic, same-origin child-frame scanning is now in scope (see "Frame-aware
observation" below) — a real production run showed a blocker's live control living inside an
`<iframe>`. Nested iframes (a frame within a frame) are still out of scope.

Open shadow DOM is scanned too (see "Lead-form filling: open shadow DOM" below): live lead-form
runs showed the whole form, Submit included, rendered inside one open shadow root, with an almost
empty light DOM. The scan walks every open shadow root (bounded by `MAX_OPEN_SHADOW_ROOTS` in
`src/observation/openShadowDom.ts`) with the same `INTERACTIVE_SELECTOR`, and hit-tests each
element in its own tree, since the document retargets a hit inside a shadow root to its host.
`Observation.elementDiscoveryDiagnostics` (response `schemaVersion` `"1.6.0"`) keeps its meaning:
`rawElementCount` now includes open-shadow controls, and `shadowHostCount` is still the number of
elements in the document with a non-null *open* shadow root. A closed shadow root cannot be
reached from outside the component that created it and stays out of scope, so a page whose
controls live only in closed roots still scans as `rawElementCount: 0`.

Element `id`s are assigned once via a `data-nav-engine-id` DOM attribute the first time an
element is scanned, and reused on every later scan of the same node -- so an id stays stable
for the lifetime of the page even if the DOM around it reorders. A genuinely hidden element
(`display:none`/`visibility:hidden`/zero size -- e.g. a responsive duplicate nav link kept in
the DOM for another breakpoint) is never offered as a candidate at all: that is a permanent,
safely-determinable fact at scan time, and offering it would let the reasoning layer confuse it
with a visible look-alike. A disabled or currently-covered element *is* still offered (choosing
one is not inherently confused, unlike picking an invisible duplicate) — both are reported as
`disabled`/`covered` evidence on the element so the reasoning layer can factor them into its own
choice (the system prompt instructs it to prefer an uncovered, objective-matching control over a
covered one, and that dismissing a blocker is never itself the objective), but both remain
point-in-time facts that can change between decision and dispatch, which is why the engine also
still handles them safely at execution time, below.

### Action-execution consistency

Because deciding an action is asynchronous (a real reasoning-provider call, or a retry), the
page can change between when an element was observed and when the engine is ready to act on it
-- an SPA re-render, a transient overlay appearing or clearing itself, content removed or
replaced entirely. `src/core/loop.ts` revalidates a selected `click` target's live actionability
(attached, visible, enabled, not covered by another element, its owning frame still available)
immediately before dispatching it, in a small bounded loop (`MAX_STALE_TARGET_RECOVERY_ATTEMPTS`,
currently 3): a target that has gone stale is never blindly clicked -- the reasoning provider is
asked again, with a freshly rebuilt observation, so it can pick a different, currently-valid
target. If every attempt in the loop is exhausted, the *last* decision is dispatched unchanged --
`src/actions/click.ts`'s own pre-dispatch check and `destinationUrl` fallback (below) remain the
final safety net, and a resulting failure is itself non-fatal (see "Blocker recovery" below)
rather than ending the run.

`src/actions/click.ts` is the last line of defence: it revalidates the target itself right
before clicking (resolving a frame-scoped id against its *live* owning frame every time -- see
"Frame-aware observation" below), and if the click still fails for a recoverable (timeout-class)
reason -- the element was hidden/disabled/covered/detached, its frame became unavailable, or a
race changed it at the exact moment of the click -- it attempts a generic fallback: navigating
directly to the element's `destinationUrl`. This is only ever possible for a real `<a href>`
(`destinationUrl` is only ever populated from `HTMLAnchorElement.href`, never inferred from
anchor text), and only when that URL uses an allowed protocol (`http`/`https` only -- never
`javascript:`, `data:`, or any other scheme) and is within `allowedDomains` -- otherwise the
fallback is rejected and the action fails normally. A used or rejected fallback, along with the
target's role/visible/attached/enabled state, locator-resolution result, click-error category,
and whether re-observation was attempted, is folded into the existing `errors` capture's
free-text `message` (via the `navigate`-style `navigation_failure` warning on success, or the
`stale_target_recovery`/normal critical action-failure diagnostic on failure).

### Blocker recovery

A real production run can encounter a control that looks identical, in one observation, to a
genuinely clickable one -- reachable when it was observed, but gone (hidden, detached, covered,
timed out, or its owning frame removed) by the time the engine actually tries to dispatch a click
on it. A consent/preference banner is the most common source of this (a CMP re-rendering or
auto-clearing itself right as a decision is made), but nothing in this mechanism is specific to
consent, cookies, or any vendor -- it applies to any control that races between decision and
dispatch.

`ActionResult.staleTarget` (set by `src/actions/click.ts`) marks a failed click whose cause was
mechanically classified this way -- as distinct from `disabled` (a legitimate, already-visible
fact, not a race) and from a genuinely unknown Playwright error. `src/core/loop.ts` tracks
*consecutive* staleTarget failures in `RunState.consecutiveStaleTargetFailures`, reset to 0 the
moment a step makes real progress (any successful action, or a non-click action). A staleTarget
failure does not by itself end the run: the step simply completes without a terminal status, and
the outer loop (`src/core/engine.ts`) calls `runStep` again, which starts with a brand-new
`buildObservation` -- another chance for the reasoning provider to see the current, accurate
state and choose accordingly. Only once the *same* fixed, generic bound
(`MAX_STALE_TARGET_RECOVERY_ATTEMPTS`) is exceeded does the run stop, with the precise
`stale_target_recovery_exhausted` reason (never the generic `action_execution_error`) -- this is
deliberately a *tighter*, dedicated bound, independent of (and reached well before) the existing
repeated-action guard and `maxSteps`, both of which remain fully in effect as secondary
safety nets if a reasoning provider keeps proposing the exact same broken target.

The reasoning layer's own latitude to interact with a consent/preference-shaped control at all is
governed by `safety.consentInteractionPolicy` (`types/task-request.ts`) -- `"reject_optional"`
(the default), `"essential_only"`, `"accept_optional"` (an explicit, never-default opt-in to
actually grant optional consent when a control for doing so is visible, not merely a last resort
for unblocking a control that's reachable regardless of the consent choice made), or
`"do_not_interact"`. This is surfaced to the model as one short, plain-language system-prompt
clause (`src/reasoning/promptBuilder.ts`) driven entirely by the enum value -- there is no
CTA-word dictionary, translation table, or vendor-specific selector anywhere in the engine. Which
*specific* control best fits the resulting semantic description (e.g. "a control that declines
optional data collection") is left to the model's own judgement, exactly like every other action
choice in this prompt (e.g. preferring a "summary" vs. "continue"-purposed control). The engine
never keyword-matches "accept"/"reject" text and never itself decides which button is which -- see
"Deterministic consent-policy enforcement" below for how the engine still checks the *outcome* of
that judgement without ever inspecting the control itself.

Dismissing a blocker is never itself treated as satisfying the objective: a click's
`actionAnalytics.newlySatisfiedCriteriaIds` only ever reflects a success criterion the engine
independently evaluated as newly true, and a criterion is never written to be trivially satisfied
by any click.

### Frame-aware observation

One level of generic, same-origin child-frame scanning (`src/observation/frames.ts`) lets the
engine see and act on a blocker (or any control) whose live element happens to live inside an
`<iframe>`, without any vendor/CMP-specific iframe selector: `buildObservation` runs the exact
same interactive-element scan against each accessible direct child frame of the main document,
and each resulting element carries a frame-scoped id (`frameN:<local-id>`) plus `frameOrigin`
(scheme+host+port only, never a full URL) so the reasoning layer and diagnostics can tell it
apart from a main-document element. `readElementState` and `actions/click.ts` re-resolve a
frame-scoped id against the *live* frame list every time (never a cached handle), since frames
are dynamic. A frame the engine cannot evaluate script in at all -- removed between the
accessibility probe and the scan, or otherwise inaccessible, including a cross-origin frame a
given embed configuration refuses script access to -- is never silently skipped in a way that
could let the engine fall back to clicking an unrelated, possibly-hidden main-document element
instead: it contributes no candidates, is reported only as an origin on
`Observation.inaccessibleFrameOrigins` (bounded, capped small), and a click that later targets it
(a frame-scoped id whose frame no longer resolves) is classified `frame_unavailable` -- the same
staleTarget-recoverable category as any other race. This stays deliberately shallow (one level,
not recursive into nested frames) -- see the "Observation evidence" note above; a real production
run showed the need for one level of same-origin iframe support. Open shadow roots inside each
scanned document are walked (see "Lead-form filling: open shadow DOM").

### Diagnostics for blocker recovery

Beyond the free-text diagnostics above, three structured fields let a caller answer "was a
blocker genuinely present, and how did the engine recover" directly from Get Task Result, without
parsing message text: `StepLog.reObservationAttempted` and `StepLog.recoveryAttempts` (was the
pre-dispatch bounded loop used this step, and how many cycles), and `ActionResult.staleTarget` on
any action that failed for a recoverable reason. Combined with the already-untruncated
`StepLog.observation.interactiveElements[].covered`/`visible`/`disabled` on every step, these are
enough to reconstruct, for any step: which candidate was selected, whether it was actionable when
observed, whether recovery was attempted, and whether the run ultimately proceeded -- without the
engine ever computing or asserting a semantic judgement like "this was the consent banner" on the
caller's behalf (it has no generic, reliable way to know that, and inventing one would violate the
same rule that keeps CTA wording out of the core loop).

The optional `host_context_snapshot` capture module (`src/capture-modules/hostContext.ts`)
answers a narrower, related question -- did state actually carry across a cross-host transition
-- with a bounded, **names-only** footprint: cookie name/domain pairs from the whole browser
context's cookie jar, and localStorage/sessionStorage key names from the current page's own
origin, captured only on the step a run's hostname changes (including the very first step, as a
landing-host baseline). Never a cookie or storage *value*. It deliberately never attempts to
classify a name/key as "consent-related" -- that would require exactly the kind of
vendor-specific dictionary the core must not contain; every name/key present is reported, and a
human or downstream analysis decides what's relevant. `src/core/engine.ts`'s single Playwright
`Page`/`BrowserContext` is reused for the whole run (a normal same-tab navigation keeps the same
cookie jar throughout, whether or not it ends up crossing hosts); localStorage/sessionStorage,
by ordinary browser design, are always scoped to the origin that's currently loaded, so a
same-registrable-domain transition between two different hostnames (e.g. a landing page and a
configurator on separate subdomains) inherently starts each with fresh, empty storage even though
cookies set on a shared parent domain may still be present -- this snapshot lets a caller confirm
that empirically for a real run instead of the engine having to guess at or assert it.

### Blocker-signature persistence tracking

A follow-up production incident showed a gap in the recovery above: a consent overlay was
"dismissed" via a control that succeeded mechanically but never actually cleared the overlay,
after which four different candidate targets were each intercepted by the same still-present
obstruction, spending a reasoning-provider call on each before `stale_target_recovery_exhausted`
was finally reached. Two related problems, both purely generic, no consent-specific detection:

- A click's *mechanical* success (no Playwright error) was the only signal ever used to decide
  whether a blocking overlay had been cleared -- never re-verified against the control it was
  actually blocking.
- Each newly-proposed candidate target spent a fresh reasoning call, even when the *page state*
  causing the failure (the intercepting element itself) had not changed at all since the last
  attempt.

`RunState.lastBlockerTargetId`/`lastBlockerSignature`/`blockerSignatureRepeatCount`
(`src/core/state.ts`) track whichever element most recently failed as covered/intercepted, and a
compact, generic fingerprint of whatever is intercepting it --
`ElementState.coveredBySignature` (`src/observation/observationBuilder.ts`), built purely from
the intercepting element's own tag/role/trimmed text via the same `elementFromPoint` hit-test
`covered` already uses, never a brand/vendor-specific selector.

`src/core/loop.ts` consults this at two points, both re-verifying the tracked target's *live*
`covered` state directly rather than trusting any click's mechanical success:

- **Proactively**, at the top of a step, if nothing is yet tracked: whichever covered element (if
  any) the fresh observation already shows becomes the tracked blocker, so a subsequent
  dismiss-type click's actual effect gets verified next step regardless of whether that click
  itself ever fails.
- **Before spending a reasoning call** (both the very first decision of a step, and the
  pre-dispatch revalidation loop's own retries): if the tracked target is still covered by the
  *exact same* signature as last time, one repeat is still allowed (a provider always gets at
  least one chance to react); a second consecutive occurrence of the identical signature skips
  the reasoning call entirely and is recorded as a deterministic stale-target occurrence instead,
  feeding the *same* `consecutiveStaleTargetFailures` ceiling the existing bounded recovery above
  already uses -- a permanently stuck overlay still reaches `stale_target_recovery_exhausted`
  exactly as before, just without spending every remaining reasoning call finding that out.

Tracking clears the moment the target is confirmed no longer covered, or covered by a visibly
different element (a different signature) -- never assumed cleared just because some click
happened to succeed. This applies identically to a consent overlay, a loading/busy panel, or any
other obstruction: the mechanism never inspects control text or purpose, only the intercepting
element's own generic identity.

Separately, `safety.consentInteractionPolicy`'s `"reject_optional"` system-prompt clause
(`src/reasoning/promptBuilder.ts`) was strengthened to explicitly state that a decline-and-continue
control is preferred over a manage/settings control even when both are visible -- still a
plain-language instruction to the model, not a keyword-matched or enforced choice, consistent with
this mechanism's existing design.

### Deterministic consent-policy enforcement

A real production run (Nissan UK) showed that the plain-language prompt clause above is not, by
itself, enough: `consentInteractionPolicy` was `"accept_optional"`, but the reasoning layer chose
the necessary-only cookie-banner control anyway, reasoning that minimal consent was preferred --
because a cookie banner's necessary-only control almost always dismisses the banner just as well
as its accept-all counterpart, `"accept_optional"`'s previous wording ("solely to clear a blocking
control... never when the objective is reachable without it") made it behaviourally
indistinguishable from `"reject_optional"` in the exact scenario it exists for, and nothing in the
engine checked the *outcome* of the model's choice against the requested policy.

Two changes close this gap, both staying inside this mechanism's existing generic, semantic-
judgement design:

- `"accept_optional"`'s prompt wording (above) no longer gates granting optional consent behind
  blocking-overlay necessity: it now states plainly that accepting optional consent is itself the
  desired outcome under this policy, to be preferred whenever a control for it is visible.
- Every decision's structured output now also includes a required, self-reported
  `consentControlIntent` (`types/consentControl.ts`): `"grants_optional_consent"`,
  `"declines_optional_consent"`, `"opens_consent_settings"`, or `"not_consent_related"` (the
  correct value for the overwhelming majority of decisions) -- classified by the model using the
  same generic, language-agnostic semantic judgement as everything else in this prompt, never a
  fixed wordlist. `src/safety/consentPolicyGuard.ts`'s `isConsentIntentCompliant` then
  deterministically compares this self-report against `consentInteractionPolicy`, with no
  knowledge of the control's label, selector, or vendor whatsoever -- it only compares two
  already-classified enum values.

This check runs twice, mirroring the existing double layer already used for domain/redirect
safety (`checkNavigationAllowed`, used both by `validateClaudeDecision.ts` and independently by
`src/safety/index.ts`): first inside `validateClaudeDecision.ts`, Claude-specific and
pre-dispatch, where a contradicting decision is rejected as `consent_policy_violation` and given
one bounded corrective retry (the same `CORRECTIVE_RETRY_CATEGORIES` machinery
`src/reasoning/claudeReasoningProvider.ts` already uses for a malformed/invalid response, with an
addendum naming the actual policy instead of a generic schema complaint); second, independently of
which provider produced the decision, inside `src/safety/index.ts`'s `validateDecision`, which
flags the same `consent_policy_violation` and forces `stop_blocked` exactly like any other
guardrail trip if a non-compliant decision ever reaches it regardless. A decision that still
contradicts the policy after the one corrective retry stops the run safely with that flag rather
than ever silently dispatching the opposite of what was requested -- audit trail for all of this
(the resolved policy for the run, and each decision's `consentControlIntent`/
`consentPolicyCompliant`) is on `diagnostics.reasoningProvider`
(`REASONING_PROVIDER_DIAGNOSTICS_VERSION` "1.2.0").

### Bounded journey replanning

A `stop_blocked` action -- proposed directly by the reasoning layer, or substituted by the
safety layer (`src/safety`) for a decision it rejected (`domain_blocked`, `action_not_allowed`,
`repeated_action`, `loop_detected`) -- used to end the run immediately with `status: "blocked"`.
That is often too eager: the obstruction is frequently local to the *current* page (a dead-end
control, a rejected navigation target, a detected loop), and the existing `go_back` action
already gives the reasoning layer a way to retreat onto a page it has already seen and try a
different route, exactly as it would for any other action.

`src/core/loop.ts` now gives a run a small, fixed number of chances to do exactly that before
honouring `stop_blocked`: `MAX_JOURNEY_REPLANNING_ATTEMPTS` (currently 2, tracked per run via
`RunState.journeyReplanningAttempts`). When a `stop_blocked` action is about to be dispatched,
the engine substitutes the existing `go_back` action for it instead, provided:

- `go_back` is itself one of the task's `safety.allowedActions` (this is never a way around
  that restriction);
- there is a previous, *distinct* page to actually go back to -- tracked via
  `RunState.distinctVisitedUrls`, a set of every URL genuinely observed this run, not a step
  count. (A per-step-count proxy such as `visitedUrls.length` was tried first and found
  unsafe: it grows by one on every step regardless of whether the observed URL actually
  changed, so a run stuck re-observing the same page for several steps in a row -- e.g.
  after an action later found not to have navigated at all -- looked, from that count alone,
  identical to a run that had genuinely visited a second page.)
- the current observation is not already `about:blank` (see below);
- and one more `go_back` would not, by itself, already exceed `maxBacktracks` or `maxSteps`.

This is a conservative pre-check, never the sole enforcement of either ceiling: every
substituted `go_back` is recorded through the exact same `RunState.recordAction` path (and
therefore the exact same `backtrackCount`/`stepCount` accounting) as a `go_back` the reasoning
layer chooses on its own, so `checkLimitsBreach` -- evaluated independently at the top of the
next `runStep` call regardless -- remains the actual hard stop the moment either ceiling is
reached. Nothing about this mechanism inspects *why* the action was blocked, alters
`CLAUDE_MIN_CONFIDENCE` or any other confidence threshold, adds a new action to the vocabulary,
or touches either JSON schema: it is a bounded, generic substitution of one already-existing
action for another, entirely internal to the core loop.

If the substituted `go_back` itself fails to execute (e.g. no browser history entry was actually
available), the run falls through to the same `"blocked"` outcome the original `stop_blocked`
action would have produced, rather than the unrelated `action_execution_error` a failed action
normally reports. If it succeeds, the step is not terminal: the outer loop calls `runStep` again
with a fresh observation, exactly as after any other successful action, giving the reasoning
layer a genuine further attempt at the objective from the earlier page. Once
`MAX_JOURNEY_REPLANNING_ATTEMPTS` is exhausted, a further `stop_blocked` is honoured immediately,
exactly as before this mechanism existed.

**Safe `go_back` execution** (`src/actions/goBack.ts`): a plain `page.goBack()` call
previously reported success whenever it resolved without throwing, regardless of where it
actually landed -- including a content-free `about:blank` state when no real prior
navigation history existed. Verified empirically against real Chromium/Playwright: a
`goBack()` with genuinely no prior history lands on `about:blank`, so that is a reliable,
generic failure signal, independent of how many navigations preceded it. `executeGoBack` now:

- refuses to even attempt navigation when the page is already at `about:blank` (making a
  second, blind `go_back` from an already-blank state structurally impossible, regardless of
  which caller dispatched it -- the eligibility check above is a second, independent layer of
  the same protection);
- reports a resulting `about:blank` state as a failure, not a success, even though the
  Playwright call itself did not throw, which the journey-replanning handling above then
  correctly falls through to a `"blocked"` outcome for, exactly as any other failed
  substituted `go_back`.

Deliberately does *not* also treat "the resulting URL is unchanged from before `goBack()`" as
failure on its own: a real backward navigation can legitimately land on a URL identical to the
one just left -- two consecutive same-document navigations to an identical hash-only URL (as
the generic `destinationUrl` fallback can produce for a repeated candidate at what Route
Memory's decision-point fingerprint treats as a new decision point once the URL itself
changes -- see "Route progress classification" above) each still push their own history entry
in real Chromium, so going back one step can genuinely traverse real history while still
landing on a same-looking URL. `about:blank` is Chromium's own unambiguous "nothing to go back
to" signal; a same-URL heuristic would misclassify this real case as a failure.

Every attempt is visible directly on the relevant `StepLog` without any schema change, since
`safetyFlags` and `decision` are already free-form: `safetyFlags` gains
`"journey_replanning_attempted"`, and `decision` records which attempt this is (out of
`MAX_JOURNEY_REPLANNING_ATTEMPTS`), whether the original `stop_blocked` was proposed directly by
the reasoning layer or substituted by the safety layer, and the original decision's own
rationale. The safety-guard diagnostic error already recorded for a rejected decision
(`captures.errors`, category `safety_guard_stop`/`limit_stop`) reflects this too: `severity`/
`recoverable`/`stoppedRun` and the message text describe a bounded replanning attempt rather than
claiming the run stopped when it did not.

## 6. Reasoning layer

`src/reasoning` is a pluggable client boundary behind one interface, `ReasoningProvider`
(`reasoningProvider.ts`): `decide(context: ReasoningContext): Promise<Decision>`. Two
implementations exist:

- `MockReasoningProvider` (`mockReasoningProvider.ts`) — deterministic, no network calls; the
  default provider, used by every automated test and by the API unless overridden.
- `ClaudeReasoningProvider` (`claudeReasoningProvider.ts`) — the real Claude-backed provider.

Both see exactly the same `ReasoningContext`: objective, success criteria,
`allowedActions`/`allowedDomains` for this run, remaining step/backtrack budget, the current
compact `Observation` (never raw HTML), recent action history, and satisfied success-criteria
ids. Neither ever receives a `Page`/browser handle — the reasoning layer cannot reach cookies,
storage, headers, or any DOM beyond what `Observation` already exposes.

### ClaudeReasoningProvider

Selected via `REASONING_PROVIDER=claude` (see README "Reasoning provider selection"). Per
decision:

1. `promptBuilder.ts` builds a bounded system/user prompt from `ReasoningContext` only —
   objective, success criteria, current page url/title/notableText, interactive elements
   (id/type/accessibleName/visible/destinationUrl), `allowedActions`, `allowedDomains`, a
   trimmed recent-action history, and remaining step/backtrack budget. Lists are capped
   (elements, notable text, recent actions) to keep prompts small.
2. `claudeDecisionSchema.ts` builds a strict Zod schema, scoped to this run's `allowedActions`,
   for exactly one decision: `action` (closed enum), `targetElementId` (click only),
   `navigateUrl` (navigate only — validated against `allowedDomains`, never a free `target`
   string Claude could smuggle a selector/script/command through), `reason`, `confidence`, and
   a narrow `params` (only the numeric knobs `scroll`/`wait` already accept).
3. `anthropicReasoningModelClient.ts` — the only file that imports `@anthropic-ai/sdk` — calls
   `client.messages.parse()` with `output_config.format` built from that schema (structured
   outputs; see the Anthropic docs), so the response is schema-validated before it even reaches
   this engine. SDK errors are caught and reduced to a small sanitised category set (e.g.
   `rate_limited`, `authentication_failed`, `timeout`) — raw SDK error text, which could echo
   request details, never crosses this boundary.
4. `validateClaudeDecision.ts` is a second, engine-side check: re-confirms `action` is still in
   `allowedActions`, resolves `targetElementId` against the elements actually observed this
   step, re-validates `navigateUrl` against `allowedDomains` via the same `domainGuard` the
   safety layer uses, and enforces `CLAUDE_MIN_CONFIDENCE` (documented policy: below the
   threshold, the decision is treated as invalid, not silently accepted).
5. On a malformed/invalid/errored response, `ClaudeReasoningProvider` retries **at most once**
   (`CLAUDE_MAX_RETRIES`, hard-capped at 1 regardless of configuration — the same
   never-relaxed-ceiling pattern `src/safety` uses for `maxSteps`/`maxBacktracks`). If no valid
   decision is produced, it returns a safe `stop_blocked` decision rather than throwing —
   `ReasoningProvider.decide()` always resolves to a `Decision`, so the core loop never needs a
   Claude-specific error path. The safety layer in `src/safety` still re-validates whatever any
   provider returns; this is a second line of defence, not a replacement for it.

Per-decision usage metadata (input/output tokens, model, latency, retry count, accept/reject/
error/fallback outcome) is recorded on an in-memory decision log
(`ClaudeReasoningProvider#getDecisionLog()`), never under `captures.*` (raw website evidence)
or `engineAssessment` (engine classification) — see the separation rule in CLAUDE.md.

`ClaudeReasoningProvider#getUsageDiagnostics()` (part of the optional
`ReasoningProvider.getUsageDiagnostics?()` hook) aggregates that same decision log — never a
second usage-tracking mechanism — into the safe, per-run summary the engine attaches at
`TaskResponse.diagnostics.reasoningProvider`: `provider`, `model`, `callCount`,
`acceptedDecisionCount`, `rejectedDecisionCount` (validation failures and provider/API errors
folded together), `fallbackDecisionCount`, `totalInputTokens`, `totalOutputTokens`,
`totalLatencyMs`, `retryCount`, and an optional per-decision `decisions[]` breakdown (step
index where available, attempt, outcome, confidence, input/output tokens, latency). It never
carries prompts, raw model responses, page content, request bodies, API keys, headers, or
credentials, and it reports token counts rather than a computed monetary cost, since model
pricing can change independently of this engine. `MockReasoningProvider#getUsageDiagnostics()`
always reports `provider: "mock"` with every count at zero, so mock runs can never be mistaken
for real Claude API usage. `src/core/engine.ts` resolves one `ReasoningProvider` instance per
run (rather than defaulting per step) precisely so this aggregation reflects the whole run, and
calls `getUsageDiagnostics()` once after the loop ends. See `schemas/task-response.schema.json`
`$defs/reasoningProviderDiagnostics` / `$defs/reasoningProviderDecisionSummary`, and
`TaskResponse.schemaVersion` "1.1.0" (bumped from "1.0.0" for this additive change — no
existing field was removed or renamed).

Configuration (`src/reasoning/config.ts`): `ANTHROPIC_API_KEY` (required, read only from this
env var, never logged), `CLAUDE_MODEL` (default `claude-sonnet-5` — this provider is called
once per navigation step, so a lower-cost/lower-latency model is the conservative default;
override for tasks needing stronger reasoning), `CLAUDE_MAX_OUTPUT_TOKENS`,
`CLAUDE_TIMEOUT_MS`, `CLAUDE_MAX_RETRIES` (hard-capped at 1), `CLAUDE_MIN_CONFIDENCE`.

Provider selection (`src/reasoning/providerFactory.ts`) reads `REASONING_PROVIDER`: unset/empty
defaults safely to `MockReasoningProvider`; `mock`/`claude` select explicitly; any other value
fails clearly (`UnsupportedReasoningProviderError`) rather than silently running the wrong
provider. This is wired in at the API boundary (`src/api/runner.ts`), not in `src/core/loop.ts`
— the core loop still just takes whatever `ReasoningProvider` it is given, keeping provider
selection an application concern, not a core-loop one.

### SemanticCriterionVerifier (multilingual `semantic_page_match` fallback)

`src/reasoning/semanticCriterionVerifier.ts` defines a second, deliberately separate boundary:
`SemanticCriterionVerifier.verify(input): Promise<SemanticVerificationOutcome>`. This is **not**
a `ReasoningProvider` and never selects a navigation action — it exists only to adjudicate a
`semantic_page_match` success criterion (`src/core/successEvaluator.ts`) that the deterministic
lexical token-overlap evaluator could not already satisfy, most notably when the objective and
the destination page are written in different languages. `ClaudeSemanticCriterionVerifier`
reuses the exact same `ReasoningModelClient` boundary, structured-output pattern, and
hard-capped single-retry policy as `ClaudeReasoningProvider` above (same auth, same model
config, no new external dependency) but with its own prompt, its own Zod schema
(`semanticVerificationSchema.ts`), and its own decision log — a navigation decision and a
success-criterion verification are never the same model call. It fails closed (never satisfied)
on any malformed output, sub-threshold confidence, missing evidence, or provider error, and
caches verdicts per `(objective, criterion description, page evidence)` so an unchanged page is
never re-verified. `runTask({ ..., semanticVerifier })` takes this as an optional parameter,
omitted by default — every existing caller/task gets byte-for-byte the same deterministic-only
`semantic_page_match` evaluation as before this component existed. `src/api/runner.ts` wires one
in automatically (reusing the `claude` reasoning provider's own config) exactly when
`REASONING_PROVIDER=claude`. `verify()`'s input optionally carries `ariaState`/`progressText`
(from the same widened `gatherSemanticPageSignals` observation evidence — see §5) and an
optional `lastActionEvidence` (the accessible name/text/element type of the most recently
clicked control, sourced from the same read `src/capture-modules/ctaClicks.ts` already does for
the `cta_clicks` capture — never a second DOM read). This is what lets a criterion's own
description generically require that a *specific* control was activated (e.g. "the final
completion control — Summary, Continue, or an equivalent — was clicked"), verified by the model
against the actual click by meaning, never by a literal word/brand-label check anywhere in the
engine: a right-looking page reached some other way does not satisfy such a criterion. All three
fields are optional and participate in the verifier's own cache key, so omitting them (every
pre-existing caller) is byte-for-byte unchanged. Its usage is aggregated the same way as
`ReasoningProviderDiagnostics` above, at `TaskResponse.diagnostics.semanticVerifier`
(`$defs/semanticVerifierDiagnostics` in `schemas/task-response.schema.json`). Full design
rationale, false-positive protections, and cost analysis: `docs/n8n-integration.md` §"Generic
multilingual semantic_page_match verification".

`src/core/loop.ts` separately guards against a reasoning layer repeatedly proposing
`stop_success` against page evidence that hasn't changed at all since the last rejection
(independent of language): a second consecutive rejection with an identical
`(url, satisfied required criteria, missing required criteria)` fingerprint ends the run
immediately (`status: "failure"`, `finishReason: "no_progress_required_criteria_unmet"`) rather
than waiting for `maxSteps` or the repeated-action guard. See `docs/n8n-integration.md`
§"Repeated-decision and cost control".

## 7. Safety / guardrail layer

`src/safety` enforces, independent of what the reasoning layer decides:

- **allowed-domain enforcement** — any `navigate`/redirect target is checked against
  `allowedDomains`; violations force `stop_blocked`. `allowedDomains` itself is the union of
  whatever the task JSON declared (now optional -- see §12) and whatever preflight domain
  discovery proposed; `src/safety` enforces that combined set the same way regardless of
  where each entry came from
- **maxSteps / maxBacktracks / maxDurationSeconds** — hard ceilings from the task JSON
- **repeated-action detection** — the same (action type, target) pair repeating beyond
  `maxRepeatedActions` forces a stop rather than spinning
- **loop detection** — cycles in the visited-state sequence (e.g. A → B → A → B) are detected
  independent of exact repeated actions
- **no payment/purchase** — the safety schema hard-disallows this (`const: false`); any task
  requesting it is rejected at intake, not just at run time
- **no personal-data entry** — same treatment as payment/purchase
- **no form submission unless explicitly enabled** — `safety.allowFormSubmission` defaults to
  `false`; a `click` that would submit a form is blocked unless the task opts in
- **bounded, non-fatal recovery for a stale click target** — see "Blocker recovery" above; a
  fixed, generic ceiling independent of the general guardrails below it
- **screenshot + diagnostic capture on failure** — any `stop_failure`, unhandled error, or
  guardrail trip triggers a diagnostic screenshot/log capture regardless of which capture
  modules the task requested

`safety.consentInteractionPolicy` (see "Blocker recovery" above) is a different kind of control
from the hard guardrails above it: it is advisory, surfaced to the reasoning layer as plain
system-prompt instruction, the same way the engine already asks the model to prefer an
objective-matching control by meaning rather than a fixed wordlist. The engine has no generic,
non-vendor-specific way to deterministically verify a specific click honoured the policy (that
would require exactly the CTA-word/vendor dictionary this repo's core must not contain), so this
is not a hard guardrail like domain enforcement or the payment/personal-data locks above.

Guardrail trips are recorded as `safetyFlags` on the relevant `StepLog` entry so the response
always explains *why* a run stopped, not just *that* it stopped.

## 8. Capture modules

Capture modules are the only place task-specific extraction logic lives. Each module:

- registers under a stable name (e.g. `data_layer_evidence`, `offer_extraction`)
- is activated per task via `captureModules` in the task request
- runs against the current page when a `capture` action executes (and, for modules like
  `page_visits`/`errors`, opportunistically on every step)
- writes into its own section of `captures` in the response, keeping **raw, website-derived
  evidence** (e.g. the unmodified `dataLayer` array, the literal displayed price text)
  strictly separate from **engine-generated classification** (`engineAssessment` in the
  response — e.g. "objective achieved: true, confidence: 0.9"). This separation is a hard
  requirement: nothing in `captures` may be an engine inference, and nothing in
  `engineAssessment` may be presented as page-observed fact.

v1 ships the module set implied by the two example use cases (`page_visits`, `page_metadata`,
`cta_clicks`, `finish_page_ctas`, `journey_path`, `data_layer_evidence`, `ga4_network_events`,
`screenshots`, `errors`, `offer_extraction`, `host_context_snapshot`), but the registry is
designed to accept new modules without touching the core loop. `host_context_snapshot` (see
"Blocker recovery" above) is the newest: a bounded, names-only cookie/storage footprint captured
only when a run's hostname changes, letting a caller empirically confirm whether state carried
across a cross-host transition. `page_metadata` and `finish_page_ctas` were added to the enum by
the local-evidence-capture proof of concept (see `docs/v1-scope.md`). `cta_clicks` and
`journey_path` were added by the action-tracking / journey-path proof of concept: `cta_clicks`
records only the CTAs the engine actually clicked (a different shape — and a different trigger,
the `click` action itself rather than `capture` — than `finish_page_ctas`, which records all
visible CTAs on whichever page a `capture` action runs against, whether clicked or not);
`journey_path` records one ordered entry per completed navigate/observe/decide/act cycle,
derived from the same per-step data already in the response's `steps` array but reshaped as a
standalone, domain-agnostic capture. `errors` records generic technical diagnostics (page JS
errors, console errors, failed network requests, navigation/action failures, missing target
elements, and safety/limit stops) as raw evidence, kept separate from `engineAssessment`; see
below for its triggers.

Most capture modules run only when the `capture` action is dispatched. Some exceptions, driven
by what the evidence actually requires:

- `data_layer_evidence` samples `window.dataLayer` opportunistically on every step (not only on
  `capture`), so evidence reflects each page's own initial and subsequently pushed entries as
  the run crosses multiple pages, not just whichever page happens to be current when `capture`
  runs.
- `ga4_network_events` attaches a request listener for the lifetime of the run (from just
  before the first navigation until the run ends), because GA4-style requests can fire at any
  point in a page's lifecycle, not only when `capture` is dispatched.
- `cta_clicks` runs opportunistically whenever the engine executes a `click` action, not on
  `capture`, because it exists to record actual click events as they happen, not evidence
  visible on demand. Its evidence (visible text, accessible name, element type, destination
  URL) is read from the target element immediately before the click executes, since a click
  can navigate away and take that element with it.
- `journey_path` runs on every completed step regardless of which action was selected, because
  it is the ordered navigation history itself, not evidence pulled from the page.
- `errors` attaches page-level listeners (page JS errors, console errors, failed network
  requests) for the lifetime of the run, from just before the first navigation, for the same
  reason as `ga4_network_events`: these can fire at any point in a page's lifecycle. It also
  records a diagnostic entry directly from the core loop whenever a navigation/action fails or
  times out, a click target isn't found among the observed interactive elements, or a safety
  guardrail (including `maxSteps`/`maxBacktracks`/loop detection) stops the run — none of which
  are tied to the `capture` action either.

### Generic action-attributed analytics capture

Every journey (configurator, test drive, dealer locator, ...) needs the same kind of evidence
about the clicks the engine actually made: what was clicked, what changed as a result, and
whether that click actually advanced the journey. Rather than a per-journey capture function,
this is one generic mechanism, layered onto the existing `cta_clicks` capture (which already
records every dispatched `click` unconditionally, gated only on `captureModules` — see above):
when a task also requests `data_layer_evidence` and/or `ga4_network_events`, each `cta_clicks`
entry additionally carries an `actionAnalytics` object built entirely from evidence the engine
already reads or already collects elsewhere — no new browser reads beyond a `dataLayer`
before/after snapshot pair and a `page.title()` read, and no additional model call:

- `dataLayerDelta` — a generic, mechanical before/after **delta** of `window.dataLayer`
  around this one click (`src/capture-modules/dataLayerDelta.ts`), never a full re-snapshot.
  `available` distinguishes "no `dataLayer` array exists at all" from "it exists but nothing
  new was pushed" (empty `newEntries`); `replaced` flags the array having been reset or
  reassigned (including the ordinary case of a full page navigation, which always starts a
  fresh JS context) rather than appended to, in which case `newEntries` is the entire post-click
  array rather than a suffix.
- `ga4RequestsObservedDuringActionWindow` — GA4-style requests observed in a short, fixed
  window (`GA4_ACTION_WINDOW_MS`, 300ms) immediately after the click, sliced from the same
  persistent `ga4_network_events` listener that already runs for the run's whole lifetime (no
  second listener). Named `...ObservedDuringActionWindow`, deliberately never
  `...CausedByClick` or similar: a request observed inside this window is temporally
  correlated with the click, never asserted to have been caused by it.
- `advancedJourney` — `true` iff the click's resulting URL or title differs from before it, or
  a success criterion newly became satisfied as a direct result of it. A purely mechanical
  fact, not a model judgement.
- `newlySatisfiedCriteriaIds` — ids of success criteria that were unsatisfied before this click
  and satisfied immediately after it, computed as the delta of the engine's own
  `satisfiedCriteriaIds` around this one click.
- `verifierDecisions` — any `SemanticCriterionVerifier` decisions made while evaluating success
  criteria immediately after this click (sliced from that verifier's own decision log), so a
  verifier verdict is directly attributable to the click that produced it.

Every field composes with which capture modules the task actually requested: `dataLayerDelta`
is present only when `data_layer_evidence` was also requested; `ga4RequestsObservedDuringActionWindow`
only when `ga4_network_events` was; `advancedJourney` is always present whenever `cta_clicks` is
requested and a click was dispatched, since it costs nothing extra to compute. No new
capture-module name or task-request field was needed for any of this.

### Cross-client analytics-capture-evidence fix: provenance, popups, and GA4 request bodies

A production run against a real client's "Request a Quote"/"View Offer Details"-style CTA
showed three structural gaps in the mechanism above, none of them brand- or client-specific:

1. **Popup/new-context capture.** A click that opens a new browsing context
   (`target="_blank"`, or a `window.open()` call from a click handler) used to be closed
   immediately, before any capture code ever ran against it — whatever GA4 request or
   `dataLayer.push()` its own click handler fired *inside that context* was permanently lost.
   `src/capture-modules/popupCapture.ts`'s `adoptPopupForCapture` now instruments a popup as
   early as possible (attached the instant Playwright's own `"popup"` event fires — see
   `src/actions/click.ts`'s `onPopup` handler — not after the click's own dispatch/navigation
   handling has already run its course) for a short, bounded window
   (`POPUP_ADOPTION_WINDOW_MS`), then closes it. The engine still never adopts the popup as
   its own tracked page — navigation safety/`allowedDomains` and the existing generic
   `destinationUrl` fallback (`src/actions/click.ts`) are entirely unchanged; this is
   capture-only. `ActionResult`/`CtaClickCapture` gain `openedNewContext` (a popup was
   opened at all) and `observedNewContext` (it was actually instrumented before closing,
   vs. neither capture module being requested at all).
2. **Frame/context provenance and the click-vs-navigation race.** `data_layer_evidence` and
   `ga4_network_events` entries now carry a generic `source`
   (`"main_frame"`/`"child_frame"`/`"popup_context"`), `contextId`, and — for a child
   frame — `frameOrigin`. `captureDataLayer` (`src/capture-modules/dataLayer.ts`) is now
   frame-aware, reusing `src/observation/frames.ts`'s existing same-origin child-frame
   discovery rather than reading only the main document. Separately,
   `attachDataLayerPushCapture` attaches a real-time `dataLayer.push` observer (a
   `page.exposeBinding` + `page.addInitScript` pair, re-applied on every navigation) that
   captures a push the moment it happens, in Node, independent of the per-step full-array
   snapshot — this is what recovers a click handler's own `dataLayer.push()` when it fires
   immediately before a same-tab navigation that would otherwise tear down the JS context
   (and reset `window.dataLayer` to a fresh array) before any later snapshot could see it.
   **Consequence for consumers:** a page's dataLayer evidence can now be split across more
   than one `data_layer_evidence` entry sharing that page's own `url`/`stepIndex` (the
   per-step snapshot, plus any real-time push entries for the same pushes) — a caller must
   flatten every entry for a given `url`/`stepIndex`, never assume a single lookup is the
   complete picture (this is why correlation is keyed on `stepIndex`/`contextId`, not
   positional indexing).
3. **GA4 request completeness.** `attachGa4NetworkCapture` (`src/capture-modules/ga4NetworkEvents.ts`)
   now also reads `request.method()` and — for a POST/`sendBeacon` hit — the raw body
   (`postDataRaw`, bounded to `MAX_GA4_POST_BODY_BYTES` and flagged `truncated` rather than
   dropped past that), plus a generic, best-effort form-urlencoded parse of it
   (`postDataParams`; never attempted when the body doesn't unambiguously look like
   `key=value` pairs). `measurementId` and `consentState` are mechanically read from GA4's
   own fixed, protocol-level parameter names (`tid`; `gcs`/`dma`/`dma_cps`) across the union
   of query and body params — never inferred, never brand/client vocabulary.

None of this adds brand/vendor/CTA-label logic anywhere in `src/capture-modules` or
`src/actions`: `source`, `contextId`, `frameOrigin`, `truncated`, `method`, `postDataRaw`,
`postDataParams`, `measurementId`, `consentState`, `openedNewContext`, and
`observedNewContext` are all generic, mechanically-derived facts about *how* evidence was
captured, never an interpretation of what it means — mapping raw evidence to a specific
client's reporting columns remains n8n's job (`docs/n8n-integration.md` §6), unchanged.

## 9. HTTP API boundary (n8n integration)

n8n submits a `task-request` JSON (see `schemas/task-request.schema.json`) over HTTP and
receives a `task-response` JSON (see `schemas/task-response.schema.json`) back. Both are
schema-validated at the boundary. n8n owns everything downstream: forms, Google Sheets,
BigQuery, alerting. See `docs/n8n-integration.md` for the API contract. The engine itself does
not know n8n exists beyond "something calls this HTTP API with a validated JSON body."

## 10. TypeScript folder structure

The v1 scaffold below is built and covered by an automated local proof-of-concept test.
Pieces from the original target layout that are not part of this phase (Claude reasoning
client, HTTP API, browser session manager, structured logging, env/config loading) are noted
as not-yet-built rather than removed from the plan — see §11.

```
/src
  /core                   # generic navigation loop / orchestration state machine
    engine.ts             # top-level runTask(taskRequest) -> taskResponse
    loop.ts               # navigate -> observe -> decide -> act -> check-success iteration
    state.ts              # run state: step count, backtrack count, visited-state history
    routeMemory.ts         # Route Memory (see §16): decision-point fingerprinting,
                            # candidate identity, and the per-run RouteMemory store
    successEvaluator.ts    # evaluates successCriteria against the live page
    semanticPageMatch.ts    # generic objective-vocabulary-overlap scoring for the
                            # semantic_page_match criterion type, used only by successEvaluator.ts
    initialNavigation.ts   # the engine's one-off first page.goto(), via robustNavigation.ts
    robustNavigation.ts    # shared domcontentloaded-first goto + timeout-recovery logic,
                            # used by initialNavigation.ts and by src/actions/navigate.ts
                            # and click.ts for in-loop action navigation
    boundedArray.ts         # generic keep-most-recent-N append-with-cap helper (see §13)
    memoryDiagnostics.ts    # bounded process.memoryUsage() sampling (see §13)

    /journeyMemory          # Persistent Cross-Run Journey Memory (see §29 and docs/journey-memory.md)
      sanitizer.ts            # URL/page-identity sanitization, allowlist field extraction
      tiering.ts               # domain/market tiered hierarchy (tier1-4)
      scoring.ts                # multi-signal candidate scoring (never word-overlap alone)
      store.ts                   # Redis keyspace (nav-engine:journey-memory:*), atomicity
      storeFactory.ts             # fail-safe (never fail-fast) store construction from env
      retention.ts                 # dedup/outcome-precedence/confidence-decay/eviction
      promptSummary.ts              # bounded prompt-injection summary builder
      segmentBuilder.ts              # sanitized forward/recovery segments from a run's steps
      service.ts                     # retrieval + write-back orchestration, time budgets

  /config                 # env-based configuration, read once and fail-fast at startup
    initialNavigationConfig.ts # INITIAL_NAVIGATION_TIMEOUT_MS
    actionNavigationConfig.ts  # ACTION_NAVIGATION_TIMEOUT_MS (navigate action / clicks that navigate)
    taskStoreConfig.ts         # TASK_RECORD_TTL_SECONDS / RUN_STALE_THRESHOLD_MS / HEARTBEAT_INTERVAL_MS
    concurrencyConfig.ts       # MAX_CONCURRENT_TASKS (see §13)
    captureLimits.ts           # bounded-growth ceilings for capture collections (see §13)
    journeyMemoryConfig.ts     # JOURNEY_MEMORY_* flags/timing (see §29)

  /api                    # HTTP API boundary (n8n integration, see §9) and run lifecycle
    server.ts               # createApiServer(): routing, auth, concurrency check
    runner.ts                # executeTaskAsync(): browser/page lifecycle, heartbeat, cleanup
    auth.ts                   # bearer-token auth
    taskStore.ts               # TaskStore interface + RunRecord/RunStatus/StaleReason types
    inMemoryTaskStore.ts        # default, non-persistent TaskStore implementation
    redisTaskStore.ts            # opt-in, persistent TaskStore implementation (see §13)
    taskStoreFactory.ts           # TASK_STORE/REDIS_URL-based backend selection, fail-fast
    staleDetection.ts              # shared idle-past-threshold -> "stale" transition (see §13)
    workerIdentity.ts               # one WORKER_ID per process instance (see §13)
    concurrencyLimiter.ts            # MAX_CONCURRENT_TASKS in-process counter (see §13)
    validation.ts                     # request/response JSON Schema validation
    version.ts                         # API_VERSION
    main.ts                             # process entry point

  /actions                # controlled action vocabulary, one deterministic executor each
    click.ts
    scroll.ts
    wait.ts
    goBack.ts
    navigate.ts
    capture.ts
    stopSuccess.ts
    stopBlocked.ts
    stopFailure.ts
    index.ts              # action registry / dispatch table

  /observation            # compact structured page observation, no raw HTML
    observationBuilder.ts

  /discovery               # deterministic preflight domain discovery (see §12), runs once
                            # before the Claude-driven loop starts -- no reasoning-layer call
    registrableDomain.ts    # PSL-backed eTLD+1 lookup (tldts), never string-splitting
    hostSafety.ts            # protocol/localhost/loopback/link-local URL safety checks
    relevance.ts              # generic objective-text overlap scoring for candidate links
    pageSignals.ts             # Playwright: canonical URL + candidate anchors off the live DOM
    domainDiscovery.ts          # pure computeDomainDiscovery() + runDomainDiscovery() orchestrator
    index.ts                     # barrel export

  /reasoning               # pluggable decision-provider boundary
    reasoningProvider.ts    # ReasoningProvider interface
    mockReasoningProvider.ts # deterministic stand-in; default provider, no Claude API call
    claudeReasoningProvider.ts       # real Claude-backed provider (see §6)
    promptBuilder.ts                 # builds the compact prompt from ReasoningContext
    claudeDecisionSchema.ts          # strict Zod schema for the one-decision structured output
    validateClaudeDecision.ts        # engine-side re-validation before a decision is trusted
    reasoningModelClient.ts          # SDK-agnostic model-client boundary (fakeable in tests)
    anthropicReasoningModelClient.ts # the only file importing @anthropic-ai/sdk
    config.ts                        # env config for ClaudeReasoningProvider
    providerFactory.ts               # REASONING_PROVIDER-based provider selection

  /capture-modules         # pluggable, task-specific evidence extraction
    pageVisits.ts           # implemented
    pageMetadata.ts         # implemented
    dataLayer.ts             # implemented (data_layer_evidence) -- frame-aware per-step
                              # snapshot (captureDataLayer) plus a real-time
                              # dataLayer.push observer (attachDataLayerPushCapture) that
                              # survives a same-tab navigation race, see §8 above
    dataLayerDelta.ts        # implemented -- generic before/after dataLayer delta used by
                              # the action-attributed analytics capture below, distinct from
                              # dataLayer.ts's own per-step full-snapshot capture
    ga4NetworkEvents.ts      # implemented -- GET query params, POST/sendBeacon body
                              # (bounded, generically parsed), measurementId/consentState
    popupCapture.ts           # implemented -- bounded popup/new-context adoption, see §8 above
    captureContext.ts         # shared contextId constants (MAIN_CONTEXT_ID, popupContextId)
    screenshots.ts           # implemented
    finishPageCtas.ts        # implemented
    ctaClicks.ts             # implemented -- also builds the optional actionAnalytics
                              # object (generic action-attributed analytics capture, §8)
    journeyPath.ts           # implemented
    errors.ts                # implemented (errors)
    registry.ts             # tracks which of the schema's captureModule names are implemented

  /safety                  # guardrails independent of the reasoning layer
    domainGuard.ts
    limitsGuard.ts
    repeatedActionGuard.ts
    loopDetector.ts
    consentPolicyGuard.ts   # deterministic ConsentInteractionPolicy vs. self-reported
                            # ConsentControlIntent check (see "Deterministic consent-policy
                            # enforcement" above) -- reused by both validateClaudeDecision.ts
                            # and this package's own validateDecision()
    index.ts               # aggregates the guards into one validateDecision() call

  /types                   # TS types mirroring /schemas/*.json
    actions.ts
    captureModule.ts
    task-request.ts
    task-response.ts
    consentControl.ts       # ConsentControlIntent -- a reasoning/diagnostics-only vocabulary
                            # type, never part of the request wire shape, kept in its own file
                            # so src/types stays self-contained (no src/types file imports
                            # outside src/types)
    routeMemory.ts          # Route Memory (see §16) shared type shapes -- kept here (not in
                            # core/routeMemory.ts) so src/reasoning can depend on the type
                            # shapes without depending on src/core's implementation module

  index.ts

/schemas                   # versioned JSON Schemas (source of truth for the contract)

/examples                  # example task requests per use case

/docs

/tests
  integration/
    local-poc.test.ts      # drives the engine against the local fixture end to end
  unit/
    promptBuilder.test.ts             # asserts the Claude prompt is compact + non-sensitive
    validateClaudeDecision.test.ts    # business-rule validation of a Claude decision
    claudeReasoningProvider.test.ts   # provider behavior via an injected fake model client
    providerFactory.test.ts           # REASONING_PROVIDER selection behavior
    fakes/, helpers/                  # deterministic test doubles, no network/API key
  manual/
    claudeReasoningProviderSmokeTest.ts # opt-in real-API smoke test (see README); not run by npm test
  fixtures/                 # start.html / success.html used by the local PoC
  helpers/
    staticServer.ts         # local-origin HTTP server for the fixture pages
```

Key intent behind this layout:

- `core`, `actions`, `observation`, `reasoning`, `safety`, and `discovery` contain **zero**
  references to automotive/GA4/brand concepts.
- `capture-modules` is the only directory allowed to know what a "dataLayer event" or an
  "offer card" is, and even there each module only knows its own concern. `page_visits`,
  `page_metadata`, `data_layer_evidence`, `ga4_network_events`, `screenshots`,
  `finish_page_ctas`, `cta_clicks`, `journey_path`, and `errors` are implemented;
  `offer_extraction` remains a reserved name in the schema's `captureModule` enum, not yet
  built.
- `types` mirrors `/schemas/*.json` so the engine's internal types and the wire contract
  cannot silently drift.

## 11. What the v1 scaffold does and does not include

This phase implements the core loop end to end against a **mock reasoning provider** and a
**local HTML fixture** by default, plus a real, opt-in **Claude-backed reasoning provider**
(`ClaudeReasoningProvider`, selected via `REASONING_PROVIDER=claude`; see §6) — automated tests
and the default configuration still never make a network call to Claude, n8n, or any real
website. See `docs/v1-scope.md` for the full scope boundary. Deliberately not built yet:

- The HTTP API surface for n8n (`/api`) exists as a local proof of concept only (see
  README.md "Local HTTP API"); a browser session manager (`/browser`) and structured
  per-run logging beyond the response's `steps` array plus `ClaudeReasoningProvider`'s
  in-memory decision log (`/logging`) remain unbuilt. A general env/config loading module
  now exists at `src/config` (`initialNavigationConfig.ts`, `actionNavigationConfig.ts`),
  alongside the reasoning-provider-scoped `src/reasoning/config.ts`.
- Computing a monetary cost from reasoning-provider token usage — `diagnostics.reasoningProvider`
  reports raw token counts (see §6) so cost can be computed downstream against whatever pricing
  applies at query time; the engine deliberately never hardcodes a per-token price.
- Using `TaskRequest.outputSchemaVersion` to change what shape of response the engine returns —
  it is validated at intake but the engine always returns the current `TaskResponse.schemaVersion`
  ("1.2.0") regardless of what a caller declares it expects; version-negotiated response shapes
  are not built.
- Capture modules beyond `page_visits`, `page_metadata`, `data_layer_evidence`,
  `ga4_network_events`, `screenshots`, `finish_page_ctas`, `cta_clicks`, `journey_path`, and
  `errors` (`offer_extraction` remains a reserved name, not yet built).
- `formSubmissionGuard` / `dataEntryGuard` as separate modules — until form submission or
  data entry is exercised by a real task, this stays unimplemented rather than speculative.
- A `/prompts` directory — the Claude prompt lives in `src/reasoning/promptBuilder.ts` and is
  covered by `tests/unit/promptBuilder.test.ts`, but is not yet split into a separately
  versioned `/prompts` asset.

## 12. Preflight domain discovery

A caller submitting a task should never be required to already know every domain and
subdomain a journey might touch (e.g. that a configurator lives on a separate
`configurator.` subdomain from the marketing site's `www.`). `src/discovery` implements a
**deterministic preflight phase** that runs once, before the Claude-driven navigate → observe
→ decide → act loop ever starts, and produces the `allowedDomains` set the rest of the run
enforces. Nothing in this phase calls the reasoning layer, and nothing in it is
automotive/GA4/brand-specific — see §2's layer table.

### What preflight does

1. **Validates `startUrl` with the standard URL parser** (`new URL(...)`, never string
   splitting or a regex). A non-http/https protocol, or a URL that doesn't parse at all, is
   rejected before any navigation is attempted (`src/discovery/hostSafety.ts`,
   `assessUrlSafety`).
2. **Performs the engine's one-off initial navigation** to `startUrl` (via
   `src/core/initialNavigation.ts`, reusing the existing domcontentloaded-first
   goto + timeout-recovery logic), capturing the actual HTTP **redirect chain**
   Playwright observed (`src/core/robustNavigation.ts`'s `RobustGotoOutcome.redirectChain`,
   built from the navigation `Response`'s `request().redirectedFrom()` chain).
3. **Determines the registrable domain** (eTLD+1) of the start hostname and the redirect
   landing hostname via `tldts`, a maintained Node.js library backed by the Public Suffix
   List — never derived by splitting or regexing the last two hostname labels (which breaks
   on multi-label public suffixes like `co.uk` or `github.io`). See
   `src/discovery/registrableDomain.ts`.
4. **Inspects the landed page** (`src/discovery/pageSignals.ts`) for:
   - its `<link rel="canonical">` URL, when present;
   - **visible actionable anchors** (any `<a href>` that is actually rendered, same
     visibility test the observation builder uses);
   - **relevant navigation anchors** — anchors inside a generic semantic landmark (`<nav>`,
     `[role="navigation"]`, `<header>`, `<footer>`), never a brand-specific selector;
   - **candidates likely to help achieve the objective** — anchors whose visible/accessible
     text shares words with the task's `objective` (and optional `journeyType` hint), via a
     generic token-overlap score (`src/discovery/relevance.ts`) with no automotive/CTA
     vocabulary baked in.
5. **Produces a proposed `allowedDomains` list** (`computeDomainDiscovery` in
   `src/discovery/domainDiscovery.ts`) *before* the main navigation task begins, per the
   conservative validation policy below. `src/core/engine.ts` unions this with whatever
   `allowedDomains` the caller explicitly supplied (if any) into the final set the safety
   layer (§7) enforces for the whole run, and reports the full picture at
   `TaskResponse.diagnostics.domainDiscovery` (`schemas/task-response.schema.json`
   `$defs/domainDiscoveryDiagnostics`).

### Conservative candidate-validation policy

**Automatically trusted**, no caller/operator review needed:

- the **exact `startUrl` hostname** — the caller's own explicit choice;
- the **redirect-landing hostname**, when it differs from the start hostname — a direct,
  server-controlled consequence of navigating to the caller-approved `startUrl`, not page
  content a third party could plant;
- any hostname — found via the redirect landing, the canonical URL, or any anchor — that
  shares a **PSL registrable domain** with the start host or the landing host (a
  same-organization subdomain, e.g. discovering `configurator.example.com` from
  `www.example.com`).

**Never automatically trusted:** a hostname on a *different* registrable domain, however it
was discovered — a canonical tag, a nav-landmark link, or even a link whose text closely
matches the objective. A page's own content (including its `<link rel="canonical">`) is not
proof that the site owner intends the engine to navigate there; it is surfaced as an
`externalCandidates` entry, with the evidence that produced it, so a caller/operator can
review it and add it to the task's `allowedDomains` explicitly if the run is meant to cross
into it. **A candidate external registrable domain is never trusted merely because it
appears in a link.**

**Always rejected as a candidate**, regardless of source (redirect, canonical, anchor):

- any protocol other than `http`/`https` (`mailto:`, `tel:`, `javascript:`, `data:`, `ftp:`,
  ...);
- `localhost` (and any `.localhost` host);
- loopback addresses (`127.0.0.0/8`, `::1`);
- link-local addresses (`169.254.0.0/16`, `fe80::/10`).

The one exemption from the last three checks is the caller's own explicit `startUrl` host
(`hostSafety.ts`'s `allowLoopbackAndLinkLocal` option) — a caller may deliberately point the
engine at a local/dev target (this repo's own fixtures run on `127.0.0.1`), and that is the
caller's choice to make. Every host *discovered* during preflight — a redirect landing on a
different host, a canonical URL, a page anchor — is always assessed with that exemption left
off, precisely so a page cannot smuggle in trust for an internal/loopback target (e.g. a
cloud metadata endpoint) just by linking to it. If the redirect landing host itself (or an
intermediate redirect hop) fails this check, preflight blocks the run outright
(`DomainDiscoveryResult.blockedReason`) rather than proceeding with an unsafe navigation.

### What the caller sees

`TaskRequest.allowedDomains` is now **optional** (schema `1.1.0`; previously required with
`minItems: 1`). When present, every listed hostname is still trusted unconditionally, on top
of whatever preflight discovers. `TaskRequest.journeyType` is a new optional free-text field,
purely advisory — blended into the same objective-relevance scoring, never parsed for
domain-specific control flow. `TaskResponse.diagnostics.domainDiscovery` (schema `1.2.0`)
reports `trustedDomains` (hostname + reason + evidence), `externalCandidates` (never
auto-trusted, with the evidence and reason why), `rejectedCandidates` (what was rejected and
why), `proposedAllowedDomains` (what preflight itself added), and `allowedDomainsUsed` (the
final enforced set) — see `examples/minimal-preflight-discovery-task.json` for a task that
supplies only `startUrl`, `objective`, and `journeyType`.

## 13. Memory stability and run persistence

A production incident (a Render instance running the API at its 512MB memory ceiling was
OOM-killed mid-run, wiping the in-memory task store; the next status poll for a still-valid
`runId` returned 404 instead of any useful terminal state) drove two related, but
independent, hardening changes. Neither introduces a Tier 3 worker/API process split —
both stay within the existing single-process API server.

### Confirmed memory-risk findings

Investigation of the browser/task lifecycle (`src/api/runner.ts`, `src/core/engine.ts`,
`src/api/taskStore.ts` as they were before this section's changes) found:

- One Chromium browser and one page per run, cleaned up in `finally` blocks — no
  browser/context/page leak. Playwright listener registrations (`ga4NetworkEvents.ts`,
  `errors.ts`) are all detached via the same `finally` in `engine.ts`.
- Screenshots are written to disk as PNG files; only the file path string is held in
  memory (`captures.screenshots`), never a base64 string or Buffer — but the *array* of
  those path strings, and separately `TaskResponse.steps` (each carrying a full
  `Observation`, including `interactiveElements`), were both confirmed unbounded across a
  run's lifetime (see "Evidence-retention limits" below).
- No duplication of the completed `TaskResponse` object itself was found: it is built once
  in `engine.ts`, held by a single reference as it passes through `runner.ts` into the
  `TaskStore` record, and the only other copy that ever exists is the transient JSON string
  produced once per HTTP response write (`JSON.stringify`) -- not a persistent second copy.
- The task store never evicted completed/failed records — every run's full
  `TaskResponse` stayed in the process's memory for its entire lifetime, accumulating
  across runs. This was the largest confirmed contributor.
- No concurrency limit existed: every accepted run launched its own full Chromium
  instance with no ceiling.
- `captureDataLayer` (`src/capture-modules/dataLayer.ts`) read the *entire* current
  `window.dataLayer` on every step (not a delta), so on a page whose dataLayer keeps
  growing, memory used by this one capture grew worse than linearly within a single run.
- `captures.ga4_network_events` and `captures.errors` accumulated for a run's entire
  lifetime via persistent listeners, with no cap.
- `chromium.launch()` was called with no memory-reducing flags.

### Bounded capture collections

`src/config/captureLimits.ts` defines generic, content-agnostic ceilings applied via
`src/core/boundedArray.ts`'s `appendBounded` (keep-most-recent-N, drop oldest):
`MAX_DATA_LAYER_RAW_ENTRIES_PER_SNAPSHOT` (200), `MAX_GA4_NETWORK_EVENTS` (500),
`MAX_ERROR_ENTRIES` (200). None of these know anything about a specific site, brand, or
capture semantics beyond "array, entry, cap". These three are fixed, not
env-configurable — they bound noisy, purely-diagnostic streams where only recency matters.

### Evidence-retention limits (screenshots, steps, interactive elements)

A keep-most-recent-only cap is the wrong shape for evidence that represents a *journey*:
`captures.screenshots`, `TaskResponse.steps`, and each stored step's
`observation.interactiveElements` were all confirmed unbounded, and naively dropping the
oldest would silently lose "where the run started" while keeping only its tail. Bounded
instead via `src/core/boundedArray.ts`'s `capPreservingEnds` / `appendBoundedPreservingEnds`
-- keep the first `keepFirst` entries permanently, then a keep-most-recent-N window over
the rest, so a run's beginning *and* its end both survive. `keepFirst` is always clamped to
at most half of the configured max, so a large `keepFirst` (or a small configured max) can
never fully suppress the tail -- the most recent entry always survives.

Unlike the fixed diagnostic caps above, how much journey evidence to retain is a
legitimate per-deployment tuning choice, so these three ceilings ARE env-configurable
(`src/config/captureLimits.ts`'s `readMaxScreenshotsPerRun` / `readMaxStoredSteps` /
`readMaxStoredInteractiveElementsPerObservation`, each fail-fast on an invalid value):

- `MAX_SCREENSHOTS_PER_RUN` (default 20, keeps the first 2) — applied in
  `src/actions/capture.ts`.
- `MAX_STORED_STEPS` (default 50, keeps the first 5) — applied incrementally in
  `src/core/engine.ts`'s main loop, so the array never grows past the limit at any point
  during a run, rather than growing unbounded and only being trimmed at the end.
- `MAX_STORED_INTERACTIVE_ELEMENTS_PER_OBSERVATION` (default 100, split evenly between
  earliest and latest) — applied per step, via `engine.ts`'s `boundStepLogForStorage`,
  **only to what gets stored** in the response. The live `Observation` object the
  reasoning/validation loop itself uses to decide and validate actions (e.g. confirming a
  clicked element was actually present) is never touched — confirmed by a regression test
  (`tests/integration/evidenceRetentionLimits.test.ts`) that runs a real journey against a
  fixture with 40+ interactive elements, a storage cap far below that count, and asserts
  the run still succeeds.

### Memory-safe Chromium launch flags

`src/api/runner.ts` launches Chromium with flags that reduce its own memory footprint
without touching rendering fidelity or multi-frame behaviour (`--disable-dev-shm-usage`,
`--disable-gpu`, `--disable-extensions`, `--disable-background-networking`,
`--disable-default-apps`, `--disable-sync`, `--metrics-recording-only`, `--mute-audio`,
`--no-first-run`). Deliberately excludes `--single-process`, which would destabilize the
multi-frame handling `observationBuilder.ts` and frame-aware observation depend on.

### Memory diagnostics

`src/core/memoryDiagnostics.ts` records a bounded (`MAX_MEMORY_SAMPLES = 50`,
keep-most-recent) series of `process.memoryUsage()` samples at run start, after each
step, and after browser/context cleanup, surfaced as `TaskResponse.diagnostics.memory`
(response schema `1.7.0`). Purely diagnostic, generic Node runtime evidence — never
anything about the page/task being run — so an out-of-memory incident can be correlated
with a run's own memory trend after the fact.

**Diagnostic logging is never treated as an OOM fix.** An OOM SIGKILL from the OS/container
is uncatchable by any JS exception handler; this repo deliberately does not add a
`process.on("uncaughtException")`/`process.on("unhandledRejection")` handler and frame it
as solving memory exhaustion. `src/api/main.ts`'s existing `SIGINT`/`SIGTERM` graceful
shutdown is unrelated (a clean shutdown signal, not a crash).

### Run-record persistence (`TaskStore`)

`src/api/taskStore.ts` defines a backend-agnostic `TaskStore` interface
(`createRun`/`getRun`/`completeRun`/`failRun`/`heartbeat`, all `Promise`-returning) with
two implementations:

- `src/api/inMemoryTaskStore.ts` — the default (`TASK_STORE` unset or `memory`). Same
  behaviour as before this change (nothing survives a process restart), used for local
  development and the test suite.
- `src/api/redisTaskStore.ts` — opt-in (`TASK_STORE=redis`, requires `REDIS_URL`). One
  Redis key per run (`nav-engine:run:<runId>`), the whole `RunRecord` as its JSON value,
  written via `SET key value EX <ttlSeconds>` with the TTL refreshed on every write. A run
  record now survives an API process restart because it lives in Redis, not in the killed
  process's own memory — directly addressing the incident above.

`src/api/taskStoreFactory.ts` selects the backend from `TASK_STORE`/`REDIS_URL` and,
matching this repo's existing fail-fast-at-startup convention (`src/api/auth.ts`,
`src/config/initialNavigationConfig.ts`), aborts server creation clearly if `TASK_STORE=redis`
is configured but Redis is unreachable, rather than serving requests that would each fail
individually once they tried to persist.

**Test coverage against a real Redis server, not only a mock.** `tests/unit/
redisTaskStore.test.ts` and `tests/unit/taskStoreFactory.test.ts` use `ioredis-mock` (an
in-process substitute) for fast, dependency-free coverage of the store's own logic.
`tests/integration/redisRealServer.test.ts` additionally runs the same create/get/complete
round-trip, plus a cross-connection persistence check (a fresh `TaskStore`/client pair
reading a record an earlier one wrote — the real-server equivalent of "survives an API
process restart"), against an **actual Redis server**, exercising the real wire protocol
end to end. CI provides this via a GitHub Actions service container (`.github/workflows/
ci.yml`'s `redis` service, `redis:7-alpine`, exposed at `localhost:6379`), so every PR
run covers the real path. Locally, `npm test` runs this file too, but it skips gracefully
(not a failure) if it can't reach a Redis server within 1.5s — running a local Redis
first (e.g. `redis-server` or `docker run -p 6379:6379 redis:7-alpine`) makes it exercise
the real path locally as well; `REDIS_URL_FOR_TESTS` overrides the default
`redis://127.0.0.1:6379` if needed.

### Heartbeat and stale detection

While a run is active, `executeTaskAsync` (`src/api/runner.ts`) refreshes its run record
every `HEARTBEAT_INTERVAL_MS` (default 15000ms). Each record also carries a `workerId` —
one random-token-plus-PID identity per process instance (`src/api/workerIdentity.ts`),
guaranteed to differ after a restart even if the OS reuses the PID.

`src/api/staleDetection.ts`'s `applyStaleDetection`, run lazily whenever a `"running"`
record is read, checks whether it has gone idle past `RUN_STALE_THRESHOLD_MS` (default
90000ms). If so, the record's status becomes `"stale"` with a `staleReason`:

- `"worker_lost"` — the record's `workerId` differs from the reading process's own: the
  run's owning process is gone (e.g. the OOM-restart scenario this section exists to fix).
- `"run_stale"` — the same process still owns the record but stopped heartbeating anyway
  (e.g. a hung run).

`GET /v1/tasks/:runId` returns this as a clear terminal-ish status
(`{status: "stale", staleReason}`) instead of an indefinite `"running"` answer or a
confusing 404. This wrapper status is outside the schema-governed `result` field (see §9),
so it required no `schemaVersion`/`outputSchemaVersion` bump; a caller (e.g. n8n) that
wants to recognize `"stale"` explicitly is a separate, later integration change.

### Concurrency limit

`src/api/concurrencyLimiter.ts` is a simple in-process counter (`tryAcquire`/`release`),
checked synchronously (no `await` between the capacity check and the increment) in
`handleCreateTask` before a run is accepted. `MAX_CONCURRENT_TASKS` defaults
conservatively to 1, since each accepted run launches its own full Chromium instance — a
meaningful fraction of a small (e.g. 512MB) instance's memory budget. Once at capacity,
`POST /v1/tasks` returns `503 {error: "concurrency_limit_reached"}` — rejection, not
queueing (a queue is Tier-3-adjacent infrastructure, deliberately out of scope here).

## 14. Low-memory browser mode

A second production incident occurred even with every §13 mitigation deployed
(screenshots removed from the calling n8n workflow's own `captureModules` selection,
`MAX_CONCURRENT_TASKS=1`, bounded stored captures/steps/observations, and the memory-safe
Chromium launch flags): a run still exceeded a 512MB Render instance's memory ceiling, was
OOM-killed, and correctly surfaced as `{status: "stale", staleReason: "worker_lost"}` per
§13's own heartbeat/stale-detection design. Every §13 mitigation targets memory held by
the **Node.js orchestration process** (stored captures, run records, diagnostics samples);
none of them touch memory used by the **Chromium browser process itself**, which every
run launches one of. This section addresses that remaining, larger contributor without
requiring a Render plan upgrade or the Tier 3 worker/API process split.

### Investigation findings

- **Resource types loaded, before this change**: all of them, unfiltered — `runner.ts` had
  no `page.route()` or resource-blocking context option prior to this change, confirmed by
  inspection.
- **Can Playwright request routing safely block image/media/font?** Yes.
  `page.route("**/*", handler)` intercepts every request before it resolves;
  `request.resourceType()` classifies it as one of Playwright's fixed vocabulary
  (`document, stylesheet, image, media, font, script, texttrack, xhr, fetch, eventsource,
  websocket, manifest, other`), so a handler can single out `image`/`media`/`font` without
  any URL-pattern or brand-specific matching.
- **Does document/script/stylesheet/xhr/fetch/beacon-GA4 traffic remain available?** Yes —
  only `image`/`media`/`font` are touched; every other resource type is passed through via
  `route.continue()` unmodified.
- **Could blocking image/media/font prevent a configurator from rendering controls or
  firing analytics?** Low residual risk: DOM structure, CSS layout, and JavaScript
  execution (including `fetch`/`xhr` calls and `dataLayer` pushes) are unaffected by
  blocked image/media/font bytes. The one edge case is a control whose own visibility is
  conditioned on that specific image's `load` event firing (rare in practice, and not
  present in this repo's own capture-module assumptions). Confirmed empirically (not just
  argued) in `tests/integration/lowMemoryBrowserMode.test.ts`: a fixture's trim-selection
  buttons remain visible interactive elements, and its own `dataLayer` push, `fetch` call,
  and GA4 `<img>`-beacon parameters are all still captured, with every image/font/media
  request blocked before reaching the origin server.
- **GA4/analytics capture safety, specifically**: `src/capture-modules/ga4NetworkEvents.ts`
  listens on `page.on("request", ...)`, which Playwright fires the moment a request is
  *issued* — independent of how routing later resolves it (`continue`/`abort`/`fulfill`).
  A GA4 beacon fired via `new Image().src = ...` (resourceType `"image"`) is therefore
  still observed and parsed for its query parameters even though its actual network
  delivery is blocked. This is the property that makes blocking `image` safe for the
  analytics use case without a beacon-URL exception.
- **Service workers, cache, video, WebGL, preloaded resources**: service worker
  registration is disabled for the run's page (`newPage({serviceWorkers: "block"})`) since
  a single-shot run torn down immediately after gets no benefit from it. Browser cache is
  already a non-issue — each run gets a fresh, non-persistent context. Preloaded resources
  are covered automatically (a preloaded font still surfaces with resourceType `"font"`).
  WebGL/3D-viewer rendering and video decoding are plausible additional contributors for a
  3D configurator viewer specifically, but are **not addressed by this change** — blocking
  them is more invasive and not required by the stated use case; noted here as a candidate
  for a future, separately-justified change if a 3D-viewer-heavy run still exceeds budget.
- **Can browser-process memory be measured separately from Node's own memory?** No, not
  via the API this engine uses: `chromium.launch()` returns a `Browser` object with no
  `.process()` accessor (confirmed against Playwright's own type definitions — only
  `BrowserServer`, returned by the unused `chromium.launchServer()`, and
  `ElectronApplication` expose one). `src/core/memoryDiagnostics.ts`'s
  `process.memoryUsage()` samples have therefore only ever measured the Node.js
  orchestration process, never the separate Chromium OS process that is the likely
  dominant contributor to an OOM. Not fixed in this change (would require
  `chromium.launchServer()` or `/proc` parsing, judged out of scope for the smallest
  generic fix); recorded here as a known gap.
- **Unnecessary Chromium subprocesses launched by the engine?** No — one `chromium.launch()`
  call per run. Chromium's own internal multi-process architecture (GPU/renderer/zygote
  processes) is standard and already partially reduced by §13's `--disable-gpu` flag.
- **One context/page per run, always closed?** Yes, confirmed unchanged from §13's own
  finding: `browser.newPage()` once per run, closed in the existing `finally` chain in
  `runner.ts`.

### Design: opt-in resource-type blocking

`LOW_MEMORY_BROWSER_MODE=true` (read by `src/config/lowMemoryBrowserConfig.ts`'s
`readLowMemoryBrowserMode`; only the literal string `"true"`, case-insensitive, enables it
— any other value, including unset, leaves it off) makes `src/api/runner.ts`:

- Open the run's page with `serviceWorkers: "block"`.
- Attach `src/api/browserResourceRouting.ts`'s `attachLowMemoryResourceRouting(page)`,
  which routes `**/*` and, for `image`/`media`/`font` requests only, calls
  `route.fulfill({status: 200, ...})` with a minimal stand-in body (a 1x1 transparent GIF
  for `image`, an empty body for `media`/`font`) instead of `route.abort()`. Every other
  resource type is passed through via `route.continue()` unmodified. `fulfill` (not
  `abort`) is deliberate: `src/capture-modules/errors.ts` records `requestfailed` events
  and `>=400` responses as capture-visible errors, and an intentionally-blocked resource
  should never crowd out a genuine error within the bounded `MAX_ERROR_ENTRIES` cap that
  §13 already established — `fulfill` with `status: 200` triggers neither listener.
- Record, per resource type, `allowedCount`/`blockedCount`, `allowedBytesMeasured` (summed
  from real `Content-Length` response headers, 0 when absent — never fabricated), and
  `blockedBytesEstimated` (`blockedCount × a fixed per-type average` — 150,000 bytes for
  image, 2,000,000 for media, 50,000 for font — explicitly an estimate, since a blocked
  resource is never actually fetched and so has no real size to measure). Surfaced as
  `TaskResponse.diagnostics.resourceRouting` (response schema `1.8.0`), following the same
  bounded-fixed-shape-aggregate pattern as `diagnostics.memory`/`diagnostics.reasoningProvider`
  — a small array keyed by Playwright's own fixed resource-type vocabulary, never an
  unbounded per-request list.
- Detach routing (and the response listener) before the page closes, matching the existing
  `finally`-chain cleanup order in `runner.ts`.

When the mode is off (the default), `runner.ts`'s behavior — and `TaskResponse` shape — is
byte-for-byte unchanged: no routing is attached, and `diagnostics.resourceRouting` is
simply absent from the response, matching the existing precedent for other opt-in
diagnostics fields.

Deliberately out of scope for this change, per the incident report's own instruction: any
Tier 3 worker/API process separation, and direct Chromium-process memory measurement.

### Tests

- `tests/unit/lowMemoryBrowserConfig.test.ts` — the env-var reader defaults off, is on only
  for the literal `"true"` (case-insensitively), and stays off for near-misses (`"1"`,
  `"yes"`, `"on"`, `""`).
- `tests/unit/browserResourceRouting.test.ts` — using fake `Page`/`Route`/`Response`
  objects (no real browser): `image`/`media`/`font` are always fulfilled with `status:
  200`, never `continue()`d; `document`/`script`/`stylesheet`/`xhr`/`fetch`/`other` are
  always `continue()`d, never fulfilled; `diagnostics()` correctly separates measured
  allowed bytes (from a real `content-length` header, 0 when absent) from estimated
  blocked bytes (always non-zero, from the fixed per-type constants); `detach()` removes
  the response listener and unroutes the page.
- `tests/integration/lowMemoryBrowserMode.test.ts` — a real Chromium instance against a
  local HTTP fixture (a generic stand-in for an OEM configurator page: an image, a
  preloaded font, a video element, a `fetch` call, and a `dataLayer` push plus a GA4
  `<img>`-beacon, deliberately not naming or shaped after any specific brand, per
  CLAUDE.md's non-negotiable design rule) proves, end to end: without the mode, image/font
  requests reach the origin server normally; with the mode enabled, the run still succeeds,
  the fixture's interactive trim-selection and continue controls are still exposed in the
  observation, image/font/media requests never reach the origin server (hit count `0`), the
  `fetch` call still reaches it normally, the GA4 beacon's parameters are still captured in
  `captures.ga4_network_events` despite its own network delivery being blocked,
  `page_visits`/`cta_clicks`/`journey_path`/`data_layer_evidence` are all still populated,
  no `network_request_failed` errors are introduced, and `diagnostics.resourceRouting`
  reports the expected blocked/allowed counts and byte figures.

### Expected memory reduction (estimate, not measured on Render)

Not measured against the actual Render deployment that experienced the OOM, so this is
an estimate based on the resource types removed from Chromium's own decode/render/GPU
pipeline, not a guaranteed figure: image decoding, video buffering, and font-file loading
are memory-**and-CPU**-non-trivial for a headless Chromium process, particularly for a
configurator page carrying multiple high-resolution product images and/or video. This
change should meaningfully reduce Chromium's own RSS for such a page; it cannot be
quantified precisely here because (per the investigation findings above) this engine has
no way to measure the Chromium process's own memory separately from Node's.
`diagnostics.resourceRouting`'s blocked-count/estimated-bytes figures are surfaced
specifically so an operator can correlate a real run's blocking activity with Render's own
instance-level memory graph after deployment.

### Deployment and rollback

Deploy with `LOW_MEMORY_BROWSER_MODE` **unset** first — zero behavior change, safe to
verify the deploy itself succeeded before opting in. Then set
`LOW_MEMORY_BROWSER_MODE=true` as a Render environment variable to enable the mode; no
code change, redeploy, n8n change, or Redis/persistence change is required to toggle it
either way. Roll back by unsetting the variable (or setting it to any value other than
`"true"`) and redeploying — matching the same unset-to-disable rollback pattern already
established for `TASK_STORE` in §13.

## 15. Container memory circuit breaker

Even with §14's WebGL disabling deployed, a run can still exceed a container's memory
ceiling: neither §13 nor §14 can measure or bound the Chromium *process's* own memory
directly (Playwright exposes no such API — see §14's own investigation findings), so any
mitigation targeting a *specific* resource type or rendering capability is inherently a
best guess at what a given page happens to be heavy on. This section adds a last-resort,
generic backstop: rather than trying to reduce memory further, it detects the *container's*
total memory approaching its own ceiling and stops the run safely, before the OS's own OOM
killer does.

### Feasibility: confirmed via a prerequisite, separate, no-op diagnostic first

Before implementing this breaker, a read-only startup diagnostic (`src/config/
cgroupMemoryDiagnostic.ts`, logged once by `src/api/main.ts`) confirmed whether the
deployed container actually exposes readable Linux cgroup memory accounting — the exact
mechanism a Render (or any containerized) instance's own memory ceiling is enforced
through. Confirmed on Render:

```
[startup] cgroup memory diagnostic: available (v2) -- current=/sys/fs/cgroup/memory.current
(120397824 bytes), limit=/sys/fs/cgroup/memory.max (536870912 bytes)
```

This breaker (`src/safety/containerMemoryGuard.ts`) reuses that exact same read (cgroup v2
`memory.current`/`memory.max`, falling back to cgroup v1
`memory.usage_in_bytes`/`memory.limit_in_bytes`) rather than duplicating the logic.

### Design

Opt-in via `MEMORY_CIRCUIT_BREAKER_ENABLED=true` (`src/config/
containerMemoryCircuitBreakerConfig.ts`). Off by default — zero behavior change unless
explicitly enabled.

- **Sampling** happens in `src/api/runner.ts`, on its own independent timer
  (`MEMORY_CIRCUIT_BREAKER_SAMPLE_INTERVAL_MS`, default 3000ms) — decoupled from the
  loop's own step cadence, since a step can take much longer or shorter than the sampling
  interval. An immediate sample is also taken at run start, so even a very fast run gets
  at least one reading.
- **Breach detection** (`readContainerMemory`, `src/safety/containerMemoryGuard.ts`):
  current usage ≥ `MEMORY_CIRCUIT_BREAKER_THRESHOLD_FRACTION` (default 0.75) ×
  the container's limit (cgroup-reported `memory.max`/`memory.limit_in_bytes`, or
  `MEMORY_CIRCUIT_BREAKER_LIMIT_BYTES` if set as an override). Pure and synchronous —
  never throws.
- **Enforcement** is checked once per step, at the exact same checkpoint
  `checkLimitsBreach` (maxSteps/maxBacktracks/maxDuration) already uses in
  `src/core/loop.ts` — a cooperative check (`isMemoryThresholdBreached`), not a preemptive
  interrupt of an in-flight action. This means detection is prompt (every sample interval)
  but enforcement can be delayed by however long the current step's own action takes to
  resolve — see "Known limitations" below.
- **Stopping safely**: reusing the *exact same* mechanism as `max_steps_reached`/
  `max_backtracks_reached`/`max_duration_reached` — a forced `stop_failure` action,
  producing a normal (bounded) `StepLog`, a `captures.errors` entry (category
  `limit_stop`), and a new terminal status, `container_memory_threshold_reached`
  (`TaskResponse.status`), with `statusReason`/`diagnostics.finishReason` set to the
  distinct string `"container_memory_threshold"`. Because this is the same path every
  other hard limit already uses, page/browser closing and evidence preservation are
  inherited for free from the existing `runner.ts` cleanup chain and the loop's own
  bounded `steps[]`/`captures` accumulation — no new closing or evidence-preservation
  logic was needed.
- **Redis persistence**: the run's `TaskStore` record (`src/api/taskStore.ts`) gains an
  optional `latestContainerMemorySample` field, refreshed via an extended
  `TaskStore.heartbeat(runId, containerMemorySample?)` on every sample tick — a single
  latest snapshot, not a growing history. The completed `TaskResponse` itself also carries
  the same latest sample as `diagnostics.containerMemory` (response schema `1.9.0`),
  attached in `runner.ts` after `runTask()` returns, following the exact precedent
  `diagnostics.resourceRouting` (§14) already established for post-hoc diagnostics
  attachment.
- **Safe failure modes** (explicit requirements, all satisfied):
  - No readable cgroup files → `available: false`, `breached` always `false` — the
    breaker is inert, never affects the task.
  - A sampling exception (e.g. a file disappearing mid-run) is caught per-tick; only that
    tick's effect is lost, never the run or the service.
  - A `TaskStore.heartbeat` write failure during sampling is fire-and-forget
    (`.catch(() => {})`), matching the existing heartbeat's own discipline — a Redis
    hiccup never blocks or crashes a run.

### Files changed

`src/config/containerMemoryCircuitBreakerConfig.ts` (new), `src/safety/
containerMemoryGuard.ts` (new), `src/api/runner.ts`, `src/api/taskStore.ts`,
`src/api/inMemoryTaskStore.ts`, `src/api/redisTaskStore.ts`, `src/core/loop.ts`,
`src/core/engine.ts`, `src/types/task-request.ts`, `src/types/task-response.ts`,
`schemas/task-request.schema.json`, `schemas/task-response.schema.json`.

### Tests

- `tests/unit/containerMemoryCircuitBreakerConfig.test.ts` — env-var defaults, bounds,
  and fail-fast validation.
- `tests/unit/containerMemoryGuard.test.ts` — pure breach-detection logic against
  injected readings: unavailable never breaches, threshold math, override precedence,
  a missing/non-positive limit never breaches.
- `tests/integration/containerMemoryCircuitBreaker.test.ts` — the loop-level mechanism
  directly (`runTask({..., isMemoryThresholdBreached})`) against a real fixture: a
  breach stops the run on the very next step with the new status/statusReason, preserves
  `journey_path`/`errors` evidence already captured, and an always-false signal never
  affects a run (no false positives).
- `tests/integration/containerMemoryCircuitBreakerRunner.test.ts` — the full
  `runner.ts` wiring against **real** cgroup files (a deliberately tiny
  `MEMORY_CIRCUIT_BREAKER_LIMIT_BYTES` override guarantees an immediate, deterministic
  breach against this process's actual current usage — no fake filesystem needed):
  `diagnostics.containerMemory` is attached to the completed result, and the sample is
  persisted to the `TaskStore` record via `heartbeat`. Skips gracefully (not a failure) if
  the running environment doesn't expose readable cgroup memory files at all, matching
  `tests/integration/redisRealServer.test.ts`'s convention for an unavailable real
  dependency. A second test confirms `diagnostics.containerMemory` stays entirely absent
  when the breaker is disabled (the default).

### Schema impact

Additive only. Response `schemaVersion` `1.8.0` → `1.9.0`: `status` gained the enum value
`"container_memory_threshold_reached"`, and `diagnostics.containerMemory` (new
`$defs/containerMemoryDiagnostics`) was added, present only when the breaker was enabled
for that run. Cascaded per this repo's convention: request `outputSchemaVersion` `1.8.0` →
`1.9.0`, request `schemaVersion` `1.9.0` → `1.10.0`. No existing field was removed,
renamed, or had its meaning changed; when the breaker is disabled (the default), a
`TaskResponse` is byte-for-byte unchanged.

### Known limitations

- **Enforcement granularity**: sampling is prompt (every `MEMORY_CIRCUIT_BREAKER_SAMPLE_
  INTERVAL_MS`), but the actual stop only happens at the next per-step checkpoint — a
  single step whose own action takes long enough (e.g. a slow navigation) can still let
  memory climb past the threshold, or in the worst case past the container's real ceiling,
  before the loop gets a chance to react. This reduces, but does not eliminate, the risk of
  an uncontrolled OOM kill.
- **No attribution**: a total-container-memory reading cannot say *what* is consuming
  memory (Chromium vs. Node, or which subsystem within Chromium) — it is a prevention
  mechanism, not a diagnostic one. See §14's own investigation findings on why Chromium's
  process memory has never been directly measurable via Playwright.
- **Deployment-environment assumption**: relies on the container actually exposing
  readable cgroup files at the expected paths — confirmed on Render (see the diagnostic
  log above), but not guaranteed on every possible deployment target. Fails safe (inert,
  never breaches) rather than failing loudly when absent.
- **Not implemented, per explicit scope**: no additional browser-level memory
  optimizations, no Tier 3 worker/API process separation, no n8n changes.

### Deployment and rollback

Deploy with `MEMORY_CIRCUIT_BREAKER_ENABLED` **unset** first — zero behavior change.
Enable via `MEMORY_CIRCUIT_BREAKER_ENABLED=true` as a Render environment variable; tune
`MEMORY_CIRCUIT_BREAKER_THRESHOLD_FRACTION` / `MEMORY_CIRCUIT_BREAKER_SAMPLE_INTERVAL_MS`
/ `MEMORY_CIRCUIT_BREAKER_LIMIT_BYTES` only if the defaults (0.75, 3000ms, cgroup-reported
limit) don't fit a specific deployment. No code change, redeploy of other services, n8n
change, or Redis-persistence-shape change is required to toggle it either way. Roll back
by unsetting `MEMORY_CIRCUIT_BREAKER_ENABLED` (or setting it to anything other than
`"true"`) and redeploying — the same unset-to-disable pattern already established for
`TASK_STORE` (§13) and `LOW_MEMORY_BROWSER_MODE` (§14).

## 16. Route Memory (Phase 1)

A real journey frequently revisits the same page more than once within a single run —
after a `go_back`, or after a dead-end `navigate`/`click` that leads somewhere unhelpful and
the reasoning layer retreats. Before this change, nothing in the engine recognised "I have
been at this exact decision point before, and I already tried this" once even one other step
intervened: `RecordedAction.observedProgress` (§6's `recentActions`) is a plain, linear,
adjacent-history signal — it tells the reasoning layer "the last action you took didn't
change anything," but says nothing once a run has moved on to a different page and later
returns. A reasoning provider could therefore re-select an already-failed or already-inert
candidate at a revisited page, burning a step (and, for a real Claude-backed run, a model
call) rediscovering something the run already knew.

Route Memory (`src/core/routeMemory.ts`, shared type shapes in `src/types/routeMemory.ts`)
is a small, generic, engine-internal memory that closes this gap for Phase 1: it remembers,
per **decision point**, which candidate route choices have already been tried and what
happened, and surfaces that as extra context to the reasoning layer's own prompt. It is
**observe-and-inform only** — it never blocks, vetoes, or overrides a decision itself; that
remains a candidate for a later phase, once this phase's evidence-gathering value has been
validated against real runs.

### Decision-point fingerprint

`computeDecisionPointFingerprint(observation)` identifies "where" a decision is being made
by the page's own content, not merely its URL: the page `url` plus the deduplicated, sorted
set of every visible interactive element's `role`+`accessibleName`. Two independently-taken
observations of the genuinely same decision point — e.g. before and after a `go_back` that
triggers a fresh page load — fingerprint identically even though every element's own
ephemeral `data-nav-engine-id` (§5) has been reassigned by that fresh scan, because the
fingerprint never reads the id. Sorting and deduplicating also makes the fingerprint
insensitive to DOM reordering and to repeated identical controls. This is deliberately
narrower than a full-page fingerprint (e.g. hashing all of `notableText` or every attribute)
— the goal is only "would the same set of candidate actions be available here again," not
"is the page byte-for-byte identical."

### Candidate identity

`computeCandidateIdentity(action, observation)` resolves a stable identity for a candidate
**route choice** — deliberately narrower than the full action vocabulary, since Route Memory
is only about which path through the site was chosen, not every action:

- `click` — identified by the target element's own `role`+`accessibleName` (resolved against
  the observation the decision was made from), never its `id` — the same reasoning as the
  fingerprint above: an id is only stable for the lifetime of one page instance, not across a
  fresh load of the same page.
- `navigate` — identified by the target URL itself (`SelectedAction.target`, the same field
  `validateClaudeDecision.ts` already populates from Claude's `navigateUrl`).
- Every other action (`scroll`, `wait`, `go_back`, `capture`, `stop_success`, `stop_blocked`,
  `stop_failure`) returns no identity at all — nothing to choose *between* at a decision
  point for these; Route Memory only ever tracks alternatives being weighed against each
  other, not the full action vocabulary.

A `click` whose target can no longer be resolved against the given observation (e.g. a
disallowed/malformed decision) also yields no identity — there is nothing stable to identify
it by, and it is not a real candidate the reasoning layer could have meaningfully chosen.

### Candidate outcome tracking

`RouteMemory` (the per-run store, held on `RunState.routeMemory`) keys records by
`(decisionPointFingerprint, candidateId)` and tracks `attempts` (an incrementing count) and
`lastOutcome`, one of:

- **`blocked`** — the safety layer rejected the candidate before it was ever dispatched.
  Recorded immediately in `src/core/loop.ts`, from `decision.action` (the reasoning layer's
  original proposal) whenever `safetyResult.allowed` is false — independent of whatever the
  engine substitutes in its place (a forced `stop_blocked`, or a further-substituted
  `go_back` via bounded journey replanning, §5's "Bounded journey replanning"), since that
  substituted action was never the candidate actually chosen.
- **`failed`** — the candidate was dispatched but did not execute successfully
  (`ActionResult.success: false`), covering a genuine failure and a still-unresolved
  `staleTarget` recovery attempt alike; the *next* real attempt (if any) can still upgrade
  `lastOutcome` away from `failed` later.
- **`advanced`** / **`no_change`** — a successful dispatch is recorded provisionally as
  `no_change` (the conservative default: no observable progress) at the moment it is
  recorded, then upgraded to `advanced` by `RunState.resolveLastActionProgress` — the exact
  same generic, deferred url/title-diff mechanism `RecordedAction.observedProgress` already
  uses — the moment the *next* observation confirms the page actually moved on. This mirrors
  `observedProgress` deliberately: no second Playwright read, no action-type-specific logic,
  and identical semantics for what counts as "progress."

Every outcome is generic and mechanical — nothing here inspects control text, purpose, or
brand, and nothing here is specific to any capture module or success-criteria type.

### Prompt context: tried candidates at the current decision point

Before asking the reasoning layer for a decision, `src/core/loop.ts`'s `obtainDecision`
computes the current observation's decision-point fingerprint and looks up
`RunState.routeMemory.getTriedCandidates(fingerprint)`. When non-empty, this is passed as the
new, optional `ReasoningContext.routeMemory` field (`src/reasoning/reasoningProvider.ts`) —
omitted entirely (never an empty array) when nothing has been tried at this decision point
yet, matching this repo's existing convention for optional context fields (e.g.
`Observation.progressIndicatorText`).

`src/reasoning/promptBuilder.ts` renders it into the prompt payload as `routeMemory`: each
entry's `type`/`label`/`attempts`/`lastOutcome`, capped at `MAX_ROUTE_MEMORY_CANDIDATES` (10)
— `getTriedCandidates` already sorts most-attempted-first, so a truncation always keeps
whichever dead ends have been repeated the most (the strongest "don't choose this again"
signal) ahead of a once-tried candidate. A short, generic system-prompt clause explains the
field and its four outcome values in plain language, and instructs the model to prefer a
control not listed in `routeMemory` at all, or one whose `lastOutcome` is `advanced`, over
repeating one whose `lastOutcome` is `no_change`, `failed`, or `blocked` — advisory, exactly
like the `observedProgress` guidance already in this same prompt, not an enforced rule.

### Why `src/types/routeMemory.ts`, not only `src/core/routeMemory.ts`

The shared type shapes (`RouteMemoryOutcome`, `RouteMemoryCandidate`,
`RouteMemoryCandidateSummary`) live in `src/types/routeMemory.ts`, alongside
`actions.ts`/`captureModule.ts`, rather than only in `src/core/routeMemory.ts`. `src/core`
already depends on `src/reasoning`'s types (`loop.ts` imports `Decision`/`ReasoningProvider`);
if `src/reasoning/reasoningProvider.ts` imported `RouteMemoryCandidateSummary` directly from
`src/core/routeMemory.ts`, the two directories would depend on each other's implementation
modules in both directions. Keeping the shared shapes in `src/types` (the layer both already
depend on for cross-cutting types) avoids that, matching the precedent `types/actions.ts`
already sets for `RecordedAction`/`SelectedAction`.

### Scope and what Phase 1 deliberately does not do

Per this phase's own scope (see `docs/v1-scope.md`):

- **No wire-schema change.** `ReasoningContext` is an internal type at the pluggable
  `ReasoningProvider` boundary (§6), never part of `schemas/task-request.schema.json` or
  `schemas/task-response.schema.json` — adding a field to it is not a contract change, needs
  no `schemaVersion`/`outputSchemaVersion` bump, and every existing example/task/response
  stays byte-for-byte valid and unchanged.
- **No brand/automotive-specific logic.** Every identifier Route Memory uses
  (`role`, `accessibleName`, `url`) is already generic observation data; nothing here reads
  CTA wording, a vendor/CMP attribute, or any site-specific selector.
- **Not enforced, not surfaced on `TaskResponse`.** Route Memory never overrides a decision,
  never appears in `captures.*` or `engineAssessment`, and never appears in the response at
  all — it is purely an addition to the reasoning layer's own prompt context. A later phase
  could add response-level diagnostics (mirroring `diagnostics.reasoningProvider`) or an
  enforcement mechanism (e.g. refusing to re-propose an exhausted candidate, the way the
  existing repeated-action guard already refuses an exact linear repeat) once this
  observe-and-inform phase has been validated against real runs — deliberately deferred
  rather than spun up speculatively ahead of that evidence.
- **Never persisted, never shared across runs.** `RouteMemory` is a plain in-memory map
  scoped to one `RunState`, discarded with the rest of the run's state once `runTask`
  returns — matching every other per-run mechanism in this file (e.g. `lastBlockerSignature`,
  `journeyReplanningAttempts`).

## 17. Goal-Directed Bounded Branch Exploration

A real journey frequently reaches a decision point where the objective is not yet directly
represented by any visible control's label — a page offering "View Details" and "Finance
Calculator" when the objective is to reach a quote form, neither of which shares any vocabulary
with "quote". Before this section's mechanism existed, the reasoning layer had exactly one shot
at such a candidate: pick it, and if it turned out to be a dead end, either PR #41's bounded
journey replanning (§"Bounded journey replanning") or an eventual `stop_blocked` was the only
recourse — there was no way for the engine to let the reasoning layer follow a plausible-but-
unlabelled candidate a few steps deep, judge it on accumulated evidence, and cleanly try the next
one without burning the run's entire replanning allowance on a single shallow probe.

This is a **current-run, local, bounded, goal-directed** capability — never cross-run learning,
never a persisted experience repository, never RAG or a vector store, and never brute-force
"click every visible control." It builds directly on, and does not replace, PR #40 (Action
Progress Awareness), PR #41 (Bounded Journey Replanning), and PR #42 (Route Memory Phase 1): the
same `observedProgress` evidence, the same `go_back` execution/accounting, and the same
decision-point fingerprint/candidate-identity mechanism are all reused, never duplicated.

### Objective milestone rollup

`computeMilestoneRollup` (`src/core/successEvaluator.ts`) reuses existing `successCriteria` —
never a second, parallel milestone system — as the objective's milestones. Every criterion
**group** (§9e's alternative-criteria grouping; an ungrouped criterion is its own singleton
group) is one milestone, in **array declaration order**; `activeSubGoal` is the first group, in
that order, not yet present in `satisfiedCriteriaIds`. See `docs/n8n-integration.md` §9f for the
full caller-facing guide to structuring `successCriteria` for this.

Because `RunState.satisfiedCriteriaIds` is (and always was, independent of this section) a
one-way ratchet — nothing anywhere in the engine ever removes an id from it — an already-completed
milestone **cannot** be un-satisfied by a later branch's failure. This is the direct fix for the
regression shape that motivated this work: selecting a required entity is expressed as one
milestone criterion; a downstream branch explored from the entity's own page is tracked in a
completely separate structure (Route Memory / `BranchRecord`, below), keyed by decision-point
fingerprint and candidate identity, never by `SuccessCriterion.id` — there is no code path from a
branch's `dead_end`/`blocked`/`unsafe` result back into `satisfiedCriteriaIds`. What is **not**
implemented: a live, page-state sense of "are we still positioned inside the entity's own
section right now," as distinct from "was the milestone historically satisfied" — deferred as a
speculative, potentially fragile heuristic (e.g. a URL-prefix comparison) without concrete
production evidence it's needed; only the unconditional ratchet-based guarantee ships in this
phase.

`src/reasoning/promptBuilder.ts` includes a compact `milestones` block in the prompt
(`completedMilestones`/`totalMilestones`/`activeSubGoal`) only once a task declares **two or
more** milestone groups (`MIN_MILESTONE_GROUPS_FOR_PROMPT`) — the common single-criterion task
(every pre-existing caller) gets a prompt payload byte-for-byte unaffected by this field's
existence.

**Ordering is now an enforced evaluation constraint, not only a prompt hint (regression fix).**
`activeSubGoal` above was, until this fix, purely advisory: `evaluateSuccessCriteria` itself
evaluated every not-yet-satisfied criterion every call, independent of declaration order, so a
later milestone's own `semantic_page_match` criterion could be satisfied by the *current* page
even while an earlier milestone remained outstanding — exactly what let a homepage's own
persistent navigation (which happened to name every downstream destination of a five-milestone
journey) satisfy all five milestones on the very first step. `evaluateSuccessCriteria`
(`src/core/successEvaluator.ts`) now computes, on every call, the first not-yet-satisfied
`required` group in declaration order (`computeEligibleCriteriaIds`, using
`alreadySatisfiedCriteriaIds` as it stood when the call began — never updated mid-call) and only
evaluates that group's members and every non-required group; a later required group is not
evaluated at all until every earlier one is satisfied, and at most one required group can newly
satisfy per call. Optional (`required: false`) groups remain entirely unaffected — still
evaluated unconditionally, exactly as before. This pairs with a second, independent change to
`src/core/semanticPageMatch.ts`: persistent site-wide navigation/menu/header/footer chrome
(`<nav>`, `<header>`, `<footer>`, or the equivalent ARIA landmark roles) is excluded from the
`"interactiveElements"` signal, so a link that merely advertises a destination elsewhere on the
site is never itself counted as evidence that destination was reached. Neither change alone was
sufficient: ordering stops several milestones from satisfying off one unchanged, un-navigated-past
observation; the chrome exclusion stops that same observation's own persistent nav from
masquerading as page content once a later milestone does become active. See
`docs/n8n-integration.md` §9f/§9 for the full caller-facing explanation, and
`diagnostics.milestoneEvidence` (§9g there, `MilestoneEvidenceRecord` in
`src/types/task-response.ts`) for the per-criterion evidence record this fix also added, so a
run's `TaskResponse` can explain exactly which page and mechanism satisfied each milestone.

### Branch-entry condition

A branch is only ever entered around a **successfully dispatched, safety-allowed `click`/
`navigate` candidate** (`computeCandidateIdentity`, PR #42) when all of the following hold
(`src/core/loop.ts`, using helpers from `src/core/branchExploration.ts`):

- no branch is already active (single active branch only — no nesting, no concurrency);
- a required milestone remains unsatisfied;
- `go_back` is one of the task's `allowedActions` (a branch that could never return is never
  started);
- the candidate budget at this exact decision-point fingerprint is not yet exhausted
  (`MAX_CANDIDATE_BUDGET_PER_DECISION_POINT`, 2);
- this exact candidate has no already-recorded branch result at this decision point (never
  re-enter a branch already known to be a dead end);
- `computeEffectiveBranchDepth(...) > 0` given the run's remaining budget (see below);
- and, the entry condition proper: `isAmbiguousMultiCandidateDecisionPoint` — the pre-dispatch
  observation offered **at least two distinct candidates**, and **no candidate's own
  `objectiveRelevanceScore`** (`src/discovery/relevance.ts`) **clears `MIN_DOMINANT_RELEVANCE_
  SCORE` (0.5)** — i.e. no candidate's label is a genuinely dominant lexical match.

This condition went through two iterations before landing here, both worth recording since the
second directly caught a regression against an existing PR #41 test:

1. Originally "every candidate scores zero". A candidate whose label shares one *incidental*
   word with the objective/criteria text (without that word actually indicating the right path)
   could silence branch exploration for the *whole* decision point — including for a genuinely
   zero-relevance alternative that might be the real route.
2. Revised to "no candidate uniquely holds the top score" (tie-based) to close that gap. This
   introduced a real regression: `tests/integration/journeyReplanning.test.ts`'s
   domain-blocked-replanning scenario has one page offering both "Continue" and "Objective
   control" for an objective that literally names both in sequence — each fully matches its own
   short label and both tie at the maximum possible score, 1.0. `objectiveRelevanceScore`'s
   equality alone cannot distinguish "these tie because neither means anything" from "these tie
   because both are excellent matches" — only the score's own *magnitude* carries that
   information, so a bare tie check incorrectly triggered branch mode on a page the existing,
   already-validated direct-selection behaviour already handled correctly.

The magnitude threshold supersedes tie-detection entirely: a candidate whose score is `overlap /
candidateTokens.size` clears 0.5 when at least half of the candidate's own words are drawn from
the objective/criteria text — a genuinely dominant match, trusted regardless of whether another
candidate ties it. Below that bar — a unique-but-weak score, a weak tie, or an all-zero tie alike
— nothing but the model's own semantic judgement is actually choosing, which is exactly when
branch bookkeeping earns its cost. `tests/unit/branchExploration.test.ts` carries the regression
case directly (a strong 1.0/1.0 tie must not be ambiguous) alongside the original gap case (a
weak, unique, non-dominant score must still be ambiguous).

Deliberately scoped to `click` candidates surfaced via `Observation.interactiveElements` only — a
`navigate` action is not something visibly "offered" at a decision point the way an interactive
element is, so it does not participate in this ambiguity signal (though a `navigate` can still
separately become a tracked branch once dispatched).

This condition is what keeps an ordinary, unambiguous journey (any page where a candidate's label
already lexically stands out, or where fewer than two distinct candidates exist at all) entirely
untouched by this phase — proven by `tests/integration/branchExploration.test.ts`'s own
backward-compatibility test.

### Branch depth and candidate budget within the run's remaining limits

`computeEffectiveBranchDepth` reduces the fixed default (`DEFAULT_MAX_BRANCH_DEPTH`, 3 — chosen
to stay comparable to, not dominant over, `MAX_JOURNEY_REPLANNING_ATTEMPTS`'s own existing
budget of 2, not merely because "two or three" was mentioned in the originating investigation)
so a branch never promises more of the run's remaining budget than it can actually afford:

```
totalStepsNeeded(d) = d (downstream) + (d + 1) (worst-case return hops) + 1 (one more candidate)
effectiveDepth = max(0, min(requestedMaxDepth, floor((stepsRemaining - 2) / 2), backtracksRemaining - 1))
```

recomputed fresh at *every* branch-entry decision from whatever budget genuinely remains at that
moment — never a value fixed once per run. Once at least 90% of `maxDurationSeconds` has already
elapsed, this returns 0 regardless of the step/backtrack numbers (no safe step-to-duration
conversion exists, so this is treated coarsely and conservatively). An effective depth of 0 means
branch entry does not happen at all — the candidate simply dispatches as an ordinary action,
exactly as it would have before this phase.

`MAX_CANDIDATE_BUDGET_PER_DECISION_POINT` (2) bounds how many separate branches may be entered
at one decision-point fingerprint — a hard, engine-owned ceiling, not an action-denial mechanism:
once exhausted, a candidate at that fingerprint can still be dispatched as an ordinary action, it
simply no longer gets multi-step branch tracking. Under tight production limits (e.g. `maxSteps:
10`, `maxBacktracks: 3`), the depth/budget interaction can reduce a branch to depth 1 or prevent
entry entirely by the time a decision point is reached several steps into a journey — this is
intentional graceful degradation (never an unsafe overrun), not a bug; a deployment that wants
consistent depth-3, two-candidate exploration should budget `maxSteps`/`maxBacktracks`
accordingly (roughly 25–30 / 8–10 comfortably covers the worst case of two candidates each at
depth 3 with full-length returns), left as an explicit per-deployment decision rather than
silently changed by the engine.

### Branch lifecycle and progress assessment

`BranchRecord` (`src/core/branchExploration.ts`, held at `RunState.activeBranch` while active and
moved into the bounded `RunState.branchHistory` once closed — capped at `MAX_BRANCH_HISTORY`, 20)
carries: `branchId`, `decisionPointId` (the origin fingerprint), `candidateId`/`candidateLabel`,
`entryStepIndex`, `depth`/`maxDepth`, `visitedFingerprints` (decision points seen since entry, for
in-branch loop detection), `satisfiedCriteriaIdsAtEntry`/`newlySatisfiedCriteriaIds`,
`consecutiveNoProgress`, `result`, and `returnStatus`/`returnHopsAttempted`/`returnHopsBudget`.
Single active branch only — no nesting, no concurrent branches, matching this phase's explicitly
narrow scope.

At the top of every step while a branch is active and still exploring (`!branch.result`),
`src/core/loop.ts` runs `assessBranchProgress` (`src/core/branchExploration.ts`) — **evidence
only, never a bare model assertion** — using signals the engine already computes every step:

- `depth += 1` after every successful in-branch dispatch (never the entry action itself, and
  never a return hop);
- the current decision-point fingerprint is compared against `visitedFingerprints`, but **only
  when the last action actually produced a page-state change** (`observedProgress !== false`) —
  a step whose last action never left the current page is not a "revisit" of anything, it simply
  never went anywhere; conflating the two would let a trivial same-page no-op pre-empt the
  dedicated no-progress check below before it ever gets a chance to fire;
- two consecutive in-branch actions with `observedProgress === false` (PR #40, reused unchanged)
  end the branch early;
- the branch-depth budget being reached always ends the branch, but distinguishes
  `plausible_progress` (evidence was gained) from `dead_end` (none was);
- a newly-satisfied criterion within the branch is `goal_progress`, and continues the branch.

A **failed dispatch** or a **safety-layer rejection** of a decision that would have continued an
active, still-exploring branch is handled inline, at its own point in `runStep`, rather than
deferred to the next step's assessment: it closes the branch immediately as `blocked` (a
non-safety, mechanical obstruction) or `unsafe` (a safety-rule rejection — `classifyClosureFrom
SafetyFlags` maps `loop_detected` to `dead_end`, `domain_blocked`/`action_not_allowed` to
`unsafe`, everything else to `blocked`) and begins the return sequence in place of ending the
whole run. This is the one generic behavioural change worth calling out precisely: a click/
navigate failure or safety rejection that would, *outside* an active branch, still end the run
(subject to PR #41's own existing recovery), instead only ends the *branch* while one is active
— the run itself continues via the return sequence below.

### Fingerprint-verified, bounded multi-hop return

Once a branch closes with anything other than `success`, `src/core/loop.ts` performs a bounded
return toward `branch.decisionPointId`, reusing the exact same `go_back` execution and
`RunState.recordAction`/backtrack-accounting path PR #41's own single-hop substitution already
uses — never a new execution primitive. `returnHopsBudget` is set to `depth + 1` at closure (a
maximum, never assumed to be the actual count needed): after **every single** `go_back` hop, the
next `runStep` call's fresh observation is fingerprint-checked against `decisionPointId` *before*
any further hop is attempted — restoration stops the moment it's verified, never dispatching a
hop it didn't need. If the hop budget is exhausted without a match, `go_back` isn't an allowed
action, or a hop itself fails to execute, `returnStatus` becomes `restore_failed` and the run
stops immediately with terminal `blocked` / `finishReason: "decision_point_restore_failed"` —
the engine never continues from a position it cannot verify. Browser-history depth is never
assumed to equal branch depth; this is precisely why the check runs after every hop rather than
issuing a fixed count up front.

PR #41's own single-hop `stop_blocked` → `go_back` substitution remains **unmodified** as the
final pre-stop fallback for a `stop_blocked` situation *outside* any active branch — the new
return sequence only engages, in its place, for a `stop_blocked` that would have closed an
*active* branch.

### Route Memory extension

`RouteMemoryCandidateSummary`/the internal `RouteMemoryEntry` (`src/types/routeMemory.ts`,
`src/core/routeMemory.ts`) gain `branchDepthReached`/`branchResult`/`branchAttempts`, written only
by the new `RouteMemory.recordBranchResult` — **`lastOutcome`/`attempts` keep exactly their PR
#42 meaning**, a single dispatched action's own mechanical outcome, untouched by branch
bookkeeping (`record()` is careful to preserve any existing branch fields across a later,
unrelated call for the same candidate, e.g. if it's later dispatched again as an ordinary
non-branch action once its own candidate budget is exhausted). `getTriedCandidates` — already
surfaced to the reasoning prompt as `routeMemory` — carries both fields for a candidate whenever
present, so a returned-to decision point shows both "the last time this exact click was
dispatched" and "the last time a branch was explored through it" as distinct, non-conflicting
evidence. Route Memory remains **advisory** for this purpose — the prompt's own guidance prefers
an untried candidate or one whose `branchResult`/`lastOutcome` is favourable, but the only *hard*
engine-enforced rule remains the candidate budget itself (never a general action-denial
mechanism).

### Diagnostics: no wire-schema change

Every branch-lifecycle event (entry, closure, return hop, restore failure) is recorded through
existing, already-free-form fields — `captures.errors` (via `recordDiagnosticError`, when the
`errors` capture module is requested) and `StepLog.safetyFlags`/`decision` — exactly the
precedent PR #41 established for journey-replanning diagnostics. Return-hop steps carry
`safetyFlags: ["branch_return_attempted"]` (or `"branch_restore_failed"`) directly, so they are
identifiable from `TaskResponse.steps` alone without needing to cross-reference `captures.errors`.
No `TaskResponse.schemaVersion`/`outputSchemaVersion` bump was needed for this phase.

Correlating a specific `cta_clicks`/`journey_path`/`data_layer_evidence`/`ga4_network_events`
entry with "which branch was this evidence produced during" is possible today via `stepIndex`
join against the `captures.errors` branch-lifecycle entries and `journey_path`'s own
`decisionReason` (= `StepLog.decision`, which already contains descriptive branch text) — but
there is no single structured label field for it yet. A dedicated `StepLog.explorationLabel`
(`primary_route`/`exploratory_branch`/`branch_return`/`discarded_branch`/`final_success_route`)
remains explicitly out of scope for this phase, deferred as a follow-up once this phase's
behaviour has been validated against real runs — the same deliberate-deferral discipline Route
Memory Phase 1 (§16) itself set.

### Scope

Single active branch (no nesting/concurrency); no task-level branch-depth or candidate-budget
override (both are fixed, internal constants for this phase, matching `MAX_JOURNEY_REPLANNING_
ATTEMPTS`'s own precedent); no live (as opposed to ratchet-based) required-entity-context
tracking; no public analytics exploration labelling; no cross-run memory, RAG, vector storage, or
persistent experience repository of any kind — `BranchRecord`/`RunState.branchHistory` are
discarded with the rest of the run's state once `runTask` returns, exactly like `RouteMemory`
itself.

## 18. Overlay-click detection, fallback verification, and modal-aware observation

Production incident: a CTA click handler successfully began opening an overlay (a same-document
modal identified only by `role="dialog"`/`aria-modal="true"`, backed by a hash-only URL change
the handler itself set as a side effect). Playwright's own actionability retry loop reported the
click as failed (`intercepted`) because the overlay's own backdrop came to cover the trigger
element mid-click. The engine discarded that state and fell back to `actions/click.ts`'s generic
`destinationUrl` navigation fallback — a raw `page.goto()` to the same hash URL. Since that
fallback never runs the site's click handler at all (a fragment-only navigation only fires
`hashchange`, never `click`), it changed the URL without ever opening the overlay. Every
subsequent observation then correctly, freshly reported the unchanged underlying page — not a
staleness/caching bug, but an accurate scan of a page state the fallback never actually reached.
Compounding this, Route Memory classified the fallback's URL change alone as `"advanced"`
(misleading the reasoning layer into retrying), and a repeated-card listing page (every card
sharing an identically-labelled CTA) meant the retried candidate's own identity was
indistinguishable from any other card's CTA of the same name.

Four independent, brand-agnostic fixes address this, all scoped to already-generic engine
mechanisms — nothing here is specific to any one site, brand, or CTA label.

### Overlay-click side effect detection (`src/actions/click.ts`, `src/observation/observationBuilder.ts`)

`observationBuilder.ts` exposes a lightweight `InteractionSnapshot` (whether a visible dialog
exists and a compact identity for it, plus a sorted set of visible interactive elements' own
`role::accessibleName` identities — never raw HTML) and a pure `detectClickSideEffect(before,
after)` comparison: a newly-appeared or changed dialog is treated as strong evidence on its own;
otherwise, at least `MIN_NEW_INTERACTIVE_ELEMENTS_FOR_SURFACE_CHANGE` (2) newly-appeared visible
interactive elements are required, so a single incidentally-injected ad/analytics/font-loading
element is never mistaken for a real overlay (a genuine modal/drawer almost always introduces
several controls — heading, close control, its own actions — at once).

**Target-attributable click success.** `detectClickSideEffect` above is a whole-page, target-blind
comparison: a click on one control cannot be told apart, from that comparison alone, from an
unrelated element (a cookie banner, an ad, an unrelated timer-driven widget) happening to mutate
at the same moment — exactly the false-positive class a real production incident demonstrated (a
click intercepted by an unrelated consent overlay was reported as successful because the overlay
itself, not the clicked control, changed state around the same time). `detectTargetAttributableSideEffect(before, after, targetBefore, targetAfter)` requires the
observed change to be attributable to the clicked target specifically: a genuine dialog/modal
signal (`role="dialog"`/`aria-modal="true"`/native `<dialog>`) is still trusted unconditionally,
exactly as before — that markup is a standards-based fact the page author chose to declare, not a
heuristic, and very few things other than the user's own just-dispatched click cause one to
appear in the same bounded settle window. Only the *weaker* elements-count fallback signal (no
dialog markup at all) now additionally requires target self-evidence: the target's own
`aria-expanded` flipping to `"true"`, the target becoming newly covered (its own click opened a
surface that now sits on top of it), or the target disappearing from the DOM entirely. An
unattributed whole-page mutation with zero involvement of the clicked target — no dialog, no
effect on the target itself — now correctly reports `detected: false`.

`actions/click.ts` captures a pre-click `InteractionSnapshot` and the target's own
pre-click state (via `readElementState`/`targetElementSnapshot`) unconditionally, before
anything else touches the page. When a direct click throws a Playwright interception timeout
specifically classified as `"intercepted"` (never the broader `"timeout"` catch-all, and never
`"disabled"`), a bounded, mutation-aware settle wait (`waitForInteractionSideEffect`, polling
every 100ms up to `CLICK_SIDE_EFFECT_CHECK_TIMEOUT_MS` = 1000ms, exiting as soon as a side effect
is recognised rather than always waiting out the full budget) re-captures the snapshot and the
target's own state, and compares both via `detectTargetAttributableSideEffect`. If evidence is
found, the click is reported as a success (`ActionResult.clickSideEffectDetected: true`) and the
`destinationUrl` fallback is never invoked at all — the overlay's own DOM state is preserved
exactly as the browser rendered it, so the next observation exposes its controls normally. A
single additional lightweight snapshot (no extra wait budget) is also taken after an ordinary,
non-intercepted non-navigating click success, so a click that opens a same-document modal
*without* ever looking intercepted is equally recognised — this feeds §18's route-progress
classification below as much as the recovery path does.

### Fallback verification (`src/actions/click.ts`)

`verifyFallbackNavigation` treats a `destinationUrl` fallback that reaches a materially
different origin/path/query as inherently verified (an ordinary GET navigation is exactly what
the fallback exists for — see the original design note in §5's "Action-execution consistency").
A fallback that only changes the URL's fragment or query on the *same* path is not assumed
equivalent to a real click: the target's own live state is re-read after the fallback navigation
(via `readElementState`) and compared, together with the pre-click `InteractionSnapshot`
baseline, via `detectTargetAttributableSideEffect` — the same target-attribution requirement
side-effect detection above uses. `ActionResult.fallbackVerified` is set accordingly
(`true`/`false`, always present when a fallback was used), and `ActionResult.
fallbackVerificationReason` names the specific mechanism (`"path_changed"`, a
`ClickSideEffectType` value, or `"unverified_hash_or_query_only_change"`).

**`fallbackVerified` is no longer diagnostic-only.** Previously an unverified fallback was still
reported as a successful action (the dispatch itself mechanically succeeded, so the run was never
blocked on it) — only excluded from the route-progress classification below counting it as
`"advanced"`. That let a fallback whose only evidence was an unattributed URL change be silently
reported as journey progress at the `ActionResult`/`StepLog` level even though nothing about it
was ever confirmed. `ActionResult.success` is now `false` whenever `fallbackVerified` is `false`,
with `staleTarget: true` — the same non-fatal, bounded recovery classification a directly-stale
target already used (`MAX_STALE_TARGET_RECOVERY_ATTEMPTS` in `core/loop.ts`), giving the
reasoning layer a further genuine chance instead of silently reporting unverified progress as
success.

### Modal-aware observation and prompt prioritisation (`src/observation/observationBuilder.ts`, `src/reasoning/promptBuilder.ts`, `src/actions/scroll.ts`)

`buildObservation` additionally scans for the first visible `role="dialog"`/`aria-modal="true"`/
native `<dialog>` surface and, when present, reports it as `Observation.activeDialog` (role plus
a short accessible-name excerpt — never full content, which is still carried element by element
in `interactiveElements` as before). Descendant controls of an open dialog need no separate
scan change: they are ordinary light-DOM elements already covered by the existing
`interactiveElements` scan. Background controls sitting underneath the dialog are, in the common
case (a full-viewport backdrop), already reported `covered: true` by the pre-existing
`elementFromPoint` hit-test — reused here rather than duplicated. `promptBuilder.ts`'s prompt-
element-selection budget excludes zero-relevance `covered` elements from its structural
(non-lexical) pools whenever `activeDialog` is present, so background chrome can never squat on
the fixed structural budget a genuinely reachable control needs; a covered element that still
scores positively on lexical relevance remains reachable exactly as before. The system prompt
also gains one sentence: when `activeDialog` is present, prefer its own controls over background
page controls. `scroll.ts` looks for the first visible, genuinely scrollable dialog surface
(`scrollHeight > clientHeight`) and moves the mouse into it before wheeling, so a scroll issued
while a modal is open moves inside the modal; with no such surface, scrolling behaves exactly as
before this fix (a plain `page.mouse.wheel` at the current cursor position). Shadow DOM and
cross-origin frames remain out of scope for this fix — see "Known limitations" below.

### Repeated-card candidate identity (`src/core/routeMemory.ts`, `src/core/branchExploration.ts`)

A candidate's identity is now built by the shared `buildClickIdentityKey` helper (used by both
`computeCandidateIdentity` and `isAmbiguousMultiCandidateDecisionPoint`, so Route Memory and
branch-entry ambiguity detection stay consistent): a click element's own `destinationUrl` is
used when present (the strongest, most stable per-card signal — a repeated-card CTA's own href
routinely differs per card, e.g. a distinct product/offer id), falling back to the element's
`nearestHeadingText` — a short, bounded ancestor-walk-derived string naming the nearest
enclosing heading, a generic proxy for "which card/section this control belongs to" — for a
plain `<button>` with no href. Falls back to the bare `role::accessibleName` identity, unchanged
from before this fix, only when neither signal is available (genuinely indistinguishable from
this engine's own generically-captured evidence).

### Route progress classification (`src/core/loop.ts`, `src/core/state.ts`)

A successful click/navigate candidate's Route Memory outcome (`"advanced"` vs `"no_change"`) is
computed synchronously, immediately after each step's own success-criteria evaluation, rather
than deferred to the next step's URL/title diff (the previous `RunState.recordRouteMemoryPending`
/ `resolveLastActionProgress` mechanism this replaces — `RunState.resolveLastActionProgress`
itself is unchanged for its other purpose, filling in `RecordedAction.observedProgress`).
`"advanced"` now requires at least one of: a milestone/success criterion newly satisfied by this
action; `ActionResult.clickSideEffectDetected`; or a URL change that was not itself an unverified
fallback (`ActionResult.fallbackVerified !== false`). An ordinary direct click or `navigate`
action's URL/title change — the overwhelming common case — is classified exactly as before,
since `fallbackVerified` is only ever present when a fallback was actually used.

### Schema impact

Additive only (`schemaVersion`/`outputSchemaVersion` "1.10.0" → "1.11.0"): `Observation.
activeDialog`, `InteractiveElement.nearestHeadingText`, `ActionResult.clickSideEffectDetected`,
`ActionResult.fallbackVerified`. No existing field was removed, renamed, or had its meaning
changed.

### Known limitations

- Dialog/overlay detection (`activeDialog`, `InteractionSnapshot.hasDialog`) is standards-based
  (`role="dialog"`, `aria-modal="true"`, native `<dialog>`) and main-document only — it does not
  reach into shadow DOM or into a same-origin child frame's own dialog. Widening either is
  deferred as a follow-up, matching this repo's existing deliberate-deferral discipline (§16,
  §17) rather than being bundled into this fix.
- `MIN_NEW_INTERACTIVE_ELEMENTS_FOR_SURFACE_CHANGE` (2) is a fixed, generic heuristic, not a
  guarantee: a modal that introduces exactly one new interactive control and does not use
  `role="dialog"`/`aria-modal` would not be recognised by the fallback signal alone (the
  dialog-based signal remains the primary, highest-confidence path).
- Route Memory remains observe-and-inform only (§16) — a candidate correctly classified as
  `"no_change"`/`"blocked"`/`"dead_end"` is surfaced strongly in the reasoning prompt (existing
  guidance, reinforced by more accurate classification and per-card identity from this fix) but
  is never mechanically blocked from being re-selected. Broadening Route Memory into an
  enforcing mechanism was deliberately left out of this fix's scope.

## 19. Non-ARIA surface-change detection and readiness-based post-click timing (PR 1C-a)

Investigation into a Nissan-brand production run (never fixed for Nissan specifically — see
`docs/phase-2-design.md` for the full Phase 2 design this PR implements the first slice of)
established the following proven failure path: a click on an offer-details-style control was
followed immediately by `low_confidence`, then two bounded journey-replanning `go_back`
substitutions (§"Bounded journey replanning"), then `stop_blocked`. Neither Branch Exploration
(§17) nor Route Memory (§16) ever activated. The most likely cause: the click opened a
drawer/side-panel built with plain CSS (no `role="dialog"`/`aria-modal="true"` at all), which
`Observation.activeDialog` and the existing `detectTargetAttributableSideEffect` (§18) cannot
see — the reasoning layer was given no signal that a new surface had appeared at all, and had to
judge an observation whose freshly-added controls looked no different from ordinary background
page content.

This is deliberately the narrowest slice of the Phase 2 design: detection and timing only, with
zero change yet to decision-making, low-confidence recovery, or route exploration (see PR 1C-b/
PR 1C-c for those).

### Layer/panel detection, kept separate from click-success attribution

`DIALOG_SELECTOR`'s own doc comment (§18) explains why dialog/overlay detection deliberately
never widened to a CSS heuristic (fixed/absolute positioning, high z-index): that signal directly
gates click-success/route-progress attribution, where a false positive has real consequences (a
production incident already demonstrated exactly that false-positive class). This PR does not
relax that — instead it adds a **second, deliberately lower-stakes** heuristic used only for
prompt-context evidence, never for success/progress attribution:

`InteractionSnapshot` (`src/observation/observationBuilder.ts`) gains `panelSignature`: a bounded,
shallow scan (`MAX_PANEL_SCAN_DEPTH` levels below `<body>`, `MAX_PANEL_SCAN_NODES` total elements
visited — generous for the common case of a portal-rendered or near-`<body>`-level drawer, while
bounding cost on a large/deeply-nested page) for the largest visible, fixed/absolute/sticky-
positioned element covering at least `MIN_PANEL_VIEWPORT_COVERAGE` (25%) of the viewport, or
spanning a full viewport edge (the classic slide-in-drawer shape: full height, partial width, or
vice versa). Written as a flat iterative stack walk with no nested named function/const binding,
for the same reason `scanInteractiveElements`'s own doc comment already documents (esbuild's dev
`__name` helper does not exist once Playwright's `evaluate()` runs the function standalone).

`classifyObservedSurfaceChange(before, after)` is a new, separate classification from
`detectClickSideEffect`/`detectTargetAttributableSideEffect`: it answers "does the observation the
reasoning layer is about to see reflect a newly-appeared interactive surface it should be told
about", not "did this click succeed". The dialog signal is trusted identically to
`detectDialogSideEffect` (unconditionally, standards-based); a newly-appeared `panelSignature` is
trusted only alongside the same `MIN_NEW_INTERACTIVE_ELEMENTS_FOR_SURFACE_CHANGE` (2) co-occurrence
guard the existing weaker fallback signal already uses (a large fixed/sticky element appearing
with no new controls at all — e.g. a loading spinner — is not evidence of a new *interactive*
surface). A false positive here costs one extra prompt sentence and, at most, a slightly longer
bounded readiness wait — never a wrong success/progress call, which is what makes it safe to use
a broader, non-target-attributed heuristic than §18's own signal.

### Post-click surface awareness

`actions/click.ts`'s non-navigating successful-click path computes `classifyObservedSurfaceChange`
against the same pre/post-click `InteractionSnapshot` pair it already captures for
`detectTargetAttributableSideEffect`, and reports the two *confident* outcomes only
(`"dialog_appeared"`/`"dialog_changed"`/`"layer_panel_appeared"` — never the weaker
`"elements_appeared"`, kept internal to the readiness wait's own early-exit condition, to keep
this new prompt-context signal itself conservative) as `ActionResult.surfaceChangeDetected`/
`surfaceChangeType`.

`core/state.ts`'s `RunState.recordAction` carries this onto the corresponding `RecordedAction` as
`surfaceChangeType`, which flows into `ReasoningContext.recentActions` exactly like
`observedProgress` already does. `src/reasoning/promptBuilder.ts` renders it in `recentActions`
and adds one system-prompt sentence: an action marked `surfaceChangeType` means the *current*
`currentPage` observation reflects a newly-opened panel/drawer/overlay, so its newly-introduced
controls should be prioritised over whatever was on the page immediately beforehand — even when
`currentPage` has no `activeDialog` value at all. This is the direct fix for "the engine did not
confidently understand the newly opened surface": the model is now explicitly told a surface just
opened, rather than left to infer it (or fail to) from a raw element diff alone.

### Replacing fixed timing with readiness detection

Previously: `click → waitForTimeout(PAGE_SETTLE_DELAY_MS) → observe`, unconditionally, on every
non-navigating successful click. `actions/click.ts`'s `waitForPostClickReadiness` replaces this
with a bounded, DOM-mutation-aware settle wait (`waitForDomSettle`, run entirely in-browser via a
single `evaluate()` call since a `MutationObserver` cannot be driven from Node): it waits at least
`PAGE_SETTLE_DELAY_MS` (never faster than the fixed wait it replaces, so a page that settles
instantly is never observed *earlier* than before this change), then keeps waiting — up to
`CLICK_SIDE_EFFECT_CHECK_TIMEOUT_MS` in total, the same fixed ceiling this repo's existing
`waitForInteractionSideEffect` settle-wait convention already uses — only while the DOM keeps
actively mutating (a slow-animating drawer transition still in progress), exiting as soon as
`DOM_QUIET_WINDOW_MS` (100ms) elapses with no further mutation. This directly answers requirement
3's "click → readiness detection → observe" with an explicit, generic strategy: DOM-mutation
quiescence, bounded on both ends, never a second unbounded wait. `navigate`/`scroll`/`wait` actions
are unchanged — only the one click path where a drawer/modal is actually triggered.

### Relationship with existing systems

Branch Exploration (§17), Route Memory (§16), and journey replanning (§"Bounded journey
replanning") are entirely unchanged by this PR — it only widens what the *observation* and
*prompt* say about a page state those systems already reason over. §20 (low-confidence
recovery and alternative route exploration) builds on the `surfaceChangeDetected`/
`surfaceChangeType` signal introduced here.

### Schema impact

Additive only (`schemaVersion`/`outputSchemaVersion` "1.13.0" → "1.14.0"; `task-request.schema.json`'s
own `schemaVersion` "1.14.0" → "1.16.0" to track `outputSchemaVersion`'s moved pin, per this repo's
existing versioning convention): `ActionResult.surfaceChangeDetected`/`surfaceChangeType`. No
existing field was removed, renamed, or had its meaning changed. `RecordedAction.surfaceChangeType`
and `ReasoningContext` are internal boundary types (matching Route Memory's own §16 precedent) —
neither is part of either wire schema.

### Known limitations

- The panel heuristic is bounded (`MAX_PANEL_SCAN_DEPTH`/`MAX_PANEL_SCAN_NODES`) and can miss a
  drawer rendered deeper than 3 levels below `<body>` on a page with many siblings at each level —
  deliberately a generous-but-bounded scan rather than an unbounded full-tree walk.
  `MIN_NEW_INTERACTIVE_ELEMENTS_FOR_SURFACE_CHANGE`'s existing co-occurrence guard still applies,
  so a panel that introduces exactly one new control is not recognised by this signal alone,
  matching the existing limitation already documented for `"elements_appeared"` above.
- This section (the original PR 1C-a) is detection/timing only. §20 covers what the reasoning
  layer's `low_confidence` result and alternative-route exploration do with the signal
  introduced here; §21 covers truthful milestone evaluation (evidence tiers), which also builds
  on this section's surface-change signal.

## 20. Low-confidence recovery and alternative route exploration (PR 1C)

### Problem

The Nissan investigation's proven failure path — `View Offer Details` → `low_confidence` →
`go_back` → `go_back` → `stop_blocked` — has two remaining gaps beyond §19's detection/timing
fix:

1. A `low_confidence` validation failure (`validateClaudeDecision.ts`) gets, at most, one
   same-observation retry (the ordinary `attempts` loop in `ClaudeReasoningProvider.decide()`,
   `CLAUDE_MAX_RETRIES` hard-capped at 1) before falling back to a `stop_blocked` `Decision`.
   Nothing re-observes the page before giving up on the current candidate.
2. `go_back` (whether proposed directly or substituted by bounded journey replanning, §"Bounded
   journey replanning") never leads to trying a *different* candidate — only to retreating
   further or eventually stopping, exactly the `go_back → go_back → stop_blocked` shape observed.

### Design

#### Low-confidence recovery

`Decision` (`src/reasoning/reasoningProvider.ts`) gains an internal, non-wire `fallbackReason?:
string`, set by `ClaudeReasoningProvider.fallback()` to whatever reason ended its attempt loop
(e.g. `"low_confidence"`, `"malformed_output"`). `src/core/loop.ts` recognises a `stop_blocked`
decision whose `fallbackReason` is exactly `"low_confidence"` **and** whose immediately preceding
dispatched action carries `RecordedAction.surfaceChangeType` (§19) — i.e. the model went
low-confidence right after a click that opened a new, possibly still-settling surface. In that
specific case, before falling through to journey replanning, the engine gives the run one bounded
extra cycle: a short settle wait (`PAGE_SETTLE_DELAY_MS`, the same fixed floor §19's own readiness
wait uses), a fresh `buildObservation()`, and one more call to the reasoning layer against that new
observation. This is capped at **once per decision-point fingerprint**
(`RunState.lowConfidenceRetriedFingerprints`, keyed by the same `computeDecisionPointFingerprint`
Route Memory already uses) — a recurring ambiguous surface can never spend unbounded extra
reasoning-provider calls, and a low-confidence result with no preceding surface change never
triggers this at all, keeping it scoped to the diagnosed failure mode rather than a blanket extra
retry for every low-confidence case. `RunState.consecutiveLowConfidenceCount` is tracked
alongside, purely as a diagnostic (reset on any non-fallback decision) — it is never itself a hard
ceiling; `maxSteps` and the existing bounded mechanisms below remain the actual stops.

#### Alternative route exploration and exhausted-candidate protection

Reuses Route Memory's existing candidate-identity machinery (`computeCandidateIdentity`,
`src/core/routeMemory.ts`) rather than inventing a second one. `RunState.
lastDispatchedRouteCandidate` records whichever click/navigate candidate this run most recently
actually dispatched (safety-layer-allowed, regardless of outcome) — set in the same place
`src/core/loop.ts` already computes a step's `routeCandidate` for Route Memory's own bookkeeping.

When bounded journey replanning substitutes `go_back` for a `stop_blocked` action (the existing,
unmodified `MAX_JOURNEY_REPLANNING_ATTEMPTS`-bounded mechanism), it now also seeds `RunState.
pendingAlternativeExploration` from `lastDispatchedRouteCandidate` — "the candidate that
apparently didn't lead anywhere" — since the step that actually triggers replanning (a
`stop_blocked`/low-confidence decision) never itself dispatches a route candidate. This
accumulates across more than one journey-replanning attempt within the same run, so a sibling
that is tried and also fails is not re-offered either.

`pendingAlternativeExploration` is a **one-shot** signal, consumed by exactly the next decision
and always cleared afterward regardless of outcome — never a persistent blacklist across the run:

- **Nudge**: `ReasoningContext.alternativeExploration.justFailedLabels` (rendered by
  `src/reasoning/promptBuilder.ts` into one prompt sentence) tells the reasoning layer which
  candidate(s) already failed and asks it to prefer a different, plausible sibling (the task's own
  examples — a Finance Calculator, Book Test Drive, Value My Car, or Brochure control in place of
  a Request a Quote control that didn't work out — are exactly this kind of generic,
  objective-driven alternative; nothing in the engine hardcodes any of those labels).
- **Guard**: if the reasoning layer's decision still resolves (via `computeCandidateIdentity`) to
  one of the just-failed candidate ids, `src/core/loop.ts` asks once more (a bounded corrective
  retry, same observation, same nudge already in its prompt) before, if it *still* matches,
  overriding the decision to `stop_blocked` with safety flag `"repeated_exhausted_candidate"` —
  exactly like a safety-layer rejection, so it flows through the same, already-bounded
  `stop_blocked`/journey-replanning handling. This can never itself create a deadlock: the
  existing `MAX_JOURNEY_REPLANNING_ATTEMPTS`/`maxSteps` ceilings are what actually end the run
  either way.

This mechanism is deliberately **not** fingerprint-gated to the exact page the failed candidate
was originally offered on (unlike Branch Exploration's own fingerprint-verified multi-hop
return, §17): a single `go_back` does not reliably land back at that exact decision point when
the failed click never pushed browser history at all (e.g. a same-document drawer/panel opened
via plain JS, §19) — it can land further back than expected. The nudge and guard apply to
whichever decision comes next regardless, which is safe (a false-positive guard trigger on an
unrelated page is a no-op, since the exhausted candidate's id will not match anything genuinely
offered there) and still directly implements the requested "CTA fails → go_back → try sibling CTA
→ continue" shape.

### Flow diagram

```
low_confidence (Decision.fallbackReason)
   |
   +-- no preceding surfaceChangeType --------------------> existing stop_blocked handling
   |
   +-- preceding action had surfaceChangeType
         |
         v
   fingerprint already retried this run?
         |
         +-- yes ------------------------------------------> existing stop_blocked handling
         |
         +-- no: mark fingerprint retried
               |
               v
         settle wait -> fresh buildObservation() -> ask reasoning layer again
               |
               +-- confident decision --------------------> dispatch as normal
               |
               +-- still low_confidence / stop_blocked -----v
                                                              |
                                                              v
                                          existing bounded journey-replanning check
                                          (MAX_JOURNEY_REPLANNING_ATTEMPTS)
                                                              |
                                          +-- attempts remaining --> substitute go_back
                                          |         |
                                          |         v
                                          |   seed pendingAlternativeExploration from
                                          |   lastDispatchedRouteCandidate
                                          |         |
                                          |         v
                                          |   next decision: prompt nudges toward a sibling;
                                          |   re-selecting the exhausted candidate gets one
                                          |   corrective retry, then a forced stop_blocked
                                          |   (safetyFlag "repeated_exhausted_candidate") if
                                          |   it still matches
                                          |         |
                                          |         +-- sibling candidate chosen --> dispatch
                                          |         |     (may itself enter Branch Exploration)
                                          |         +-- forced stop_blocked --> loops back to
                                          |               the journey-replanning check above
                                          |
                                          +-- attempts exhausted --> honour stop_blocked (terminal)
```

### Relationship with existing systems

| System | Treatment |
|---|---|
| **Route Memory** (§16) | Reused unchanged for its candidate-identity/fingerprint machinery (`computeCandidateIdentity`, `computeDecisionPointFingerprint`); `lastDispatchedRouteCandidate` and `lowConfidenceRetriedFingerprints` are new, separate `RunState` fields, not additions to `RouteMemory` itself. |
| **Branch Exploration** (§17) | Entirely unmodified. Both new mechanisms are explicitly excluded while a branch is actively exploring — bounded journey replanning (which seeds `pendingAlternativeExploration`) already only fires `!branchActiveAndExploring`, matching §17's own "PR #41 remains the fallback only outside an active branch." A sibling candidate chosen via the alternative-route nudge is dispatched as an ordinary candidate and can itself trigger branch entry through the exact same, unmodified code path any other candidate would. |
| **Journey Replanning** ("Bounded journey replanning" above) | Reused and given a second responsibility: the same `stop_blocked`→`go_back` substitution and `MAX_JOURNEY_REPLANNING_ATTEMPTS` ceiling now also seeds the alternative-route nudge/guard, rather than a separate budget — deliberately, to avoid the run acquiring two independent "give the model more chances" allowances that together could exceed what a task's `maxSteps`/`maxBacktracks` were sized for. |
| **Safety Layer** (`src/safety`) | Unchanged hard guardrails (domain, `maxSteps`/`maxBacktracks`, payment/personal-data/form-submission locks). The exhausted-candidate guard is implemented entirely in `src/core/loop.ts` (not `src/safety/index.ts` or `validateClaudeDecision.ts`), reusing the existing `SafetyCheckResult`/`effectiveAction` override pattern a real safety-layer rejection already produces, so every downstream consumer (Route Memory outcome recording, branch-closure detection, diagnostics) treats it identically to any other guardrail rejection — no new safety-layer file or rejection-reason enum was needed. |

### Schema impact

None. `Decision.fallbackReason` and `ReasoningContext.alternativeExploration` are internal
boundary types (matching Route Memory's own §16 precedent — never part of either wire schema).
The new `"repeated_exhausted_candidate"` safety flag flows through the existing, already
free-form `StepLog.safetyFlags: string[]` (no enum restriction in `schemas/task-response.schema.json`,
matching every previous safety-flag addition in this repo), so no `schemaVersion` bump was needed
for this PR.

### Known limitations

- The alternative-route guard is deliberately soft-bounded (one corrective retry, then a forced
  `stop_blocked` for *this* decision point) rather than a hard, run-wide blacklist — a candidate
  that failed for a genuinely transient reason is not permanently excluded from ever being tried
  again later in the run (only for the one decision point immediately following the substitution
  that flagged it).
- Because the mechanism is not fingerprint-gated (see Design above), the nudge/guard can
  occasionally apply to a decision point unrelated to where the failed candidate was offered, on a
  site whose `go_back` overshoots past it. This is a deliberate, documented trade-off: the
  alternative is Branch Exploration's own more expensive fingerprint-verified multi-hop return,
  which this mechanism intentionally does not duplicate.
- The low-confidence recovery's extra reasoning-provider call is real cost/latency, strictly
  bounded to once per fingerprint per run.

## 21. Truthful milestone evaluation (PR 1D)

### Problem

Milestone evaluation (`src/core/successEvaluator.ts`, §17's objective milestone rollup,
`MilestoneEvidenceRecord`) is already evidence-based in shape — `evidenceSource`, `score`, and
`matchedValue` are all recorded per satisfied criterion — but:

1. There is no explicit, enforced distinction between a **mechanically observed** fact
   (`url_pattern`, `element_present`, a `data_layer_event`/`network_event`) and an **inferred**
   judgement (`semantic_page_match`, whether its deterministic lexical path or its optional
   `semanticVerifier` fallback). Both look identical to a caller reading
   `diagnostics.milestoneEvidence`.
2. Nothing formalises or tests the invariant that a milestone can never be satisfied by mere
   model self-report/confidence with no independent corroborating evidence (an "assumed" tier) —
   true today by construction, but not stated or enforced anywhere.
3. A `semantic_page_match` criterion evaluated immediately after PR 1C-a's surface-change
   detection has no way to scope its evidence to the newly-appeared surface specifically — it
   could be satisfied by leftover background-page vocabulary that a just-opened drawer/panel now
   visually covers, producing a false milestone completion indistinguishable, in the response,
   from a real one.
4. `score` is populated only for the semantic path today; there is no uniform confidence signal
   across every evidence type for a caller to audit.

### Design

All changes are additive and **observability-only**: no criterion that would have satisfied
before this change is newly withheld, and none that would not have satisfied now does. Tightening
actual satisfaction behaviour (e.g. a stricter required-milestone semantic threshold, tuned
against production data once this observability has run against real traffic) is deliberately
deferred as explicit future work, not part of this PR — the same deliberate-deferral discipline
§16/§17/§18/§19 already established.

1. **`MilestoneEvidenceRecord.evidenceTier: "observed" | "inferred" | "assumed"`**
   (`src/types/task-response.ts`) — computed deterministically from the already-existing
   `evidenceSource` string by `computeEvidenceTier` (`src/core/successEvaluator.ts`), never a new
   judgement call:
   - `"observed"`: `url_pattern`, `element_present`, `data_layer_event`, `network_event` — a
     direct mechanical DOM/URL/event read, no reasoning-layer or model involvement at all.
   - `"inferred"`: `semantic_page_match:deterministic` (lexical vocabulary-overlap — a
     deterministic algorithm, but over fuzzy textual similarity, not a literal fact) and
     `semantic_page_match:verifier` (an actual model judgement call).
   - `"assumed"`: reserved, structurally unused by this evaluator today.
2. **Enforced invariant, not just documentation**: `tests/unit/milestoneEvidenceTiers.test.ts`
   asserts that every evidence-source string this evaluator's own code can actually produce for a
   *satisfied* criterion maps to `"observed"` or `"inferred"`, never `"assumed"` — "a milestone is
   never satisfied on assumption alone" is a codified, tested property of `evaluateSuccessCriteria`
   and its sub-evaluators, not merely a convention documented in a comment.
3. **Uniform confidence score across tiers**: `MilestoneEvidenceRecord.score` (now required,
   previously optional and populated only for `semantic_page_match`) is populated for every
   satisfied criterion — `1.0` for every `"observed"` entry (a mechanical match is unambiguous),
   and the existing deterministic-overlap/verifier-confidence value for an `"inferred"` entry.
4. **Surface-scoped evidence** (`src/core/semanticPageMatch.ts`'s `gatherSemanticPageSignals`,
   depends on PR 1C-a's `ActionResult.surfaceChangeDetected`): when a `semantic_page_match`
   criterion is evaluated in the same step as a detected surface change, its candidate evidence
   pool (headings and interactive elements alike) is scoped to elements not currently covered by
   another element — the same generic `elementFromPoint` hit-test
   `observation/observationBuilder.ts`'s own `covered` field already uses — so background page
   content sitting underneath a newly-opened drawer/panel is excluded. `src/core/loop.ts` passes
   this as a new, trailing optional `surfaceScoped` parameter through
   `evaluateSuccessCriteria`/`evaluateSingle`/`evaluateSemanticPageMatch`, sourced from the POST-
   action `ActionResult` of the step's own dispatched action. Every pre-existing caller (every one
   that doesn't pass this new parameter) gets byte-for-byte the same whole-page evidence pool as
   before.
5. **`EngineAssessment.evidenceTierSummary`** (`src/core/engine.ts`) — an additive rollup
   (`observedCount`/`inferredCount`/`assumedCount`) computed from `state.milestoneEvidence` once a
   run ends, so a caller can audit at a glance whether a run's outcome rests entirely on hard
   observed evidence or partly on inferred judgement. `assumedCount` is always `0` today — its
   presence in the schema is what makes that absence auditable from the response itself, rather
   than merely asserted in this document. Omitted (not a zeroed object) when no criterion was ever
   satisfied, matching this repo's existing optional-field convention.
6. **Explicit future work, out of scope for this PR**: a stricter
   `MIN_SEMANTIC_MILESTONE_SCORE_FOR_REQUIRED` threshold (a required milestone needing a higher
   overlap/confidence score than an optional one before being marked satisfied, mirroring the
   existing `MIN_DOMINANT_RELEVANCE_SCORE` = 0.5 pattern already used for branch-entry ambiguity in
   `src/discovery/relevance.ts`) — deferred until this PR's own observability surfaces real
   production evidence of where false-positive semantic matches actually cluster, so any such
   threshold is tuned against data rather than guessed.

### Flow diagram

```
evaluateSuccessCriteria() called (pre_action / post_action phase)
   |
   v
for each eligible criterion (ordered milestone constraint unchanged, §17):
   |
   +-- url_pattern / element_present / data_layer_event / network_event
   |        |
   |        v
   |   satisfied? --yes--> MilestoneEvidenceRecord { evidenceTier: "observed", score: 1.0 }
   |
   +-- semantic_page_match
            |
            v
       was surfaceScoped passed as true this call? (core/loop.ts, from PR 1C-a's
       ActionResult.surfaceChangeDetected on the step's own dispatched action)
            |
            +-- yes --> gatherSemanticPageSignals() scoped to uncovered elements only
            +-- no  --> gatherSemanticPageSignals() scoped to the whole page (unchanged)
            |
            v
       deterministic lexical overlap score computed
            |
            +-- clears minScore --> MilestoneEvidenceRecord
            |                          { evidenceTier: "inferred",
            |                            evidenceSource: "semantic_page_match:deterministic",
            |                            score: <overlap> }
            |
            +-- falls short, semanticVerifier configured -->
                     |
                     v
               SemanticCriterionVerifier.verify() (existing, unchanged)
                     |
                     +-- satisfied --> MilestoneEvidenceRecord
                     |                   { evidenceTier: "inferred",
                     |                     evidenceSource: "semantic_page_match:verifier",
                     |                     score: <verifier confidence> }
                     +-- not satisfied --> criterion remains unsatisfied (unchanged)

run ends
   |
   v
EngineAssessment.evidenceTierSummary = rollup of state.milestoneEvidence[].evidenceTier
   (assumedCount structurally always 0 -- enforced by tests/unit/milestoneEvidenceTiers.test.ts)
```

### Files impacted

- `src/core/successEvaluator.ts` — `computeEvidenceTier`, `evidenceTier`/uniform `score`
  population in the `evaluateSuccessCriteria` sink-push, `surfaceScoped` threading.
- `src/core/semanticPageMatch.ts` — `GatherSemanticPageSignalsOptions.scopeToUncoveredOnly`.
- `src/core/loop.ts` — passes `actionResult.surfaceChangeDetected` as `surfaceScoped` to the
  post-action `evaluateSuccessCriteria` call.
- `src/core/engine.ts` — `evidenceTierSummary` rollup.
- `src/types/task-response.ts` — `MilestoneEvidenceRecord.evidenceTier`, `score` now required;
  `EngineAssessment.evidenceTierSummary`.
- `schemas/task-response.schema.json` / `schemas/task-request.schema.json` — additive fields,
  `score` now required within `milestoneEvidenceRecord`, `schemaVersion`/`outputSchemaVersion`
  bumps per this repo's existing versioning convention.
- `tests/unit/milestoneEvidenceTiers.test.ts` (new) — the enforced invariant.
- `tests/unit/successEvaluator.test.ts` — `evidenceTier`/`score`/`surfaceScoped` coverage.
- `tests/integration/orderedMilestoneEnforcement.test.ts` — end-to-end `evidenceTierSummary`
  assertion on a real five-milestone engine run.

### Schema impact

Additive, with one narrowing exception, both covered by an additive `schemaVersion`/
`outputSchemaVersion` bump: `MilestoneEvidenceRecord.evidenceTier` (new, required) and
`EngineAssessment.evidenceTierSummary` (new, optional) are purely additive. The one non-additive
change is `MilestoneEvidenceRecord.score`, previously optional and populated only for
`semantic_page_match`, now required and always populated — every existing consumer that only reads
it when present is unaffected; nothing reads its *absence* as meaningful. No other existing field
was removed, renamed, or had its meaning changed.

### Known limitations

- Surface-scoped evidence depends on PR 1C-a's `ActionResult.surfaceChangeDetected`; a run using a
  provider/task path that never triggers a detected surface change simply never engages the
  scoping (falls back to whole-page evidence, today's behaviour) — this is expected, not a defect.
- `evidenceTier` classifies *how* evidence was obtained, never whether it is *correct* — an
  `"inferred"` entry must not be over-trusted merely because it now carries a formal label; the
  underlying `semanticVerifier`/lexical-overlap mechanism's own known limitations (see §6's
  `SemanticCriterionVerifier` section) are unchanged by this PR.
- The stricter required-milestone threshold that would actually change satisfaction behaviour is
  explicitly deferred (see Design, item 6) — this PR only makes existing behaviour auditable.

## 22. Milestone-anchored recovery, bounded alternative route exploration, deterministic consent behaviour, and candidate-selection redesign (corrective pass)

### Problem

A production audit of a real Nissan UK run (see the corrective-pass investigation report; not
reproduced here) traced a failed journey to gaps in exactly the mechanisms §20/§21 built: PR 1D's
milestone evidence (§21) was recorded truthfully but never read by recovery; PR 1C's "Alternative
Route Exploration" (§20) was, in the code that actually shipped, a single corrective retry plus a
one-shot exhausted-candidate guard, not bounded multi-candidate exploration; bounded journey
replanning (§20, "PR #41") retreats via an unconstrained `go_back`, with no concept of *which*
decision point it is trying to return to, so it can — and in the traced run, did — overshoot a
same-document half-window state straight back past the browser-history entries that actually exist
toward the homepage; the reasoning layer's own self-reported `consentControlIntent` (§ various) was
never independently verified against DOM evidence, and the engine never proactively pursued an
accept-all control under `consentInteractionPolicy: "accept_optional"`; and the intercepted-click
recovery path in `actions/click.ts` (the overlay-click-detection fix, §18) reported
`clickSideEffectDetected` without ever computing `classifyObservedSurfaceChange`, silently
starving §20's own low-confidence recovery of the one signal it is gated on.

### Design

**Milestone-anchored recovery (`src/core/recoveryAnchors.ts`, `src/types/recovery.ts`,
`src/core/state.ts`, `src/core/loop.ts`).** The moment a required success criterion is first
satisfied, `RunState.recoveryAnchors` gains one `RecoveryAnchor`: the criterion id, its declaration
order (the same milestone-order convention §17's `computeMilestoneRollup` already uses), the step
index, a *freshly re-observed* page url/title/decision-point fingerprint, the candidate identities
visible there, and the evidence tier PR 1D already computed for that same criterion. The
re-observation is deliberate: the criterion may have been satisfied as a direct side effect of the
very action that also revealed the anchor's own useful candidates (a click that both selects an
item and opens its own half-window is exactly this repo's own production trace) — anchoring to the
stale pre-action observation would silently miss everything the action just revealed.

When a decision would otherwise fall through to bounded journey replanning (§20's unconstrained
`go_back` substitution), `selectRecoveryAnchor` picks the *highest-order* recorded anchor not
already excluded (own doc comment: descending usefulness order, never an automatic jump to the
very first/homepage anchor while a closer one is untried). Two outcomes:

- **The current decision point already *is* the anchor** (`computeDecisionPointFingerprint`
  match) — the common case for a same-document drawer/half-window that added no browser-history
  entry at all (see "One-step-back requirement" below). No `go_back` is dispatched; the reasoning
  layer is simply asked again, with this anchor's own persistent exhausted-candidate history
  guaranteed visible (see Alternative Route Exploration below).
- **It is not** — a single bounded `go_back` hop is dispatched toward it (`MAX_ANCHOR_RESTORE_HOPS_TOTAL`
  = 6 across the whole run, a per-anchor ceiling of 3 hops), and the next step's fresh fingerprint
  check confirms whether it landed on the anchor. An anchor that cannot be reached within its own
  hop ceiling is excluded (`RunState.exhaustedAnchorFingerprints`) so the *next* trigger reaches for
  the next-older anchor instead of retrying a known-unreachable one — never an automatic fallback
  straight to the homepage while a closer anchor remains untried. Only when every recorded anchor is
  exhausted does behaviour degrade to §20's original, unconstrained `go_back` substitution
  (`journeyReplanningAttempted`), which remains entirely unchanged as the fallback for a task that
  has not yet satisfied any required criterion at all — zero behavioural change for that case.

**One-step-back requirement.** "Go back one step" means "return to the immediately preceding
*useful logical decision point*", not "call `page.goBack()` once" and not "keep calling
`page.goBack()` until the homepage." A recovery anchor's own decision-point fingerprint (url plus
the deduplicated, sorted set of visible interactive elements' role+accessibleName — §17's
`computeDecisionPointFingerprint`, reused unchanged) is what actually answers "is this the same
logical state", independent of whether the browser's own history stack grew a new entry to reach
it — the zero-hop restore path above is precisely what lets a same-document drawer/filter/selection
be recognised and returned to without over-retreating through browser history that was never
actually as deep as the logical journey.

**Bounded, persistent Alternative Route Exploration (`src/core/loop.ts`,
`RunState.exhaustedCandidatesByFingerprint`/`alternativeExplorationAttemptsByFingerprint`).**
Distinct from, and a genuine multi-attempt upgrade over, §20's original one-shot
`pendingAlternativeExploration` nudge (kept only as the no-anchor fallback's own context — never
removed, since some tasks legitimately never satisfy a criterion before needing to recover). Each
time an anchor-recovery cycle fires, the candidate that just failed (`RunState.lastDispatchedRouteCandidate`)
is recorded into a *persistent*, fingerprint-keyed exhausted-candidate map — surfaced on every
subsequent decision at that fingerprint via `ReasoningContext.alternativeExploration.justFailedLabels`
(§20's existing prompt field, now fed from this persistent store first, falling back to the
one-shot nudge only when the persistent store is empty), and enforced by the pre-existing
exhausted-candidate-protection block (one corrective retry, then a hard `repeated_exhausted_candidate`
block — unchanged mechanism, now checking the persistent set too). A bounded budget
(`MAX_ALTERNATIVE_CANDIDATES_PER_ANCHOR` = 3, configurable per task via
`Safety.maxAlternativeCandidatesPerDecisionPoint`) caps how many *distinct* candidates one anchor's
decision point may be given before it is considered exhausted; exploration stops when a candidate
produces progress, the budget is exhausted, the anchor cannot safely be restored, or a hard
safety/journey limit is reached — never by inventing an irrelevant click merely to reach the budget
count.

**Deterministic consent classification and proactive accept-all
(`src/safety/consentClassifier.ts`, `src/core/loop.ts`).** `assessConsentSurface` independently
classifies a *genuine* consent surface from the same generic `Observation` evidence already
captured (visible text/accessibleName/role, plus notableText headings for page-level context) —
never a selector, vendor/CMP attribute, or single brand-specific string. Deliberately conservative:
a lone control whose label happens to contain a short polarity word (e.g. "Allow location access")
is never enough on its own — `surfaceDetected` requires both independent consent-context evidence
(a small, appendable, English-centric token list: cookie/consent/privacy/tracking/gdpr/etc., checked
against page headings and candidate labels) *and* a genuine accept/decline-or-settings choice shape
(an accept-all-shaped control coexisting with a decline- or settings-shaped one). Engine-*enforced*
only for `consentInteractionPolicy: "accept_optional"` (an explicit, caller-opted-in instruction to
actually grant optional consent): a dedicated pre-decision block in `runStep`, checked before the
existing branch/anchor-recovery handling on every step, detects a genuine surface and — bounded by
`MAX_CONSENT_RETRIES` (2), entirely separate from every navigation-exploration budget above —
dispatches the accept-all click directly, verifies the surface closed or changed via a fresh
`assessConsentSurface` re-check, records the outcome (`ConsentSurfaceDiagnostic`), and resumes the
existing journey state completely untouched. Every other consent policy remains **advisory only** —
plain prompt instruction (`consentInteractionPolicyClause`) plus the pre-existing reactive
`consentPolicyGuard`/`isConsentIntentCompliant` backstop against the model's own self-report — since
the engine has no safe, generic way to independently decide *which* narrower action (decline vs a
specific settings choice) a caller wants without guessing; this asymmetry (engine-enforced
acceptance, advisory-only decline/settings) is deliberate, not an oversight.

**Candidate-selection redesign (`src/reasoning/promptBuilder.ts`).** Two additive changes to
`selectPromptInteractiveElements`, evaluated against the three options the requirement asked to be
weighed (send-everything-active-surface-plus-a-sample; separate bounded pools per category;
adaptive-limit-on-truncation-loss) — the implemented approach is the third, deliberately: (1) a
bounded **guaranteed-inclusion top-up** (`MAX_GUARANTEED_INCLUSION_ADDITIONS` = 10,
`GUARANTEED_INCLUSION_MIN_SCORE` = 0.5, the same magnitude-threshold reasoning §17's
`isAmbiguousMultiCandidateDecisionPoint` already established for "genuinely strong, not incidental"
lexical matches) adds any element strongly matching the *currently-unresolved milestone specifically*
(`milestones.activeSubGoal.description`, not the whole objective+every-criterion blob the existing
`relevant` tier already uses) that the ordinary relevance/structural budgets still dropped — applied
on top of, never in place of, the existing selection, so it can only add elements, never remove one
already chosen for another reason; (2) `consentControls`, a separately labelled category in the
prompt payload, populated only when `assessConsentSurface` confirms a genuine surface (never a bare
per-element label scan — see the false-positive risk above) so consent controls are visible to the
model as a distinct, corroborating category rather than mixed anonymously into `interactiveElements`.
Diagnostics (`PromptElementSelectionDiagnostic`) gained `guaranteedInclusionCount`,
`truncationStrategy`, and `omissionReason` — additive, alongside the pre-existing `candidateCount`/
`selectedCount`/`excludedRelevantCount`. Option (2) from the task's own list (fully separate bounded
pools per category: active surface / milestone / alternatives / consent / global nav) was not
implemented as a wholesale restructure — the existing relevance+structural-reserve+container-group
algorithm already does most of that work implicitly (lexical relevance dominated by milestone-
relevant text, `hasActiveDialog` already excludes covered background chrome from the structural
pool, `MAX_ROUTE_MEMORY_CANDIDATES`/`alternativeExploration` already carry alternatives-specific
context) — a full rewrite was judged higher-risk than the two additive, independently-testable
changes actually shipped, for equivalent effect on the reported failure mode.

**Half-window settle/surface-signal fix (`src/actions/click.ts`).** The intercepted-click recovery
path (§18's overlay-click-detection fix) is the one most likely to be the click that opens a
delayed, non-ARIA half-window (a target becoming newly covered by the very surface it opened is
exactly `detectTargetAttributableSideEffect`'s `targetNewlyCovered` signal), yet it previously
returned success with only `clickSideEffectDetected: true` set — never running the same bounded,
DOM-mutation-quiet settle wait (`waitForPostClickReadiness`) or computing the same
`classifyObservedSurfaceChange` signal the *other* click-success path already does. Both gaps are
fixed together, since they compound: without the settle wait, the very next observation can be
taken before the surface's own content has finished rendering; without `surfaceChangeType` being
set, §20's own low-confidence recovery (gated on exactly that field) never engages for precisely
this situation — the production trace's actual failure mode.

### Relationship with existing systems

Originally layered alongside, not replacing, §17's proactive "Goal-Directed Bounded Branch
Exploration": branch exploration remained the mechanism for a decision point recognised as
*ambiguous* (no candidate is a dominant lexical match) at the moment a candidate is about to be
dispatched; milestone-anchored recovery was the mechanism for *reactive* recovery once a decision had
already been rejected or fallen back — triggered from the same `journeyReplanningEligible` gate §20
already established, and, like §20's original substitution, never engaged while a branch is actively
exploring or returning (`!branchActiveAndExploring`, unchanged). **This pass's own corrective
follow-up (§23) unified the two**: a milestone-recovery candidate now enters the exact same bounded
branch-tracking machinery an ambiguity-triggered candidate always has, through a second,
independently-budgeted entry path (`BranchRecord.entryReason`) that never contends for the other's
counter — see §23 for the full design and the two correctness fixes the unification required.

### Schema impact

Additive only. `schemas/task-request.schema.json`: new optional `safety.maxAlternativeCandidatesPerDecisionPoint`
(`schemaVersion` `1.16.0` → `1.17.0`; `outputSchemaVersion` `1.15.0` → `1.16.0`).
`schemas/task-response.schema.json` (`schemaVersion` `1.15.0` → `1.16.0`): new optional
`diagnostics.recovery` (`$defs/recoveryDiagnostics`/`recoveryAttemptDiagnostic`), new optional
`diagnostics.alternativeExploration` (`$defs/alternativeExplorationDiagnostics`/
`alternativeCandidateAttemptDiagnostic`), new optional `diagnostics.consent`
(`$defs/consentDiagnostics`/`consentSurfaceDiagnostic`), and two new required-when-present fields
(`guaranteedInclusionCount`, `truncationStrategy`) plus one new optional field (`omissionReason`) on
the existing `$defs/promptElementSelectionDiagnostic`. No existing field removed, renamed, or had
its meaning changed. `RecoveryAnchor` itself (`src/types/recovery.ts`) is engine-internal only,
matching `BranchRecord`'s own precedent (§17) — never part of either wire schema.

### Known limitations

- The zero-hop anchor-restore path assumes a recovery anchor's own fingerprint, once matched, is
  stable for the duration of one exploration cycle — a page that continues mutating in the
  background (an unrelated timer-driven widget) between the anchor being recorded and being
  re-checked could in principle cause a spurious fingerprint mismatch, falling back to a (still
  safe, still bounded) hop attempt rather than the cheaper zero-hop path. Not observed in testing;
  noted as a theoretical edge case.
- `consentInteractionPolicy` values other than `"accept_optional"` remain advisory-only by design
  (see Design above) — the engine still only ever *rejects* a self-reported violation for those
  policies, never proactively selects a decline/settings control on the model's behalf.

The remaining three items originally noted here (branch/recovery exhaustion state not shared,
English-centric consent, and the `observationBuilder.ts` element-id edge case) were all resolved in
the corrective follow-up pass — see §23.

## 23. Complete route-exploration lifecycle, multilingual consent, and the element-identity fix (corrective follow-up pass)

### Problem

A further audit of §22's own shipped behaviour found three specific gaps still short of the actual
production requirement:

1. **Alternative Route Exploration only ever *dispatched* a candidate and checked immediately** —
   §22's own "known limitations" already flagged that it shared no state with §17's Goal-Directed
   Bounded Branch Exploration; the deeper problem was that a milestone-recovery candidate was never
   *followed* as a multi-step route the way an ambiguity-triggered branch already was, so a
   candidate needing more than one downstream action to prove itself a dead end (or a success) was
   never actually given the chance.
2. **The consent classifier was English-only**, with no path at all for a genuine surface phrased in
   another language, and no signal exposed when a page's own wording didn't match anything the
   engine understood.
3. **`observation/observationBuilder.ts`'s per-scan element-id assignment could silently reuse a
   removed element's own id** for a brand-new, unrelated element (§22's own noted edge case) —
   letting a stale reference from an earlier observation resolve to the wrong live control.

### Design

**Unifying milestone-anchored recovery with Goal-Directed Bounded Branch Exploration
(`src/core/loop.ts`, `src/core/branchExploration.ts`, `src/core/state.ts`, `src/types/recovery.ts`).**
Rather than build a fourth bespoke state machine, a milestone-recovery candidate now enters the
*exact same* bounded-branch tracking §17 already implements (depth budget, dead-end/revisit/
no-progress detection, fingerprint-verified return), through a second, independently-budgeted entry
path tagged on the branch record itself (`BranchRecord.entryReason: "ambiguity" | "milestone_recovery"`).
The two paths never contend for the same counter: `"ambiguity"` still counts against
`MAX_CANDIDATE_BUDGET_PER_DECISION_POINT` (2, unchanged); `"milestone_recovery"` counts against the
task's own `alternativeCandidateBudget` (`Safety.maxAlternativeCandidatesPerDecisionPoint`, default
3, §22). A `"milestone_recovery"` branch additionally records
`recoveryAnchorCriterionId`/`targetMilestoneCriterionIds` (the specific required-criterion group it
was entered to pursue — `computeTargetMilestoneCriterionIds`, `src/core/recoveryAnchors.ts`) and
`hasBranchAchievedTargetMilestone` lets a branch that has already satisfied *that* milestone continue
toward a *later* one without ever being forced back to its own recovery anchor, even if its own
later, downstream outcome would otherwise have closed it unproductively — directly answering "do not
return to the earlier anchor merely because the route needs more than one step."

Every lifecycle transition is reported as its own `RouteAttemptDiagnostic`
(`diagnostics.recovery.routeAttempts`, `RecoveryDiagnostics.version` `"1.0.0"` → `"1.1.0"` for this
new required field) with an explicit `RouteStatus`: `candidate_selected` → `route_active` →
(any number of) `route_progressing` → either `route_succeeded` or `route_blocked` →
`anchor_restore_required` (zero or more, one per return hop) → `anchor_restored` →
`candidate_exhausted`. Each record carries the route's own `urlsVisited`/`surfacesOpened` (proving a
route was genuinely followed downstream, not only dispatched once), `milestoneStateBefore`/
`milestoneStateAtTransition`, and `consentInterruptionsHandled` (see below). A coarser, one-row-per-
candidate summary (`diagnostics.alternativeExploration.candidates`, unchanged shape from §22) is
still populated alongside it, pushed once a candidate's outcome is final.

Two correctness fixes were needed to make this unification behave correctly, both found via the
combined-sequence integration test (`tests/integration/milestoneAnchoredRecovery.test.ts`) once it
was rewritten to prove genuine multi-step routes (see Testing below) rather than single clicks:

- **Zero-hop restore for a branch closed via a direct `stop_blocked`.** A branch closed because the
  reasoning layer itself proposed (or the safety layer substituted) `stop_blocked` mid-branch
  previously *always* dispatched a `go_back` to begin its return sequence, even when the branch's own
  decision point required zero hops (a same-document drawer/half-window the candidate action never
  actually navigated away from) — retreating the *real* browser history one entry too far. Fixed by
  checking `computeDecisionPointFingerprint(observation) === branch.decisionPointId` first, exactly
  like the pre-existing `anchorAlreadyAtTarget` zero-hop path this mirrors, before ever falling back
  to a hop.
- **The milestone-recovery entry gate fired for an ordinary, unambiguous dispatch, not just a genuine
  recovery attempt.** A recorded recovery anchor existing at a fingerprint is not, by itself,
  evidence that *this specific* dispatch is a recovery attempt — an entirely ordinary, first-ever,
  single-candidate click (e.g. the one link on a freshly-loaded page) can coincidentally be
  dispatched from a fingerprint an *earlier* milestone happened to anchor, since every satisfied
  criterion gets one. Without a further check, that ordinary click would start being tracked as a
  bounded candidate route, leaving it vulnerable to being hijacked by a later, unrelated
  `stop_blocked` as if it were the route that had failed. Fixed with `RunState.markAnchorRecovered`/
  `wasAnchorRecoveredThisStep`: a fingerprint is only eligible for `"milestone_recovery"` entry on the
  exact step a genuine anchor-recovery event (a zero-hop retry, a verified hop-based restoration, or
  the already-achieved-target bypass) happened there, never carried over to a later, ordinary revisit
  of the same fingerprint.

**Multilingual consent handling (`src/safety/consentClassifier.ts`,
`src/observation/observationBuilder.ts`, `src/core/loop.ts`, `src/core/engine.ts`).** The wording
table (`CONSENT_LANGUAGES`) is now a small, independent, appendable array of per-language token sets
— English, French, German, Spanish, Italian, and Dutch today — each checked in table order (English
first) for accept-all/decline/settings phrases and single words. English's own classification and
evidence text is byte-for-byte unchanged by the languages added alongside it. `Observation.pageLanguage`
(new, optional — the page's own `<html lang>`, normalised to its primary subtag) is threaded through
as one further signal, alongside structural surface shape (an accept-shaped control coexisting with a
decline- or settings-shaped one, §22's own conservative gate, unchanged) and consent-context evidence.
Never claims "any language" support from the table alone: when a genuine surface's own wording
matches none of the configured languages, `assessConsentSurface` reports `languageAmbiguous: true`
instead of silently reporting no surface at all. A caller may supply an optional, bounded
`ConsentAmbiguityResolver` (structurally the same optional-callback shape
`SemanticCriterionVerifier` already established, §21) — invoked only in that ambiguous case, given
the exact bounded candidate list already observed, and its answer independently verified against
that same list (a resolution naming an element that was never actually offered, or falling below a
conservative confidence bar, resolves to nothing — fail closed, never guessed at). `resolveAmbiguousConsentSurface`
performs that verification; `core/loop.ts`'s consent-handling block tries the deterministic
`acceptAllCandidate` first and falls back to the resolver only when it is undefined. Every consent
surface, in any language, still pauses the current candidate route without resetting or exhausting
it, preserves every existing budget (`state.activeBranch` is left completely untouched; only
`consentInterruptionsHandled` is incremented, purely for visibility), and confirms/verifies the click
exactly as before — see `tests/integration/multilingualConsent.test.ts` for the proof across all six
languages at six distinct journey stages (initial load, after milestone 1, after milestone 3, while a
candidate route is active, while progressing 4→5, and after a real navigation to a further page).
`MAX_CONSENT_RETRIES` (`core/loop.ts`) moved from 2 to 8 to comfortably cover a real multi-surface
journey's own worth of distinct consent interruptions — still a small, fixed, non-task-configurable
ceiling, never unbounded.

A related fix was needed in `computeDecisionPointFingerprint` (`src/core/routeMemory.ts`): a
genuinely-detected consent surface's own accept/decline/settings controls are now excluded from the
fingerprint signature. Without this, a milestone satisfied in the very same observation a consent
surface first appears in (a realistic shape: a new component opening both a required marker and its
own cookie banner at once) baked that soon-to-be-dismissed banner into a recovery anchor's own
fingerprint — permanently preventing the anchor from ever being recognised as restored again once the
engine's own proactive handling removed the banner on a later step. A consent banner is transient by
nature and never a meaningful part of "which decision point is this," so it is excluded from every
fingerprint computation (ambiguity detection, route-memory candidate keys, revisit detection, branch/
anchor return-sequence matching), not only the anchor-recording path — one principled fix rather than
a narrower, anchor-only special case.

**Element-identity fix (`src/observation/observationBuilder.ts`, `src/core/routeMemory.ts`).** The
root cause behind §22's own noted edge case: a fallback `data-nav-engine-id` was assigned from the
element's own position (`el-${index}`) in that scan's array — stable for an element that keeps its
own already-issued attribute across scans, but for a *brand-new* element never scanned before, its
fallback id depended on the current array's own length/ordering. Once an earlier-scanned element left
the DOM (a closed drawer, a dismissed banner) and a later, unrelated new element happened to land at
that same freed array position, it received that now-unused id string — letting a stale reference
from an earlier observation silently resolve to the wrong live control. Fixed with a monotonically
increasing counter stored on `window` (naturally frame-scoped: each frame has its own global, zero
extra bookkeeping), never decremented or reused, so a freshly-assigned id can never coincide with one
ever handed out before in that frame. An already-scanned element (one that already carries the
attribute) is entirely unaffected — its identity remains exactly as stable as before this fix.
Alongside it, `buildClickIdentityKey` (`src/core/routeMemory.ts`) gained `frameOrigin` as a further,
always-applied disambiguating layer (on top of, not instead of, the existing `destinationUrl`/
`nearestHeadingText` context) — a control living inside a same-origin child frame was not previously
distinguished from an otherwise-identical main-document control at all when neither had a
`destinationUrl` or nearby heading. See `tests/unit/elementIdentity.test.ts` for the nine required
identity scenarios (duplicate labels on different cards/surfaces, correct dispatch resolution,
re-observation after a drawer opens, exhaustion isolation, anchor-candidate correctness, frame
isolation, DOM-reorder stability, and diagnostic context) — no test in this repo works around the
collision any more; `milestoneAnchoredRecovery.test.ts`'s own fixture now genuinely removes its
cookie banner from the DOM (`.remove()`, not `style.display = 'none'`) and passes unmodified.

### Testing

`tests/integration/milestoneAnchoredRecovery.test.ts` was fully rewritten (not merely extended) to
prove the complete 16-point required sequence with genuine multi-step routes: both candidates' routes
are real, same-document `location.hash` navigation sequences (a small client-side router keyed off
the hash), so the browser's own history genuinely backs each downstream step and a bounded `go_back`
return sequence is a real, verifiable restoration rather than a same-document no-op the engine could
get away with faking. Candidate A is followed for more than one downstream action before being judged
a verified dead end (proven via `routeAttempts` showing ≥2 `route_progressing` transitions and ≥2
distinct `urlsVisited`); the engine restores and verifies the exact milestone-3 anchor with exactly
two `go_back` hops; candidate A is marked exhausted; candidate B's own route reaches milestone 4 (a
`route_succeeded` transition recorded the moment it happens) and continues, unreset, on to milestone 5
— the run never returns to the milestone-3 anchor or to milestones 1/2 after that point.

### Schema impact

Additive only, `schemaVersion` `"1.16.0"` → `"1.17.0"` (`outputSchemaVersion` `"1.16.0"` →
`"1.17.0"`, request `schemaVersion` `"1.17.0"` → `"1.18.0"`): `diagnostics.recovery.routeAttempts`
(new required field, `RecoveryDiagnostics.version` `"1.0.0"` → `"1.1.0"`, `$defs/routeAttemptDiagnostic`
new), `observation.pageLanguage` (new, optional), and three new optional fields on
`$defs/consentSurfaceDiagnostic` (`resolvedViaModelAssist`, `languageAmbiguous`, `pageLanguage`). No
existing field removed, renamed, or had its meaning changed.

### Known limitations

- `consentInteractionPolicy` values other than `"accept_optional"` remain advisory-only, unchanged
  from §22 — the ambiguity/model-assist fallback is itself also scoped to `"accept_optional"` only.
- The configured-language table (six languages) is a starting set, not an exhaustive one — a genuine
  surface in a further language is reported as `languageAmbiguous` and handled only if a caller
  supplies its own `ConsentAmbiguityResolver`; with none supplied, behaviour degrades to the
  pre-existing reactive `consentPolicyGuard` backstop only, same as an undetected surface always did.

## 24. Adaptive settling (Phase 3 PR 1)

### Problem

Several settle points in the engine used a fixed, unconditional wait rather than watching the page
for actual readiness:

- `src/core/robustNavigation.ts`'s `robustGoto` waited a flat `PAGE_SETTLE_DELAY_MS` (250ms) after
  every navigation, whether the page was a static document that painted instantly or a client-side-
  rendered SPA still mounting content well past that window.
- `src/actions/click.ts` had its own separate, click-only DOM-mutation-aware settle
  (`waitForDomSettle`/`waitForPostClickReadiness`, introduced in §19/PR 1C-a) capped at a fixed
  1000ms ceiling — real, but narrower than genuinely slow transitions (a configurator summary page,
  a newly-adopted surface still rendering) sometimes need, and not shared with any other settle point.
- `src/core/loop.ts`'s low-confidence-retry re-observation (§20/PR 1C) and
  `src/capture-modules/popupCapture.ts`'s popup-adoption capture window (`POPUP_ADOPTION_WINDOW_MS`,
  1500ms) each used their own flat, unconditional wait.

None of these adapted to how long a given page actually took to settle: a fast page waited the full
fixed duration for no reason, and a genuinely slow one got no more room than the fixed constant
allowed.

### Design

`src/core/robustNavigation.ts` now exports a single shared mechanism, `waitForAdaptiveSettle(page,
config?)`, used by every settle point in the engine. It combines two independent readiness signals,
both of which must be quiet before the wait resolves early:

- **DOM mutation** — a `MutationObserver` on `document.body` (`childList`/`attributes`, `subtree:
  true`), the same signal PR 1C-a's original click-only mechanism already used.
- **Interactive-element count stability** — the number of elements matching the same
  `INTERACTIVE_SELECTOR` `src/observation/observationBuilder.ts` uses to build the reasoning layer's
  own observation (now exported so this probe can never drift out of sync with what the model is
  actually shown). Deliberately a coarse, cheap proxy — element *count* only, not full
  role+accessibleName identity — since recomputing full identity on every ~50ms poll would be too
  expensive to run this often; a page that swaps one control for another of the same total count is
  the one case this proxy misses, left to the next step's ordinary `buildObservation`/decision cycle
  to catch instead of this settle probe.

The wait never resolves before a fixed floor (`PAGE_SETTLE_DELAY_MS`, 250ms, unchanged from before —
so a fast page is never slower than it was) and never runs past a ceiling: `DEFAULT_SETTLE_CEILING_MS`
(3000ms) unless a task overrides it via the new `settling.maxSettleMs` request field, always clamped
to the hard, non-relaxable `MAX_SETTLE_CEILING_MS` (10000ms — the Phase 3 requirement's own "maximum
wait of 10 seconds") regardless of what's requested. Both signals must be quiet for
`SETTLE_QUIET_WINDOW_MS` (100ms) before the wait resolves early as `"quiet_window"`; otherwise it is
cut off at the ceiling and reported as `"ceiling_reached"`. The outcome (`elapsedMs`, `reason`) is
surfaced as `SettleDiagnostic` on `actionResult.settleDiagnostic` and mirrored onto
`steps[].settleDiagnostic`, so a caller can empirically see, per action, whether a given site
regularly hits the ceiling (evidence that its own `maxSettleMs` should be raised) or consistently
settles well inside it.

Every settle point now goes through this one function instead of its own bespoke wait:

- `robustGoto` (post-navigation, both the plain-success and the timeout-recovered paths) —
  threaded through `src/actions/navigate.ts`'s `executeNavigate` and `src/core/initialNavigation.ts`'s
  one-off preflight navigation (which uses the default ceiling only — deliberately not threaded with a
  per-task override, to keep this PR's blast radius on the one-off preflight path smaller).
- `src/actions/click.ts`'s three settle points (the intercepted-recovery/side-effect path, the plain
  non-navigating success path, and the main-frame-navigated path) — `waitForPostClickReadiness` is now
  a thin wrapper over `waitForAdaptiveSettle`, and the old local `DOM_QUIET_WINDOW_MS`/
  `waitForDomSettle` are gone.
- `src/core/loop.ts`'s low-confidence-retry re-observation wait (§20).
- `src/capture-modules/popupCapture.ts`'s popup-adoption capture window — the previous fixed
  `POPUP_ADOPTION_WINDOW_MS` wait is now that settle's ceiling rather than an unconditional delay, so
  a popup whose analytics activity (which typically fires on load, not near the end of a multi-second
  wait) and DOM both go quiet early no longer holds the run up for the full fixed duration. This
  settle result is not surfaced on `ActionResult` — it describes the adopted popup context's own
  settling, never the tracked page's, and `ActionResult.settleDiagnostic` always describes the
  tracked page.

`task.settling.maxSettleMs` is resolved once per step in `src/core/loop.ts` (`runStep`) and threaded
into every `dispatchAction` call that step makes (the reasoning-selected action, the forced consent
click, and the forced return-hop `go_back`) as `settleCeilingMs`, so one task-level override applies
uniformly regardless of which settle point actually runs for a given step.

### Relationship with existing systems

This is a strict generalisation, not a new decision-making mechanism: no action-selection, safety, or
recovery logic changed. Milestone-anchored recovery, alternative route exploration, and consent
handling are all unaffected — they call the same actions as before, which now simply settle more
adaptively underneath them. `clickSideEffectDetected`/`surfaceChangeDetected` (§19) and
`settleDiagnostic` are deliberately independent: the former are click-outcome classifications, the
latter is purely a timing diagnostic — a click can report `surfaceChangeDetected: true` and a
`settleDiagnostic.reason` of either value, with no correlation implied either way.

### Schema impact

Additive only, `schemaVersion` `"1.17.0"` → `"1.18.0"` (request `schemaVersion` `"1.18.0"` →
`"1.19.0"`, `outputSchemaVersion` `"1.17.0"` → `"1.18.0"`): new `$defs/settleDiagnostic`
(`elapsedMs`, `reason`), referenced by `actionResult.settleDiagnostic` and `stepLog.settleDiagnostic`;
new request-side `settling.maxSettleMs` (optional, 1–10000). No existing field removed, renamed, or
had its meaning changed.

### Known limitations

- The interactive-element-count signal is a coarse proxy (count only) — see Design above; a same-count
  control swap is not itself detected by this probe.
- The one-off preflight/initial-navigation path benefits from the adaptive mechanism itself but not
  from a per-task `maxSettleMs` override (scoping decision, see Design above).
- `MAX_SETTLE_CEILING_MS` (10000ms) is a hard ceiling per individual settle wait, not a run-wide
  budget — a run with many settle points can still accumulate significant total wait time across
  a run; `limits.maxDurationSeconds` remains the run-level backstop for that, unchanged.

## 25. Active surface tracking scaffolding (Phase 3 PR 2)

### Problem

Every piece of per-run recovery/route state in `src/core/state.ts` -- `lastBlockerTargetId`,
`lastBlockerSignature`, `blockerSignatureRepeatCount`, `routeMemory`, and
`lowConfidenceRetriedFingerprints` -- was a single flat field, implicitly scoped to "whatever the
one `Page` this run navigates is doing right now." That was harmless while a run only ever had one
`Page`, but it cannot survive Phase 3's genuine surface adoption (PR 3 onward): once a second
context (a popup, or a same-document drawer/modal treated as its own active surface) can become the
active navigation target, a blocker signature or a tried-route fingerprint recorded while adopting
that surface must never bleed into the tracked page's own state, and vice versa, once control
returns.

### Design

`src/core/state.ts` introduces a small per-surface bucket (`SurfaceState`: the five fields above,
grouped) keyed by surface id in a `Map`, plus a stack (`surfaceStack`, floored at `MAIN_SURFACE_ID`
= `"main"`) recording which surface is currently active. `RunState.activeSurface` is a getter
returning the stack's top; `pushSurface`/`popSurface` enter and leave a surface, and `popSurface`
refuses to remove the last remaining ("main") entry, so a caller that pops without a matching push
simply stays on "main" rather than ever leaving the stack empty.

The five fields that used to be flat `RunState` properties are now getters/setters (for the three
scalar fields) or getters (for the two object-valued ones, `routeMemory`/
`lowConfidenceRetriedFingerprints`, whose own mutating methods -- `.record()`, `.add()`, etc. --
still work exactly as before) that resolve against `currentSurfaceState()`, the bucket for whichever
surface is currently active. Every one of `core/loop.ts`'s many call sites that read or write
`state.lastBlockerTargetId`, `state.routeMemory.recordBranchResult(...)`, and so on needed **no
change at all** -- the refactor is entirely inside `RunState`, invisible to every caller.

As of this PR, nothing anywhere in the engine calls `pushSurface`/`popSurface` yet (that is PR 3's
job), so `activeSurface` is always `"main"` for the whole of every run, `currentSurfaceState()`
always resolves to the same single bucket it always implicitly was, and every existing behaviour is
provably unchanged -- not merely expected to be, since the getters/setters are a pure
indirection layer over what was previously direct field access to the one bucket that now happens to
be named `"main"` instead of being the object itself.

`Observation.activeSurface` (new, `ActiveSurfaceInfo`: `{kind: "main" | "adopted_context" |
"in_document", identity?}`) makes today's implicit "which page is this" explicit on every step.
`core/loop.ts`'s new `withActiveSurface(observation, state)` helper is the single place that
attaches it, called at every `buildObservation()` call site whose result eventually becomes this
step's stored `StepLog.observation` or is passed to the reasoning layer (the top-of-step
observation, and the low-confidence-retry and stale-target-recovery re-observations that get
assigned back into it) -- never at a call site whose result is only used internally (e.g. the
post-consent-click verification observation, or the post-action anchor-building observation), which
never reach the response. `withActiveSurface` derives `kind`/`identity` from `state.activeSurface`
itself, so it too always reports `{kind: "main"}` today.

`safety.allowSurfaceAdoption` (boolean, default `false`), `safety.surfaceAdoptionDomainPolicy`
(enum: `require_allowed_domain` default, `extend_trust_from_landing`), and
`safety.maxAdoptedSurfacesPerRun` (integer, default 5) are added to the request schema now, ahead of
PR 3 actually consuming them, purely so the contract shape and validation are settled before any
behaviour depends on them -- setting `allowSurfaceAdoption: true` today changes nothing, since no
adoption path exists yet.

### Relationship with existing systems

Purely additive scaffolding: no action-selection, safety-enforcement, or recovery logic changed.
Every existing test that never touches a second surface exercises exactly the same single-bucket
code path it always did.

### Testing

`tests/unit/runStateSurfaceScoping.test.ts` (new): `RunState` surface-stack push/pop behaviour, and
per-surface scoping of `lastBlockerTargetId`/`lastBlockerSignature`/`blockerSignatureRepeatCount`/
`routeMemory`/`lowConfidenceRetriedFingerprints` -- a fixture that pushes a second surface, writes
state on it, pops back to "main", and confirms "main"'s own state was never touched and the second
surface's state is preserved (not discarded) if re-entered. `tests/integration/activeSurfaceObservation.test.ts`
(new): a real run confirms every stored `StepLog.observation.activeSurface` is `{kind: "main"}`
end to end, and that the full existing regression suite (which never adopts a surface) is
byte-for-byte unaffected.

### Schema impact

Additive only, `schemaVersion` `"1.18.0"` → `"1.19.0"` (request `schemaVersion` `"1.19.0"` →
`"1.20.0"`, `outputSchemaVersion` `"1.18.0"` → `"1.19.0"`): new `safety.allowSurfaceAdoption`/
`safety.surfaceAdoptionDomainPolicy`/`safety.maxAdoptedSurfacesPerRun` (request), new
`observation.activeSurface` (response, `$defs/observation`). No existing field removed, renamed, or
had its meaning changed.

### Known limitations

- `identity` on a non-`"main"` `ActiveSurfaceInfo` is unpopulated by this PR (nothing produces a
  non-`"main"` surface yet) -- its exact content (a URL? a title? both?) is left to PR 3, which is
  the first PR with a real surface to describe.
- `SurfaceState` buckets are never evicted once created -- for the small, bounded surface counts
  `safety.maxAdoptedSurfacesPerRun` (default 5) will enforce starting in PR 3, this is not a
  practical growth concern, but it is worth noting the map is never pruned even after a surface is
  permanently closed.

## 26. Surface adoption (Phase 3 PR 3)

### Problem

Before this PR, a click that opened a popup/new tab (`target="_blank"`, `window.open()`) was
never anything more than capture-only evidence: `capture-modules/popupCapture.ts`'s
`adoptPopupForCapture` gave it a short, bounded window to attach GA4/dataLayer capture, then
always closed it. The engine's own navigation loop never observed or acted on it. This is
exactly wrong for any journey whose actual next step -- a CTA-selection or a multi-step
configurator continuation -- happens *inside* that new tab (e.g. "View Offer Details" opening a
partner site in a new tab, where the interesting continuation lives).

### Design

The core mechanism is a single new local in `core/loop.ts`'s `runStep`:

```ts
const page = state.activePage ?? params.page;
```

`RunState` (PR 2's surface stack) is extended to optionally carry a live `Page` alongside each
non-`"main"` surface id (`pushSurface(surfaceId, page?)`, `activePage` getter,
`pageBySurfaceId` map -- "main" deliberately has no entry, since its Page is always the one
`runTask`/`runStep` were originally called with). Every one of `runStep`'s ~20 pre-existing
`page`-using call sites (`buildObservation`, `dispatchAction`, `evaluateSuccessCriteria`,
`readElementState`, ...) needed zero further changes: they were already written against one
local `page` binding, so once that binding resolves to the adopted Page, everything downstream
-- ranked interactive elements, the reasoning layer's own context, milestone
satisfaction/`state.satisfiedCriteriaIds`, multi-step action dispatch -- naturally observes/acts
against the adopted surface, from the *next* `runStep` call on (the step that dispatches the
adopting click itself still finishes against the page it started on -- see Acceptance criterion
2 in the PR 3 plan).

The adoption *decision* is pure, dependency-free logic in the new `core/surfaceAdoption.ts`
(`decideSurfaceAdoption`): disabled -> `adoption_disabled`; budget
(`safety.maxAdoptedSurfacesPerRun`, default `DEFAULT_MAX_ADOPTED_SURFACES_PER_RUN` = 5, a
one-way ratchet that counts every surface ever adopted, nested chains included, never
decremented by a surface closing) exhausted -> `budget_exhausted`; otherwise checked against
`safety.surfaceAdoptionDomainPolicy`: `"require_allowed_domain"` (the default) adopts only when
the popup's own landing hostname is already in `allowedDomains`; `"extend_trust_from_landing"`
adopts regardless, naming the popup's own hostname as `extendedAllowedDomain` so the *caller*
(`core/loop.ts`) can record a per-surface domain-trust extension
(`RunState.extendAllowedDomainForCurrentSurface`/`effectiveAllowedDomains`) that applies only to
that one surface's own subsequent navigation, never retroactively and never to any other
surface.

Wiring, end to end:

- `actions/click.ts`'s existing `page.on("popup", ...)` handler now calls
  `capture-modules/popupCapture.ts`'s new `adoptOrCapturePopup` instead of
  `adoptPopupForCapture` directly. When the caller-supplied `SurfaceAdoptionRequest` is
  absent/disabled, this is byte-for-byte the pre-PR-3 capture-only-and-close path (see
  `crossClientAnalyticsCapture.test.ts`'s own unchanged regression coverage). When enabled, the
  popup is given a bounded chance to reach a real document (so its landing hostname can be
  checked), `decideSurfaceAdoption` is consulted, and either kept open (never instrumented with
  the capture-only listeners -- it becomes the engine's own surface instead) or capture-only-
  and-closed exactly as before, tagged with the specific rejection reason.
- The live `Page` itself never travels through the JSON-serializable `ActionResult`/`StepLog` --
  `SurfaceAdoptionRequest` carries a write-only `adopted` slot that `click.ts` fills in the
  instant a popup is actually kept open, and `core/loop.ts` reads immediately after
  `dispatchAction` returns, in the same step. `ActionResult` itself only gains two plain,
  serializable fields: `surfaceAdopted` (boolean) and `adoptionRejectedReason`
  (`"domain_rejected"` | `"budget_exhausted"`).
- `core/loop.ts` builds a fresh `SurfaceAdoptionRequest` for every `click` dispatch (the only
  action type a `"popup"` event can ever originate from), from the run's own *live*
  `RunState.adoptedSurfaceCount` -- so a nested popup-from-popup's own budget check sees any
  earlier adoption this same run already made. On `actionResult.surfaceAdopted`, it calls
  `state.nextAdoptedSurfaceId()` (`"adopted-1"`, `"adopted-2"`, ...) and `state.pushSurface(id,
  adoptedPage)`; `withActiveSurface` (PR 2) already maps any non-`"main"` surface id to
  `{kind: "adopted_context", identity: surfaceId}`, so `Observation.activeSurface` needed no
  further change either.
- Nested popup-from-popup falls out of the same mechanism for free: `actions/click.ts`'s
  `page.on("popup", ...)` listener is attached to whichever `Page` it was actually called
  against -- which, for a click dispatched while an adopted surface is active, *is* that
  adopted Page (via the `const page = state.activePage ?? params.page` local above) -- so a
  `window.open()` from inside an already-adopted popup fires "popup" on that popup's own Page,
  runs through `decideSurfaceAdoption`/`adoptOrCapturePopup` exactly the same way, and (within
  budget) becomes `"adopted-2"` on top of `"adopted-1"` on the same stack.
- Nested/repeated-control disambiguation: `observation/observationBuilder.ts`'s
  `nearestHeadingText` (added for route-memory candidate identity before this PR) is now also
  forwarded into `reasoning/promptBuilder.ts`'s `interactiveElements` payload. Before this PR it
  disambiguated candidate *identity* (`core/routeMemory.ts`'s `buildClickIdentityKey`) without
  ever being shown to the reasoning layer itself -- two visually identical "Select" buttons
  under different offer cards looked completely indistinguishable in the very payload the model
  chooses from. No new scan, no new field: purely surfacing data already captured.

### Relationship with existing systems

- Success-criteria evaluation (`core/successEvaluator.ts`) reads `page.url()`/the page's own DOM
  directly -- it already runs against whichever `page` `core/loop.ts`'s `runStep` passes it, so
  a milestone satisfied on an adopted surface updates `state.satisfiedCriteriaIds` through the
  exact same path a milestone satisfied on `"main"` does. No adoption-specific code exists in
  `successEvaluator.ts` at all.
- `RunState`'s per-surface state buckets (PR 2: `lastBlockerTargetId`/`routeMemory`/
  `lowConfidenceRetriedFingerprints`) already isolate an adopted surface's own recovery state
  from `"main"`'s -- this PR is the first to actually populate a non-`"main"` bucket via real
  use.
- `go_back` while `activeSurface !== "main"` was deliberately unenforced by this PR: it dispatched
  against the adopted Page's own browser history exactly like an ordinary `go_back` on `"main"`
  would, with no verified return-to-parent semantics. PR 4 ("Return-to-parent recovery", §27
  below) is what gives `go_back` off `"main"` its own verified meaning.

### Schema impact

`schemaVersion` (response) bumped `"1.19.0"` -> `"1.20.0"`; `outputSchemaVersion` (request)
bumped to match. New: `actionResult.surfaceAdopted` (boolean), `actionResult.adoptionRejectedReason`
(`"domain_rejected"` | `"budget_exhausted"`). No existing field removed, renamed, or had its
meaning changed. `Observation.activeSurface`'s `identity` is populated for the first time by
this PR (`"adopted-1"`, `"adopted-2"`, ...) -- the schema shape itself is unchanged from PR 2.

### Known limitations

- No verified return-to-parent, and no handling of an adopted surface closing unexpectedly
  (site-initiated, or after a form post) -- both addressed by PR 4 ("Return-to-parent recovery",
  §27 below).
- GA4/dataLayer real-time capture (`captureModules`) is not re-attached to an adopted surface --
  it continues to work exactly as before for `"main"`, but an adopted surface's own analytics
  activity is not captured while it is active. Milestone/objective evaluation is entirely
  unaffected (it reads the page directly, not `captures`); this is a capture-completeness gap
  only, not tracked for a specific future PR since Phase 3's own scope is navigation, not
  capture-module completeness.

## 27. Return-to-parent recovery (Phase 3 PR 4)

### Problem

PR 3 made adopting a popup/new-tab as the active surface possible, but left two gaps it
explicitly deferred to this PR (see PR 3's own "Known limitations" above): (1) `go_back` while
`activeSurface !== "main"` dispatched against the adopted Page's own browser history with no
verified return-to-parent semantics -- there was no notion of "leave this surface and resume on
its parent" at all, so a journey that hit a dead end inside an adopted tab, or simply finished
what it needed there, had no way back; (2) a site that closes its own adopted popup (e.g. a
"Continue in original tab" pattern, or a completed-flow `window.close()`) would leave the next
`buildObservation`/`dispatchAction` call operating against an already-closed Page, throwing and
propagating as an ordinary run failure instead of a diagnosed, recovered return to the parent.

### Design

- `core/surfaceReturn.ts` (new) exports `returnToParentSurface({state, mainPage})`: closes the
  current (non-`"main"`) surface's own Page if still open (a deliberate go_back-triggered return
  undoes the adoption, exactly as an ordinary go_back undoes a navigation -- never left dangling
  in the background), pops it off `RunState`'s surface stack, and verifies the parent surface's
  own Page is still usable (`isClosed()`, then `url()`). Returns `{restored, poppedSurfaceId,
  parentSurfaceId, parentUrl?, reason?}`; `reason` is `"parent_closed"` or
  `"parent_navigation_unverified"` when `restored` is false.
  - Deliberately **not** fingerprint-based, unlike milestone-anchored recovery's own go_back
    handling elsewhere in `core/`: popping the surface stack always deterministically returns to
    the same live parent `Page` object `RunState` already holds a reference to (or the run's own
    original tracked page, for a surface adopted directly under `"main"`) -- there is no
    browser-history ambiguity here to resolve by re-observing and matching a fingerprint the way
    an ordinary `go_back` on `"main"` can have. Verification is therefore just "is the parent Page
    still open and readable", not "does it look like the page we expect".
  - Because a single call always resolves in exactly one pop, there is no separate "return hop
    budget" to bound (unlike milestone-anchored recovery's per-anchor hop ceiling, which exists
    because repeated blind `go_back` calls on `"main"` can legitimately need several hops and have
    no other natural stopping point). A return either verifies immediately or it doesn't.
  - `core/surfaceReturn.ts` also exports `detectClosedAdoptedSurfaces(state)`: called once at the
    very top of every `runStep`, before `page` is resolved for the step, so the rest of the step
    never observes/dispatches against an already-closed Page. Pops every closed surface in turn
    (handling a closed surface sitting beneath another closed one) until it finds one still open,
    or returns to `"main"`. Never closes anything itself -- the surface is already closed by the
    time this runs; it only updates `RunState`'s own bookkeeping to match reality.
- `core/loop.ts` substitutes `returnToParentSurface` for the ordinary `dispatchAction` at every
  point a `go_back` can be dispatched while `state.activeSurface !== MAIN_SURFACE_ID`: the shared
  main dispatch site (covering an ordinary reasoning-selected `go_back`, an anchor-hop restore,
  journey replanning, and a zero-hop branch-closure retry -- every one of those callers just sets
  `effectiveAction = {type: "go_back"}` and falls through to this one site), and the earlier,
  separate branch-return dispatch used while a bounded branch is actively closing unproductively.
  Both sites increment `state.surfaceReturnAttempts` and push a `"returned"`/`"return_failed"`
  `SurfaceAdoptionAttemptDiagnostic`. On `"main"`, nothing about either site changes -- confirmed
  by the full pre-existing regression suite passing unchanged, including
  `milestoneAnchoredRecovery.test.ts` and `branchExploration.test.ts` specifically.
- `RunState` gained `surfaceAdoptionDiagnostics: SurfaceAdoptionAttemptDiagnostic[]` and
  `surfaceReturnAttempts: number` (`src/core/state.ts`). PR 3's own adoption/rejection handling in
  `core/loop.ts` now also pushes into this same array (`"adopted"`/`"rejected"` events), so the
  full adopt/return lifecycle is visible from one diagnostic channel instead of only from
  `captures.errors`' free-text entries.
- `TaskResponse.diagnostics.surfaceAdoption` (new, `src/types/recovery.ts`,
  `src/types/task-response.ts`): `{version, attempts: SurfaceAdoptionAttemptDiagnostic[],
  returnAttempts}`, wired into `core/engine.ts`'s `buildTerminalResponse` exactly like
  `recovery`/`alternativeExploration`/`consent` already are -- present only when at least one
  adopted-surface lifecycle event occurred this run.

### Relationship with existing systems

- Milestone-anchored recovery's own `go_back` hop budget (`MAX_ANCHOR_RESTORE_HOPS_TOTAL`,
  per-anchor `PER_ANCHOR_HOP_LIMIT`) and bounded branch exploration's `returnHopsBudget` are
  entirely unaffected: they still govern how many `go_back` hops a run may spend restoring toward
  a fingerprint-matched decision point on `"main"`. This PR only changes what a `go_back`
  dispatched while off `"main"` *means* (leave the adopted surface, verified) -- it never changes
  when the surrounding recovery/branch logic decides to dispatch one in the first place.
- Every one of those pre-existing callers (anchor-hop restore, journey replanning, bounded
  branch-closure return) is therefore return-to-parent-aware for free: none of them had to be
  taught anything about surfaces, since they all already funnel through the same two dispatch
  sites this PR intercepts.

### Testing

- `tests/unit/surfaceReturn.test.ts`: pure-logic coverage of `returnToParentSurface` (verified
  restore to main, verified restore to a nested parent surface, an already-closed child page
  never re-closed, a closed parent reported as `parent_closed`, a parent whose `url()` throws
  reported as `parent_navigation_unverified`) and `detectClosedAdoptedSurfaces` (no-op on main
  and on a still-open surface, a single closed surface popped and reported, a chain of nested
  closed surfaces unwound down to the first still-open/main surface), using fake Page objects.
- `tests/integration/surfaceReturn.test.ts`: genuine multi-window Playwright coverage --
  an explicitly reasoning-selected `go_back` off a freshly adopted surface, returning to the
  parent tab and continuing on it to the milestone; a genuine dead end inside the adopted
  surface, where the engine's own journey-replanning fallback (not an explicitly scripted
  `go_back`) substitutes the return; and a site that closes its own adopted tab
  (`window.close()`, deferred slightly so adoption still observes it first) before any `go_back`
  was ever dispatched, recovered via `detectClosedAdoptedSurfaces` rather than
  `returnToParentSurface`. `tests/helpers/scriptedReasoningProvider.ts` gained a literal
  `"go_back"` queue-step option for the first of these.

### Schema impact

`schemaVersion` (response) bumped `"1.20.0"` -> `"1.21.0"`; `outputSchemaVersion` (request)
bumped to match; request `schemaVersion` itself unchanged (no request-contract field changed).
New: `diagnostics.surfaceAdoption` (`{version, attempts: SurfaceAdoptionAttemptDiagnostic[],
returnAttempts}`), where each attempt is `{stepIndex, surfaceId, event: "adopted" | "rejected" |
"returned" | "return_failed" | "closed_unexpectedly", pageUrl?, reason?}`. No existing field
removed, renamed, or had its meaning changed.

### Known limitations

- GA4/dataLayer real-time capture is still not re-attached to an adopted surface (unchanged from
  PR 3) -- returning to the parent doesn't newly expose or hide anything here, since that capture
  gap was already scoped to "while an adopted surface is active", not to how it's left.
- A return verifies only that the parent Page is open and readable, never that it still shows the
  page a caller might expect (e.g. the parent could itself have navigated away while the adopted
  surface was active, for a site that drives both tabs from a shared session). Milestone/success-
  criteria evaluation on the parent after a return is exactly as tolerant (or not) of that as it
  already is anywhere else in the engine -- no special-casing was added or is needed.

## 28. Drawer/modal formalization (Phase 3 PR 5)

### Problem

PR 2's `activeSurface` scaffolding always reported `{kind: "main"}` for anything happening in the
main document, even while a drawer/modal/side panel (`Observation.activeDialog`, or the broader
`ActionResult.surfaceChangeType` heuristic) was clearly the actual focus of the page -- the
`"in_document"` enum value existed in both schemas since PR 2 but nothing ever produced it. The
reasoning prompt's own prioritization of a dialog's controls over background chrome
(`selectPromptInteractiveElements`'s covered-element exclusion) was also gated on
`Observation.activeDialog` alone, so a non-aria drawer/side panel -- the broader
`surfaceChangeType` heuristic exists precisely because many real drawers are not marked up as a
standards-based dialog at all -- never got that same structural protection, only the model-facing
text instruction (which already covered it).

### Design

- `core/inDocumentSurface.ts` (new): `shouldEnterInDocumentSurface`/`shouldLeaveInDocumentSurface`,
  pure decision logic mirroring `surfaceAdoption.ts`'s own style.
  - **Enter**: while on `"main"` OR on an already-adopted `"adopted_context"` surface (adopted-
    context panel-evidence fix, addendum below) -- never while already on an in_document surface
    (a drawer opening from within an already-tracked in_document surface is out of scope -- no
    two-levels-deep nested-drawer support) -- and only when this step's fresh observation shows a
    genuine `activeDialog`, or the immediately preceding action carried a `surfaceChangeType` --
    the same two signals the prompt already reasoned about, now also driving `RunState`'s own
    surface stack.
  - **Leave**: only for a surface that was entered via a genuine `activeDialog` signal, once that
    signal disappears on a later observation -- a surface entered only via the one-shot
    `surfaceChangeType` heuristic has no equivalent persistent "is it still there" signal, so it
    is left active until an explicit return (see "Known limitations" below) rather than guessed at.
- `RunState` (`core/state.ts`) reuses its existing Page-less `pushSurface`/`popSurface` (already
  exercised by PR 2's own pre-adoption stack-mechanics tests) for an in_document surface --
  `nextInDocumentSurfaceId()` (`"in_document-1"`, ...), its own counter independent of
  `adoptedSurfaceCounter` (an in_document surface never draws from
  `safety.maxAdoptedSurfacesPerRun`'s budget, and is never Page-backed). `withActiveSurface`
  (`core/loop.ts`) tells `"in_document"` apart from `"adopted_context"` purely by the surface id's
  own prefix, never by re-deriving it from the observation.
- **Return-to-parent reuse**: `core/surfaceReturn.ts`'s `returnToParentSurface` already worked
  for a Page-less surface unchanged (its `childPage && ...` close-check is simply skipped) -- the
  one real gap this PR closed is that popping a Page-less surface never itself changes the real
  page's DOM, so the very next observation would still show the same `activeDialog`/
  `surfaceChangeType` evidence and `shouldEnterInDocumentSurface` would immediately re-enter it,
  defeating the return before whoever asked for it (an explicit `go_back`, or the journey-
  replanning fallback) ever got a real step on `"main"` instead. Fixed with a one-shot suppression
  (`RunState.suppressNextInDocumentEntry`/`consumeSuppressInDocumentEntry`): set whenever
  `returnToParentSurface` pops a Page-less surface, consumed (read-and-cleared) exactly once at
  the top of the very next `runStep`, immediately before the entry check runs.
- **Prompt prioritization** (`reasoning/promptBuilder.ts`): `selectPromptInteractiveElements`'s
  boolean parameter (renamed `hasActiveOverlay`) now also fires for `observation.activeSurface?.
  kind === "in_document"`, not only a genuine `activeDialog` -- tied to the same `activeSurface`
  field PR 2/3/4 introduced rather than to markup alone. The model-facing prompt *text* needed no
  change: it already told the model to prioritize a newly-introduced surface's controls "even
  when currentPage has no activeDialog value (many drawers/side panels are not marked up as a
  standards-based dialog at all)" -- what changed is that the underlying element-selection code
  now actually enforces what that text already promised, for the non-aria case too.
- **Nested-control disambiguation inside a drawer/modal** needed no new code at all: it is the
  same generic, surface-agnostic mechanism PR 3 already proved for an adopted popup
  (`nearestHeadingText`, forwarded into the prompt payload) -- `core/inDocumentSurface.ts` only
  decides *when* the engine is inside a drawer, never how its controls are told apart once there.
- **Lifecycle diagnostics**: entering and leaving an in_document surface pushes the same
  `SurfaceAdoptionAttemptDiagnostic` events (`"adopted"`/`"closed_unexpectedly"`) PR 3/4 already
  use for adopted tabs, onto the same `state.surfaceAdoptionDiagnostics` array -- `surfaceId`
  simply carries an `"in_document-N"` id instead of an `"adopted-N"` one, so a caller reading
  `diagnostics.surfaceAdoption` sees one unified lifecycle regardless of surface kind.

### Relationship with existing systems

- `go_back` substitution at both existing dispatch sites (PR 4) needed zero changes: it was
  already gated on `state.activeSurface !== "main"`, which is equally true for an in_document
  surface. `returnToParentSurface` was already Page-optional. The only new code this PR added to
  that path is the one-shot re-entry suppression described above.
- Route memory / branch exploration / milestone-anchored recovery are all keyed by decision-point
  fingerprint and per-surface state buckets (PR 2) that already isolate an in_document surface's
  own recovery state from `"main"`'s, exactly like an adopted `Page` does -- no changes needed.

### Testing

- `tests/unit/inDocumentSurface.test.ts`: pure-logic coverage of both decision functions (enter on
  `activeDialog`, enter on `surfaceChangeType` alone, never enters while already off `"main"`,
  leaves once a dialog-entered surface's signal disappears, never auto-leaves a
  `surfaceChangeType`-only entry, no-op cases).
- `tests/unit/surfaceReturn.test.ts` gained two cases: a Page-less return sets the one-shot
  suppression exactly once; a Page-backed return never sets it.
- `tests/integration/e2eAcceptance.test.ts`: the two required end-to-end acceptance journeys --
  (1) new tab with three repeated-label CTA cards, the correct one selected, multi-step, milestone;
  (2) a same-document drawer with the same repeated-label-card shape, `activeSurface.kind ===
  "in_document"` asserted directly on the step the drawer opens, correct nested CTA selected,
  multi-step, milestone; plus (3) a variant proving an explicit `go_back` off a drawer returns to
  `"main"` and the run continues to the milestone, with `diagnostics.surfaceAdoption` showing both
  the `"adopted"` and `"returned"` in_document lifecycle events.
- Regression: full existing suite, including `overlayClickDetection.test.ts`,
  `coveredControlPreference.test.ts`, and `tests/unit/promptBuilder.test.ts` explicitly (the three
  most directly exercising `selectPromptInteractiveElements`/`activeDialog` behaviour this PR
  touched) -- all pass unchanged.

### Schema impact

None. `"in_document"` has been a valid `Observation.activeSurface.kind` enum value since PR 2;
this PR is the first to actually produce it, which is a behavioural change, not a schema-shape
one. `diagnostics.surfaceAdoption.attempts[].surfaceId` is already an unconstrained string (PR 4)
-- an `"in_document-N"` id needs no schema change to be valid there. `RunState.
suppressNextInDocumentEntry`/`consumeSuppressInDocumentEntry` and `core/inDocumentSurface.ts`'s
two decision functions are internal boundary logic, never part of either wire schema (matching
Route Memory's own §16 precedent).

### Known limitations

- Only one level of in_document nesting is supported: a drawer opening a second drawer from
  within itself is not tracked as a distinct nested surface (unlike a genuinely nested popup-from-
  popup, which PR 3 does support, since that case has real, separate Page objects to key off).
  `shouldEnterInDocumentSurface` simply leaves the existing in_document surface active in that
  case, rather than incorrectly nesting or replacing it.
- A surface entered only via the one-shot `surfaceChangeType` heuristic (a non-aria drawer/panel)
  is never auto-left on its own -- there is no symmetric, generic "is it still there" signal for
  that case the way `activeDialog`'s own presence/absence gives one. It is only left via an
  explicit return (a dispatched `go_back`, or the journey-replanning/branch-return fallback).
- Returning from a Page-less in_document surface is bookkeeping-only: it never itself dismisses
  the drawer/modal's own DOM (there is no single, generically-correct DOM action for that across
  every real implementation -- pure CSS/JS toggle, `history.pushState`, or a dedicated close
  button all exist in the wild, and the engine's fixed action vocabulary has no "close this
  overlay" action to add per CLAUDE.md's own non-negotiable rule against ad hoc actions). A run
  recovers because the reasoning layer gets a genuine further step against the rest of the page
  once `activeSurface` correctly reports `"main"` again -- not because the drawer visually
  disappeared. `tests/integration/e2eAcceptance.test.ts`'s dead-end variant tests exactly this
  claim, not a stronger one.

### Addendum: adopted-context panel-evidence fix

`shouldEnterInDocumentSurface` originally hard-required `onMain`, so a drawer/panel opened
*inside* an already-adopted browsing context (e.g. a configurator opened as its own tab via §27
surface adoption) could never be formalised as an in_document surface -- it stayed
`"adopted_context"` forever, so `core/panelEvidence.ts`'s causal-linkage/scoped-evidence subsystem
(this section's own panel-attribution corrective pass, §13 of the BMW investigation referenced in
CLAUDE.md) was only ever available for the one step of the causing click itself
(`buildPanelMatchContext`'s `justOpenedThisStep` branch, ungated on surface kind), then
permanently lost on every later step. Fixed generically (no brand-specific logic): entry is now
considered from either `"main"` or `"adopted_context"`, still never from `"in_document"` itself
(the same one-level-nesting limit above, just no longer anchored to `"main"` specifically).
`RunState.activePage` stayed a direct, un-walked lookup (several callers, e.g.
`core/loop.ts`'s `onAdoptedSurfaceWithAnchor` and `core/surfaceReturn.ts`'s own close-decision,
rely on it meaning "the current top surface itself owns a separate Page"); a new
`RunState.effectivePage` getter walks down the surface stack instead, for every caller that needs
the real live Page to read/act against (per-step page resolution, `detectClosedAdoptedSurfaces`,
diagnostics). Separately, `src/reasoning/semanticCriterionVerifier.ts`'s prompt no longer
instructs a hard veto on a panel's own `relevanceTier` being `"reject"`/`"ambiguous"` for a
resulting-surface milestone -- that tier is only a same-language lexical-overlap score and is not
reliable evidence when the panel's content is in a different language than the criterion (the
exact Peugeot "Résumé panel" case this fix was written for); causal linkage, `documentUsable`, and
genuine meaning-based correspondence are still required to fail closed. `observation/
observationBuilder.ts`'s `classifyObservedSurfaceChange` also now recognises a newly-appeared
panel-shaped container with as few as one new interactive control (not two) as `layer_panel_appeared`,
so a sparse panel (e.g. a summary/price panel with just a close control) is not missed purely for
having little interactive content -- a panel with zero new controls (a pure backdrop/loading
overlay) is still never treated as a new surface. See `tests/integration/
adoptedContextPanelEvidence.test.ts` for end-to-end coverage (panel evidence persisting past the
opening step, and a false-positive-protection case).

## 29. Persistent Cross-Run Journey Memory

A separate, complementary layer to §16's Route Memory and Goal-Directed Bounded Branch
Exploration (§17): those are strictly single-run, in-process (`RunState.routeMemory` /
`branchHistory`), discarded the moment a run ends. Journey Memory instead persists sanitized,
fine-grained evidence to Redis (`nav-engine:journey-memory:*`, a separate keyspace from
`nav-engine:run:*`, §13) so a later, unrelated run can benefit from an earlier run's verified
route segments and recovery outcomes. Full design, env flags, deployment/rollback steps, and
measured overhead numbers live in `docs/journey-memory.md`; this section only places the
feature in the engine's own architecture.

Entirely opt-in and inert by default (`JOURNEY_MEMORY_ENABLED` unset): every existing run is
byte-for-byte unaffected. When enabled, `src/core/engine.ts#runTask` performs one deterministic,
zero-Claude-call lookup (`src/core/journeyMemory/service.ts#retrieveJourneyMemoryContext`)
before the run's first navigation decision, storing the result on `RunState.journeyMemory` (a
field distinct from `RouteMemory`, never nested inside `SurfaceState`, since it is a cross-run,
not per-surface, concept). `src/core/loop.ts#obtainDecision` injects a compact, bounded summary
(`src/core/journeyMemory/promptSummary.ts`) into the *next* `buildReasoningPrompt` call only
when an existing detection signal already computed there fires (a historically-known-bad branch
about to be retried, recovery beginning, a decision-point restoration, or no milestone progress
after a bounded number of actions) -- never on every step. If that augmented call still cannot
resolve recovery, exactly one further bounded "recovery-focused" reasoning call may fire, capped
per run by `JOURNEY_MEMORY_MAX_RECOVERY_CALLS`; it uses the identical `reasoning.decide()` call
shape as every other decision, so it can never bypass the fixed action vocabulary or see raw page
HTML. At run end, `src/core/journeyMemory/segmentBuilder.ts` builds sanitized forward/recovery
segments from the run's own `steps[]`/`RunState.recoveryAttemptDiagnostics` (never a whole-run
summary), and `recordJourneySegments` writes them, applying dedup/outcome-precedence/confidence-
decay (`retention.ts`) and the per-domain retention cap.

`schemas/task-response.schema.json`'s additive `diagnostics.journeyMemory` block
(`$defs/journeyMemoryDiagnostics`) reports the lookup's durations, candidates considered/
accepted/rejected, which record influenced which decision, whether the extra reasoning call
fired and its token/latency numbers, and the confidence-change audit trail -- present only when
the feature was enabled for that run.

### Schema impact

Additive only. `schemaVersion`/`outputSchemaVersion` moved `1.26.0` -> `1.27.0`
(`task-response.schema.json`/`task-request.schema.json`). No existing field removed, renamed, or
had its meaning changed; no new task-request field at all (the feature is entirely env-flag-
gated, never a task JSON field).

## 30. goBack timeout/classification fix, readiness reuse, decision-point checkpoint, and recovery-segment-source widening (2026-09-28)

Production incident `run_b3743f06-1667-443e-b9fa-e804aa5caecf` (`decision_point_restore_failed`)
traced to `src/actions/goBack.ts`'s own hardcoded 5000ms timeout/`waitUntil: "load"` wait,
compounded by `src/core/journeyMemory/segmentBuilder.ts#buildRecoverySegments` only reading one
of the three diagnostic sources a branch-return-hop restoration can actually write to. Full
root-cause detail lives in `docs/journey-memory.md`'s "Journey Memory remediation pass" section;
this entry only places the fix in the engine's own architecture, alongside §17/§20/§22/§27.

- **`src/actions/goBack.ts`** now takes the same configurable `actionNavigationTimeoutMs` every
  other action uses (wired through `src/actions/index.ts`'s `case "go_back"`, exactly like
  click/navigate), and uses `page.goBack({ waitUntil: "commit" })` instead of the previous
  default (`"load"`). It reports one of five explicit outcome states (`GoBackOutcome`:
  `no_navigation`, `navigation_committed_restoration_unverified`, `restoration_verified`,
  `blank_or_unusable_page`, `restoration_failed`) plus sanitized diagnostics (URL before/after,
  whether the URL/document changed, whether navigation committed, the timeout used, whether
  Playwright threw, and its error category). `restoration_verified` is never assigned by this
  executor itself -- a changed URL alone is never sufficient; only `src/core/loop.ts`'s own
  live-evidence re-observation (below) can confirm it.
- **Readiness reuse (`src/core/loop.ts`)**: the branch-return-hop restoration path (the one that
  actually throws `decision_point_restore_failed`, distinct from §22's anchor-hop path) no
  longer treats `navigation_committed_restoration_unverified` as a hard failure. It falls
  through to an existing, unchanged mechanism -- `waitForAdaptiveSettle`
  (`src/core/robustNavigation.ts`, the same bounded DOM-mutation/interactive-element-count
  settle probe every click/navigate settle point already shares) followed by the same
  fingerprint check (`currentFingerprint === branch.decisionPointId`) the engine's own per-step
  re-observation already performs on the *next* `runStep` call. No second, parallel readiness
  framework was introduced.
- **Decision-point checkpoint (`src/core/decisionPointCheckpoint.ts`)**: a small, bounded,
  in-process-RAM-only object captured once, right before a bounded branch is entered
  (`RunState.captureCheckpoint`, alongside `RouteMemory`/`branchHistory` inside the same
  single-run `RunState` -- never a second memory system). It reuses
  `computeDecisionPointFingerprint` (`src/core/routeMemory.ts`) and
  `sanitizePageIdentity`/`buildSemanticSignature` (`src/core/journeyMemory/sanitizer.ts`)
  rather than inventing new sanitization. Guidance/recognition only -- it never independently
  verifies a milestone or forces an action -- and is discarded the moment its branch completes
  (`RunState.archiveActiveBranch`) or at run end; never persisted, never surfaced on the
  task-response wire schema.
- **Recovery-segment-source widening (`buildRecoverySegments`)**: now normalizes and consumes
  all three diagnostic sources a restoration can actually write to --
  `RunState.recoveryAttemptDiagnostics` (unchanged, the anchor-hop path), and, newly,
  `RunState.routeAttemptDiagnostics`/`alternativeCandidateDiagnostics` (the branch-return-hop
  path). Each normalized segment is tagged `segmentSource` and deduped across sources; a
  failed/unverified restoration is never reported with success-shaped confidence and never
  overwrites a verified success. Still passes through the unchanged Tier1-4 abstraction
  (`abstraction.ts`) and retention/precedence (`retention.ts`) pipeline before being written.
- **Diagnostics**: `diagnostics.journeyMemory` was re-verified end to end and confirmed already
  correctly attached whenever the feature is enabled; new, additive observability fields were
  added regardless (`lookupAttempted`, `forwardSegmentsBuilt`, `recoverySegmentsBuilt`,
  `segmentsWriteAttempted`, `writeFailureReason`, `diagnosticsAttached`,
  `persistenceConfirmed`), plus a safe startup log and a safe run-completion log
  (`src/core/journeyMemory/observability.ts`) independent of the HTTP response.

### Schema impact

Additive only. `actionResult` gains optional `goBackOutcome`/`goBackDiagnostics`.
`$defs/journeyMemoryDiagnostics.version` moved `1.0.0` -> `1.1.0` for the new optional fields
above plus required `diagnosticsAttached`. `schemaVersion`/`outputSchemaVersion` moved
`1.27.0` -> `1.28.0`. No existing field removed, renamed, or had its unconditional meaning
changed.

## 31. Branch-return bounded re-observation, checkpoint reconstruction, and recovery-segment eligibility (2026-09-28, 2nd occurrence)

A third production run (`run_fae0519a-ef71-46b9-a053-4ca82bb30000`) reached §30's own
`navigation_committed_restoration_unverified` outcome (working as designed) but still ended in
`decision_point_restore_failed`, with `reObservationAttempted: false`,
`fallbackNavigationAttempted: false`, and `recoverySegmentsBuilt: 0` despite 4 forward
segments being written that same run. Full root-cause detail lives in
`docs/journey-memory.md`'s "Branch-return re-observation and checkpoint reconstruction"
section; this entry only places the fix in the engine's own architecture, alongside §17/§20/
§22/§27/§30.

- **`src/core/branchReturnRecovery.ts` (new)**: `matchesDecisionPoint` (synchronous, against a
  step's own already-built `Observation` -- never a second DOM read that could bypass or
  reorder `loop.ts`'s own per-step preamble) and `reobserveForBranchReturn` (a fresh,
  bounded live re-observation: `buildObservation`, then up to
  `MAX_BOUNDED_SCROLL_DISCOVERY_ATTEMPTS` rounds of `executeScroll` +
  `waitForAdaptiveSettle` + re-check). Both try the branch's own exact
  `decisionPointId` fingerprint first, then fall back to a semantic-vocabulary match
  (`scoreSemanticPageMatch`, `title`/`headings` signals only -- see below) against the
  branch's `DecisionPointCheckpoint`. `loop.ts`'s branch-return-hop path -- both its
  hop-budget-exhausted branch and its failed-go_back-dispatch branch -- now runs this bounded
  re-observation before `decision_point_restore_failed` can fire.
- **Checkpoint reconstruction wired in (§30's own explicitly-deferred piece)**:
  `attemptCheckpointReconstruction` (same file) is the last-resort fallback, run only once the
  above re-observation still cannot verify restoration. It navigates via the ordinary
  `navigate` action's own `executeNavigate` mechanics to the checkpoint's already-sanitized URL
  only, restores at most a bounded scroll position, then re-verifies through
  `reobserveForBranchReturn`. `RunState.reconstructionAttemptedFingerprints` guards against
  reconstructing to the same checkpoint fingerprint twice in one run. The checkpoint itself
  never verifies anything -- only the live re-observation that follows it does.
- **Semantic-match false-positive fix**: comparing a checkpoint's full `candidateMeanings`
  (every interactive element visible at branch entry, including persistent/background/filler
  controls) against a live page's own interactive-element signal let two genuinely different
  pages sharing the same background chrome score a near-perfect match. Restoration
  verification now scores only `title`/`headings` (never `interactiveElements`), drops
  `candidateMeanings` from the checkpoint's own anchor text, and skips semantic matching
  entirely when the anchor text tokenizes to fewer than 4 distinct words (a checkpoint with no
  semantic milestones otherwise collapses to just the origin page's own short title, trivially
  a substring of an unrelated page's longer one).
- **`recoverySegmentsBuilt: 0` fix**: `pushRouteAttemptDiagnostic`/
  `pushAlternativeCandidateDiagnostic` (`loop.ts`) previously no-op'd for any branch whose
  `entryReason` was `"ambiguity"` -- but the branch-return-hop path that throws
  `decision_point_restore_failed` runs for every closed branch regardless of entry reason, so
  an ordinary ambiguity-entered branch's restore-failure was silently never recorded, and
  `buildRecoverySegments` had nothing to build from. The guard is now `if (!branch.result)
  return;`, with `anchorCriterionId` falling back to `branch.decisionPointId` when
  `recoveryAnchorCriterionId` is absent. New `computeRecoveryEligibilityDiagnostics`
  (`segmentBuilder.ts`) exposes the full accounting (`recoveryCandidatesBuilt`,
  `recoveryCandidatesRejected`, `recoveryRejectionReasons`) rather than a silent zero, using
  the same eligibility rules `buildRecoverySegments` itself applies. A failed/unverified
  restoration still never overwrites or outranks a verified success.

### Schema impact

Additive only. `$defs/routeAttemptDiagnostic` gains optional `reObservationAttempted`,
`reObservationOutcome`, `fallbackNavigationAttempted`, `fallbackNavigationUsed`,
`checkpointMatched`, `reconstructionOutcome`, `finalLiveVerificationOutcome` (version `1.1.0`
-> `1.2.0`). `$defs/journeyMemoryDiagnostics` gains optional `recoveryCandidatesBuilt`,
`recoveryCandidatesRejected`, `recoveryRejectionReasons` (version `1.1.0` -> `1.2.0`).
`schemaVersion`/`outputSchemaVersion` moved `1.28.0` -> `1.29.0`. No existing field removed,
renamed, or had its unconditional meaning changed. No new action type, no new
waiting/readiness framework, no second memory system, zero extra Claude calls on a normal run,
`JOURNEY_MEMORY_*` flags unchanged (still default off).

### Surface-adoption three-tier corrective work (schemaVersion 1.29.0 -> 1.30.0)

Additive only, wiring the Tier-3 Claude ambiguity resolver (reasoning/
claudeSurfaceRelevanceAmbiguityResolver.ts) and popup fingerprinting/retry protection (core/
surfaceFingerprint.ts) onto the wire. `ActionResult` and `$defs/surfaceAdoptionAttemptDiagnostic`
each gain optional `candidateSurfaceFingerprint`, `fingerprintPreviouslySeen`,
`popupReconsiderationReason`. No existing field removed, renamed, or had its unconditional
meaning changed; `relevanceScore`/`relevanceTier`/`consentActionTaken`/`extendedAllowedDomain`
are reused as-is rather than duplicated under new names. `relevanceAmbiguityResolver` is now
wired to a real, Claude-backed implementation in `src/api/runner.ts` (previously always
undefined in production, so the ambiguous relevance band always failed closed) -- no schema
change, since the resolver itself was already part of the internal (non-wire) surface.

### Low-memory resource routing extended to the full popup/new-tab chain (schemaVersion 1.30.0 -> 1.31.0)

Low-memory browser mode's resource routing (`src/api/browserResourceRouting.ts`) previously
attached only to the run's originally-tracked page (`page.route(...)`), so an adopted popup or
new tab -- which can load another full website, images, fonts and all -- was never protected,
risking the same container-memory pressure the mode exists to prevent. `attachLowMemoryResourceRouting`
now registers on the page's whole `BrowserContext` (`context.route(...)`), which Playwright
applies to every page already in that context and every page created in it afterwards --
a popup, a new tab, a popup opened from that popup, recursively -- from the instant each Page
is created, before its own destination document requests a single resource. No per-popup
attach call was added anywhere in `capture-modules/popupCapture.ts` or `core/loop.ts` for the
blocking itself; `core/loop.ts`'s surface-adoption handling only calls the new `describePage`
to label an already-protected Page's role (`adopted_popup`/`nested_popup`) for diagnostics.

`$defs/resourceRoutingDiagnostics` gains a new required `byPage` array (`$defs/resourceRoutingPageDiagnostics`,
new): per-page role, contextId/surfaceId once adopted, registration/navigation/closure
diagnostics, and its own `byResourceType` breakdown -- alongside the existing `byResourceType`,
now a true run-level total across every page. `schemaVersion`/`outputSchemaVersion` moved
`1.30.0` -> `1.31.0`. No existing field removed, renamed, or had its meaning changed; no second
routing framework, no brand/site-specific logic, and blocking behaviour itself is unchanged
(still only image/media/font, still fulfilled rather than aborted).

### Lead-form filling Phase 1 (schemaVersion 1.32.0 -> 1.33.0)

A new, deliberate action-vocabulary addition (see §4): `fill_form`, the engine's only action
capable of writing a value into a form field. Previously `safety.allowPersonalDataEntry` was
hard-locked to `const: false` with no vocabulary member able to fill anything at all (see
`tests/integration/noPersonalDataEntry.test.ts`'s original structural proof); this phase
relaxes that lock to an explicit, per-task boolean opt-in, exactly matching the existing
`allowFormSubmission` pattern, and gates `fill_form` behind both flags together
(`src/safety/index.ts`'s `validateDecision`) so a task can never fill personal data merely by
listing the action. `allowPaymentOrPurchase` keeps its unconditional `const: false` lock
unchanged -- this relaxation never extends to payment/purchase flows, and every task that
omits or sets either flag false keeps the original guarantee that no field can ever be filled.

Scope is deliberately Phase 1 only: **single-page** lead-capture forms (on-page, in a
dialog/side panel, or in a same-document iframe is covered since `fill_form` operates on
whatever `<form>` Playwright can locate in the document; a genuinely cross-origin iframe is
out of scope, as is any multi-step/wizard form, address-lookup autocomplete, a date picker,
or hour-slot selection with next-date fallback -- all explicitly backlogged, not silently
dropped).

- **Test data**: `config/formTestData.json`, loaded by `src/forms/testData.ts` -- fixed,
  approved values only, never generated. Per-market postcode/landline/mobile (national and
  international), and a title keyed by page language.
- **Field mapping** (`src/forms/fieldKeywords.ts`, `fieldMapper.ts`): deterministic,
  per-language (en/fr/de/nl/it/es/pl/pt) keyword matching against a field's label/name/
  placeholder/autocomplete -- generic vocabulary only, never a brand- or market-specific
  phrase (CLAUDE.md's non-negotiable design rule). Distinguishes landline vs. mobile vs. a
  generic phone fallback.
- **Fill rules** (`src/forms/fillPlan.ts`, pure and unit-tested independent of Playwright):
  never touches a pre-filled/pre-selected field; never fills a hidden/invisible field
  (honeypot protection); fills required fields only; a dropdown with no clear "No"/negative
  option takes its first valid (non-placeholder) option; a yes/no dropdown or marketing-
  consent select with no explicit value defaults to its localized negative option; a
  marketing-consent checkbox is ticked only when required to submit.
- **The one optional Claude call** (`src/forms/unmappedFieldResolver.ts`): an injectable
  interface, called at most once per form, only for required fields the deterministic mapper
  could not classify. No resolver configured (the default) simply leaves such a field
  unfilled, surfaced through the normal validation-retry path below.
- **Executor** (`src/actions/fillForm.ts`): locates the form, checks for a CAPTCHA first
  (`src/forms/captcha.ts` -- detected, never solved or bypassed; stops with
  `formFillOutcome: "blocked_captcha"` before filling anything), fills per the plan above,
  submits, and retries up to twice by re-filling only the fields a native
  `checkValidity()`/`aria-invalid` scan reports missing/invalid before giving up with
  `formFillOutcome: "form_validation_failed"`. Success is confirmed by either a URL change or
  an on-screen confirmation-text match with no URL change (`formSuccessDetection`).
- **Analytics**: the submit click and the confirmation state are captured as two separate,
  `stepIndex`-tagged entries in the existing, generic `captures.data_layer_evidence`/
  `captures.ga4_network_events` capture modules (`attachGa4NetworkCapture`/`captureDataLayer`,
  reused as-is) -- deliberately simpler than `core/loop.ts`'s full per-click
  attribution/correlation pipeline for CTA clicks; folding `fill_form`'s submit/confirmation
  evidence into `analyticsReportingRows`' classification is a reasonable follow-on, not done
  in this phase.

`ActionResult` gains `formFillOutcome`/`formFieldsFilled`/`formRetriesUsed`/
`formSuccessDetection`/`formValidationMissingFields`/`formMarketDetected`/
`formLanguageDetected`/`formClaudeCallUsed`, present only on a `fill_form` action's result.
`schemaVersion`/`outputSchemaVersion` moved `1.32.0` -> `1.33.0`. No existing field removed,
renamed, or had its meaning changed.

### Lead-form filling: multi-form discovery/mapping fix (schemaVersion 1.33.0 -> 1.34.0)

Production incident (2026-10-05, Peugeot FR): `fill_form` always located
`page.locator("form").first()` -- the first `<form>` in document order -- and operated on it
unconditionally. A real page with more than one `<form>` (a search box, a newsletter signup,
the actual lead-capture form, etc. in any order) could have its wrong, unrelated form read and
"filled" (zero matching fields, nothing written), then still clicked that form's own submit
control; the site's own validation/cancel handling then produced a `gtm.formCanceled` with no
diagnosable signal at all (`formFieldsFilled: []`, `formValidationMissingFields: []`,
`formRetriesUsed: 0`, no Claude fallback -- there was nothing unmapped-and-required on the
*wrong* form to trigger one).

Two generic fixes, neither brand/site-specific:

- `executeFillForm` now scores **every** `<form>` on the page by how many of its fields the
  existing fill plan (`buildFillPlan`) can actually act on (any decision other than `skip`) and
  fills the highest-scoring one, instead of always the first in document order.
- Before ever clicking submit, the engine checks whether it detected at least one visible
  required field and filled zero of them (deterministically or via the Claude fallback). If so,
  it never submits at all and reports the new `formFillOutcome` value
  `"form_discovery_failed"` -- submitting a form the engine never actually filled is worse than
  not submitting it.

`ActionResult` gains `formDiscoveryDiagnostics` (present whenever `fill_form` found at least
one `<form>`, independent of outcome): `formsOnPage`, `selectedFormIndex`, `fieldsDiscovered`,
`requiredFieldsDetected`, `requiredFieldsFilled`, `unmappedRequiredFieldIds`,
`skippedFieldReasons` (mirrors `fillPlan.ts`'s own `skip` reasons) -- so a discovery/mapping
failure is diagnosable from the response alone, without reproducing the run.
`formFillOutcome`'s enum gains `"form_discovery_failed"`. `schemaVersion`/`outputSchemaVersion`
moved `1.33.0` -> `1.34.0`. All changes are additive except the new submit guard itself: a run
that would previously have clicked submit having filled zero required fields now reports
`form_discovery_failed` instead of attempting submission. No existing field removed, renamed,
or had its meaning changed.

### Lead-form filling: journey-relevance/visibility-prominence form selection (schemaVersion 1.34.0 -> 1.35.0)

Field-actionability-only selection (above) was still wrong whenever a form with *more*
fillable fields wasn't the journey's actual lead-capture form (e.g. a 5-field newsletter signup
next to the real 2-field "Request a quote" form, or an off-screen form with more fields than
the visible one). `executeFillForm` now scores every candidate `<form>` on three generic,
brand-agnostic dimensions (`src/forms/formRelevance.ts`), weighted so field actionability is
supporting evidence only:

- **Journey relevance** (weight 0.5): per-anchor-max token-overlap (the same dilution-avoiding
  pattern as `surfaceRelevance.ts`/`successEvaluator.ts`) between the form's own local text
  (nearest heading, submit-button text, form attributes) plus the page title, and the
  objective/active-milestone descriptions/previous clicked CTA's accessible name. A generic,
  multi-language (en/fr/de/nl/it/es/pl/pt) keyword vocabulary zeroes the score for newsletter/
  search/login-purpose forms and gives a bonus for request-a-quote/offer/test-drive/contact/
  dealer-enquiry-purpose forms. Deliberately excludes every heading anywhere on the page (only
  the form's own nearest heading) so one form's heading can never inflate or veto a different
  form's score when several forms share a page.
- **Visibility/prominence** (weight 0.35): 0 for any form not actually on-screen (a form can
  have a positive bounding-rect size while still being positioned off-screen, e.g.
  `left: -9999px` -- `visible` now requires the rect to intersect the viewport, not just have
  nonzero area); otherwise a bounded sum of in-main-content-area (vs. header/footer/nav
  chrome), visible area ratio, a nearby heading, and a visible submit control.
- **Field actionability** (weight 0.15, unchanged computation): fraction of discovered fields
  the deterministic fill plan can act on.

`RunState` gains `lastClickLabel` (the most recently clicked control's own accessible name,
never cleared), threaded through `core/loop.ts`'s existing per-dispatch evidence construction
into a new `formJourneyContext` passed only to `fill_form` dispatches -- no new Playwright
evidence-gathering, reusing the click-accessible-name computation every click already performs.

Selection is three-tier, mirroring `surfaceRelevance.ts`: a total score below
`FORM_SELECTION_ADOPT_THRESHOLD` (0.4), or an ambiguous near-tie between the top two candidates
(within 0.1 of each other, both above `FORM_SELECTION_REJECT_THRESHOLD` 0.15), never fills or
submits -- reported as `form_discovery_failed`, never guessed. An optional, bounded
`FormSelectionAmbiguityResolver` may resolve the ambiguous band only (no caller configures one
yet, same as the existing `unmappedFieldResolver` precedent); its resolution is trusted only at
confidence >= 0.7 and only when its rationale cites a token actually present in the chosen
candidate's own evidence -- never trusted blindly.

`ActionResult.formDiscoveryDiagnostics` gains `journeyRelevanceScore`,
`visibilityProminenceScore`, `fieldActionabilityScore`, `totalFormScore`, `selectedFormReason`,
`rejectedFormsAndReasons` (each rejected candidate's own score and why). `schemaVersion`/
`outputSchemaVersion` moved `1.34.0` -> `1.35.0`. All changes are additive except the stricter
`visible` computation and the new confidence gate itself: a run that would previously have
picked the highest-field-count form now reports `form_discovery_failed` when no candidate
clears the confidence threshold or the top two are too close to call deterministically. No
existing field removed, renamed, or had its meaning changed.

### Lead-form filling: required-field detection and submit-guard fix (schemaVersion 1.35.0 -> 1.36.0)

Production incident (2026-10-05, same Peugeot FR thread as the two fixes above): the correct
form was now selected (`journeyRelevanceScore 0.6`, `visibilityProminenceScore 0.8`), but every
visible, empty, asterisk-marked required field (civility, first name, surname, email) was
reported `fieldActionabilityScore: 0`, `requiredFieldsDetected: 0`, `formFieldsFilled: []` --
then the engine still clicked Submit, which the site's own validation cancelled
(`gtm.formCanceled: true`).

**Root cause (field discovery)**: `tagAndReadFields` only ever decided `required` from the
HTML `required` attribute or `aria-required`. A site that marks a field required only
visually -- a bare `"*"` appended to the label text, or as a separate sibling element next to
the label or the field, with neither attribute set -- was invisible to the engine: the field
was classified `"optional"` and skipped before the fill plan ever looked at whether it was
mapped to a known purpose.

**Root cause (safety guard)**: the existing submit guard (added in the 1.34.0 fix above) only
fired when `requiredFields.length > 0 && requiredFieldsFilled === 0`. With the detection gap
above, `requiredFields.length` was itself `0`, so the guard never tripped and Submit was
clicked having filled nothing.

**Fixes, both generic (no brand-specific selectors)**:

- `tagAndReadFields` now also treats a bare `"*"` near a field's own label (in the label's own
  text, as the label's next sibling, or as the field's own next sibling) as a required marker,
  independent of the `required`/`aria-required` attributes; `requiredEvidence`
  (`"attribute" | "marker" | "none"`) records which. When a control's `id` resolves to no
  label's `for` and it isn't wrapped in a `<label>` either (a custom-widget-generated id, or a
  label still pointing at a hidden backing duplicate), a bounded sibling/ancestor walk -- the
  same shape `forms/formRelevance.ts`'s `gatherFormSignals` already uses for
  `nearestHeadingText` -- finds the nearest short preceding text as a fallback label; it never
  runs for a hidden field (which is always skipped regardless of its label) and never climbs
  past the form's own boundary.
- A field whose current value only echoes its own label or `placeholder` text (a site
  rendering its placeholder into the live value) is no longer treated as `"prefilled"` --
  `isPlaceholderMimicry` on the descriptor, surfaced as `valueState: "placeholder_mimicry"`.
- The submit guard now also stops (`form_discovery_failed`) whenever the selected form's
  `fieldActionabilityScore` is `0` or nothing was actually filled (`initialFilledIds.size ===
  0`), independent of whether any field was detected as required -- closing the exact gap that
  let the Peugeot FR run submit anyway. The original `requiredFields.length > 0 &&
  requiredFieldsFilled === 0` condition is kept alongside it.
- `findInvalidFieldIds` (the post-submit validation-retry check) now reuses the same
  requiredness `tagAndReadFields` already computed (via a `data-nav-engine-field-index-required`
  attribute written at tagging time) instead of recomputing `hasAttribute("required")` alone.

`ActionResult.formDiscoveryDiagnostics` gains `fieldDiagnostics` (now required within
`formDiscoveryDiagnostics`, itself still optional): one entry per discovered field with its
label, control type, visibility, `requiredEvidence`, `valueState`
(`"empty" | "has_value" | "placeholder_mimicry"`), matched purpose (if any), fill-plan decision,
and whether it was actually filled -- so a discovery/mapping failure is diagnosable field-by-
field from the response alone. `schemaVersion`/`outputSchemaVersion` moved `1.35.0` ->
`1.36.0`. All changes are additive except the stricter required-detection/prefilled logic and
the broadened submit guard themselves. No existing field removed, renamed, or had its meaning
changed.

### Lead-form filling: dealer-search flow and post-submit validation re-read fix (schemaVersion 1.36.0 -> 1.37.0)

Production incident (2026-10-05, same Peugeot FR thread as the three fixes above): after the
1.36.0 fix, the correct form was selected and every required field was detected and filled
(`requiredFieldsDetected: 6`, `requiredFieldsFilled: 6`, `formFieldsFilled` including
`firstName`/`lastName`/`email`/`genericPhone`/`postcode`), including a `searchBox/postCode`
field. Submit was still clicked and still cancelled (`gtm.formCanceled: true`), with
`formValidationMissingFields: []` -- no diagnosable signal.

**Root cause (dealer-search flow)**: the `dealer_search` decision only ever filled the
postcode value and pressed Enter. It never waited for dealer results to appear, never selected
one, and never verified the widget's own JS actually committed that selection. A site requiring
a committed dealer before it accepts the lead form kept cancelling submit even though every
field the engine could see (the postcode text itself) was filled -- `requiredFieldsFilled`
being non-zero was never, by itself, proof this dynamic widget's dependent selection was
complete.

**Root cause (post-submit validation)**: `findInvalidFieldIds` was only ever checked against
whatever `data-nav-engine-field-index`/`-required` attributes `tagAndReadFields` had already
written during the initial fill pass -- before any submit was attempted. A field a dynamic
widget only reveals or creates after that first submit attempt (e.g. a page injecting a new
required field into the DOM once it sees a cancelled submission) never carried those
attributes at all and was invisible to the check, which is why `formValidationMissingFields`
could report empty even though the site's own validation cancelled the submit.

**Fixes, both generic (no brand-specific selectors)**:

- `dealer_search` now runs postcode -> trigger search (a nearby button whose accessible name
  matches a generic, multilingual search/go/find/ok vocabulary, falling back to Enter only when
  no such button exists) -> wait (bounded, 3s) for an accessible dealer-result candidate
  (`[role="radio"]`, a radio `<input>`, or `[role="option"]` -- never a brand-specific selector)
  -> select the first one -> verify the widget's own state (`checked`, or `aria-selected`)
  actually committed the selection after a short settle.
- Every post-submit validation check (`collectPostSubmitDiagnostics`) now re-runs
  `tagAndReadFields` immediately before reading `findInvalidFieldIds`/native
  `validationMessage`/visible error text, so a field only revealed or created after the submit
  attempt is never invisible to it.
- Retries (still bounded at 2) are now driven by a real corrective action: an unverified dealer
  selection re-runs the dealer search/select/verify flow; any other invalid field is re-read and
  re-filled via the existing fill pass. With neither (submit cancelled but nothing invalid and no
  uncommitted dealer selection to act on), the engine does not retry at all rather than
  resubmitting identical state.

New `ActionResult.formDealerSearchDiagnostics` (`postcodeSearchTriggered`,
`dealerResultsDetected`, `dealerSelected`, `dealerSelectionVerified`) -- present only when the
selected form had a field mapped to the `dealerSearch` purpose. New
`ActionResult.formPostSubmitDiagnostics` (`submitCanceled`, `invalidFieldIds`,
`nativeValidationMessages`, `postSubmitValidationMessages`, `retryDecision`) -- present whenever
a submit control was found and clicked. `schemaVersion`/`outputSchemaVersion` moved `1.36.0` ->
`1.37.0`. All changes are additive except the `dealer_search` behaviour and the post-submit
re-tag themselves. No existing field removed, renamed, or had its meaning changed.

### Lead-form filling: dealer postcode workflow overhaul (schemaVersion 1.47.0 -> 1.48.0, outputSchemaVersion 1.49.0 -> 1.50.0)

The full failure-mode review, with the confirmed root cause, the implemented sequence, and every
predicted failure mode with its protection, tests and residual risk, is in
[`docs/dealer-postcode-failure-mode-review.md`](dealer-postcode-failure-mode-review.md).

Structure:

- `src/actions/dealerLookup.ts`: trigger association plus the dealer-lookup state machine:
  - real keyboard input;
  - the activation ladder;
  - tiered result discovery;
  - commit verification by element state or keyed hidden-identifier commit only;
  - failure classification and `retryRecommendation`.
- `src/actions/dealerLookupNetwork.ts`: sanitised request capture and classification:
  - purpose and result category;
  - XML root, element names and record count;
  - activation-step correlation.

  It keeps no request or response body.
- `src/actions/dealerLookupProbe.ts` (new): one in-page probe, evaluated as a string source.
  It provides:
  - a mutation observer;
  - an implicit lead-form submission guard, active only during the lookup;
  - a geolocation request counter;
  - keyed hidden-input state with purpose classes;
  - field-anchored discovery of portal, ARIA-linked and hidden-then-visible results.
- `src/actions/fillForm.ts`:
  - dealer retries run only on `await_pending_lookup` and never re-type the value;
  - a disabled submit gets a final blur and is never clicked;
  - success requires a URL change or a newly appeared confirmation;
  - submission outcomes now also classify the server response.

### Lead-form filling: optional consent and delayed submission confirmation (schemaVersion 1.48.0 -> 1.49.0, outputSchemaVersion 1.50.0 -> 1.51.0)

A live run after the dealer postcode overhaul passed the dealer flow but was reported as
unconfirmed. The site confirmed the lead on the same page about a minute after Submit, while the
engine stopped after a settle of at most 3 s. Two optional commercial consent radio groups were
also left unanswered, and tracking pings fired by the click were read as the submission request.

Structure:

- `src/actions/submissionObserver.ts` (new): the adaptive post-submit state machine.
  - States: submit activated, business-request discovery, submission in progress, then one
    terminal state: `succeeded`, `validation_failed`, `server_rejected`, `server_error`,
    `blocked_or_challenged` or `unknown_outcome`.
  - It polls every 250 ms inside a 10 s base window and stops on the first decisive signal.
  - At the deadline it extends by 10 s only while progress is observed: a business request in
    flight, a disabled submit control, a loading indicator, DOM changes around the form, or the
    form being replaced. The hard cap is 75 s. With nothing in progress it stops at the base
    window.
  - The business request is the state-changing request sent to the page's own registrable
    domain or to the host the form's `action` names. Tracking, advertising, analytics and other
    third-party hosts never qualify.
  - HTTP 2xx alone is never success. Success needs a URL change, newly appeared confirmation
    text, a new success status/alert/dialog surface, a dataLayer success or virtual-page event, or
    the form being replaced after an accepted business response.
  - A business request that was accepted or is still pending blocks any retry, so the lead is
    never submitted twice.
- `src/forms/consentGroups.ts`: radio consent groups are resolved by purpose.
  - The question is found through fieldset/legend, `role="radiogroup"` labelling, aria
    references, the group's own exclusive container, preceding text, or the nearest heading.
  - Only visible options are used. A hidden responsive copy is never touched.
  - Optional marketing, profiling and third-party groups always end on the decline option. A
    pre-selected accept is flipped; a pre-selected decline is explicitly clicked to commit it.
  - Required processing and terms are accepted only when the form marks them required.
  - Ambiguous groups, including bundled required-plus-optional wording, are never touched.
  - Every interaction is read back.
- `src/forms/radioGroupClassifier.ts`: `classifyConsentPurpose` matches question text, option
  labels and generic group-name tokens (such as `mrkt`, `prfl` or `thirdparty`) across every
  supported language, whatever the detected page language.
- `src/forms/inPageFunction.ts` (new): installs a string-source in-page helper through the
  frame and calls it on a locator's element.
- `src/actions/fillForm.ts`:
  - `hiddenFieldValues` is replaced by `hiddenFieldEvidence`, which carries a purpose, a safe
    name and populated/changed/committed booleans, never a value;
  - post-submit validation text has e-mail addresses and digit runs masked.

Consent diagnostics no longer return the question text.

### Lead-form filling: custom-radio verification, 50 s submission window and the test-only consent retry (schemaVersion 1.50.0 -> 1.51.0, outputSchemaVersion 1.52.0 -> 1.53.0)

A live run after the optional-consent change attempted the optional declines, but none read back
as checked. Submit was clicked, no business request followed, and observation ended after about
20 s, while the site confirms manually after about a minute. The consent click only targeted the
native input whenever it had a non-zero box, even an off-screen one, so the label was never
tried, and only the input's own `checked` flag was read back.

Structure:

- `src/forms/consentGroups.ts`:
  - Discovery treats an option as visible when its input, label or component wrapper (the
    nearest ancestor holding that option and no other radio) is rendered on the document and not
    clipped. Off-screen copies and hidden responsive duplicates are excluded.
  - Activation tries, in order: a pointer click on the native input (only when it is on the
    document and not clipped), the label, the wrapper, focus plus keyboard Space, then the
    element's own `click()`, which fires click, input and change only when the click is not
    cancelled. Each route waits up to 1.2 s for framework state to reconcile and re-reads after
    250 ms to catch a revert.
  - Verification reads native `checked`, the form's selected value for the shared name, the
    `checked` attribute, `aria-checked`, a selected class on the option's own label or wrapper,
    and framework data attributes. Any other option reading as selected is a contradiction. A
    hidden input in the group's container is recorded as changed or not, never as a value.
  - A decline that never reads back is tagged `consent_decline_not_committed`.
  - `applyOptionalConsentOptInForTest` switches only optional marketing, profiling and
    third-party groups to accept, with strict verification: native state plus every component
    state the widget exposes.
- `src/actions/submissionObserver.ts`: the minimum window is 50 s, polled every 500 ms, with the
  75 s hard cap and 10 s progress extensions unchanged. Only a decisive terminal signal ends it
  sooner. A new alert or status surface carrying a duplicate-submission or rate-limit notice is a
  terminal `blocked_or_challenged`, never a confirmation. Under `NODE_ENV=test` only, an unset
  config keeps a 10 s minimum so the fixture suite stays practical. Tests that check production
  timings pass `DEFAULT_SUBMISSION_OBSERVATION_CONFIG`.
- `src/actions/submitAttemptPlan.ts` (new): attempt classification, the fallback guards and the
  `submitAttemptSummary` shape. A form gets at most two Submit clicks, including validation and
  dealer retries.
- `src/actions/fillForm.ts`: after the first attempt, the opt-in fallback runs only when
  `safety.allowOptionalConsentOptInFallbackForTest` is true and every guard holds:
  - the minimum observation elapsed;
  - there was no confirmation;
  - no business request was started, is pending or was accepted;
  - no progress remains at the end;
  - there is no validation, rejection, challenge, duplicate or rate-limit status;
  - the form is still present with Submit enabled;
  - the first attempt is `cancelled_before_business_request` or `consent_state_not_committed`;
  - no earlier retry ran.
  With the flag on, the first attempt is held to the 75 s cap, so a late confirmation is never
  answered with a duplicate. The second Submit happens only after every accept reads back, is
  observed for at least 50 s, and is never followed by a third.

### Lead-form filling: consent-group actionability and live fallback rediscovery (additive to response 1.53.0; request 1.51.0 unchanged)

A live run with the test-only opt-in flag detected five radio groups but treated none as visible,
so nothing was declined, the rescan loop stopped at once and the fallback reported no optional
group. The native inputs sat about 9,000 px off the left edge (a visually-hidden custom radio),
and discovery measured the label and wrapper against the document's own scroll size, so a page
that scrolls inside a container rejected every surface outside the viewport. Invisible groups
also produced no diagnostic, and the fallback reused that empty first scan.

Structure:

- `src/forms/consentGroups.ts`:
  - One logical option is its native input, its browser-associated label (`input.labels`, so a
    label whose `for` resolves to a responsive copy with the same id does not count) and its own
    exclusive wrapper. It is actionable when one of those surfaces is rendered, enabled, on
    screen, not clipped and wins a hit-test (`elementFromPoint` at the centre of its on-screen
    part). An off-screen native input is never pointer-clicked because it has a box.
  - A group with no actionable member is scrolled into view (its label, wrapper or fieldset,
    never the off-screen input) and measured again before it can be rejected. Inputs under a
    `display:none` ancestor are inactive copies; non-actionable members repeating an actionable
    option are responsive duplicates; a fully hidden group asking the same question as an
    actionable one is rejected at `responsive_dedupe`.
  - Every detected group ends in `consentGroupDiagnostics` or `consentGroupRejections`, with the
    rejection stage, the reason and per-surface found, visible, on-screen and clipped flags.
  - The resolution loop rescans (bounded, 400 ms apart) while a detected group is still not
    actionable, so controls rendered after the dealer step or a layout change are picked up.
  - `rediscoverOptionalConsentGroups` re-reads the optional groups from the live DOM for the
    fallback decision.
- `src/actions/submitAttemptPlan.ts` and `src/actions/fillForm.ts`: the fallback check
  `optionalConsentGroupsActionable` requires every optional group from the live rediscovery to
  be actionable. When groups exist but are not, the summary reports
  `fallbackNotUsedReason: "optional_consent_groups_detected_but_not_actionable"` with the
  rejection records. The summary also reports the rediscovery count, actionable and
  non-actionable optional group counts and whether the second attempt's consents committed.

### Lead-form filling: required selects behind custom controls and submit-cancellation diagnostics (additive to response 1.53.0; request 1.51.0 unchanged)

A live run committed both consent modes, yet both Submits were cancelled client-side before the
business request: the site's own `submit` listener prevented the default (its tag manager
reported the form submit as cancelled 6-9 ms after the click) and no business request followed.
The trace showed the form's required, marker-labelled title select hidden at zero size with an
empty value, its visible stand-in a read-only text input in the same container, and the field
skipped as "hidden". Every other marker-required field was filled. Hidden native selects were
never filled and never counted by the readiness gate.

Structure:

- `src/forms/selectProxy.ts` (new) and `src/actions/fillForm.ts`: a hidden native `<select>`
  (not under a hidden ancestor) whose small container holds exactly one visible read-only input,
  `role="combobox"`, `aria-haspopup` control and no unrelated field has that control as its proxy.
  A required one (not a dealer select) is planned like a visible select and committed through the
  proxy: open it, click the option that newly appeared with the chosen label, and require the
  native select to read back the value. When the custom list cannot be operated, the native
  select gets the value with `input` and `change` events, the events the widget's own sync
  listens to. It counts as a required field for the readiness gate, so a select that cannot be
  committed stops Submit. The proxy itself is skipped (`select_proxy`) and never typed into.
  `formDiscoveryDiagnostics.proxiedSelectDiagnostics` reports the surface used and what read back.
- `fillForm.ts`: a required checkbox whose native box cannot be checked (off-screen custom
  checkbox) is ticked through its visible label and read back. `findSubmitControl` prefers the
  first rendered Submit control over a hidden copy.
- `src/actions/submitCancellationProbe.ts` (new): passive in-page instrumentation installed once
  the form is selected. Listeners on `window` for click, submit (capture and bubble), invalid,
  reset, formdata, error, unhandledrejection and securitypolicyviolation, and call recorders on
  `fetch`, `XMLHttpRequest` open/send, `navigator.sendBeacon`, `HTMLFormElement`
  submit/requestSubmit and jQuery's serialize/serializeArray. A recorder is a `Proxy` whose trap
  notes the call and returns `Reflect.apply`'s result unchanged (same `this`, arguments, return
  value and exception, synchronously); nothing calls `preventDefault`, chains a page promise or
  calls `checkValidity()`. `classifyClientSideCancellation` names the earliest stage the evidence
  proves (`submit_event_never_fired`, `native_validity_blocked`, `custom_validation_rejected`,
  `required_acknowledgement_missing`, `state_not_committed`, `submit_handler_prevented_default`,
  `submit_handler_exception`, `serialisation_failed`, `business_dispatch_not_invoked`,
  `business_transport_not_observed`, `form_reset_before_dispatch`, `anti_bot_or_security_block`,
  `unknown_client_side_cancellation`), or null when a business request reached the network.
- `src/actions/formStateSnapshot.ts` (new): a sanitised per-control snapshot (purpose, masked
  technical name, type, visibility, enabled, read-only, required by HTML, ARIA or page metadata,
  populated, checked, committed, included in serialisation, validity category, validation message
  present), taken before each Submit and after each cancellation, plus the differences between
  them across both attempts and one record per checkbox (who set it, native/ARIA/visual
  agreement, hidden companion change, serialisation, validation result). Never a value, label
  text, option text or serialised data.
- A second attempt re-tags the live form first and refills any required control that was
  committed before the previous Submit but no longer is (a site that re-renders the form); it is
  the same fill, never a third Submit. All of it is reported under
  `formPostSubmitDiagnostics.submitCancellationDiagnostics`.

### Lead-form filling: site-validator evidence for a cancelled Submit (additive to response 1.53.0; request 1.51.0 unchanged)

After the hidden title select was committed, a live run's two Submits were still cancelled: the
submit event fired from the real click with its submitter, the page's own listener prevented the
default, nothing was serialised and no business request followed, and an error-like element
appeared inside the form outside every field's own container. Earlier runs, recorded before the
submit probe existed, were cancelled the same way, so the probe is not the cause. The trace could
not name the rejected field: native validity was valid everywhere and nothing read the site's
own validator state. This change adds evidence only; no fill or Submit behaviour changes.

Structure:

- `src/actions/fieldValidationState.ts` (new): read before each Submit and after each
  cancellation. Per logical field (a native control and its widest ancestor that holds no other
  field), it records error/pending/valid/touched class tokens, a rendered error icon (the file-name
  stem of a background, pseudo-element or `img` whose name says error/wrong/invalid), an error
  message's length and required/format/unspecified rule category (the text never leaves the
  page), `aria-invalid`, data-* state flags, and a readable jQuery Validation instance's
  invalid/error-list/pending maps (property reads only, never `valid()` or `element()`). It also
  lists error surfaces outside every field with the field before them, validator libraries and
  jQuery handler counts on the form, Submit control and ancestors.
  `compareDomAndValidatorState` sets the DOM-committed state against the validator state per
  field, and `siteRejectedFields` names the fields the site marks invalid.
- `src/actions/submitCancellationProbe.ts`: records the `isTrusted` flag of the click and the
  submit event, each `preventDefault()` / `stopPropagation()` call on them (event phase, current
  target and page-script stack frames as origin + path, line and column), a cancellation with no
  recorded call (an inline handler returning false), page functions already wrapped by another
  script, and validation-like requests (path containing valid/verif/check/qas) completed before
  Submit. `SUBMIT_PROBE_MODE=passive` installs listeners only and replaces no page function, for an
  A/B run. The classifier names `custom_validation_rejected` with the rejected fields when the
  site marks one invalid, or with the count of unattributed error surfaces.
- `src/actions/submitListenerInventory.ts` (new): after the last client-side-cancelled attempt,
  `DOMDebugger.getEventListeners` on the form, Submit control, two ancestors, body, document and
  window, expanding jQuery's single dispatcher into each handler's own function location. Only
  the type, phase, flags, function name and script origin + path, line and column are kept. It is
  Chromium-only and reports `available: false` elsewhere.
- `src/diagnostics/manualSubmitComparison.ts` (new): `npm run manual:submit-comparison-snippet`
  prints a DevTools-console snippet that records the same passive probe and field-state evidence
  for a Submit made by hand, to compare by `safeName` with an automated run.

No barrier, extra wait, blur or re-commit was added: the trace showed no request in flight at
Submit and the cause is not yet proven. The next live run's
`submitCancellationDiagnostics.attempts[].siteRejectedFields`, `fieldValidationAfterCancellation`,
`evidence.preventDefaultCalls` and `submitListenerInventory` decide the generic fix.

### Dealer lookup: timing evidence for a lookup that times out (additive to response 1.53.0; request 1.51.0 unchanged)

A live run's location lookup fired at the same step and with the same input as earlier successful
runs, but its request took 8.2 s instead of about 0.2 s. The stage gave up at its 9 s cap about a
second after the response headers arrived, with no DOM change in that second, and the response
structure was unreadable. The trace could not show whether the body was still arriving or whether
a result would have rendered later. This change adds evidence only; no lookup behaviour changes.

- `src/actions/dealerLookupNetwork.ts`: each request records `bodyFinishedAtMs` (the body fully
  received, as opposed to `durationMs`, which ends at the headers) and, when the response
  structure is unknown, `structureUnknownReason`.
- `src/actions/dealerLookup.ts`: each activation step records `startedAtMs` on the network
  evidence's clock. Under `FORM_DISCOVERY_DIAGNOSTIC=1`, an unresolved stage timeout is followed
  by a passive 15 s watch (`DEALER_LATE_RESULT_OBSERVATION_MS`) using the same result finder,
  recorded as `execution.lateResultObservation`. Nothing found during the watch is selected, so
  the outcome is unchanged.

Sites do not all start a lookup the same way: some search as the value is typed, some reveal or
enable a search/OK control next to the field only after a value is entered, and some controls
respond late. The lookup only clicks the trigger it associated with the field when the form was
planned, and it abandons the remaining activation steps once a stage wait has seen a request in
flight. To show which case a run hit, the trace also records (diagnostics only, under the same flag):

- `escalationSkipped`: which activation steps (ArrowDown, Enter, Tab, trigger click) were never tried
  because the wait had seen the lookup in flight, and how many lookup requests were still pending
  at that moment.
- `lookupControlTimeline` (`src/actions/dealerControlTimeline.ts`): read-only samples, recorded on
  change, of the buttons in the lookup scope and every planned trigger. Each sample records whether
  the button is rendered, on screen and enabled, whether this engine clicked it, its text length,
  and whether it matches the generic lookup or geolocation vocabulary. It never records the text
  itself. `controlsBecameActionable` lists controls that became usable after typing;
  `controlsDisabledAtEnd` lists the ones still disabled.
- `lookupStateClassification`: the end state, one of results appearing automatically or after an
  engine action, a request pending at timeout, a body still arriving, results appearing after the
  timeout, a control that became usable but was not clicked, a control present but disabled, a
  request that completed with the UI unchanged, or nothing at all.

### Lead-form filling: opt-in visual evidence (additive to response 1.53.0; request 1.51.0 unchanged)

The only screenshots the engine took were from explicit `capture` steps with the `screenshots`
module. Those were written to the server's local disk, and the response returned only the file
path. Nothing was captured while a form was filled, a dealer lookup ran, or Submit was clicked.

With `FORM_VISUAL_EVIDENCE=1`, `src/diagnostics/visualEvidence.ts` takes a viewport-only JPEG
(quality 35, at most 8 per `fill_form` action) at each transition the structured diagnostics
describe:

- right after the postcode/location value is entered
- when a control near the field first becomes usable (from the dealer-lookup control timeline)
- when the lookup ends, and again after the post-timeout watch
- before each Submit click, and after its outcome

The screenshots are returned base64-encoded on `actionResult.formVisualEvidence`. Nothing is
written to disk. A capture never scrolls, never takes a full page (which resizes the viewport) and
leaves the caret alone, so the page is not changed. A failed capture is counted, not raised.
`npm run manual:extract-visual-evidence -- response.json out-dir` writes the JPEGs to files.

### Lead-form filling: form-presence evidence (additive to response 1.53.0; request 1.51.0 unchanged)

A `fill_form` that finds no `<form>` reported only `no_form_found`. The observation sent to the
reasoning layer lists buttons and links but never text fields. So a run could not show whether
a form page had no fields at all, had them only later, hid them, or rendered them somewhere
discovery does not look: a child frame, open shadow DOM, or a container without a `<form>`.

With `FORM_DISCOVERY_DIAGNOSTIC=1`, `src/diagnostics/formPresenceProbe.ts` counts, without
touching the page, the following for the main document and each child frame (by origin):

- `<form>` elements and fillable controls
- which controls are visible, hidden or zero-size, and which visible ones sit outside any form
- open shadow roots, and the forms and fields inside them
- iframes, unregistered custom elements, `aria-busy` and progress indicators
- whether an overlay covers the viewport
- document readiness and navigation timing

It then classifies the page. The probe runs:

- on `no_form_found`, as `formDiscoveryDebug.formPresence.atDiscovery`. A passive watch of at
  most 15 s (`lateRender`) follows and stops as soon as a form and a visible field appear. The
  action's result is decided before the watch and is never changed by it.
- after every click, scroll, wait, go_back, navigate and capture step, as
  `actionResult.formPresence`.

With `FORM_VISUAL_EVIDENCE=1`, `no_form_found` also adds the `form_not_found` and
`form_not_found_after_late_watch` screenshots.

### Lead-form filling: open shadow DOM (no contract change; request 1.51.0 and response 1.53.0 unchanged)

Live runs showed lead forms rendered by a web component: one open shadow root held the whole
form, Submit included, and the light DOM held only page chrome. Playwright CSS locators (the
`<form>` discovery, the `data-nav-engine-*` marks, `fill`, `check`, `selectOption`, `click`) already
pierce open shadow roots, so those were left unchanged. Page-side code that used
`document.querySelector*`, `document.getElementById`, `document.elementFromPoint`,
`document.activeElement`, `document.body.innerText`, a document-level `MutationObserver` or a
window-level listener for `submit` did not. The observation, CAPTCHA, confirmation-text,
consent hit-test, post-submit observer, cancellation probe and dealer probe changes were each found
failing on a shadow-root copy of an existing fixture before they were changed; the remaining
diagnostic look-ups were moved to the same helpers so their evidence covers the same elements.

`src/observation/openShadowDom.ts` holds the shared in-page helpers (string source, bounded by
`MAX_OPEN_SHADOW_ROOTS`): open roots under a scope, a query across them, an id lookup that resolves
in the referencing node's own tree first, and rendered text including open roots. What now reaches
into open shadow roots:

- observation: the interactive-element scan, element revalidation before a click, and the click
  side-effect snapshot. Hit-testing for `covered` uses the element's own tree, because the
  document retargets a hit inside a shadow root to its host.
- `fill_form`: CAPTCHA detection, confirmation-text success detection, the post-submit observer
  (its region and mutation observer include the form's shadow root), checkbox label clean-up,
  consent-group hit-testing and `aria-labelledby` text, custom-select option discovery,
  location-gate discovery, field validation and form-state `aria-describedby` lookups.
- dealer lookup: the in-page probe observes every open root for result mutations, blocks an
  implicit submit dispatched inside the form's shadow root (`submit` is not composed and never
  reaches `window` from there), reads the click's real target through `composedPath()`, and
  resolves `aria-controls`/`aria-activedescendant` in the field's own tree.
- Submit diagnostics: the cancellation probe also listens on the form's shadow root for `submit`,
  `invalid`, `reset` and `formdata`, and the listener inventory adds that root as a target.
- diagnostics: the form debug capture indexes forms through the same piercing locator as discovery,
  and the dealer trace finds its tagged elements in open roots.

One generic resolution fix came out of the same fixture: a results container (for example
`role="radiogroup"`) can become a new visible candidate in the same poll in which its ARIA results
are inserted. The container is no longer selected; the result inside it is.

A second generic race, also present in light DOM, made about one run in fifteen take over three
minutes: when a site removes the form and then renders its confirmation, the post-submit observer's
last form snapshot can come from just before the removal, so the form was reported as still present
and six post-submit reads each waited out Playwright's 30 s default on the removed form. A
`succeeded` attempt whose form no longer resolves now skips those reads, as one reported gone already
did.

Tests: `tests/integration/shadowDomLeadForm.test.ts` runs a generic shadow-root lead form
(`tests/fixtures/shadow-dom-lead-form.html`, also renderable in light DOM with `dom=light`) through
observation, the reasoning layer choosing `fill_form` via `runTask`, discovery, filling, dealer
lookup, consent, Submit and success, plus a site-validator rejection and a CAPTCHA.
`tests/integration/shadowDomFixtureParity.test.ts` re-serves existing light-DOM fixtures inside an
open shadow root (`tests/helpers/openShadowFixture.ts`, test-only) and requires the same
`fill_form` outcome. Setting `FIXTURE_DOM_MODE=open-shadow` serves every transformable lead-form
fixture that way for any test file.

Not covered: closed shadow roots (unreachable by design), forms split across several shadow roots
(form-associated controls cannot cross a shadow boundary), `activeDialog`, headings and other
observation text inside shadow roots, and the semantic page match used for run success criteria,
which still read the light DOM only.

### Lead-form filling: form-selection scoring parity (no contract change beyond an additive diagnostic; request 1.51.0 and response 1.53.0)

A live run had an open-shadow lead form, reached directly by URL, rejected at 0.36 < 0.4 before
anything was filled. Earlier light-DOM runs that passed had been reached by clicking a CTA. The
CTA's label is a journey anchor (`previousActionLabel`), and its tokens matched the page, so it
supplied their journey relevance. English step instructions alone share no tokens with a
non-English page, so a direct-start form depends on the form's own purpose vocabulary.

A fixture rendered in both DOMs (`tests/fixtures/form-scoring-parity.html`) showed four generic
defects. Each was fixed where it occurred:

- **Ancestry stopped at the shadow root.** The heading walk and the header/footer chrome check
  used `parentElement`/`closest`, so a form inside a web component lost the page heading around
  it. With the purpose heading outside the app, the light DOM scored journey 0.30 and the open
  shadow root scored 0. Ancestry now continues from a shadow root to its host, searching the root
  on the way.
- **Actionability counted every control.** The denominator included hidden backing inputs and
  disabled conditional sections; the live form had 58 hidden inputs among 79 controls. It now
  counts only user-actionable controls: rendered (or a required select operated through its
  stand-in), enabled, and not `type=hidden`.
- **The first rendered submit-type control was taken as the form's Submit.** An in-form dealer
  search button ("Recherchez") placed before the real Submit therefore did two things: its text
  matched the negative purpose vocabulary ("recherche") and vetoed relevance to 0, and it was the
  control clicked to submit. The form's submission control is now the rendered submit-type
  control with no operable field after it, or the last rendered one when every candidate has a
  field after it. Scoring and the Submit click share this choice.
- **No evidence of scoring inputs.** `formDiscoveryDebug.candidates[].scoringEvidence` (under
  `FORM_DISCOVERY_DIAGNOSTIC=1`) now records:
  - control counts (discovered, user-actionable, plannable);
  - the heading and its source, the submission control and its source, and any skipped
    submit-type controls;
  - the page title;
  - each journey anchor with its token coverage;
  - positive and negative purpose matches, the veto and the bonus;
  - the visibility inputs and the weights.

The threshold, the weights, the purpose vocabulary and the local-only negative veto are
unchanged. A newsletter form is still vetoed, and still loses to a lead form on the same page.
`tests/integration/formScoringParity.test.ts` covers each case in both DOMs, plus direct-start and
CTA-navigated end-to-end runs.

### Lead-form filling: field actionability counted the way the fill works (no contract change beyond an additive diagnostic; request 1.51.0 and response 1.53.0)

The next live run of the same open-shadow form scored 15 user-actionable controls, 5 plannable,
journey 0 and visibility 1: 0.5 × 0 + 0.35 × 1 + 0.15 × 5/15, which is 0.39999999999999997 in
binary floating point, so it was rejected at "0.40 < 0.4". A fixture shaped like that form
(`tests/fixtures/lead-form-widget-app.html`) reproduces exactly those numbers in both DOMs. Two
generic defects:

- **The score was not rounded.** An exact-threshold sum fell just under the threshold. The total
  is now rounded to 1e-9 before the comparison. The threshold stays at 0.4.
- **Actionability counted only per-field plan actions.** Of the 15 controls, 8 were radios in
  four groups (private/business and three optional consents). The per-field plan skips every
  optional radio, but `resolveConsentGroups` answers each of those groups, and it does so after
  the form is adopted. A required select the page had already filled also counted as not
  plannable, although the readiness gate treats it as done. Actionability now counts each radio
  group once. A group counts as plannable when the group resolver would answer it or finds it
  already answered (`consentGroupWillResolve`, the same decision `resolveOneGroup` acts on). A
  required field with a real value counts as already filled.

`scoringEvidence.controls` lists each user-actionable control with whether it is plannable, how
(`fill_plan`, `already_filled`, `radio_group`) and, when it is not, why. The fixture test runs the
whole fill in both DOMs. Name, e-mail and phone are filled; the preselected model is kept and the
engine select is filled after its options arrive; the dealer is looked up and selected; the
private-customer option is chosen; three optional consents are declined; and the final Submit
posts the lead once.

### Dealer lookup: a widget that swaps out its own search view (no contract change; request 1.51.0 and response 1.53.0 unchanged)

A live open-shadow run typed a postcode, got no locality suggestion, pressed Enter, and the dealer
endpoint answered with 9 records that rendered at once. The lookup clicked the first rendered
result. From then on every step took Playwright's 30 s default wait and reported the field's value
as unknown: the widget had replaced its search view, the field included, and the probe reached the
page only through the field's mark attribute. The dealer stage was blind, nothing was committed,
readiness held Submit back, and the run ended unresolved. The same failure reproduces in light DOM.

- `src/actions/dealerLookupProbe.ts`: the probe keeps the field, its ancestors and the scope as
  references and is reached through the form. Once the field is detached, its nearest connected
  ancestor anchors result discovery, and field-only facts are reported as unknown. Every probe call
  is bounded (`PROBE_CALL_TIMEOUT_MS`).
- `src/actions/dealerLookup.ts`:
  - A stage's own results are baselined before its click, not after it. Results the click renders,
    generic or ARIA, now belong to the next stage. Before this, a generic dealer list rendered by a
    locality click was baselined away.
  - A native radio or checkbox whose own box is visually hidden is pressed through its rendered
    label, as a visitor would. Before this, the pointer click timed out.
  - A result node the widget replaced before the click landed is looked up again and clicked once
    (`STALE_RESULT_REFINDS`). A click that landed is never repeated.

Commit evidence is unchanged: a checked or ARIA-selected state, or a hidden identifier written by
the widget. A dealer only shown as selected stays `dealer_dependency_unresolved`, and Submit is never
pressed. `tests/integration/dealerLocatorParity.test.ts` runs every scenario in light and open
shadow DOM against `tests/fixtures/dealer-locator-widget.html`.

### Lead-form filling: phone verified after blur, dealer click identity, visual checkpoints (additive to response 1.53.0; request 1.51.0 unchanged)

The live open-shadow run after the dealer view-swap fix still ended with no Submit. Its screenshot
at the lookup outcome shows the site rejecting the phone on blur: the field held the compact
international number, with a red border and an inline error asking for a national number. That
number came from the configured test data, which chooses the international format whenever the page
has no country-code selector. The site uses no `aria-invalid`, and the engine never looked at the
field again after typing into it, so the rejection would have cancelled Submit with no recorded
cause. The same run also left the dealer unresolved, but its trace does not say which element each
selection click pressed.

- `src/actions/phoneValidation.ts`: a phone field is blurred after the fill and judged by the
  site's own verdict: native validity, `aria-invalid`, and the error class, icon or message read by
  `fieldValidationState.ts`. A visible rejection gets one refill with the same configured test
  number in the market's other format (`alternatePhoneFormatFor` in `src/forms/testData.ts`), then
  one more verdict. `formDiscoveryDiagnostics.phoneValidationDiagnostics` records the shape of each
  value (format, digit and separator counts, whether the DOM kept it) and each verdict, never the
  number.
- Readiness re-reads each verified phone field. A field the site still rejects adds
  `phone_rejected_by_site:<ids>`, and Submit is not pressed.
- `src/actions/dealerLookup.ts`: each selection step records `clickedElement` (tag, role, input
  type, whether it was pressed through its label, nested radio or checkbox, sibling count, text
  length, shadow-root membership, and the ARIA or checked state before and after the click) and
  `revertedPreviousStep` (the step exactly undid the previous scope-text change, as a disclosure
  toggled open and then shut would). This is diagnostic only, under `FORM_DISCOVERY_DIAGNOSTIC=1`,
  and commit evidence is unchanged.
- `src/diagnostics/visualEvidence.ts` (still only under `FORM_VISUAL_EVIDENCE=1`) adds checkpoints:
  form discovered, fields filled, phone after fill, after blur and after the alternate format,
  dealer results rendered, before and after each dealer click, after a follow-up wait, before
  readiness or with validation errors visible, and the final state. The cap rises to 20 shots.
  Control-level checkpoints are clipped to the control or widget when it is on screen, which keeps
  them small. A full viewport JPEG can exceed a downstream field-size limit.

### Dealer lookup: a choice confirmed only by a separate selected section (no contract change)

The owner's screenshots of the live dealer locator show how it confirms a choice. Clicking a
dealer card repeats that dealer in its own bordered box, with a checkmark, under a "change" link.
The run's trace shows the clicked card gained no checked or ARIA state, and no hidden dealer field
was written at any step. The engine did not count that box as a commit, so it pressed what the
click had rendered: first the change link, then a card in the reopened list. The run ended
unresolved with no Submit. `dealers=picked` in `tests/fixtures/dealer-locator-widget.html`
reproduces the live event sequence exactly on the unfixed code, in light DOM and in open shadow
DOM.

`src/actions/dealerSelectedSection.ts` adds a third kind of commit evidence. It requires a new,
visible element that:
- holds the clicked result's full text;
- contains no control;
- is not one of several similar siblings.

Every element that existed before the click is marked first, so text written into an existing
element never counts (a "selected: ..." line, or the field's value). A detail
view that still offers a choose control does not qualify, and neither does a list re-rendered in
place. Once a stage-1 click is confirmed this way, the lookup stops: anything else the click
rendered would only undo the choice if pressed. The verification evidence is
`selected_result_shown_in_separate_selected_section`.

### Lead-form filling: consent the site requires only at Submit (additive to response 1.53.0; request 1.51.0 unchanged)

A live run after the selected-section fix had a valid phone, a committed dealer and a passed
readiness gate. Its single Submit was cancelled before any business request. Both options of one
Yes/No consent group were unchecked. Neither carried a required marker, `aria-invalid` or native
invalidity. After Submit, the site's validator gave both an error class and one inline "required"
message.

Two gaps let this through:
- **Classification.** The pre-submit pass called the group `ambiguous` and left it alone. The
  group's name split into `opt`/`in`/`mkg`, so the vocabulary's `optin` and its marketing
  abbreviations never matched. The question's inflected "promotional" word also missed the one
  English spelling in the vocabulary.
- **Recovery.** The retry gate read only `postSubmit.invalidFieldIds`, which holds native and
  `aria-invalid` invalidity. It never read the site-validator capture that already showed the
  rejection, so it reported nothing to correct.

Fixes in `src/forms/radioGroupClassifier.ts`:
- `identifierTokens` also joins each adjacent pair of words, so `optIn` meets `optin`.
- The marketing name tokens gain the generic abbreviations `mkg` and `mktng`.
- The text vocabulary uses language-neutral stems (`promot`, `promoc`, `promoz`) in place of one
  spelling. These match from a word start only.
- A required acknowledgement bundled with any of these is still ambiguous.

Recovery is `recoverSiteRejectedConsentGroups` in `src/forms/consentGroups.ts`, run from the
`fillForm.ts` retry loop. A group counts as site-rejected when either:
- the site's validator shows one of its members invalid; or
- the validator found an error surface around the group, or right after it, that it could not tie
  to one field.

Each rejected group is classified again on the question seen before Submit plus the live page,
which includes any newly rendered inline error. Only a proven optional commercial purpose
(marketing, profiling, third-party sharing) gets the usual decline, read back. Anything else is
reported and left unanswered: ambiguous, required processing or terms. Those groups are never
accepted and never guessed.

Submit is pressed once more only when:
- every rejected group reads back declined;
- nothing outside a radio group was rejected; and
- the live readiness re-check passes (dealer, required consent groups, phone verdicts).

That second press is the last: the existing two-click ceiling and the duplicate-lead guard still
apply. `formPostSubmitDiagnostics.siteRejectedConsentRecovery` records each group's link to the
rejection, its purpose, the action taken, the read-back and the readiness re-check. It never
records a label, value or page text.

With `FORM_VISUAL_EVIDENCE=1`, recovery adds two crops of the group's own block (options,
question and inline error): `consent_validation_rejected` and `consent_after_recovery`.
`submit_before_click` and `submit_outcome` are now cropped to the Submit control. A full viewport
remains the fallback when the control is gone. A region crop is kept within 11 500 base64
characters, below the about-12 000-character cut a downstream extractor applies. If needed the
crop is re-shot at lower JPEG quality, then with tighter padding. If it still does not fit, it is
reported in `omittedStages`. `dealer-locator-widget.html` adds `consent=named|text|ambiguous|late`
and `consentError=outside`, in light DOM and open shadow DOM.

### Milestones after a verified form submission (no contract change; request 1.51.0 and response 1.53.0 unchanged)

A live run's `fill_form` filled 6/6 required fields, passed readiness, pressed Submit once and saw
an on-screen confirmation with the form gone. The objective's later milestones ("fill out the
details of the form", "submit the form", "stop and return") were still never satisfied:
- The semantic verifier saw only the page's light-DOM chrome (a menu). Nothing of the `fill_form`
  result ever reached it.
- The run therefore kept exploring. It clicked the confirmation's own "modify" control, which
  reopened the form, then pressed its Submit again. A second lead id followed.

`src/core/verifiedSubmission.ts` closes both gaps:
- `deriveVerifiedFormSubmission` turns one `fill_form` result into a run fact (`RunState.
  verifiedFormSubmission`) only when all of these hold:
  - `formFillOutcome` is `submitted` and `submissionOutcome` is `succeeded`;
  - pre-submit readiness passed, and every detected required field was filled with none unmapped;
  - the observer's terminal state is `succeeded` with at least one on-page signal: a URL change,
    an on-screen confirmation, a success status surface, or the form replaced after an accepted
    response.
  A Submit click alone, a validation failure, an unconfirmed or cancelled outcome, and an analytics
  event alone (`virtual_page_success_event`) never qualify. Analytics is kept only as
  `analyticsCorroboration`. A business request is reported as observed or not; it is never inferred.
- `evaluateSuccessCriteria` forwards the fact to the semantic verifier for every later
  `semantic_page_match` check. The verifier prompt allows it to satisfy exactly three kinds of
  criterion: filling in a form, submitting it, and a pure stop/return instruction. Any other
  criterion is still judged on page evidence alone. The ordered milestone gate is unchanged, and
  the fact is part of the verifier's cache key.
- Termination. Once the fact exists and no required milestone is missing, the step ends the run
  as `success` with `finishReason` `objective_complete_after_verified_submission`. A later step
  in that state gets an engine-issued `stop_success` with no reasoning call.
- Duplicate-submit guard. After the fact exists, a `fill_form` decision is refused, and so is a
  click on a submit control or anything inside a form (light DOM or open shadow root;
  `isFormInteractionTarget`). The safety flag is `duplicate_submission_prevented`. Journey
  replanning and branch-return `go_back` are not attempted, so the run stops blocked.

`tests/fixtures/post-submit-journey.html` is a lead form whose confirmation offers a "Modify my
details" control. It runs in light DOM and in an open shadow root, with
`scenario=ok|reject|unconfirmed|analytics_only`.

### Failed-run black-box diagnostics (no contract change; request 1.51.0 and response 1.53.0 unchanged)

When `runTask` throws, `src/core/engine.ts` attaches an `EngineFailureContext`
(`src/types/failureDiagnostics.ts`, built by `src/diagnostics/failureContext.ts`) to the error.
`src/api/runner.ts` stores it in the run record's `errorDetails`, which
`GET /v1/tasks/:runId` returns. `errorDetails` is not schema-governed, and a successful run is
unchanged. The context always holds:
- `currentUrl` from the active surface's page (`state.activePage ?? page`) and `mainPageUrl`;
- `partialDiagnostics`: steps so far, surface adoption and return attempts, recovery and
  alternative exploration, reasoning decisions, milestone evidence and Journey Memory use;
- `pageLifecycle` (`src/diagnostics/pageLifecycle.ts`): new pages, page close/crash, context
  close, browser disconnect and surface enter/leave. Each entry has a time, a stable page id
  and the URL. A close is `closedBy: "engine"` only when `returnToParentSurface` or
  `popupCapture` marked it with `markEngineClose` first; any other close is `"external"`;
- `actionTrace` (`src/diagnostics/dispatchTrace.ts`): the active page, surface and open pages
  before and after each dispatched action. A `go_back` also records its source (reasoning
  decision, journey replanning, stop_blocked substitution, anchor hop, branch closure, branch
  return hop or other recovery). This is recorded only; selection is unchanged.

Caps: 100 lifecycle events, 50 action-trace records and 50 entries per exported list, keeping
the first and the latest entries. Text and metadata only: no screenshots, DOM, traces or
network bodies.

`NAV_FAILURE_DIAGNOSTICS_LOG=1` (default off) also writes a time-ordered timeline of these
entries to the logs (`src/diagnostics/failureTimeline.ts`). It changes logging only.

### Adopted surfaces: post-action page, closed-page guard and recovery anchors (no contract change)

`runStep` resolves `page` once at the top of the step (`state.activePage ?? params.page`) so
that observation, decision and dispatch all act on one page. Two dispatches can change the
active page within a step. A `go_back` off an adopted tab closes that tab
(`returnToParentSurface`), and a click can adopt a new tab or popup. After dispatch, the step
therefore re-derives `postActionPage`, and the branch return hop re-derives
`pageAfterReturnHop`. Post-action panel evidence, `evaluateSuccessCriteria` and the recovery
anchor observation all use that page. A milestone satisfied by a click that opens and adopts
a tab is now judged on the adopted tab in the same step. Its recovery anchor is recorded there
too, with `RecoveryAnchor.surfaceId`.

With `emptyWhenClosed`, `gatherSemanticPageSignals` returns empty, never-matching signals for a
page that is closed, or closes while it is read, instead of throwing. Errors on an open page
still throw. Milestone evaluation (`successEvaluator.ts`) opts in. Surface-relevance scoring
does not, so its handling of a popup that closes itself while being assessed is unchanged.

When recovery would retreat (the action has become `stop_blocked`) and the selected anchor was
recorded on the adopted tab the run is on now, it counts as already reached even if the
fingerprint drifted (e.g. after a scroll). A `go_back` there would close the tab and land on
the opener, never on the anchor. The reasoning layer is asked again on the current tab, which
is the existing zero-hop retry. If that retry still blocks, the next step falls back as before
(an older anchor or journey replanning). A bounded branch that closes (`stop_blocked`) while
the run is on such a tab is archived in place, with no branch-closure `go_back`, and this same
recovery decides the next action. An adopted tab that satisfied no new milestone has no anchor
of its own, so recovery still goes back to the opener to try another CTA.

### Adopted surfaces: tag step attribution (no contract change)

The GA4 and dataLayer listeners that `popupCapture.ts` attaches to a popup before the adoption
decision stamp each event with a step read through `PopupContextCaptureHandles.stepIndexSource`.
It starts as the opening click's step. On adoption, `retagPopupContextCaptureAsMain` swaps it for
the run's live step counter (`SurfaceAdoptionRequest.getRunStepIndex`, i.e.
`RunState.stepCount`, the same getter the start page's listeners use). Events fired on an
adopted tab during later steps therefore carry those steps. A popup that is captured and
closed without adoption keeps the opening step. The raw capture entries are otherwise
unchanged.

`buildAnalyticsReportingRows` adds two kinds of action marker alongside the start, `page_visits`
and `navigate` markers. Each is a `PAGE_VISIT` row whose `actionId` is
`<taskId>:action:<step>`, and the marker's evidence rows carry the same `actionId`:

- an adopted tab, at the opening click's step, using the click's `resultingUrl` and
  `resultingTitle`;
- each `fill_form` step, using that step's `currentUrl`.

Evidence is still attributed by URL first. An action marker never takes evidence from a step
before its own, because it shares its URL with the page it acted on. Evidence that matches no
marker URL (for example a confirmation page after a `fill_form` submit) falls back, as before,
to the latest marker at or before its step. A journey with no adopted tab and no `fill_form`
step gets the same rows as before. A click's `resultingTitle` is read from the active page, so
for a click that adopts a tab it is that tab's title.

### Run-end analytics timing diagnostics (no contract change)

These are diagnostics only, so it can be measured whether GA4 hits caused by a run's final action
arrive after the engine stops capturing. Capture timing is unchanged.

- `postSubmitObservation.submitClickedAt`: wall-clock time just before fill_form's Submit click.
  The observation's other timings (`confirmationDetectedAtMs`, `totalObservationMs`, ...) are
  offsets from it.
- `formPostSubmitDiagnostics.postSubmitAnalyticsCaptureStartedAt` / `...EndedAt`: the existing
  300 ms post-submit analytics capture (`contextId` `fill_form:N+1`) after a successful submit.
- `diagnostics.runTiming`: `terminalDecisionAt` (the loop's terminal decision),
  `listenersDetachedAt` (the run's GA4/dataLayer/error listeners are removed; `captures` cannot
  change after this) and `runEndedAt`. Present when the run reached the end of the loop.
- `diagnostics.postTerminalAnalyticsProbe`, only when `POST_TERMINAL_ANALYTICS_PROBE_ENABLED` is
  on and the run ended in success. After the listeners are detached, one passive request listener
  on the run's browser context records GA4 collect requests for 8 s: timestamp, ms after the
  terminal decision, event names (query and every batched body line), host/path, method, and the
  page index / whether it is the active page. It never navigates, clicks, calls the reasoning
  layer or writes to `captures`, so late hits never reach `analyticsReportingRows`. Off, it does
  nothing and adds no time.

### Terminal analytics drain (additive contract amendment)

A run that ends in success used to detach its GA4/dataLayer listeners and build the response at
once, so a hit caused by the final action but sent a little later (a form's lead/form_complete batch,
a destination page's own beacons) was lost. Right after the loop reaches a terminal success decision,
`runTask` now runs `runTerminalAnalyticsDrain` (`src/core/terminalAnalyticsDrain.ts`) before the
response and its `analyticsReportingRows` are built.

- Passive. Navigation is over: no reasoning call, click, scroll, navigation, recovery, extra step or
  milestone evaluation. It only polls `captures.ga4_network_events` and `captures.data_layer_evidence`
  (100 ms), which the run's live listeners, on the start page and every adopted surface, keep
  appending to. Timers only, so a page that closed itself meanwhile cannot break it.
- Runs only for a success terminal and only when `ga4_network_events` or `data_layer_evidence` is
  captured. Other runs are unchanged.
- It ends when 1500 ms pass with no new entry (`exitReason: quiet_window`), or at the hard cap
  (`hard_cap`): 8000 ms when the run ended after a verified form submission
  (`RunState.verifiedFormSubmission`), 3000 ms after any other successful terminal action. Not a fixed
  sleep, so a quiet page costs one quiet window (about 1.5 s).
- Entries recorded during the drain are ordinary captures. For `analyticsReportingRows` they are
  reported under the final action (the last step that is not a `stop_*` decision) as
  `<taskId>:action:<step>`, rather than falling back by URL to an earlier page marker.
  `buildAnalyticsReportingRows` takes them as `terminalDrainEvidence` for that attribution only; the
  capture entries themselves are not modified.
- `diagnostics.terminalAnalyticsDrain`: `startedAt`, `endedAt`, `durationMs`, `quietWindowMs`,
  `hardCapMs`, `exitReason`, `verifiedFormSubmission`, `ga4HitsObserved`, `dataLayerPushesObserved`.
  A capture array that is already at its bound keeps a constant length, so a new entry is detected
  by its last element changing (counted as one per poll).
- `POST_TERMINAL_ANALYTICS_PROBE_ENABLED` (above) is independent and still off by default. When on,
  the probe starts after the drain and the listeners' detachment, so it shows what still arrives
  after the drain; `runTiming.terminalDecisionAt` is stamped before the drain.

### Container-aware scrolling and measured scroll movement (`src/actions/scroll.ts`, `src/actions/index.ts`)

Reasoning only chooses the `scroll` action (and an optional `deltaY`). The engine then picks the
scroller deterministically and measures what happened:

- **Target-aware** (the action names a main-document target): walk the target's ancestors (crossing
  open shadow roots); an ancestor qualifies only if its computed `overflow-y` permits scrolling and
  `scrollHeight > clientHeight`. The nearest qualifying ancestor that can still move in the requested
  direction wins, else the nearest qualifying one, else the window (`document_fallback`). An
  unresolvable or frame-scoped target never invents a container.
- **Exploratory** (no target): the active interaction region -- an open scrollable dialog (or a
  scrollable descendant of it), else the scroller of the focused element -- else the window. An
  unrelated scrollable region elsewhere is never chosen. `containerSelectionSource` records
  `target_ancestor | active_region | document_fallback`.
- **Execution**: for a container the pointer is moved to a probe point inside it that is actually
  hit-tested to that container before `mouse.wheel`; if every probe point is covered, the container is
  scrolled programmatically (`dispatchMethod: "programmatic"`). Window scrolling keeps the previous
  behaviour.
- **Success** is measured: window `scrollY`/`documentElement.scrollTop`/`body.scrollTop` or the
  container's `scrollTop`, plus the target's bounding rect and **viewport** visibility (a DOM-visible box
  that meaningfully intersects the viewport and its clipping ancestors -- distinct from the DOM-only
  `visible` flag, which is unchanged). Movement of at least 1 px, a target moving relative to the viewport,
  or a target entering the viewport verifies the scroll. A top/bottom boundary, a non-scrollable
  scroller, a sub-threshold or zero delta yields `movementVerified: false` with a
  `movementFailureReason`; the action still reports `success: true` (it was dispatched) so run-level
  failure handling is unchanged.
- **Outcome**: a scroll whose movement is verified is `IN_PAGE_STATE_CHANGE` even when the control set
  is identical; it is `NO_OBSERVABLE_CHANGE` only when nothing moved and nothing structural changed.
- Diagnostics are `actionResult.scrollDiagnostics` (additive within 1.53.0). `fill_form` and Playwright's
  own auto-scroll are untouched.

## 32. Modal deployment (on-demand execution alternative to the always-on Render deployment)

Infrastructure-only addition, motivated by unexpected Render hosting charges: the existing
`src/api` Node HTTP server (`main.ts`/`server.ts`/`runner.ts`) stays exactly as it is and
remains fully supported for local development or any other always-on deployment. Alongside
it, `deploy/modal/modal_app.py` deploys the same engine on [Modal](https://modal.com), where
compute is consumed only while a task is actually running and scales back to zero the moment
it finishes -- no continuously running container, unlike the previous Render web service.

### What changed, and what deliberately didn't

- **No navigation/reasoning/capture/verification/reporting change.** `src/core`,
  `src/actions`, `src/observation`, `src/reasoning`, `src/safety`, and `src/capture-modules`
  are untouched. The only new engine-adjacent file is `src/cli/runSingleTask.ts`: a thin
  one-shot CLI wrapper that reads one `TaskRequest` from stdin, calls the same `runTask()`
  (`src/core/engine.ts`) the Node HTTP server already calls, and writes the resulting
  `TaskResponse` to stdout as one JSON line. `src/api/runner.ts` was deliberately left
  unmodified rather than refactored to share code with the new CLI (it is covered by a large,
  fixture-pinned test suite -- `tests/unit/runnerLaunchArgs.test.ts`,
  `tests/integration/runnerCleanup.test.ts`, `tests/integration/containerMemoryCircuitBreakerRunner.test.ts`,
  etc.) -- the small (~15-line) duplication of browser-launch/reasoning-provider setup
  between the two was judged a better trade than risking that suite for an infra-only
  change. See `tests/integration/runSingleTaskCli.test.ts` for an end-to-end test that spawns
  the real CLI subprocess against a local fixture, the same way Modal invokes it.
- **The Docker image is reused, not reinvented.** `modal_app.py` builds its container image
  via `modal.Image.from_dockerfile("Dockerfile")` against this repository's own existing
  `Dockerfile` -- the same Playwright/Chromium runtime, compiled `dist/`, and non-root
  `pwuser` that CI already builds and the Node deployment already uses.
- **Task submission/status/result contract is unchanged.** The Modal deployment's FastAPI
  web app (`modal_app.py`'s `fastapi_app`) implements `GET /v1/health`, `POST /v1/tasks`, and
  `GET /v1/tasks/:runId` with the same request/response shapes, status codes, and bearer-token
  auth as `src/api/server.ts` -- n8n's existing workflow needs only a base-URL change (see
  "Required n8n changes" below), not a schema or field change.
- **Render Valkey is replaced by `modal.Dict`, not by another always-on database.**
  `src/api/redisTaskStore.ts` (the thing actually being replaced) only ever does a per-run
  `GET`/`SET ... EX <ttl>` -- no Redis-specific data structure. A Modal `Dict`
  (`modal.Dict.from_name(...)`, a plain, persistent, cross-container key/value store native
  to Modal) represents that directly. This is the "smallest practical" substitution the
  migration asked for, not a reach for a general-purpose Redis replacement.
- **The opt-in Persistent Cross-Run Journey Memory feature (`src/core/journeyMemory/*`,
  `docs/journey-memory.md`, off by default via `JOURNEY_MEMORY_ENABLED`) is deliberately NOT
  migrated here.** Unlike the task store, it uses real Redis set semantics
  (`SADD`/`SREM`/`SMEMBERS`/`EXPIRE` for its per-domain/per-market/global indices -- see
  `src/core/journeyMemory/store.ts`) that a Modal `Dict` cannot represent atomically or
  efficiently. Flagging this rather than silently porting it (which would risk subtle
  correctness bugs in the indices) or silently reintroducing an always-on database: if
  Journey Memory is wanted on the Modal deployment, it still needs `JOURNEY_MEMORY_ENABLED=true`
  plus a reachable `REDIS_URL` -- which means *some* Redis-compatible endpoint still has to
  exist (e.g. a managed, pay-per-request Redis service), a new piece of recurring paid
  infrastructure this migration does not add on its own and that needs separate, explicit
  approval before anyone provisions it. Journey Memory stays off by default on Modal exactly
  as it already is on Render.

### Execution model

- `run_navigation_task` (a `@app.function`) runs one task per invocation, in its own
  on-demand container, by shelling out to `node dist/src/cli/runSingleTask.js` with the task
  JSON on stdin -- `MODAL_TASK_TIMEOUT_SECONDS` (default 600), `MODAL_TASK_CPU` (default 2),
  and `MODAL_TASK_MEMORY_MB` (default 2048) bound its resources; `MAX_CONCURRENT_TASKS`
  (default 1, same default and same env var name as `src/config/concurrencyConfig.ts`) caps
  how many containers can run this function at once via `max_containers`.
- `POST /v1/tasks` validates the request against `schemas/task-request.schema.json` (via
  `jsonschema`, mirroring `src/api/validation.ts`'s `ajv` validation so an invalid request
  still gets an immediate `400`, not a `202` that only fails once polled), checks an
  in-`Dict` in-flight counter against `MAX_CONCURRENT_TASKS` (returning `503` at capacity,
  matching `src/api/concurrencyLimiter.ts`'s reject-not-queue behavior), then calls
  `run_navigation_task.spawn(task)` and returns `202` immediately with `{taskId, runId,
  status: "accepted"}` -- the function call itself runs asynchronously in the background,
  exactly as `executeTaskAsync` does today, just in a separate container rather than a
  `void` promise in the same process.
- `GET /v1/tasks/:runId` looks up the run record in the `Dict` and, if not already terminal,
  non-blockingly polls the underlying `modal.FunctionCall` (`timeout=0`) -- never a
  long-running HTTP request, satisfying the "no long-running HTTP requests, use async +
  polling" requirement. A call still in flight reports `"running"`; one that has gone quiet
  past `RUN_STALE_THRESHOLD_MS` reports `"stale"`, mirroring `src/api/staleDetection.ts`;
  one whose underlying container crashed, was OOM-killed, or hit `MODAL_TASK_TIMEOUT_SECONDS`
  reports `"failed"` with the caught exception's message.

### Cost control (Phase 4)

Per Modal's published pricing (<https://modal.com/pricing>, checked 2026-12; verify current
rates before relying on this): CPU is billed at roughly $0.0000131 per physical core-second,
memory at roughly $0.00000222 per GiB-second, billed per second with a 0.125-core/128MiB
minimum, and the Starter plan (used here) has no monthly platform fee plus $30/month in
free credits. At the defaults above (2 cores, 2048MB, a journey typically completing in
well under a minute per the local fixture runs) **a single task is estimated at roughly
$0.0015–$0.01**, dominated by however many seconds the browser run actually takes --
multi-minute runs (e.g. a slow dealer-lookup flow) scale linearly with duration, not a flat
per-request charge. The idle-container cost is $0: both `run_navigation_task` and
`fastapi_app` scale to zero when nothing is in flight, which is the entire point of this
migration.

Hard cost ceilings in place:

- `max_containers` on `run_navigation_task` bounds total concurrent spend regardless of how
  many requests arrive at once.
- `timeout=MODAL_TASK_TIMEOUT_SECONDS` bounds the worst case per-task charge.
- A **workspace spend limit**, set once at <https://modal.com/settings/usage> (available on
  every plan, including Starter -- distinct from the Team/Enterprise-only "Environment
  budget" feature), is a hard monthly cap: Modal stops new workloads that would exceed it.
  **Set this before the first real deploy** -- see `deploy/modal/README.md`'s setup steps.
- No other recurring paid infrastructure is introduced by this migration. The one item that
  *would* be recurring paid infrastructure -- a managed Redis endpoint for the opt-in Journey
  Memory feature -- is explicitly not provisioned here (see above); it needs its own
  explicit approval if ever wanted.

### Required n8n changes (not applied automatically -- see below)

Only the base URL n8n's existing "Build Navigation Engine Task" node calls needs to change,
from the Render service's URL to the Modal-deployed `fastapi_app`'s URL (printed by
`modal deploy`, of the form `https://<workspace>--navigation-engine-fastapi-app.modal.run`).
Request/response bodies, the bearer-token header, task IDs, and polling behavior are all
unchanged. This migration does **not** modify the live n8n workflow -- that is a separate,
explicit step for the workflow's owner once the Modal deployment is validated.

### Known risks / open items (flagged, not resolved here)

- **Concurrency accounting across containers is best-effort, not atomic.** The in-flight
  counter lives in a `Dict` read-then-write with no cross-container lock, unlike
  `src/api/concurrencyLimiter.ts`'s single-process, no-await-between-check-and-increment
  guarantee. Acceptable risk at the conservative default (`MAX_CONCURRENT_TASKS=1`); a
  stricter guarantee (e.g. a Modal `Queue` used as a semaphore) is a follow-up, not part of
  this migration.
- **Cold starts.** Both the web endpoint and the task function can incur a cold-start delay
  (container image pull/start) after an idle period, which the previous always-on Render
  service never had. Not measured yet against this specific image's size.
- **`modal.Dict` has no native per-key TTL.** Unlike Redis's `SET ... EX`, stale run records
  are not automatically reclaimed; `TASK_RECORD_TTL_SECONDS` is read but not yet enforced by
  a reaper in `modal_app.py`. Low risk at low task volume, but worth a follow-up before high
  volume (either a scheduled Modal function that sweeps expired records, or accepting
  `Dict`'s own size limits as the practical ceiling).
- **Journey Memory on Modal** needs its own decision (separate Redis-compatible endpoint, or
  stays permanently off) -- see above. Not resolved by this migration.
- **Not validated against a real Modal deployment.** Per the migration's own instructions, no
  paid Modal call (a real `modal deploy` or `modal serve`) has been made; `deploy/modal/modal_app.py`
  has been reviewed and syntax-checked locally but not run on Modal's infrastructure. The
  Node-side CLI it shells out to (`src/cli/runSingleTask.ts`) **has** been validated
  end-to-end locally (see `tests/integration/runSingleTaskCli.test.ts`), including against
  the real local Chromium build this sandbox uses -- only the Modal-specific orchestration
  around it (the `Dict`, the `FunctionCall` polling, the FastAPI routes) is unverified against
  the real platform.
