---
name: mutation-testing
description: 'Run Mutmut on native Linux or from Windows through WSL. Use for full or focused mutation runs, survivor triage, and verifying that pytest tests kill targeted mutants.'
---

# Mutation testing

Read [the repository guidance](../../copilot-instructions.md) and follow the
[pytest-testing skill](../pytest-testing/SKILL.md) when editing tests.
See [CONTRIBUTING.md](../../../CONTRIBUTING.md#mutation-testing) for the suite configuration and CI conventions.

## Windows host with WSL

From PowerShell, find your Linux distribution and open its shell. Substitute your installed distribution for `Ubuntu`.

```powershell
wsl.exe --list --verbose
git status --short --untracked-files=all
wsl.exe --distribution Ubuntu
```

Run `git status` from the Windows checkout in PowerShell and use that output as the list of changes to mirror.
Git in WSL can report many files as modified when the Windows checkout uses CRLF and the two Git installations
handle line endings differently. If the list is unexpectedly large, inspect `git ls-files --eol` and the Git
line-ending settings, including `core.autocrlf` and `core.eol`.

In the WSL shell, replace the example Windows path with your checkout's path.
Create a dedicated checkout on the WSL Linux filesystem and check out the Windows workspace's current commit.

```bash
windows_repo=$(wslpath -a 'C:\Users\you\Documents\ArduPilot\MethodicConfigurator')
revision=$(git -C "$windows_repo" rev-parse HEAD)
run_repo=$(mktemp -d "$HOME/methodic-mutmut.XXXXXX")
git clone --no-hardlinks --no-checkout -- "$windows_repo" "$run_repo"
git -C "$run_repo" switch --detach "$revision"
cd "$run_repo"
```

Copy the current working-tree versions of relevant changed and untracked source, test, configuration, and fixture files
from `$windows_repo` to the same relative paths in `$run_repo`. For example, from the run checkout:

```bash
(cd "$windows_repo" && cp --parents -- tests/test_example.py "$run_repo")
cmp -- "$windows_repo/tests/test_example.py" tests/test_example.py
```

Use the actual changed paths and check the copy of each file with `cmp`. Mirror relevant deletions and confirm those paths
are absent from the run checkout. Use the Windows workspace for intended edits and sync the inputs again before rerunning.
Continue with the shared setup and run commands from the WSL checkout's root.

## Native Linux

Open a terminal at the root of your existing Linux checkout. Local changes are already available to Mutmut.
Use that checkout for targets and tests covered by the existing configuration. Use a disposable checkout containing the same
source and test changes if the run needs temporary configuration edits. Run the shared setup and commands directly in Linux.

## Shared Linux setup

Use Linux installations of `uv` and Python 3.11 or newer with Tk support. Install `xvfb` and `xauth` through the Linux package
manager if missing. The test fixtures import PyAutoGUI during collection, so the commands below use a private virtual display.
From the run checkout's root, install the same development and mutation extras as CI.

```bash
uv venv --python "$(command -v python3)" .venv   # Only when .venv is absent.
.venv/bin/python -c 'import tkinter'
uv pip install --python .venv/bin/python --editable '.[dev,mutation]'
```

## Scope and run

- For targets already covered by `[tool.mutmut].only_mutate`, use a quoted module or function pattern. Confirm the configured
  `pytest_add_cli_args_test_selection` includes the relevant tests, including any new test file.
- For targets or tests outside the configuration, adjust `only_mutate` and `pytest_add_cli_args_test_selection` as needed in a
  disposable checkout. Include existing behavior tests for the target as well as new tests. Add any resources and
  helpers the selected tests need to `also_copy`. For example, `tests/test__main__.py` reads `USERMANUAL.md`.
  Preserve the other Mutmut settings and exclusions, and check the parsed TOML and selected paths before running.
- Use separate checkouts for concurrent runs because they write to `mutants/`. Resume with the existing state
  when the run scope and inputs are unchanged. If a copied resource changes or a test file is deleted or renamed,
  save the previous results and move the old `mutants/` directory aside before rerunning. Mutmut copies files
  into the existing tree without pruning stale paths, so a deleted test can still kill a mutant.

Run the full configured suite.

```bash
PATH="$PWD/.venv/bin:$PATH" xvfb-run -a mutmut run --max-children 2
```

For a focused run, pass a quoted module or function pattern.

```bash
PATH="$PWD/.venv/bin:$PATH" xvfb-run -a mutmut run --max-children 2 \
  'ardupilot_methodic_configurator.plugins.imu_helpers.*'
```

Mutmut checks the selected tests on unmodified code first. Check the run's exit status and resolve baseline failures
before interpreting mutant outcomes. After the run, use `.venv/bin/mutmut results --all true` to see every status.
On macOS, contributors can use the native checkout and a working desktop display in place of `xvfb-run -a`.

## Triage and verify

1. Inspect survivors with `.venv/bin/mutmut show '<mutant-name>'`, using the full name from the results.
   Document equivalent mutants with the reason their observable behavior is unchanged.
2. Extend the relevant pytest tests to cover observable behavior. When the contract requires exact exception text,
   capture the exception with `pytest.raises(ExpectedError) as exc` and compare
   `str(exc.value) == expected_message`. An unanchored `match=` can also accept a string with extra text.
3. Run the changed tests against unmodified code using the same environment, for example
   `PATH="$PWD/.venv/bin:$PATH" xvfb-run -a python -m pytest -q tests/test_example.py`.
   After strengthening an existing test, rerun with the explicit mutant name or quoted module or function pattern.
   Save the previous results and move `mutants/` aside before a full rerun, or before a focused rerun if the edited
   test now reaches a function it did not call before. Mutmut can reuse the cached function-to-test map for an
   existing test ID and omit that test even when you explicitly rerun the mutant.
   Mutmut 3.8.1's Git-backed cache check can miss edits to files directly under `tests/` because it filters changed
   hashes against `tests/**/*.py`. Inspect `.venv/bin/mutmut results --all true` again.
4. Account for every targeted mutant. Confirm that the run succeeded, the scope produced mutants,
   and each targeted mutant was killed or reviewed and documented as equivalent.
   Report remaining survivors, unchecked and unassociated mutants, timeouts, and crashes separately.
   Treat these outcomes as unresolved and report the scope of the run.
