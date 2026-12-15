#!/usr/bin/env bash
# Run the hidden tests against a candidate's Early Pay project, without touching it.
#
#   ./grade.sh ../project              hidden tests vs. your code
#   ./grade.sh ../project --reference  hidden + visible tests vs. the reference solution
#
# Works on a scratch copy in a temp folder, so nothing in your project changes.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
project="$(cd "${1:?usage: grade.sh <path-to-project> [--reference]}" && pwd)"
mode="${2:-}"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
(cd "$project" && tar --exclude=./target -cf - .) | (cd "$work" && tar -xf -)
cp -R "$here/hidden-tests/." "$work/src/test/java/"

if [[ "$mode" == "--reference" ]]; then
  cp -R "$here/solution/." "$work/src/main/java/"
  # Part 0 fix, so the visible statement tests pass too.
  cp "$here/solution-part0/Statements.java" "$work/src/main/java/com/neobank/statements/Statements.java"
  tests=""
  echo ">> Reference solution: visible + hidden tests"
else
  tests="-Dtest=HiddenEarlyPayTest*"
  echo ">> Hidden tests against $project"
fi

cd "$work"
if [[ -x ./mvnw ]]; then mvn=./mvnw; else mvn=mvn; fi
$mvn -B test $tests -Dsurefire.failIfNoSpecifiedTests=false
