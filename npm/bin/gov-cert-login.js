#!/usr/bin/env node
'use strict';

const { spawn, execFile } = require('node:child_process');
const { createHash } = require('node:crypto');
const { createWriteStream } = require('node:fs');
const { mkdtemp, rm } = require('node:fs/promises');
const { tmpdir } = require('node:os');
const path = require('node:path');
const { pipeline } = require('node:stream/promises');
const { promisify } = require('node:util');
const { version } = require('../package.json');

const api = 'https://api.github.com/repos/seojaehong/gov-cert-login/releases/latest';
const releases = 'https://github.com/seojaehong/gov-cert-login/releases/download/';
const assetOrigins = new Set(['https://objects.githubusercontent.com', 'https://release-assets.githubusercontent.com']);
const redirectCodes = new Set([301, 302, 303, 307, 308]);
const uninstallKey = 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{A86A9AE9-E83E-42CD-87B7-186C6DAE0751}_is1';
const help = '사용법: gov-cert-login [install | check | --help | --version]\n인자 없음 또는 install: 최신 런처 설치·갱신\ncheck: 설치된 판과 최신 판 조회';

function runInstaller(file, args) {
  return new Promise((resolve, reject) => {
    const child = spawn(file, args, { stdio: 'ignore', windowsHide: true });
    child.once('error', reject);
    child.once('close', (code, signal) => {
      if (code === 0) resolve();
      else reject(new Error('설치 프로그램 종료 ' + (signal || code)));
    });
  });
}

const defaults = {
  platform: process.platform,
  fetch: globalThis.fetch,
  mkdtemp, rm, createWriteStream,
  spawn: runInstaller,
  queryRegistry: promisify(execFile),
  log: console.log,
  error: console.error,
};

function describe(error) {
  const reason = error.cause?.code;
  return (String(error.message || error) + (reason ? ' (' + reason + ')' : '')).replace(/[\r\n]+/g, ' ');
}

async function latestRelease(fetch) {
  for (let attempt = 0; ; attempt++) {
    let response;
    try {
      response = await fetch(api, {
        headers: { Accept: 'application/vnd.github+json', 'User-Agent': 'gov-cert-login/' + version },
        redirect: 'error', signal: AbortSignal.timeout(20_000),
      });
    } catch (error) {
      if (attempt === 0) continue;
      throw new Error('GitHub API 연결 실패: ' + describe(error));
    }
    if (response.ok) return response.json();
    await response.body?.cancel();
    if (attempt > 0 || (response.status < 500 && response.status !== 429)) {
      throw new Error('GitHub API HTTP ' + response.status);
    }
  }
}

function setupAsset(release) {
  const assets = (release.assets || []).filter(asset => /^GovLogin_setup_[\w.+-]+\.exe$/.test(asset?.name));
  if (assets.length !== 1) throw new Error('릴리스에서 설치 파일 한 개를 찾아야 합니다. 발견 ' + assets.length + '개');
  const [asset] = assets;
  const expected = releases + encodeURIComponent(release.tag_name) + '/' + encodeURIComponent(asset.name);
  if (asset.browser_download_url !== expected) throw new Error('허용되지 않은 GitHub 릴리스 주소입니다.');
  if (asset.digest != null && !/^sha256:[\da-f]{64}$/i.test(asset.digest)) {
    throw new Error('릴리스의 SHA256 형식을 확인할 수 없습니다.');
  }
  return asset;
}

async function download(fetch, original) {
  let url = new URL(original);
  const signal = AbortSignal.timeout(600_000);
  for (let redirects = 0; redirects <= 5; redirects++) {
    if (url.href !== original && (url.protocol !== 'https:' || !assetOrigins.has(url.origin) || url.username || url.password)) {
      throw new Error('허용되지 않은 다운로드 리다이렉트입니다.');
    }
    const response = await fetch(url.href, { redirect: 'manual', signal });
    if (response.status === 200 && response.body) return response.body;
    await response.body?.cancel();
    if (!redirectCodes.has(response.status)) throw new Error('설치 파일 다운로드 HTTP ' + response.status);
    const next = response.headers.get('location');
    if (!next) throw new Error('다운로드 리다이렉트 주소가 없습니다.');
    url = new URL(next, url);
  }
  throw new Error('다운로드 리다이렉트 횟수가 너무 많습니다.');
}

async function install(asset, io) {
  const dir = await io.mkdtemp(path.join(tmpdir(), 'gov-cert-login-'));
  const file = path.join(dir, asset.name);
  try {
    const body = await download(io.fetch, asset.browser_download_url);
    const hash = createHash('sha256');
    await pipeline(body, async function* (chunks) {
      for await (const chunk of chunks) {
        hash.update(chunk);
        yield chunk;
      }
    }, io.createWriteStream(file, { flags: 'wx' }));
    if (asset.digest != null && asset.digest.toLowerCase() !== 'sha256:' + hash.digest('hex')) {
      throw new Error('설치 파일의 SHA256이 릴리스와 다릅니다.');
    }
    try {
      await io.spawn(file, ['/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART']);
    } catch (error) {
      throw new Error(describe(error) + '. 런처를 닫고 다시 실행하세요.');
    }
  } finally {
    await io.rm(dir, { recursive: true, force: true, maxRetries: 3 });
  }
}

async function installedVersion(queryRegistry) {
  const reg = path.win32.join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'reg.exe');
  try {
    const { stdout } = await queryRegistry(reg, ['query', uninstallKey, '/v', 'DisplayVersion', '/reg:64'], {
      windowsHide: true, timeout: 5000,
    });
    return stdout.match(/^\s*DisplayVersion\s+REG_SZ\s+([^\r\n]+)/im)?.[1].trim() || '확인 불가';
  } catch {
    return '확인 불가';
  }
}

async function run(args, overrides = {}) {
  const io = { ...defaults, ...overrides };
  const [command = 'install'] = args;
  if (args.length > 1 || !['--help', '--version', 'install', 'check'].includes(command)) {
    io.error(help);
    return 1;
  }
  if (command === '--help' || command === '--version') {
    io.log(command === '--help' ? help : version);
    return 0;
  }
  if (io.platform !== 'win32') {
    io.error('공단 로그인 런처는 Windows에서 사용할 수 있습니다.');
    return 2;
  }
  try {
    const release = await latestRelease(io.fetch);
    if (!/^v?\d+(?:\.\d+)+(?:[-+][\w.+-]+)?$/.test(release?.tag_name)) {
      throw new Error('GitHub 릴리스에서 판 정보를 읽을 수 없습니다.');
    }
    const latest = release.tag_name.replace(/^v/, '');
    if (command === 'check') {
      io.log('설치된 판: ' + await installedVersion(io.queryRegistry));
      io.log('최신 판: ' + latest);
    } else {
      await install(setupAsset(release), io);
      io.log('설치 완료 ' + latest);
      io.log('실행 방법: 시작 메뉴에서 「공단 로그인」을 여세요.');
    }
    return 0;
  } catch (error) {
    io.error(describe(error));
    return 1;
  }
}

module.exports = { run };
if (require.main === module) {
  run(process.argv.slice(2)).then(code => { process.exitCode = code; });
}
