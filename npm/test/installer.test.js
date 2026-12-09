'use strict';

const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { Writable } = require('node:stream');
const test = require('node:test');

const api = 'https://api.github.com/repos/seojaehong/gov-cert-login/releases/latest';
const tag = 'v1.2.3';
const name = 'GovLogin_setup_1.2.3.exe';
const url = `https://github.com/seojaehong/gov-cert-login/releases/download/${tag}/${name}`;
const bytes = Buffer.from('offline installer fixture');
const digest = 'sha256:' + createHash('sha256').update(bytes).digest('hex');
const setup = { name, browser_download_url: url, digest };
const release = { tag_name: tag, assets: [{ name: 'notes.txt' }, setup] };
const json = (value) => new Response(JSON.stringify(value));
const redirect = (location) => new Response(null, { status: 302, headers: { location } });

function fixture({ metadata = release, download = () => new Response(bytes) } = {}) {
  const requests = [], launches = [], removed = [], output = [], errors = [];
  const files = new Map();
  const dir = path.join('temp', 'gov-login-unique');
  const deps = {
    platform: 'win32',
    async fetch(address, options) {
      requests.push(String(address));
      assert.ok(['manual', 'error'].includes(options.redirect));
      return String(address) === api ? json(metadata) : download(String(address));
    },
    async mkdtemp() { return dir; },
    createWriteStream(file) {
      const chunks = [];
      return new Writable({
        write(chunk, encoding, done) { chunks.push(Buffer.from(chunk)); done(); },
        final(done) { files.set(file, Buffer.concat(chunks)); done(); },
      });
    },
    async rm(target) {
      removed.push(target);
      assert.equal(target, dir);
      files.clear();
    },
    async spawn(file, args) {
      assert.deepEqual(files.get(file), bytes);
      launches.push({ file, args });
    },
    log: (message) => output.push(message),
    error: (message) => errors.push(message),
  };
  const run = (...args) => require('../bin/gov-cert-login.js').run(args, deps);
  return { run, deps, requests, launches, files, removed, output, errors };
}

test('the npm version matches the launcher source', () => {
  const source = readFileSync(path.join(__dirname, '..', '..', 'version.py'), 'utf8');
  const version = source.match(/^__version__\s*=\s*["']([^"']+)["']/m);
  assert.ok(version);
  assert.equal(require('../package.json').version, version[1]);
});

test('default install selects the setup asset, verifies bytes, runs Inno and cleans up', async () => {
  const f = fixture();
  assert.equal(await f.run(), 0);
  assert.deepEqual(f.requests, [api, url]);
  assert.equal(f.launches.length, 1);
  assert.deepEqual(f.launches[0].args, ['/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART']);
  assert.equal(f.files.size, 0);
  assert.equal(f.removed.length, 1);
  assert.match(f.output.join('\n'), /설치 완료 v?1\.2\.3/);
  assert.match(f.output.join('\n'), /실행/);
});

for (const assets of [[], [setup, setup]]) {
  test(`rejects a release with ${assets.length} setup assets`, async () => {
    const f = fixture({ metadata: { ...release, assets } });
    assert.equal(await f.run('install'), 1);
    assert.deepEqual(f.requests, [api]);
    assert.equal(f.launches.length, 0);
    assert.equal(f.errors.length, 1);
  });
}

test('a sha256 mismatch removes the download and never runs it', async () => {
  const f = fixture({ download: () => new Response('wrong content') });
  assert.equal(await f.run('install'), 1);
  assert.equal(f.files.size, 0);
  assert.equal(f.removed.length, 1);
  assert.equal(f.launches.length, 0);
  assert.match(f.errors.join(' '), /sha-?256/i);
});

test('checks every redirect before sending the next request', async () => {
  const object = 'https://release-assets.githubusercontent.com/example';
  const f = fixture({ download: (address) => redirect(address === url ? object : 'https://example.org/file') });
  assert.equal(await f.run(), 1);
  assert.deepEqual(f.requests, [api, url, object]);
  assert.equal(f.launches.length, 0);
});

for (const target of [
  'http://release-assets.githubusercontent.com/object',
  'https://release-assets.githubusercontent.com:8443/object',
  'https://user@objects.githubusercontent.com/object',
  'blob:https://objects.githubusercontent.com/object',
  url.replace('/seojaehong/', '/another/'),
]) {
  test(`blocks a redirect to ${target} before fetching it`, async () => {
    const f = fixture({ download: (address) => address === url ? redirect(target) : new Response(bytes) });
    assert.equal(await f.run(), 1);
    assert.deepEqual(f.requests, [api, url]);
    assert.equal(f.launches.length, 0);
  });
}

for (const address of [
  url.replace('/seojaehong/', '/another/'),
  url.replace('https:', 'http:'),
  url.replace('github.com', 'github.com.example.org'),
  'https://objects.githubusercontent.com/direct',
]) {
  test(`rejects an untrusted initial address: ${address}`, async () => {
    const f = fixture({ metadata: { ...release, assets: [{ ...setup, browser_download_url: address }] } });
    assert.equal(await f.run(), 1);
    assert.deepEqual(f.requests, [api]);
    assert.equal(f.launches.length, 0);
  });
}

test('both GitHub asset hosts can serve a release with no digest', async () => {
  const a = 'https://objects.githubusercontent.com/object';
  const b = 'https://release-assets.githubusercontent.com/object?signature=test';
  const f = fixture({
    metadata: { ...release, assets: [{ ...setup, digest: null }] },
    download: (address) => address === url ? redirect(a) : address === a ? redirect(b) : new Response(bytes),
  });
  assert.equal(await f.run('install'), 0);
  assert.deepEqual(f.requests, [api, url, a, b]);
  assert.equal(f.launches.length, 1);
});

test('a failed installer returns 1 with a close-launcher hint and removes temporary files', async () => {
  const f = fixture();
  f.deps.spawn = async () => { throw new Error('exit 5'); };
  assert.equal(await f.run('install'), 1);
  assert.match(f.errors.join(' '), /런처를 닫고 다시/);
  assert.equal(f.removed.length, 1);
  assert.equal(f.output.length, 0);
});

test('a non-Windows install returns 2 without any I/O', async () => {
  const f = fixture();
  f.deps.platform = 'linux';
  assert.equal(await f.run(), 2);
  assert.deepEqual(f.requests, []);
  assert.equal(f.launches.length, 0);
});

test('help and package version work offline', async () => {
  const f = fixture();
  assert.equal(await f.run('--help'), 0);
  assert.match(f.output.join(' '), /check/);
  assert.equal(await f.run('--version'), 0);
  assert.equal(f.output.at(-1), require('../package.json').version);
  assert.deepEqual(f.requests, []);
});

for (const installed of ['0.9.1', null]) {
  test(`check reports the local and release versions without downloading: ${installed}`, async () => {
    const f = fixture();
    f.deps.queryRegistry = async () => {
      if (!installed) throw new Error('Missing registry key');
      return { stdout: '    DisplayVersion    REG_SZ    ' + installed + '\r\n' };
    };
    assert.equal(await f.run('check'), 0);
    assert.deepEqual(f.requests, [api]);
    assert.match(f.output.join('\n'), /최신.*1\.2\.3/);
    assert.ok(f.output.join('\n').includes(installed || '확인 불가'));
    assert.equal(f.removed.length, 0);
    assert.equal(f.launches.length, 0);
  });
}

test('API unavailability gives a single error line and no download', async () => {
  const f = fixture();
  f.deps.fetch = async () => new Response(null, { status: 503 });
  assert.equal(await f.run(), 1);
  assert.equal(f.errors.length, 1);
  assert.match(f.errors[0], /503/);
  assert.equal(f.launches.length, 0);
});
