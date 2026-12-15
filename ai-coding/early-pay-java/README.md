# Early Pay, Java edition

The same round as [`../early-pay`](../early-pay) (Python), ported to Java 17 + Maven + JUnit 5 and
set up for practising with Claude Code.

- `project/`: what the candidate gets. Copy it somewhere outside this repo and open it in Claude Code
  (`cd project && claude`). It has `CLAUDE.md`, `.claude/settings.json` (lets Claude run the tests
  without asking), the Maven wrapper, and the task brief in `README.md`.
- `grading/`: rubric, reference solution, hidden tests and `grade.sh`. Keep it out of the folder you
  open in Claude Code.

Copying the project out matters: if you open this repo in Claude Code, it can read the solution.
