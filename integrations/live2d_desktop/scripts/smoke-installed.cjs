// Run only on the disposable Windows runner, against the NSIS installation, with no test backend.
const { _electron: electron } = require('playwright-core');
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { build, version } = require('../package.json');

function digest(file) {
  return createHash('sha256').update(fs.readFileSync(file)).digest('hex');
}

async function main() {
  assert.equal(process.platform, 'win32');
  assert.equal(process.env.GITHUB_ACTIONS, 'true');
  const root = path.resolve(__dirname, '..');
  const base = path.join(root, 'release', 'AgentStrata-Live2D-' + version + '-x64');
  const install = fs.mkdtempSync(path.join(process.env.RUNNER_TEMP, 'live2d-installed-'));
  for (const ext of ['.exe', '.zip']) {
    assert(fs.statSync(base + ext).size > 0);
    console.log(path.basename(base + ext), 'SHA256', digest(base + ext));
  }
  // NSIS requires /D as the final, unquoted argument.
  const result = spawnSync(base + '.exe', ['/S', '/D=' + install], {
    windowsVerbatimArguments: true, timeout: 180000, stdio: 'inherit',
  });
  if (result.error) throw result.error;
  assert.equal(result.status, 0, 'Silent installation failed');
  const executablePath = path.join(install, build.productName + '.exe');
  const payload = path.join(install, 'resources', 'runtime-payload');
  for (const name of ['application.json', 'artifacts.json']) {
    assert.equal(digest(path.join(payload, name)), digest(path.join(root, 'runtime-payload', name)), name);
  }
  const artifacts = JSON.parse(fs.readFileSync(path.join(payload, 'artifacts.json'), 'utf8'));
  const source = JSON.parse(fs.readFileSync(path.join(payload, 'application.json'), 'utf8'));
  for (const [file, hash] of Object.entries(artifacts.files)) {
    assert.equal(digest(path.join(payload, file)), hash, file);
  }
  for (const [file, entry] of Object.entries(source.source_manifest)) {
    assert.equal(digest(path.join(payload, 'source', file)), entry.sha256, file);
  }
  console.log('Installed payload verified:', Object.keys(artifacts.files).length, 'artifacts,',
    Object.keys(source.source_manifest).length, 'source files');
  const app = await electron.launch({executablePath, timeout: 45000});
  try {
    const page = await app.firstWindow({timeout: 30000});
    const failures = [];
    page.on('crash', () => failures.push('renderer crash'));
    page.on('pageerror', error => failures.push(error.message));
    await page.waitForURL('file://**/resources/app.asar/ui/settings.html', {timeout: 30000});
    assert(await app.evaluate(({app}) => app.isPackaged));
    await page.waitForFunction(() => document.querySelector('#root').value.length > 0);
    await page.locator('#kind').selectOption('chatgpt');
    await page.locator('#login').waitFor({state: 'visible'});
    await page.locator('#kind').selectOption('openai_compatible');
    await page.locator('#api-fields').waitFor({state: 'visible'});
    assert(await app.evaluate(({BrowserWindow}) => BrowserWindow.getAllWindows().some(
      win => win.isVisible() && !win.webContents.isCrashed())));
    assert.deepEqual(failures, []);
    console.log('Installed desktop started: packaged settings visible, IPC and form controls responsive.');
  } finally {
    await app.evaluate(({app}) => app.quit()).catch(() => undefined);
    await app.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
