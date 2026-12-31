// Downloads files for `downloads.py`, in a fetch (SPEC §9.3): `node -e THIS -- <JSON>`, with the
// addresses, the hosts it may go to, and where to put the files (each named after its SHA-256)
// and the list of them. Plain GETs through the proxy: nothing is run or unpacked, and nothing a
// script said is sent but the address.
'use strict';
{
  const crypto = require('node:crypto');
  const fs = require('node:fs');
  const http = require('node:http');
  const https = require('node:https');
  const path = require('node:path');
  const tls = require('node:tls');

  const {urls, hosts, folder, list, maxBytes, maxTotal} = JSON.parse(process.argv[1]);
  const IDLE_MS = 60000;
  const DAY_MS = 24 * 60 * 60 * 1000;
  let total = 0;
  const proxy = new URL(process.env.HTTPS_PROXY);

  const tunnel = (host) => new Promise((resolve, reject) => {
    const target = `${host}:443`;
    const options = {host: proxy.hostname, port: proxy.port, method: 'CONNECT', path: target};
    const request = http.request({...options, headers: {host: target}, timeout: IDLE_MS});
    request.on('timeout', () => request.destroy(new Error('the proxy does not answer')));
    request.on('error', reject);
    request.on('connect', (response, socket) => {
      if (response.statusCode === 200) return resolve(socket);
      socket.destroy();
      return reject(new Error(`${host} cannot be reached (${response.statusCode})`));
    });
    request.end();
  });

  const answer = async (url) => {
    const socket = await tunnel(url.hostname);
    return new Promise((resolve, reject) => {
      const createConnection = () => tls.connect({socket, servername: url.hostname});
      const headers = {'user-agent': 'node', accept: '*/*'};
      // Without an agent Node would take the port of http, and name it in the Host header.
      const options = {createConnection, defaultPort: 443, headers, timeout: IDLE_MS};
      const request = https.get(url, options, resolve);
      request.on('timeout', () => request.destroy(new Error('nothing came')));
      request.on('error', reject);
    });
  };

  const save = async (response) => {
    const made = path.join(folder, `new-${crypto.randomBytes(8).toString('hex')}`);
    const digest = crypto.createHash('sha256');
    const file = await fs.promises.open(made, 'wx');
    try {
      let size = 0;
      for await (const block of response) {
        size += block.length;
        total += block.length;
        if (size > maxBytes) throw new Error(`larger than ${maxBytes} bytes`);
        if (total > maxTotal) throw new Error(`more than ${maxTotal} bytes in all`);
        digest.update(block);
        await file.writeFile(block);
      }
      if (!response.complete) throw new Error('broken off');
    } catch (error) {
      await fs.promises.rm(made, {force: true});
      throw error;
    } finally {
      await file.close();
    }
    const sha256 = digest.digest('hex');
    await fs.promises.rename(made, path.join(folder, sha256));
    return sha256;
  };

  const get = async (first) => {
    let url = new URL(first);
    for (let hop = 0; hop < 6; hop += 1) {
      if (url.protocol !== 'https:' || url.port || !hosts.includes(url.hostname)) {
        throw new Error(`leads to ${url.origin}, which is not allowed`);
      }
      const response = await answer(url);
      const {statusCode: status, headers} = response;
      if ([301, 302, 303, 307, 308].includes(status) && headers.location) {
        response.destroy();
        url = new URL(headers.location, url);
      } else if (status === 200 || status === 404) {
        return {status, type: (headers['content-type'] ?? '').slice(0, 200), sha256: await save(response)};
      } else {
        response.destroy();
        throw new Error(`answered ${status}`);
      }
    }
    throw new Error('too many redirects');
  };

  (async () => {
    fs.mkdirSync(folder, {recursive: true});
    // What a fetch that was killed has left. Another run may be busy with a newer one.
    for (const name of fs.readdirSync(folder)) {
      const file = path.join(folder, name);
      if (name.startsWith('new-') &&
          fs.lstatSync(file, {throwIfNoEntry: false})?.mtimeMs < Date.now() - DAY_MS) {
        fs.rmSync(file, {force: true});
      }
    }
    const found = {};
    for (const url of urls) {
      try {
        found[url] = await get(url);
      } catch (error) {
        found[url] = {error: error.message};
      }
    }
    fs.writeFileSync(list, JSON.stringify(found));
  })();
}
