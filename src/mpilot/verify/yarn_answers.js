// What the npm registry answered in a fetch, for an install without a network (SPEC §9.3).
// `fetch_yarn.py` puts this file in front of yarn (2 to 4), which asks everything through
// `https.request`. In the fetch each answer is kept (MPILOT_KEEP=1), in the install it is given
// again. Yarn's own cache would not do: each version of yarn has its own format for it.
//
// Yarn gets a real HTTP answer, from a server in its own process at a socket in a new folder.
'use strict';
if (process.env.MPILOT_CACHE) { // a tool may start Node with other variables
  const crypto = require('node:crypto');
  const fs = require('node:fs');
  const http = require('node:http');
  const https = require('node:https');
  const net = require('node:net');
  const os = require('node:os');
  const path = require('node:path');

  const HOSTS = ['registry.npmjs.org', 'registry.yarnpkg.com'];
  const IDLE_MS = 60000; // yarn's own limit is for this too, but it only sees our server
  const HEADERS = ['content-type', 'content-encoding', 'location'];
  const folder = path.join(process.env.MPILOT_CACHE, 'mpilot-answers');
  // What one fetch was told, a line of JSON for each answer: several runs share the cache.
  const index = path.join(folder, `fetch-${process.env.MPILOT_ANSWERS}`);
  const keeping = process.env.MPILOT_KEEP === '1';
  const send = https.request;
  const random = () => crypto.randomBytes(8).toString('hex');

  // The file with this content, if it is still what it was.
  const intact = async (name) => {
    const file = path.join(folder, name);
    if (!/^[0-9a-f]{64}$/.test(name) || !fs.existsSync(file)) return null;
    const digest = crypto.createHash('sha256');
    for await (const block of fs.createReadStream(file)) digest.update(block);
    return digest.digest('hex') === name ? file : null;
  };

  let known;
  const kept = (asked) => {
    if (!known) {
      const text = fs.existsSync(index) ? fs.readFileSync(index, 'utf8') : '';
      const lines = text.split('\n').filter(Boolean).map((line) => JSON.parse(line));
      known = new Map(lines.map((about) => [about.asked, about]));
    }
    return known.get(asked);
  };

  // The content goes to a file named after its hash, in pieces: it can be large.
  const download = (url, options) => new Promise((resolve, reject) => {
    const request = send(url, options);
    let timer;
    const alive = () => {
      clearTimeout(timer);
      timer = setTimeout(() => request.destroy(new Error(`nothing came: ${url}`)), IDLE_MS);
    };
    alive();
    request.on('error', (error) => {
      clearTimeout(timer);
      reject(error);
    });
    request.on('response', (response) => {
      const made = path.join(folder, `new-${random()}`);
      const digest = crypto.createHash('sha256');
      const file = fs.createWriteStream(made, {flags: 'wx'});
      const failed = (error) => {
        clearTimeout(timer);
        file.destroy();
        fs.rmSync(made, {force: true});
        reject(error);
      };
      response.on('data', (block) => {
        alive();
        digest.update(block);
      });
      response.on('error', failed);
      file.on('error', failed);
      file.on('finish', () => {
        clearTimeout(timer);
        if (!response.complete) return failed(new Error(`broken off: ${url}`));
        const sha256 = digest.digest('hex');
        fs.renameSync(made, path.join(folder, sha256));
        const found = HEADERS.filter((name) => response.headers[name]);
        const headers = Object.fromEntries(found.map((name) => [name, response.headers[name]]));
        return resolve({status: response.statusCode, headers, sha256});
      });
      response.pipe(file);
    });
    request.end();
  });

  // A published package never changes: one that an earlier fetch has got is not loaded again.
  const fetched = async (url, options) => {
    if (!url.endsWith('.tgz')) return download(url, options);
    const name = crypto.createHash('sha256').update(url).digest('hex');
    const place = path.join(folder, `package-${name}`);
    if (fs.existsSync(place)) {
      const about = JSON.parse(fs.readFileSync(place, 'utf8'));
      if (await intact(about.sha256)) return about;
    }
    const about = await download(url, options);
    if (about.status === 200) {
      const made = path.join(folder, `new-${random()}`);
      fs.writeFileSync(made, JSON.stringify(about));
      fs.renameSync(made, place);
    }
    return about;
  };

  const keep = async (url, options, asked) => {
    fs.mkdirSync(folder, {recursive: true});
    const about = await fetched(url, options);
    // Yarn asks again after a server's error.
    if (about.status < 500) fs.appendFileSync(index, `${JSON.stringify({...about, asked})}\n`);
    return about;
  };

  const waiting = new Map();
  let socket;
  const start = () => {
    const made = fs.mkdtempSync(path.join(os.tmpdir(), 'mpilot-'));
    process.on('exit', () => fs.rmSync(made, {recursive: true, force: true}));
    socket = path.join(made, 'socket');
    const server = http.createServer(async (request, response) => {
      const [url, options, asked] = waiting.get(request.url);
      waiting.delete(request.url);
      try {
        const about = keeping ? await keep(url, options, asked) : kept(asked);
        const file = await intact(about.sha256);
        if (!file) throw new Error(`not what it was: ${url}`);
        response.writeHead(about.status, about.headers);
        fs.createReadStream(file).pipe(response);
      } catch (error) {
        console.error(`[mpilot] ${error.message}`);
        request.socket.destroy();
      }
    });
    server.listen(socket);
    server.unref();
  };

  https.request = (where, options, callback) => {
    const url = String(where instanceof URL || typeof where === 'string' ? where : 'x:');
    const plain = (options?.method ?? 'GET') === 'GET';
    if (!plain || !HOSTS.includes(new URL(url).hostname)) return send(where, options, callback);
    const accept = options?.headers?.accept ?? options?.headers?.Accept ?? null;
    const asked = JSON.stringify([url, accept]);
    if (!keeping && !kept(asked)) {
      const nowhere = new net.Socket();
      const message = `[mpilot] not fetched, and there is no network: ${url}`;
      process.nextTick(() => nowhere.destroy(new Error(message)));
      return http.request({createConnection: () => nowhere}, callback);
    }
    if (!socket) start();
    const id = `/${random()}`;
    waiting.set(id, [url, {...options}, asked]); // yarn changes its options after this call
    return http.request({socketPath: socket, path: id, agent: false}, callback);
  };
}
