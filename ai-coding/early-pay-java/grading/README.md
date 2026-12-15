# Early Pay (Java): grading pack

**Spoilers.** Keep this folder away from the project you practise in, so Claude Code can't read it.

```
INTERVIEWER.md          timeline, rubric, traps, follow-up questions
SOLUTION.md             how the reference solution works and why
solution/               reference EarlyPayService.java
solution-part0/         the Part 0 fix (Statements.java)
hidden-tests/           HiddenEarlyPayTest.java: 21 edge cases a strong submission handles unprompted
grade.sh                runs the hidden tests against a project, on a scratch copy
```

After your 60 minutes of building:

```bash
./grade.sh /path/to/early-pay-java              # hidden tests vs. your code
./grade.sh /path/to/early-pay-java --reference  # sanity check: reference passes 61/61
```

`grade.sh` copies your project to a temp folder, drops the hidden tests in, and runs Maven there.
Your project isn't changed. It needs bash (macOS, Linux, or WSL / Git Bash on Windows).
