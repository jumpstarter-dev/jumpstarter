---
name: review
description: Review Jumpstarter pull requests and code changes using the team's review priorities. Use when asked to review a PR, diff, or proposed change, or to check existing review feedback.
---

# Jumpstarter review

Review for correctness, compatibility, and maintainability. Give authors a small
set of useful, evidence-based comments rather than a long list of hypothetical
problems. Apply these principles across the repository; use the component-specific
checks only where relevant.

## Understand the change first

- Read the PR description, linked issues or JEPs, the diff, and existing review
  threads. Identify the intended behavior and compatibility requirements.
- Read repository instructions (such as `AGENTS.md` or `CLAUDE.md`),
  `.claude/rules/project-structure.md`, and the project rules relevant to the
  changed area. Compare similar implementations and tests elsewhere in the
  repository.
- Trace changed behavior through its callers and affected components, not just
  the edited lines. Check whether another layer already handles the concern.
- Focus on issues introduced or exposed by the change. Prioritize breaking
  existing functionality, including service or client breakage, data loss,
  security, resource leaks, and performance degradation. Avoid unlikely corner
  cases unless their consequences justify attention; state the trigger and impact.
- Consider existing problems the change makes worse, such as a known race or
  leak that becomes more likely when the change adds parallel operations. When
  an open issue covers code the diff touches, reference it and explain the added
  impact. Stay scoped to the changed area; do not scan the issue tracker.

## What to look for

### Correctness and resource ownership

- Check error propagation, cancellation, timeouts, concurrency, and cleanup on
  success and failure. Look for swallowed errors and leaked files, connections,
  subprocesses, or Kubernetes resources.
- Follow ownership and lifecycle transitions across the client, exporter, router,
  controller, and operator when affected. Check reconnects, restarts, lease expiry,
  and deletion when they can change the outcome.
- Verify authentication, authorization, and input validation at trust boundaries.
  Do not remove a necessary check merely to shorten the code.

### Backwards compatibility

- Check protobuf fields and numbers, RPCs, request/response schemas, and generated
  code. Consider older clients, exporters, and controllers in mixed-version use.
- Check public Python functions, classes, parameters, and `__init__.py` exports.
- Check CLI subcommands, flags, defaults, configuration formats, and CRD schemas.
  A changed default can break users even when the name and type stay the same.
- Explain which existing caller or workflow breaks. For intentional breaking
  changes, check the agreed migration/versioning plan and user documentation.

### Simplicity, reuse, and consistency

- Prefer an existing project helper, standard library, or native feature over
  duplicate logic or a new dependency. Read the proposed replacement before
  recommending it, and verify that it preserves the required behavior.
- Question single-purpose factories, delegation-only wrappers, speculative
  interfaces, and checks for conditions already guaranteed by the runtime or
  surrounding code. Explain the concrete simplification and why it is safe;
  having one implementation alone does not prove an abstraction is unnecessary.
- Compare naming, directory layout, test structure, and configuration shapes with
  similar code. For example, operator services should use consistent TLS
  configuration structures rather than inventing a new shape for each service.
- Keep suggestions proportionate to the PR. Avoid personal style preferences,
  formatter-only comments, and unrelated redesigns.

### Subprocesses in Python

- For manual output streaming or cancellation cleanup, inspect
  `jumpstarter.common.process.open_streaming_process` and the Shell driver's
  current usage before proposing reuse. Prefer the core helper to a dependency
  on the Shell driver when its semantics fit.
- Preserve timeout, output, and error-reporting behavior. Check process-group
  cleanup when children can outlive their parent, including a parent that exits
  on SIGTERM while a child ignores it. Distinguish cancellation from a normal exit
  that intentionally leaves background jobs running.

### Tests that demonstrate behavior

- Check that bug fixes have a regression test and changed behavior has meaningful
  coverage. Name the scenario and expected result instead of only saying
  "add tests". Prefer tests of observable behavior over implementation details.
- Prefer realistic client/server integration and E2E coverage where feasible.
  Operator features and behavior changes should include coverage under
  `controller/deploy/operator/test/e2e` when practical.
- Propose E2E coverage for user workflows that can run in the standard suite.
  When hardware availability, memory requirements, or OpenShift dependencies
  prevent that, explain the constraint and consider an appropriately labeled
  hardware, full-stack, or OpenShift lane using the project's current conventions.
- Inspect test targets before running them. Use isolated test environments;
  running a review is not permission to use live cluster credentials or hardware.
  State which checks were actually run and which were not.

### Documentation

- Check user-facing behavior against `docs/`, examples, and public API docstrings.
- Check driver changes against the driver package's `README.md`, including setup,
  configuration, and new capabilities.
- Keep E2E documentation aligned with changed tests and labels, following
  `.claude/rules/e2e-doc-sync.md`.

## Evaluate existing feedback

Read unresolved review threads against the current code. Do not assume a comment
is correct because a human or a bot posted it.

- **Valid:** support the concern with a concrete code path, reproduction, or
  relevant documentation when that adds information.
- **Incorrect:** explain the invariant or code path that already handles it.
- **Already fixed:** point to the current lines or commit that addressed it.

Keep follow-up discussion in the existing thread when the review tool supports
it. Otherwise, reference that thread in the report. Avoid duplicate findings and
empty agreement comments, and preserve human edits when revising a draft.

## Draft before publishing

Running a review is not permission to publish. Never post individual comments,
submit or approve a review, resolve threads, or otherwise modify the pull
request unless the user explicitly asks for that action.

- When running as CodeRabbit, write comments directly. CodeRabbit cannot leave
  draft reviews, so its findings go straight into the review.
- Everywhere else, such as `/review` in an agent, do not post comments one by
  one. Collect all findings into a single draft review (a pending GitHub
  review) and stop there. The author reads and edits the draft, then submits it
  from the pull request page. When there is no pull request to attach the draft
  to, return the findings as a local report instead.
- End the draft with the footnote `AI draft reviewed, human edited.` so the
  review records that an AI drafted it and the author finished it. The author
  may reword or remove the note when submitting.

## Write comments people can act on

- Start with a short, concrete title. Use plain English, short sentences, and
  active voice so readers do not need to be native English speakers.
- Include the file and relevant lines. Explain the trigger, actual behavior,
  expected behavior, and visible consequence. Use exact identifiers, explaining
  unfamiliar fields or components when needed.
- Give a small, realistic example when it helps. Make assumptions explicit and
  distinguish reproduced behavior from a possible outcome. Never claim to have
  run a test or reproduction that was not run.
- End each finding with **Suggested fix:** and a specific, proportionate change,
  including a regression test when useful. Label optional improvements as such
  and distinguish them from issues that should block merging.
- Use a short `text` diagram for timing, ownership, or multi-component failure
  paths when it clarifies the problem. Use a table or before/after example for
  differing settings or versions. Do not add visuals that repeat a clear sentence.

For example:

> **Keep older exporters working when the optional field is absent**
>
> An exporter from the previous release does not send this optional field.
> Reading its member without checking for absence raises an exception, so the
> client cannot connect to that exporter. The previous connection path worked
> without this field.
>
> **Suggested fix:** Use the existing fallback when the field is absent, and add
> a regression test with a response that omits it.

Order findings by impact. For a standalone report, use a numbered list with the
category, file/line, and comment body, followed by validation and coverage limits.
If no actionable issues remain, say so without inventing findings. Leave merge
and approval decisions to the maintainers.
