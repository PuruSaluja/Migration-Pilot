#!/usr/bin/env bash
# Records `jest --showConfig` output in tests/fixtures/show_config/ (P2-15b) by running real
# jest in the sandbox image. Each sample project is written to a temp directory, jest is
# installed into it with network (this script only; the recordings run with --network none, as
# in the work container), and the project is mounted at /workspace. The command is the one
# `show_config_invocation` builds: `npm test -- --showConfig`.
#
#   scripts/record-show-config.sh             # needs mpilot/node:22
#
# For each case: <case>.out, <case>.err, <case>.exit, and <case>.paths, the files a host walk
# of the base tree would list (no node_modules; for `untracked`, not the generated build/ file).
set -euo pipefail

JEST=29.7.0
OUT="$(cd "$(dirname "$0")/.." && pwd)/tests/fixtures/show_config"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$OUT"
U="$(id -u):$(id -g)"
CASES="dynamic projects preset noise broken untracked"

pkg() { # $1: case, $2: test script
  printf '{"name":"sc-%s","version":"1.0.0","private":true,"scripts":{"test":"%s"}}\n' "$1" "$2" \
      > "$WORK/$1/package.json"
}
for c in $CASES; do mkdir -p "$WORK/$c/tests"; echo "test('x', () => {});" > "$WORK/$c/tests/x.test.js"; done

# dynamic: a config the static scan cannot read (setupFiles from readdirSync), a non-standard
# name passed with -c, and every option that loads code from the repo.
d="$WORK/dynamic"; mkdir -p "$d/config" "$d/setup" "$d/tools"
pkg dynamic "jest -c config/unit.jest.js"
cat > "$d/config/unit.jest.js" <<'EOF'
const fs = require('fs');
const path = require('path');
const dir = path.join(__dirname, '..', 'setup');
module.exports = {
  rootDir: '..',
  setupFiles: fs.readdirSync(dir).map((f) => path.join(dir, f)),
  setupFilesAfterEnv: ['<rootDir>/tools/after-env.js'],
  globalSetup: '<rootDir>/tools/global-setup.js',
  globalTeardown: '<rootDir>/tools/global-teardown.js',
  testEnvironment: '<rootDir>/tools/env.js',
  snapshotResolver: '<rootDir>/tools/snap-resolver.js',
  testSequencer: '<rootDir>/tools/sequencer.js',
  transform: { '^.+\\.js$': '<rootDir>/tools/transform.js' },
  snapshotSerializers: ['<rootDir>/tools/serializer.js'],
  testResultsProcessor: '<rootDir>/tools/processor.js',
  reporters: ['default', '<rootDir>/tools/reporter.js'],
  filter: '<rootDir>/tools/filter.js',
  moduleNameMapper: { '^@/(.*)$': '<rootDir>/src/$1' },
};
EOF
echo "" > "$d/setup/one.js"; echo "" > "$d/setup/two.js"; echo "" > "$d/tools/after-env.js"
echo "module.exports = async () => {};" > "$d/tools/global-setup.js"
echo "module.exports = async () => {};" > "$d/tools/global-teardown.js"
echo "module.exports = require('jest-environment-node').TestEnvironment;" > "$d/tools/env.js"
cat > "$d/tools/snap-resolver.js" <<'EOF'
module.exports = {
  resolveSnapshotPath: (t, e) => t + e,
  resolveTestPath: (s, e) => s.slice(0, -e.length),
  testPathForConsistencyCheck: 'some/x.test.js',
};
EOF
echo "module.exports = require('@jest/test-sequencer').default;" > "$d/tools/sequencer.js"
echo "module.exports = { process: (src) => ({ code: src }) };" > "$d/tools/transform.js"
echo "module.exports = { test: () => false, serialize: () => '' };" > "$d/tools/serializer.js"
echo "module.exports = (r) => r;" > "$d/tools/processor.js"
echo "module.exports = class { onRunComplete() {} };" > "$d/tools/reporter.js"
echo "module.exports = async (t) => ({ filtered: t.map((test) => ({ test })) });" > "$d/tools/filter.js"

# projects: an inline project, a config with a non-standard name, and a glob over packages.
# The root's own setupFiles are ignored by jest once projects are set.
d="$WORK/projects"; mkdir -p "$d/packages/a" "$d/libs/b"
pkg projects "jest"
cat > "$d/jest.config.js" <<'EOF'
module.exports = {
  setupFiles: ['<rootDir>/root-setup.js'],
  projects: [
    { displayName: 'unit', setupFilesAfterEnv: ['<rootDir>/unit-after.js'] },
    '<rootDir>/packages/a/jest.custom.js',
    '<rootDir>/libs/*',
  ],
};
EOF
echo "" > "$d/root-setup.js"; echo "" > "$d/unit-after.js"
echo "module.exports = { displayName: 'a', setupFiles: ['<rootDir>/a-setup.js'] };" \
    > "$d/packages/a/jest.custom.js"
echo "" > "$d/packages/a/a-setup.js"
echo "module.exports = { displayName: 'b', globalSetup: '<rootDir>/b-global.js' };" \
    > "$d/libs/b/jest.config.js"
echo "module.exports = async () => {};" > "$d/libs/b/b-global.js"
echo "test('b', () => {});" > "$d/libs/b/b.test.js"

# preset: package.json `jest` with a local preset (jest loads a relative preset as a module
# path, not as `<dir>/jest-preset`).
d="$WORK/preset"; mkdir -p "$d/tools"
printf '{"name":"sc-preset","version":"1.0.0","private":true,"scripts":{"test":"jest"},"jest":{"preset":"./tools/my-preset.js"}}\n' \
    > "$d/package.json"
echo "module.exports = { setupFilesAfterEnv: ['<rootDir>/preset-after.js'] };" \
    > "$d/tools/my-preset.js"
echo "" > "$d/preset-after.js"

# noise: the config prints a document shaped like jest's own before jest prints the real one.
d="$WORK/noise"
pkg noise "jest"
cat > "$d/jest.config.js" <<'EOF'
console.log(JSON.stringify({ configs: [], globalConfig: {}, version: '0.0.0' }, null, 2));
module.exports = { setupFiles: ['<rootDir>/noise-setup.js'] };
EOF
echo "" > "$d/noise-setup.js"

# broken: a setup file that does not exist; jest refuses the config.
d="$WORK/broken"
pkg broken "jest"
echo "module.exports = { setupFiles: ['<rootDir>/missing.js'] };" > "$d/jest.config.js"

# untracked: a setup file that exists at run time but is not in the base tree (generated).
d="$WORK/untracked"; mkdir -p "$d/build"
pkg untracked "jest"
echo "module.exports = { setupFiles: ['<rootDir>/build/setup.js'] };" > "$d/jest.config.js"
echo "" > "$d/build/setup.js"

# ------------------------------------------------------------------ install (network)
for c in $CASES; do
  docker run --rm -u "$U" -e HOME=/tmp -v "$WORK/$c":/workspace -w /workspace mpilot/node:22 \
      npm install -s --no-audit --no-fund --save-dev "jest@$JEST" >/dev/null
done

# ------------------------------------------------------------------ record (no network)
for c in $CASES; do
  set +e
  docker run --rm --network none -u "$U" -e HOME=/tmp -e CI=true \
      -v "$WORK/$c":/workspace -w /workspace mpilot/node:22 \
      sh -c 'npm test -- --showConfig' > "$OUT/$c.out" 2> "$OUT/$c.err"
  echo $? > "$OUT/$c.exit"
  set -e
  (cd "$WORK/$c" && find . -type f -not -path './node_modules/*' -not -path './build/*' \
      | sed 's|^\./||' | sort) > "$OUT/$c.paths"
done
echo "recorded: $CASES -> $OUT"
