# Repository instructions

Read and follow .github/copilot-instructions.md before working in this repository. It is the canonical shared guidance for Codex and GitHub Copilot.

## Port assignments and configuration steps

- Check for conflicting component port assignments only in the Vehicle Component Editor window.
  Do not perform port ownership checks in the parameter editor, including its inline component controls.
- Treat intermediate `.param` files as an ordered sequence. The same parameter can have different values in different steps,
  for example to run a temporary test and then restore the operating value.
  Do not reject these differences or propagate an edit to other steps to make the files agree.
- Keep safeguards against overwriting an existing parameter when renaming rows within the current step.
  A duplicate destination row is a data loss risk even when the port selection is valid.
