#!/usr/local/bin/node
// The `yarn` of the sandbox (SPEC §9.3, P2-22j). A project without a `yarnPath` expects corepack
// to download the yarn it names. Here the fetch has put that one into the package cache, checked
// against our list of hashes (`fetch_yarn.py`); this starts it, for the install and for every
// later command. In any other project it starts yarn 1, which hands over to a `yarnPath` itself.
'use strict';
const fs = require('node:fs');
const path = require('node:path');

const RELEASES = '/cache/yarn-berry/mpilot-releases';
const CLASSIC = '/opt/yarn-v1.22.22/bin/yarn.js';

const read = (...parts) => {
  try {
    return fs.readFileSync(path.join(...parts), 'utf8');
  } catch {
    return null;
  }
};

// Only a key of the file itself counts, not one further in.
const hasItsOwn = (settings) => {
  if (!settings.trimStart().startsWith('{')) return /^["']?yarnPath["']?\s*:/m.test(settings);
  try {
    return 'yarnPath' in JSON.parse(settings);
  } catch {
    return /\byarnPath["']?\s*:/.test(settings);
  }
};

// The name the fetch gave it, or null. Keep in step with `_asked` in `fetch_yarn.py`.
const wanted = () => {
  let berry = false;
  for (let folder = process.cwd(); ; folder = path.dirname(folder)) {
    const settings = read(folder, '.yarnrc.yml');
    if (settings !== null && hasItsOwn(settings)) return null;
    let field;
    try {
      field = JSON.parse(read(folder, 'package.json'))?.packageManager;
    } catch {
      // No manifest, or one that yarn will complain about.
    }
    const named = /^yarn@(\d{1,3})((?:\.[0-9A-Za-z-]{1,40}){0,8})(?:\+|$)/.exec(field);
    if (named) return Number(named[1]) < 2 ? null : named[1] + named[2];
    berry ||= settings !== null || /^__metadata:/m.test(read(folder, 'yarn.lock') ?? '');
    if (folder === path.dirname(folder)) return berry ? 'default' : null;
  }
};

const name = wanted();
const release = name && path.join(RELEASES, `${name}.js`);
if (release && !fs.existsSync(release)) {
  // Not yarn 1 instead: it would write a lockfile of its own.
  const which = name === 'default' ? 'the yarn of this project' : `yarn ${name}`;
  console.error(`[mpilot] ${which} was not fetched, and there is no network`);
  process.exitCode = 1;
} else {
  // Yarn has its scripts start `yarn` as this again.
  process.argv[1] = release || CLASSIC;
  require(process.argv[1]);
}
