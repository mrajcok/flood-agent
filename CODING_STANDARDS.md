# Coding standards

Judgement calls for review. Mechanical rules live in `ruff` and `pyright` (config in `pyproject.toml`); this file holds what no tool can check.

## Async resource lifecycles

Anything that starts a subprocess or a task (a `start()`, a restart path) owns its cleanup on every exit, including the start itself being cancelled or failing: catch `BaseException`, signal stop, await the owner, re-raise. A half-started resource is reaped before the error propagates.

A lifecycle object rejects reuse: a second `start()`, or `start()` after `aclose()`, raises a clear error.

Closing an owner (the Agent, the app lifespan) cancels and awaits the work it started before releasing what that work uses.

## One test per rule

Each rule is tested once, at the deepest interface that owns it (a module's own test file, e.g. `tests/test_notebook.py` for the Notebook module). Shallower layers test only their wiring: one test that a route reaches the module and maps its errors, not the rule again through HTTP or the Agent. A test that repeats a rule already tested deeper is duplication: delete the shallower one. A change that adds tests at a new, deeper interface deletes the tests it subsumes.

## No style or layout tests

Tests assert behaviour: clicks, state, visibility, content, persistence. A change to colors, widths, positions or alignment gets no test, and a test whose only assertion is how something looks is deleted. `bounding_box` is fine for finding where to hover or click.

## Browser tests wait before reading

The page fills much of its content from scripts, after the element appears. Wait with `expect` for the content (e.g. `to_have_text`) before reading it with `inner_text()` or `text_content()`, and before asserting that text is absent.

## Comments only for what the code cannot say

A comment or docstring is prose that no tool checks. When the code changes and the comment does not, it misleads the next reader, and AI coding agents trust it over the code. So the default is no comment. Add one only when it is all of these:

- **A reason, not a description**: why the code is this way, never what it does. Clear names and code say what.
- **Outside the code's reach**: a constraint the code cannot show. Examples are a library, browser or provider quirk (name it), a measured behaviour (link the issue), a security choice (a timing-equalised check, scrypt settings), or a non-obvious invariant (what a crash leaves).
- **Unlikely to drift**: it does not list things the code also lists, such as entry kinds, settings, environment variables, columns, modules, files or token rules. A list like that is wrong as soon as someone adds one entry.
- **Said once**: a decision recorded in an ADR gets a pointer (`(ADR 0007)`), never a paraphrase.

A docstring states what the signature cannot: units, what None means, ordering, the errors raised, the caller's obligations. Leave it out when it would only restate the name.

Never write these; do this instead:

- **"Keep in sync with X"**: write a test that fails when the two disagree (`tests/test_time_picker.py`, `tests/test_cannot_run_browser.py`).
- **TODOs, "provisional", "for now"**: open an issue. A comment may link it.
- **Compatibility with old stored data**: remove the code and its comment together.
- **A comment defending a workaround with no outside cause**: fix the code instead.
- **Section banners, and labels that repeat an assertion or a line of code.**

When code changes, delete the comments it makes wrong, rather than patching them.

## ADRs describe the current state

A decision that changes an ADR rewrites that ADR in place; git holds the history. A new ADR is only for a decision no existing one covers.
