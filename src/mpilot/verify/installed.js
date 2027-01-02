// What an install with pnpm or yarn gave each place that lists a bumped package, and which
// installed packages do not accept it (`bump.py`). Runs in the work container, through `yarn node`
// for yarn berry, so that Plug'n'Play answers where there is no `node_modules`.
'use strict';
const fs = require('node:fs');
const Module = require('node:module');
const path = require('node:path');
// npm's own, in every Node image: the rules by which all of them compare versions.
const semver = require('/usr/local/lib/node_modules/npm/node_modules/semver');

const {out, places, names} = JSON.parse(process.argv[1]);
const MAX_CONFLICTS = 50;
const root = process.cwd();
const pnp = Module.findPnpApi?.(root + path.sep);

function manifest(folder) {
  try {
    const data = JSON.parse(fs.readFileSync(path.join(folder, 'package.json'), 'utf8'));
    return data && typeof data === 'object' ? data : {};
  } catch {
    return {};
  }
}

// The folder of the `name` that code in `folder` gets, or null.
function find(name, folder) {
  if (pnp) {
    try {
      return pnp.resolveToUnqualified(name, folder + path.sep, {considerBuiltins: false});
    } catch {
      return null; // not a dependency there, or a peer nobody brings
    }
  }
  for (let at = folder; ; at = path.dirname(at)) {
    const found = path.join(at, 'node_modules', name);
    if (path.basename(at) !== 'node_modules' && fs.existsSync(path.join(found, 'package.json'))) {
      return fs.realpathSync(found); // pnpm's packages have their dependencies beside them
    }
    if (at === path.dirname(at)) return null;
  }
}

const versions = {};
for (const place of places) {
  versions[place] = {};
  for (const name of names) {
    const folder = find(name, path.join(root, place));
    if (folder) versions[place][name] = manifest(folder).version;
  }
}

const start = places.map((place) => path.join(root, place));
const ours = new Set(start);
const seen = new Set(start);
const conflicts = new Map();
for (const folder of seen) { // also goes over what is added on the way
  const data = manifest(folder);
  const wanted = new Set();
  const sections = ['dependencies', 'optionalDependencies', 'peerDependencies'];
  if (ours.has(folder)) sections.push('devDependencies');
  for (const section of sections) Object.keys(data[section] ?? {}).forEach((n) => wanted.add(n));
  for (const name of wanted) {
    const found = find(name, folder);
    if (found) seen.add(found);
    const range = data.peerDependencies?.[name];
    if (!found || ours.has(folder) || !names.includes(name) || !semver.validRange(range)) continue;
    const {version} = manifest(found);
    if (!semver.valid(version) || semver.satisfies(version, range)) continue;
    const said = `${data.name} ${data.version} wants ${name} ${range} and gets ${version}`;
    if (conflicts.size < MAX_CONFLICTS) conflicts.set(said, true);
  }
}
fs.writeFileSync(out, JSON.stringify({versions, conflicts: [...conflicts.keys()]}));
