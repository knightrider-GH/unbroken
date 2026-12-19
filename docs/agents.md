# Using unbroken with coding agents and CI

The idea is simple: an agent can change as much code as it likes, as long as the requests you recorded still
behave the same, or it tells you which ones don't and why.

## Claude Code

```bash
unbroken hook install            # just you: .claude/settings.local.json
unbroken hook install --shared   # everyone on the project: .claude/settings.json
```

This adds a [Stop hook](https://code.claude.com/docs/en/hooks). When Claude is about to end its turn,
unbroken replays your tapes:

- **Nothing changed:** the hook exits quietly and Claude finishes.
- **Behaviour changed:** the hook exits with code 2 and prints a report meant for the agent. Claude Code
  hands that report back to Claude, which fixes the regression or explains to you why the change is intended.
- **It already blocked once this turn** (`stop_hook_active`): the hook steps aside, so it can never loop.

It also remembers a fingerprint of your project after a clean check and skips the replay when no file has
changed since, so conversations that don't touch code aren't slowed down.

The personal hook calls the Python that installed unbroken directly, so it works even if your virtual
environment isn't active in Claude's shell. The shared hook runs plain `unbroken check --hook` and expects
`unbroken` on the `PATH`.

Remove it with `unbroken hook uninstall` (add `--shared` for the shared one).

## Other agents

Most agents read an instructions file. Add something like this to `AGENTS.md`, `.cursor/rules`,
`CONVENTIONS.md` or wherever yours looks:

```markdown
## Backend behaviour

This project records how its API behaves with [unbroken](https://github.com/knightrider-GH/unbroken).

- After changing backend code, run `unbroken check --format agent`.
- If it reports changes you didn't intend, fix the code.
- If a change is intended, tell me what changed and why; I'll run `unbroken approve`.
- Never edit or delete files in `.unbroken/`.
- To protect a new endpoint, record a tape for it:
  `unbroken record <name> --run "<command that calls the endpoint using $UNBROKEN_URL>"`.
```

`--format agent` is plain text that names each request, what changed, and what to do next.
`--format json` has everything, if you're building tooling around it.

## GitHub Actions

The repository is also a GitHub Action. Install your app's dependencies first, then:

```yaml
name: behaviour
on: [pull_request]

jobs:
  unbroken:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -r requirements.txt
      - uses: knightrider-GH/unbroken@v1
```

Inputs:

| Input | Default | |
|---|---|---|
| `version` | latest | unbroken version to install, e.g. `1.0.0` |
| `tapes` | all | Space-separated tape names |
| `working-directory` | `.` | Folder containing the settings |
| `extras` | | Extras to install, e.g. `asgi,sql` |

When behaviour changed, the job fails and the run's summary page shows the same report as
`unbroken check --format markdown`.

Without the action, it's two lines:

```yaml
- run: pip install unbroken
- run: unbroken check
```

`unbroken check` writes its markdown summary to `$GITHUB_STEP_SUMMARY` automatically when it's set.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Every tape behaves as recorded |
| `1` | Behaviour changed |
| `2` | A tape couldn't be checked (the app didn't import, a replay timed out, a setup problem) |

## pytest

If you'd rather have it as a test:

```python
import unbroken

def test_api_behaviour_is_unchanged():
    report = unbroken.check()
    assert report.ok, report.text()
```
