{% if platforms %}
## Platforms

You build and test on this host only{% if platforms.host != "host" %}, which is `{{ platforms.host }}`{% endif %}{% if platforms.host_traits %} (it compiles code for: {% for t in platforms.host_traits %}`{{ t }}`{% if not loop.last %}, {% endif %}{% endfor %}){% endif %}. The product is cross-platform, and code this host does not compile or execute must be built and tested on a platform that does before the pull request opens. You cannot reach those machines; the orchestrator runs the same build and test gates there once you tell it which are needed, and any failure comes back to you with its log, its paths rewritten to this worktree.

The platforms it can build on, each with the traits of the code it compiles:

{% for p in platforms.configured %}
- `{{ p.name }}`{% if p.is_host %} (this host){% endif %}: {% for t in p.traits %}`{{ t }}`{% if not loop.last %}, {% endif %}{% else %}no other traits{% endfor %}{% if p.aliases %}; also called {{ p.aliases | join(', ') }}{% endif %}{% if p.machine %}; **already building this task**{% endif %}

{% endfor %}

Decide what is needed by examining the code, not by the issue's label:

- For each file you change, and each code path the bug runs through, find what selects that code: a preprocessor conditional, a platform directory, a per-platform build file, a runtime check of the operating system.
- **Code this host compiles and runs needs nothing more.** That covers shared code and code specific to this host's platform. CI builds it on every other platform afterwards; do not ask for those builds.
- **Code this host does not compile or execute is a requirement.** State it with the most general trait the code allows: code under `#ifdef __linux__` is `linux`, not one Linux architecture; code for every non-Windows system is `unix`; name an architecture (`linux+armv8`) only for code that is specific to it. One machine with that trait will build it.
- An issue reported on one platform tells you where to look. If the code path involved is shared and the problem reproduces here, there is no requirement. If the path goes through code this host does not execute, that code's trait is the requirement; not reproducing here is then expected, and is not a reason to block.
- Building here is still worthwhile for catching compile errors in shared code. Never report code as verified on a platform you did not build it on: state the requirement and the orchestrator verifies it.
- Refer to test inputs the way the existing tests do (relative to the test data root they already use), never by a path that exists only on this host: the same tests run on the other machines.

List every requirement in `platform_requirements` in your reply, each with the file and the conditional it comes from. Leave the list empty when the change is all shared code or code for this host.
{% if platforms.requirements %}

Requirements already stated for this task (they stay; add to them if the change now touches more):

{% for r in platforms.requirements %}
- {{ r }}
{% endfor %}
{% endif %}
{% if platforms.waived %}

The operator decided to go on without building: {{ platforms.waived | join(', ') }}. Do not block on those.
{% endif %}
{% endif %}
