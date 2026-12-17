# Guidelines

## Documentation

- Use clear, concise language
- Include practical examples
- Break up text with headers, lists, and code blocks
- Target both beginners and advanced users
- For third-party tools (`pytest`, `kubectl`, `cert-manager`, etc.), link to the
  official documentation on first mention rather than defining them inline
- The [glossary](../glossary.md) is reserved for Jumpstarter-specific terms only
  (entities, concepts, CLI commands). Do not add well-known industry terms or
  third-party project names to it
- Use ASCII hyphens (`-`) instead of en-dash or em-dash characters

## AI Assistants

This project accepts contributions from AI assistants, although you should be
careful when creating code from AI assistants, and figure out if the code you
are submitting could infringe any licensing, for example, reusing code from
other incompatible GPL licenses, you should do your due diligence.

### Cursor AI

This project includes cursor rules to help Cursor AI understand our codebase
and development patterns. When working with Cursor AI:

- **{term}`Driver` Creation**: If asked to create a new driver, Cursor will guide you
  through the process using our `create_driver.sh` script
- **Code Style**: Cursor will follow our established patterns and conventions
- **Testing**: Cursor will remind you to add tests and run our test suite

The cursor rules are located in `.cursor/rules/` directory, with specific
guidance for driver creation in `.cursor/rules/creating-new-drivers.mdc`.

### Claude Code

This project also includes Claude Code configuration in the `.claude/`
directory. When working with Claude Code:

- **Project Rules**: The `.claude/rules/` directory contains rules for project
  structure, driver creation, {term}`operator` releases, the {term}`JEP` process,
  the documentation demo recording, and keeping `e2e/README.md` in sync with
  the E2E tests. Claude Code loads these automatically.
- **Skills**: The `.claude/skills/` directory provides `/propose-jep` to draft
  a new JEP, `/release` to guide a Jumpstarter release, and `/review` to review
  changes using the team's shared review principles.
- **CLAUDE.md**: The root `CLAUDE.md` provides project-level instructions
  including key commands for testing (`make -C python pkg-test-<package_name>`),
  linting (`make -C python lint-fix`), and type checking
  (`make -C python pkg-ty-<package_name>`).
- **Code Style**: Claude Code follows TDD practices - writing failing tests
  first, then minimal implementation code.
- **Driver Creation**: When asked to create a new driver, Claude Code follows
  the guidelines in `.claude/rules/creating-new-drivers.md`.

## Code reviews

The shared [review skill](https://github.com/jumpstarter-dev/jumpstarter/blob/main/.agents/skills/review/SKILL.md)
is the source of truth for our review priorities and comment style. It covers
correctness, backwards compatibility, simplicity and reuse, consistency, tests,
documentation, and checking existing review feedback against the current code.
Comments should explain a concrete problem and a proportionate fix in plain
English.

Shared Agent Skills live in `.agents/skills/` so agents that support that directory
can discover them directly. With other assistants, ask them to read
`.agents/skills/review/SKILL.md` and apply it to the diff. Claude Code's
`.claude/skills/review/SKILL.md` is a symlink to the shared file, so `/review` works
with a PR number, URL, or description of the changes without duplicating guidance.
Human reviewers can use the same checklist. Checkout,
authentication, and publishing reviews are handled by the reviewer's tool;
the skill describes how to evaluate changes.

### CodeRabbit

[CodeRabbit code guidelines](https://docs.coderabbit.ai/knowledge-base/code-guidelines)
support repository Agent Skills directly. Our `.coderabbit.yaml` explicitly maps
the same skill to all repository files through
`knowledge_base.code_guidelines.filePatterns`, with `applyTo: "**"`. CodeRabbit
uses its content as review criteria; it does not run an interactive `/review`
session. Edit the skill to change the shared guidance rather than copying rules
into CodeRabbit path instructions.

The configuration enables code guidelines and review details, and uses
`inheritance: true` to inherit other settings from the applicable CodeRabbit
configuration layers. CodeRabbit must be installed and enabled for the repository.

To verify a review used the skill, expand **Review details** (or **Recent review
details**) in CodeRabbit's review or walkthrough, then **Additional context used**
and **Code guidelines**. Look for `.agents/skills/review/SKILL.md`, labeled
`configured`. If it is missing, check the effective configuration and any skipped
guideline sources. This confirms the guidance reached the review; maintainers
should still assess the quality of the resulting comments. Fork PRs use the target
branch's configuration, so validate adoption there after this configuration lands.
