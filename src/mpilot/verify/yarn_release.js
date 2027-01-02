// Takes yarn out of the package `node_get.js` has just downloaded (SPEC §9.3, P2-22j), if it is
// the one we know the hash of: `node -e THIS -- <JSON>`. Runs in the fetch, and runs nothing.
'use strict';
{
  const crypto = require('node:crypto');
  const fs = require('node:fs');
  const path = require('node:path');
  const zlib = require('node:zlib');

  const {url, folder, list, integrity, name} = JSON.parse(process.argv[1]);
  const WANTED = 'package/bin/yarn.js';

  const unpacked = (archive) => {
    const tar = zlib.gunzipSync(archive, {maxOutputLength: 64 * 1024 * 1024});
    for (let at = 0; at + 512 <= tar.length;) {
      const text = (from, size) => tar.toString('latin1', at + from, at + from + size).split('\0')[0];
      const size = parseInt(text(124, 12), 8) || 0;
      if (text(0, 100) === WANTED) return tar.subarray(at + 512, at + 512 + size);
      at += 512 + Math.ceil(size / 512) * 512;
    }
    throw new Error(`it has no ${WANTED}`);
  };

  try {
    const got = JSON.parse(fs.readFileSync(list, 'utf8'))[url];
    if (got.error || got.status !== 200) throw new Error(got.error ?? `answered ${got.status}`);
    const archive = fs.readFileSync(path.join(folder, got.sha256));
    const hash = `sha512-${crypto.createHash('sha512').update(archive).digest('base64')}`;
    if (hash !== integrity) throw new Error('it is not the one we know the hash of');
    const made = path.join(folder, `new-${crypto.randomBytes(8).toString('hex')}`);
    fs.writeFileSync(made, unpacked(archive));
    fs.renameSync(made, path.join(folder, `${name}.js`)); // another run may be using the old one
  } catch (error) {
    console.error(`[mpilot] yarn cannot be had from ${url}: ${error.message}`);
    process.exitCode = 1;
  }
}
