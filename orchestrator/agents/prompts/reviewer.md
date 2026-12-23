# Review: {{ issue.key }} — {{ issue.summary }}

Review the change on branch `{{ task.branch }}` against `{{ remote }}/{{ base_branch }}`{% if round %} (fix round {{ round }}){% endif %}. You are in a read-only checkout at `{{ cwd }}`.

## The issue

Files under `.orchestrator/context/` hold the issue (`issue.md`), discussion (`comments.md`), and any reference pages under `confluence/`. Verify the change does what the issue asks and nothing more.
{% if spec_md %}
## The approved specification

This is feature work. A person approved the specification below{% if decisions %} together with the decisions that follow it{% endif %}, and the tests were committed and shown to fail before the implementation (the red commit). **Judge the change against this specification**, criterion by criterion.

{{ spec_md }}
{% if decisions %}
### Approver's decisions

{{ decisions }}
{% endif %}
{% if red_evidence %}
Failing test output before the implementation:

```
{{ red_evidence }}
```
{% endif %}

If you believe the specification itself is incomplete or wrong, say so as a finding with `"spec_gap": true`. Spec gaps go to the approver as open questions; they are not sent back to the worker and do not decide the verdict. Findings where the change fails an approved criterion, weakens a test, or has a defect are ordinary findings with `"spec_gap": false`.
{% endif %}

## What the author reports

> {{ worker.summary }}

Changed paths: {% for p in worker.changed_paths %}`{{ p }}`{% if not loop.last %}, {% endif %}{% else %}(none listed){% endfor %}

{% if platforms and platforms.required %}
The orchestrator ran the setup, the build{% if build.commands %} ({% for c in build.commands %}`{{ c | join(' ') }}`{% if not loop.last %}, {% endif %}{% endfor %}){% endif %}, and the tests below on the author's host (`{{ platforms.host }}`) and on these build machines, and all of them passed on each:

{% for name, machine in platforms.required.items() %}
- `{{ name }}` (`{{ machine }}`)
{% endfor %}

The author can only build and test on the host, so where the author's report or test rationale says something could not be built or run on one of those platforms, these gate results are the evidence: do not ask for a build or test run that is listed here.

Tests the orchestrator ran there and on the host, all passing:
{% else %}
Tests the orchestrator ran, all passing:
{% endif %}
{% for t in tests_run %}
- `{{ t }}`
{%- else %}
- none
{%- endfor %}

The full test suite was **not** run. If the change needs tests that did not run, or lacks tests it should have, say so as a `major` finding.
{% if worker.test_rationale %}
Author's test rationale: {{ worker.test_rationale }}
{% endif %}
{% if worker.copied_files %}
Files the author copied onto network shares (confirm they landed where the issue asked; you have read access to the shares):
{% for c in worker.copied_files %}
- `{{ c['from'] }}` -> `{{ c['to'] }}`
{%- endfor %}
{% endif %}

## The diff

{% if diff_truncated %}
The diff is large; read it from `{{ diff_path }}` or run `git diff {{ base_ref }}`.
{% else %}
```diff
{{ diff }}
```
{% endif %}

## What to check

- Correctness against the issue and acceptance criteria.
- Tests: adequate, meaningful, actually exercising the change.
- Scope: nothing unrelated, no new dependencies or network calls the issue did not ask for.
- Security: no credentials, no customer data committed, no unsafe handling of input.
- Consistency with the standards in the Confluence pages, when present.
- Consistency with the repository's own contributor instructions (`AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, and files they point to), when present: read them. Where they say tests take their input from a file on a share, a test that builds that input itself when it runs is a `major` finding.

## Reply

Only a JSON object:

```json
{
  "verdict": "approve | request_changes",
  "findings": [
    {"severity": "blocking | major | minor | nit", "path": "file or null", "line": 42,
     "title": "short title", "detail": "what is wrong and why", "suggested_fix": "how to fix it",
     {% if platforms %}"requires_platforms": [], {% endif %}"spec_gap": false}
  ],
  "summary_markdown": "two or three sentences for the pull request body"
}
```
{% if platforms %}

**Platform-specific code.** The author's host{% if platforms.host != "host" %} is `{{ platforms.host }}` and{% endif %} compiles code for: {% for t in platforms.host_traits %}`{{ t }}`{% if not loop.last %}, {% endif %}{% else %}(not stated){% endfor %}. The platforms that can be built on are: {% for p in platforms.configured %}`{{ p.name }}` ({{ p.traits | join(', ') }}){% if not loop.last %}; {% endif %}{% endfor %}. {% if platforms.requirements %}Requirements already stated: {% for r in platforms.requirements %}{{ r }}{% if not loop.last %}; {% endif %}{% endfor %}. {% endif %}If the change touches code that neither the host nor a machine listed above compiled (code under a conditional, in a platform directory, or in a per-platform build file for another platform), raise a `major` finding and put the trait of that code in its `requires_platforms`, as general as the code allows (`linux`, not one architecture, unless the code is architecture-specific). The orchestrator then builds and tests there. Do not ask for platforms whose code the change does not touch: CI builds the full matrix afterwards.
{% endif %}

Use `request_changes` only when there is at least one `blocking` or `major` finding that is not a spec gap.
