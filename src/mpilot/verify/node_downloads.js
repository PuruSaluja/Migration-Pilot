// What install scripts want to download, in an install without a network (SPEC §9.3).
// `downloads.py` has Node load this file first in every process of the install. It notes which
// package asked for which address (MPILOT_ASKED), and answers with the files that mpilot has
// downloaded for the packages the owner allows (MPILOT_GIVEN, MPILOT_FILES). Everything else goes
// on as before, and fails: there is no network.
//
// It runs among the scripts, so nothing here protects anything: `downloads.py` decides what is
// downloaded, whatever is noted here.
'use strict';
// A tool can start scripts of its own with NODE_OPTIONS and without the other variables.
if (process.env.npm_lifecycle_event && process.env.MPILOT_ASKED && process.env.MPILOT_FILES) {
  const crypto = require('node:crypto');
  const fs = require('node:fs');
  const http = require('node:http');
  const https = require('node:https');
  const os = require('node:os');
  const path = require('node:path');
  const {Readable} = require('node:stream');

  const {MPILOT_ASKED: notes, MPILOT_FILES: folder} = process.env;
  const given = new Map(Object.entries(JSON.parse(process.env.MPILOT_GIVEN || '{}')));

  // What downloads often keeps a copy, in a cache that only a fetch may write to.
  process.env.XDG_CACHE_HOME = path.join(path.dirname(notes), 'cache');

  // Yarn 2 does not say whose script it runs, but starts it in the folder of the package.
  const here = () => {
    const {npm_package_name: name, npm_package_version: version} = process.env;
    if (name) return {name, version};
    for (let at = process.cwd(); ; at = path.dirname(at)) {
      try {
        const found = JSON.parse(fs.readFileSync(path.join(at, 'package.json'), 'utf8'));
        if (found.name) return {name: found.name, version: found.version};
      } catch { /* not here */ }
      if (at === path.dirname(at)) return {name: '', version: ''};
    }
  };
  let asker;
  const noted = new Set();
  // True if the file for this address is there and still what it was.
  const has = (url, method) => {
    asker ??= here();
    const about = method === 'GET' && given.get(url);
    // Only for the package that may have it: another one is named instead.
    if (about && about.packages.includes(asker.name)) {
      try {
        const data = fs.readFileSync(path.join(folder, about.sha256));
        if (crypto.createHash('sha256').update(data).digest('hex') === about.sha256) return true;
      } catch { /* as if it had not been downloaded */ }
    }
    // The notes are read up to a limit: one script must not fill them.
    const note = `${method} ${url}`;
    if (noted.has(note) || url.length > 2000) return false;
    noted.add(note);
    try {
      fs.appendFileSync(notes, `${JSON.stringify({...asker, method, url})}\n`);
    } catch { /* the install says itself that it failed */ }
    return false;
  };

  const headers = (url) => {
    const {sha256, type} = given.get(url);
    const size = fs.statSync(path.join(folder, sha256)).size;
    return {'content-type': type || 'application/octet-stream', 'content-length': String(size)};
  };
  const file = (url) => fs.createReadStream(path.join(folder, given.get(url).sha256));

  // A real HTTP answer, from a server in this process at a socket in a new folder.
  let socket;
  const start = () => {
    const made = fs.mkdtempSync(path.join(os.tmpdir(), 'mpilot-'));
    process.on('exit', () => fs.rmSync(made, {recursive: true, force: true}));
    socket = path.join(made, 'socket');
    const server = http.createServer((request, response) => {
      const url = decodeURIComponent(request.url.slice(1));
      const {status} = given.get(url);
      response.writeHead(status, {...headers(url), connection: 'close'});
      file(url).pipe(response);
    });
    server.listen(socket);
    server.unref();
  };

  // What `request(url, options, callback)` or `request(options, callback)` is about.
  const about = (args, scheme) => {
    const [first, second] = args;
    const isUrl = typeof first === 'string' || first instanceof URL;
    const options = {...((isUrl ? second : first) ?? {})};
    const plain = isUrl ? new URL(first) : null;
    const protocol = options.protocol ?? plain?.protocol ?? scheme;
    const host = options.hostname ?? options.host ?? plain?.hostname ?? 'localhost';
    const port = options.port ?? plain?.port;
    const at = `${host}`.replace(/:\d+$/, '') + (port ? `:${port}` : '');
    const place = options.path ?? (plain ? plain.pathname + plain.search : '/');
    const url = options.socketPath ? null : new URL(place, `${protocol}//${at}`).href;
    return {url, method: String(options.method ?? 'GET').toUpperCase()};
  };
  const outside = (url) => /^https?:\/\/(?!localhost|127\.|\[::1\])/.test(url ?? '');

  const real = http.request;
  for (const [module, scheme] of [[http, 'http:'], [https, 'https:']]) {
    const send = module.request;
    module.request = (...args) => {
      let wanted;
      try {
        wanted = about(args, scheme);
      } catch {
        return send(...args); // it says itself what is wrong with them
      }
      if (!outside(wanted.url) || !has(wanted.url, wanted.method)) return send(...args);
      if (!socket) start();
      const callback = args.find((arg) => typeof arg === 'function');
      const to = {socketPath: socket, path: `/${encodeURIComponent(wanted.url)}`, agent: false};
      return real(to, callback);
    };
    module.get = (...args) => {
      const request = module.request(...args);
      request.end();
      return request;
    };
  }
  require('node:module').syncBuiltinESMExports();

  const ask = globalThis.fetch;
  if (ask) {
    globalThis.fetch = async (what, options) => {
      const url = new URL(what?.url ?? what).href;
      const method = String(options?.method ?? what?.method ?? 'GET').toUpperCase();
      if (!outside(url) || !has(url, method)) return ask(what, options);
      const {status} = given.get(url);
      return new Response(Readable.toWeb(file(url)), {status, headers: headers(url)});
    };
  }
}
