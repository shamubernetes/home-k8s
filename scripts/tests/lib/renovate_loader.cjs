'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { createRequire } = require('node:module');
const { pathToFileURL } = require('node:url');

const REPO_ROOT = path.resolve(__dirname, '../../..');

async function loadRenovate() {
  const install = execFileSync('mise', ['where', 'npm:renovate'], {
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe'],
  }).trim();
  const root = fs.realpathSync(path.join(install, 'node_modules', 'renovate'));
  const load = (name) => import(pathToFileURL(path.join(root, 'dist', name)).href);
  await (await load('logger/index.js')).init();
  (await load('config/global.js')).GlobalConfig.set({ localDir: REPO_ROOT });
  const json5 = createRequire(path.join(root, 'package.json'))('json5');
  const parseJson5 = (filePath) =>
    json5.parse(
      fs.readFileSync(
        path.isAbsolute(filePath) ? filePath : path.join(REPO_ROOT, filePath),
        'utf8',
      ),
    );
  return { load, repo: REPO_ROOT, root, json5, parseJson5 };
}

module.exports = { REPO_ROOT, loadRenovate };
