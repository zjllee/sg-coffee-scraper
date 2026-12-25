#!/usr/bin/env node
// Browser check for the report page. No npm packages: Node's built-in HTTP server and
// WebSocket drive an installed Chrome or Edge over the DevTools protocol.
//
//   node tests/page_check.mjs        (set CHROME_PATH to use a particular browser)
//
// It runs the same checks on the repository's index.html and on a small hostile site built
// in a temporary folder. Nothing here depends on particular shops or counts in the data.

import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const PHONE = 390;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// ── Browser and server ──

function findBrowser() {
  const env = process.env;
  const windows = [env.PROGRAMFILES, env['PROGRAMFILES(X86)'], env.LOCALAPPDATA].filter(Boolean)
    .flatMap(base => [path.join(base, 'Google/Chrome/Application/chrome.exe'),
                      path.join(base, 'Microsoft/Edge/Application/msedge.exe')]);
  const found = [env.CHROME_PATH, ...windows,
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser',
    '/usr/bin/microsoft-edge'].find(candidate => candidate && existsSync(candidate));
  if (!found) throw new Error('No Chrome or Edge found; set CHROME_PATH');
  return found;
}

async function serve(root) {
  const types = { '.html': 'text/html; charset=utf-8', '.json': 'application/json; charset=utf-8' };
  const server = createServer(async (request, response) => {
    const pathname = decodeURIComponent(new URL(request.url, 'http://localhost').pathname);
    if (pathname === '/favicon.ico') return response.writeHead(204).end();
    const file = path.join(root, pathname === '/' ? 'index.html' : pathname);
    const type = types[path.extname(file)];
    try {
      if (!type || !file.startsWith(root + path.sep)) throw new Error('not served');
      const body = await readFile(file);
      response.writeHead(200, { 'Content-Type': type, 'Cache-Control': 'no-store' }).end(body);
    } catch {
      response.writeHead(404).end();
    }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  return { server, url: `http://127.0.0.1:${server.address().port}/` };
}

async function until(test, what, timeout = 15000) {
  const end = Date.now() + timeout;
  for (;;) {
    const value = await test();
    if (value) return value;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(20);
  }
}

const cleanup = { child: null, socket: null, send: null, servers: [], folders: [] };

async function startBrowser() {
  const profile = await mkdtemp(path.join(tmpdir(), 'page-check-profile-'));
  cleanup.folders.push(profile);
  const child = spawn(findBrowser(), [
    '--headless=new', '--remote-debugging-port=0', `--user-data-dir=${profile}`,
    '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--disable-component-update', '--disable-default-apps', '--disable-extensions', '--disable-sync',
    // Only this machine is reachable: the check must never touch the network.
    '--no-proxy-server', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
    'about:blank',
  ], { stdio: 'ignore' });
  cleanup.child = child;
  let spawnError = null;
  child.on('error', error => { spawnError = error; });

  const [port, endpoint] = await until(async () => {
    if (spawnError) throw spawnError;
    if (child.exitCode !== null) throw new Error(`browser exited with code ${child.exitCode}`);
    const lines = (await readFile(path.join(profile, 'DevToolsActivePort'), 'utf8').catch(() => ''))
      .trim().split('\n');
    return lines.length === 2 && lines;
  }, 'the browser to start');

  const socket = new WebSocket(`ws://127.0.0.1:${port}${endpoint}`);
  cleanup.socket = socket;
  await new Promise((resolve, reject) => {
    socket.onopen = resolve;
    socket.onerror = () => reject(new Error('cannot connect to the browser'));
  });

  let id = 0;
  const pending = new Map();
  const listeners = [];
  socket.onmessage = event => {
    const message = JSON.parse(event.data);
    if (!message.id) return listeners.forEach(listener => listener(message));
    const call = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) call?.reject(new Error(message.error.message));
    else call?.resolve(message.result);
  };
  socket.onclose = () => pending.forEach(call => call.reject(new Error('browser connection closed')));
  const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    pending.set(++id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params, sessionId }));
  });
  cleanup.send = send;
  return { send, listeners };
}

async function shutDown() {
  const { child, send, socket, servers, folders } = cleanup;
  if (child && child.exitCode === null) {
    const exited = new Promise(resolve => child.once('exit', () => resolve(true)));
    const within = ms => Promise.race([exited, sleep(ms).then(() => false)]);
    send?.('Browser.close').catch(() => {});
    if (!await within(5000)) { child.kill(); await within(5000); }
  }
  socket?.close();
  for (const server of servers) { server.closeAllConnections(); server.close(); }
  for (const folder of folders) {
    // Windows can hold profile files for a moment after the browser has gone.
    await rm(folder, { recursive: true, force: true, maxRetries: 20, retryDelay: 100 })
      .catch(error => { process.exitCode = 1; console.log(`FAIL  could not remove ${folder}: ${error.code}`); });
  }
}

async function openPage(browser) {
  const { targetId } = await browser.send('Target.createTarget', { url: 'about:blank' });
  const { sessionId } = await browser.send('Target.attachToTarget', { targetId, flatten: true });
  const send = (method, params) => browser.send(method, params, sessionId);
  const errors = [];
  browser.listeners.push(({ method, params, sessionId: from }) => {
    if (from !== sessionId) return;
    if (method === 'Runtime.exceptionThrown') {
      errors.push(params.exceptionDetails.exception?.description || params.exceptionDetails.text);
    } else if (method === 'Runtime.consoleAPICalled' && ['error', 'assert'].includes(params.type)) {
      errors.push(params.args.map(arg => arg.value ?? arg.description).join(' '));
    } else if (method === 'Log.entryAdded' && params.entry.level === 'error') {
      errors.push(`${params.entry.text} ${params.entry.url || ''}`);
    } else if (method === 'Page.javascriptDialogOpening') {
      errors.push(`dialog opened: ${params.message}`);
      send('Page.handleJavaScriptDialog', { accept: false }).catch(() => {});
    }
  });
  for (const domain of ['Runtime', 'Log', 'Page']) await send(`${domain}.enable`);

  const evaluate = async (fn, ...args) => {
    const result = await send('Runtime.evaluate', {
      expression: `(${fn})(...${JSON.stringify(args)})`, returnByValue: true, awaitPromise: true,
    });
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
    }
    return result.result.value;
  };
  const waitFor = (what, fn, ...args) => until(() => evaluate(fn, ...args).catch(() => false), what);
  return { send, evaluate, waitFor, errors };
}

// ── What the page should show, worked out from the data alone ──

const isWeb = url => typeof url === 'string' && /^https?:\/\//i.test(url);
const PLACEHOLDER = /^\$?\s*(null|undefined|NaN)$/;

function display(value) {
  if (value === null || value === undefined) return '';
  if (typeof value === 'object') return Object.values(value).map(display).filter(Boolean).join(', ');
  return PLACEHOLDER.test(String(value)) ? '' : String(value).replace(/\r\n?/g, '\n');
}

function singaporeDate(stamp) {
  if (typeof stamp !== 'string') return '';
  const zoned = /(Z|[+-]\d\d:?\d\d)$/.test(stamp) || !stamp.includes('T') ? stamp : `${stamp}Z`;
  if (Number.isNaN(Date.parse(zoned))) return '';
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Singapore', day: 'numeric', month: 'short', year: 'numeric',
  }).formatToParts(new Date(zoned)).map(part => [part.type, part.value]));
  return `${parts.day} ${parts.month} ${parts.year}`;
}

function grams(weight) {
  const match = weight.toLowerCase().replace(/\s/g, '').match(/^([\d.]+)(kg|g|oz|lb)$/);
  return match ? Number(match[1]) * { kg: 1000, g: 1, oz: 28.35, lb: 453.6 }[match[2]] : null;
}

function model(data) {
  const sellers = data.roasters || [];
  const shops = [...sellers].sort((a, b) => display(a.name).localeCompare(display(b.name)))
    .filter(shop => shop.coffees?.length || shop.error)
    .map(shop => {
      const date = singaporeDate(shop.checked_at);
      const note = shop.status === 'stale' ? `Could not refresh; prices from ${date || 'an earlier run'}`
        : date && shop.status !== 'failed' ? `Checked ${date}` : null;
      const rows = (shop.coffees || []).map(coffee => {
        const cells = ['name', 'origin', 'process', 'roast_level', 'tasting_notes', 'price', 'weight',
                       'price_per_100g'].map((key, i) => display(coffee[key]) || (i ? '-' : ''));
        const per = cells[7].replace(/,/g, '').match(/\d+(\.\d+)?/);
        return {
          cells, name: cells[0], price: cells[5], weight: cells[6], per: cells[7],
          perValue: cells[7] !== '-' && per ? Number(per[0]) : Infinity,
          grams: grams(cells[6]), soldOut: coffee.available === false,
          link: isWeb(coffee.url) ? coffee.url : null,
        };
      });
      return { name: display(shop.name), note, shop: isWeb(shop.url) ? shop.url : null, rows };
    });
  return { shops, attempted: sellers.length, coffees: shops.reduce((n, s) => n + s.rows.length, 0),
           sellers: shops.filter(s => s.rows.length).length };
}

const NO_FILTER = { q: '', weight: 'all', min: null, max: null, inStock: true, roasters: null };

function matches(row, f) {
  return (!f.q || row.cells.some(cell => cell.toLowerCase().includes(f.q)))
    && (f.weight === 'all' || (f.weight === 'small' ? row.grams !== null && row.grams < 400
                                                    : row.grams !== null && row.grams >= 400))
    && ((f.min === null && f.max === null) || (Number.isFinite(row.perValue)
        && (f.min === null || row.perValue >= f.min) && (f.max === null || row.perValue < f.max)))
    && (!f.inStock || !row.soldOut);
}

function inlineData(html) {
  const marker = 'const INLINE_DATA = ';
  const start = html.indexOf(marker);
  if (start < 0) throw new Error('no INLINE_DATA in the page');
  return JSON.parse(html.slice(start + marker.length).split('\n')[0].trim().replace(/;$/, ''));
}

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

function same(actual, expected, what) {
  const a = JSON.stringify(actual), e = JSON.stringify(expected);
  if (a === e) return;
  let at = 0;
  while (a[at] === e[at]) at++;
  const around = text => text?.slice(Math.max(0, at - 40), at + 80);
  throw new Error(`${what}: expected …${around(e)}… but the page has …${around(a)}…`);
}

// ── Functions that run inside the page ──

function snapshot() {
  const read = id => document.getElementById(id)?.textContent;
  const box = document.querySelector('#best-value-container .highlight-card');
  return {
    stats: [read('stat-coffees'), read('stat-coffees-sub'), read('stat-roasters'), read('stat-roasters-sub'),
            document.querySelector('#stats .stat:last-child .num')?.textContent],
    best: box && { name: box.querySelector('.highlight-name').textContent,
                   detail: box.querySelector('.highlight-detail').textContent },
    tags: document.querySelectorAll('.best-tag').length,
    cards: [...document.querySelectorAll('.roaster-card')].map(card => ({
      name: card.dataset.name,
      shown: card.getClientRects().length > 0,
      note: card.querySelector('.checked')?.textContent ?? null,
      shop: card.querySelector('.roaster-header a')?.getAttribute('href') ?? null,
      count: card.querySelector('h2 .count')?.textContent ?? null,
      rows: [...card.querySelectorAll('tbody tr')].map(row => {
        const name = row.querySelector('.coffee-name');
        return {
          name: name.textContent, price: row.cells[5].textContent, weight: row.cells[6].textContent,
          per: row.cells[7].textContent, link: name.getAttribute('href'),
          safe: !name.hasAttribute('href') || name.getAttribute('rel') === 'noopener',
          soldOut: !!row.querySelector('.sold-tag'), best: row.classList.contains('best-value'),
          shown: row.getClientRects().length > 0,
        };
      }),
    })),
  };
}

const click = selector => document.querySelector(selector).click();
const type = (selector, value) => {
  const input = document.querySelector(selector);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
};
const tickRoaster = name => [...document.querySelectorAll('#roasterList label')]
  .find(label => label.textContent.slice(1) === name).querySelector('input').click();
const choose = value => {
  const select = document.getElementById('archive-select');
  select.value = value;
  if (select.value !== value) throw new Error(`no archive option ${value}`);
  select.dispatchEvent(new Event('change'));
};
const tableText = () => [...document.querySelectorAll(
  '.roaster-card th, .roaster-card td, .roaster-card .count, #stats, #best-value-container')]
  .map(node => node.textContent).filter(text => /undefined|null|NaN/.test(text));
const phoneOverflow = width => {
  const wide = Math.max(document.documentElement.scrollWidth, document.body.scrollWidth, innerWidth);
  const panel = document.querySelector('.roaster-dropdown-panel.open')?.getBoundingClientRect();
  if (panel && (panel.left < 0 || panel.right > width)) return 'the roaster list runs off the screen';
  if (wide <= width) return null;
  const culprit = [...document.querySelectorAll('body *')].find(
    node => !node.closest('.table-wrap table') && node.getBoundingClientRect().right > width + 0.5);
  return `page is ${wide}px wide (${culprit ? `${culprit.tagName} ${culprit.className}` : 'a table'})`;
};

// ── Checks ──

let failures = 0;
async function check(label, body) {
  try {
    const detail = await body();
    console.log(`PASS  ${label}${detail ? ` (${detail})` : ''}`);
  } catch (error) {
    failures++;
    console.log(`FAIL  ${label}: ${String(error.message).split('\n')[0].slice(0, 400)}`);
  }
}

async function checkSite(browser, label, root, extra) {
  const data = inlineData(await readFile(path.join(root, 'index.html'), 'utf8'));
  const latest = model(data);
  const manifest = JSON.parse(await readFile(path.join(root, 'archives/manifest.json'), 'utf8'));
  const { server, url } = await serve(root);
  cleanup.servers.push(server);
  const page = await openPage(browser);
  const { evaluate, waitFor } = page;
  const bestProblems = [], textProblems = [], overflowProblems = [];
  let bestStates = 0;

  // Data strings that legitimately contain "null" and the like, such as a coffee's name.
  const genuine = new Set();
  const collect = value => {
    if (typeof value === 'string') {
      if (/undefined|null|NaN/.test(value) && !PLACEHOLDER.test(value)) genuine.add(display(value));
    } else if (value) Object.values(value).forEach(collect);
  };
  const noteText = async where => {
    for (const found of await evaluate(tableText)) {
      const left = [...genuine].reduce((text, known) => text.split(known).join(''), found);
      if (/undefined|null|NaN/.test(left)) textProblems.push(`${where}: "${found.slice(0, 80)}"`);
    }
  };
  const noteOverflow = async where => {
    const problem = await evaluate(phoneOverflow, PHONE);
    if (problem) overflowProblems.push(`${where}: ${problem}`);
  };
  collect(data);

  async function load() {
    await page.send('Page.navigate', { url: 'about:blank' });
    await page.send('Page.navigate', { url });
    await waitFor('the page and archive list to load', runs =>
      document.getElementById('roasters')?.dataset.run === 'latest'
        && document.getElementById('archive-select').options.length === runs + 1, manifest.runs.length);
  }

  // Compare rows, cards and stats with the model, and note whether Best Value is right.
  async function expectState(expected, filter, where) {
    const f = { ...NO_FILTER, ...filter };
    const view = await evaluate(snapshot);
    const chosen = expected.shops.filter(shop => !f.roasters || f.roasters.includes(shop.name));
    const rows = chosen.flatMap(shop => shop.rows.filter(row => matches(row, f)).map(row => ({ shop, row })));
    const key = (shop, row) => JSON.stringify([shop, row.name, row.price, row.weight, row.per, row.soldOut]);
    same(view.cards.flatMap(card => card.rows.filter(row => row.shown).map(row => key(card.name, row))).sort(),
         rows.map(({ shop, row }) => key(shop.name, row)).sort(), `${where}: visible rows`);
    const withRows = new Set(rows.map(({ shop }) => shop.name));
    same(view.cards.filter(card => card.shown).map(card => card.name),
         chosen.filter(shop => !shop.rows.length || withRows.has(shop.name)).map(shop => shop.name),
         `${where}: visible roasters`);
    const of = (shown, total) => shown === total ? '' : `of ${total}`;
    same(view.stats, [String(rows.length), of(rows.length, expected.coffees), String(withRows.size),
                      of(withRows.size, expected.sellers), String(expected.attempted)], `${where}: stats`);

    bestStates++;
    const priced = rows.filter(({ row }) => !row.soldOut && row.perValue > 0 && Number.isFinite(row.perValue));
    const cheapest = Math.min(...priced.map(({ row }) => row.perValue));
    const tagged = view.cards.flatMap(card => card.rows.filter(row => row.best).map(row => ({ card, row })));
    try {
      if (!priced.length) {
        assert(!view.best && !view.tags && !tagged.length, 'a pick is shown with nothing eligible');
      } else {
        assert(view.best && view.tags === 1 && tagged.length === 1, 'there is not exactly one pick');
        const [{ card, row }] = tagged;
        assert(row.shown && !row.soldOut, 'the pick is hidden or sold out');
        assert(priced.some(p => p.shop.name === card.name && p.row.name === row.name
                                && p.row.per === row.per && p.row.perValue === cheapest),
               `picked ${row.per}, but the cheapest eligible is ${cheapest}`);
        same([view.best.name, view.best.detail], [row.name, `${card.name} — ${row.per}/100g`], 'box');
      }
    } catch (error) {
      bestProblems.push(`${where}: ${error.message}`);
    }
    return view;
  }

  await check(`${label}: stats match the embedded JSON`, async () => {
    await load();
    await expectState(latest, {}, 'on load');
    await noteText('latest');
    await evaluate(click, '#stockToggle');
    await expectState(latest, { inStock: false }, 'all stock');
    await noteText('latest, all stock');
    return `${latest.coffees} rows, ${latest.sellers} of ${latest.attempted} roasters`;
  });

  await check(`${label}: links, sold-out tags and checked dates`, async () => {
    await load();
    await evaluate(click, '#stockToggle');   // filtered rows move to the end, so show them all
    const view = await evaluate(snapshot);
    same(view.cards.map(card => card.name), latest.shops.map(shop => shop.name), 'roaster cards');
    view.cards.forEach((card, i) => {
      const shop = latest.shops[i];
      same([card.note, card.shop], [shop.note, shop.shop], `${shop.name}: note and shop link`);
      same(card.rows.map(row => [row.name, row.link, row.soldOut, row.safe]),
           shop.rows.map(row => [row.name, row.link, row.soldOut, true]), `${shop.name}: rows`);
    });
  });

  await check(`${label}: search filter`, async () => {
    await load();
    const all = latest.shops.flatMap(shop => shop.rows);
    const queries = [all[0]?.name, all.find(row => row.cells[1] !== '-')?.cells[1],
                     all.at(-1)?.cells[4], 'sold out', 'zz-no-such-coffee'].filter(q => q && q !== '-');
    for (const query of queries) {
      await evaluate(type, '#search', query);
      await expectState(latest, { q: query.toLowerCase().trim() }, `search "${query.slice(0, 30)}"`);
    }
    await evaluate(type, '#search', '');
    await expectState(latest, {}, 'search cleared');
  });

  await check(`${label}: weight filter`, async () => {
    await load();
    for (const weight of ['small', 'large', 'all']) {
      await evaluate(click, `[data-weight="${weight}"]`);
      await expectState(latest, { weight }, `weight ${weight}`);
    }
  });

  await check(`${label}: price band filter`, async () => {
    await load();
    const bands = { b1: [null, 5], b2: [5, 10], b3: [10, 20], b4: [20, null], all: [null, null] };
    for (const [band, [min, max]] of Object.entries(bands)) {
      await evaluate(click, `[data-price="${band}"]`);
      await expectState(latest, { min, max }, `price ${band}`);
    }
    await evaluate(type, '#priceMin', '8');
    await evaluate(type, '#priceMax', '12.5');
    await expectState(latest, { min: 8, max: 12.5 }, 'price 8 to 12.5');
  });

  await check(`${label}: stock filter`, async () => {
    await load();
    const pressed = () => document.getElementById('stockToggle').getAttribute('aria-pressed');
    same(await evaluate(pressed), 'true', 'default');
    await evaluate(click, '#stockToggle');
    same(await evaluate(pressed), 'false', 'after one click');
    await expectState(latest, { inStock: false }, 'all stock');
    await evaluate(click, '[data-price="b1"]');
    await expectState(latest, { inStock: false, max: 5 }, 'all stock under $5');
    await evaluate(click, '#stockToggle');
    await expectState(latest, { max: 5 }, 'in stock under $5');
    return `${latest.shops.flatMap(shop => shop.rows).filter(row => row.soldOut).length} sold out`;
  });

  await check(`${label}: roaster filter`, async () => {
    await load();
    await evaluate(click, '#roasterDropdownBtn');
    same(await evaluate(() => [...document.querySelectorAll('#roasterList label')].map(l => l.textContent.slice(1))),
         latest.shops.map(shop => shop.name), 'dropdown names');
    await evaluate(click, '.dropdown-action-btn:last-child');
    await expectState(latest, { roasters: [] }, 'none selected');
    const picks = latest.shops.filter(shop => shop.rows.length).slice(0, 2).map(shop => shop.name);
    for (let i = 0; i < picks.length; i++) {
      await evaluate(tickRoaster, picks[i]);
      await expectState(latest, { roasters: picks.slice(0, i + 1) }, `${i + 1} selected`);
    }
    await evaluate(click, '.dropdown-action-btn:first-child');
    await expectState(latest, {}, 'all selected');
    const find = latest.shops.at(-1)?.name || '';
    await evaluate(type, '.roaster-dropdown-search', find);
    same(await evaluate(() => [...document.querySelectorAll('#roasterList label')]
           .filter(l => l.getClientRects().length).map(l => l.textContent.slice(1))),
         latest.shops.map(shop => shop.name).filter(n => n.toLowerCase().includes(find.toLowerCase())),
         'dropdown search');
  });

  await check(`${label}: sorting`, async () => {
    await load();
    await evaluate(click, '#stockToggle');
    const order = async () => (await evaluate(snapshot)).cards
      .map(card => card.rows.filter(row => row.shown).map(row => [row.name, row.per]));
    const listed = latest.shops.map(shop => shop.rows.map(row => [row.name, row.per]));
    // Array.sort is stable, so equal rows keep their listing order, as they should on the page.
    const value = per => latest.shops.flatMap(s => s.rows).find(row => row.per === per)?.perValue;
    const perValue = new Map(listed.flat().map(([, per]) => [per, value(per)]));
    const byPrice = ([, a], [, b]) => perValue.get(a) === perValue.get(b) ? 0 : perValue.get(a) - perValue.get(b);
    await evaluate(click, '[data-sort="price"]');
    same(await order(), listed.map(rows => [...rows].sort(byPrice)), 'by price');
    await expectState(latest, { inStock: false }, 'sorted by price');
    await evaluate(click, '[data-sort="alpha"]');
    same(await order(), listed.map(rows => [...rows].sort(([a], [b]) => a.localeCompare(b))), 'by name');
    await evaluate(click, '[data-sort="default"]');
    same(await order(), listed, 'default order');
  });

  // Run at phone width, so that each archive is also measured for overflow.
  await page.send('Emulation.setDeviceMetricsOverride',
                  { width: PHONE, height: 844, deviceScaleFactor: 1, mobile: true });

  await check(`${label}: every archive opens and Latest returns`, async () => {
    await load();
    for (const run of manifest.runs) {
      const value = `archives/${run.filename}`;
      const archive = JSON.parse(await readFile(path.join(root, value), 'utf8'));
      collect(archive);
      await evaluate(choose, value);
      await waitFor(`${run.filename} to open`, wanted => {
        if (getComputedStyle(document.getElementById('archive-msg')).display !== 'none') return 'failed';
        return document.getElementById('roasters').dataset.run === wanted;
      }, value);
      await expectState(model(archive), { inStock: false }, run.filename);
      await noteText(run.filename);
      await noteOverflow(run.filename);
      await evaluate(choose, '');
      await waitFor('Latest to return', () => document.getElementById('roasters').dataset.run === 'latest');
      await expectState(latest, {}, `Latest after ${run.filename}`);
    }
    return `${manifest.runs.length} archives`;
  });

  await check(`${label}: no sideways page overflow at ${PHONE}px`, async () => {
    await load();
    await noteOverflow('latest');
    await evaluate(click, '#stockToggle');
    await noteOverflow('all stock');
    await evaluate(click, '#roasterDropdownBtn');
    await noteOverflow('roaster list open');
    assert(!overflowProblems.length, overflowProblems.join('; '));
  });

  await page.send('Emulation.clearDeviceMetricsOverride');
  if (extra) await extra({ page, load, label, shops: latest.shops });

  await check(`${label}: Best Value is the cheapest visible in-stock row`, async () => {
    assert(!bestProblems.length, `${bestProblems.length} wrong, first ${bestProblems[0]}`);
    assert(bestStates, 'no state was examined');
    return `${bestStates} states`;
  });
  await check(`${label}: no "undefined", "null" or "NaN" in table text`, async () => {
    assert(!textProblems.length, `${textProblems.length} found, first ${textProblems[0]}`);
  });
  await check(`${label}: no console errors or uncaught exceptions`, async () => {
    assert(!page.errors.length, `${page.errors.length}, first ${page.errors[0]}`);
  });
}

// ── Hostile site ──

async function buildHostileSite() {
  const data = JSON.parse(await readFile(path.join(ROOT, 'tests/fixtures/page_data.json'), 'utf8'));
  // An archive from before url, available, currency, status and checked_at existed,
  // with the odd value types that some early runs stored.
  const old = structuredClone(data);
  for (const shop of old.roasters) {
    delete shop.status;
    delete shop.checked_at;
    for (const coffee of shop.coffees) {
      delete coffee.url;
      delete coffee.available;
      delete coffee.currency;
    }
  }
  Object.assign(old.roasters[0].coffees[1],
                { price: ['$24.00', '$40.00'], tasting_notes: null, price_per_100g: '$null' });

  const attack = '<img src=x onerror=window.__pwned=1>';
  const row = (name, url, price) => ({
    name, origin: `"><b>${attack}`, process: "' onmouseover='window.__pwned=1", roast_level: attack,
    tasting_notes: '</td></tr></table><script>window.__pwned=1</script>', price, weight: '100g',
    price_per_100g: price, url, available: true, currency: 'SGD',
  });
  // All dearer than the fixture's sold-out coffee, which must stay the cheapest row overall.
  data.provider = attack;
  data.roasters.push({
    name: `${attack} "Q'uote" & Co`, url: 'javascript:window.__pwned=1', status: 'fresh',
    checked_at: '2026-12-25T00:00:00+00:00', error: null, summary: `</script>${attack}`,
    coffees: [
      row(attack, 'javascript:window.__pwned=1', '$2.50'),
      row('Quote " onmouseover="window.__pwned=1', `https://shop.test/p?a="><img src=x onerror=1>`, '$3.00'),
      row('</span></td> data link', 'data:text/html,<script>1</script>', '$6.00'),
    ],
  }, {
    name: 'Broken "Shop"', url: 'https://broken.test/"onclick="window.__pwned=1', status: 'failed',
    checked_at: null, error: `</p>${attack}`, summary: null, coffees: [],
  });

  const root = await mkdtemp(path.join(tmpdir(), 'page-check-site-'));
  cleanup.folders.push(root);
  const template = await readFile(path.join(ROOT, 'page_template.html'), 'utf8');
  const json = JSON.stringify(data).replace(/</g, '\\u003c');
  await writeFile(path.join(root, 'index.html'), template.replace('__INLINE_DATA__', () => json));
  await mkdir(path.join(root, 'archives'));
  await writeFile(path.join(root, 'archives/old.json'), JSON.stringify(old));
  await writeFile(path.join(root, 'archives/manifest.json'), JSON.stringify({
    runs: [{ filename: 'old.json', scraped_at: attack, coffee_count: 8, provider: attack }],
  }));
  return root;
}

async function hostileChecks({ page, load, label }) {
  await check(`${label}: shop text stays text`, async () => {
    await load();
    await page.evaluate(click, '#stockToggle');
    await page.evaluate(click, '#roasterDropdownBtn');
    same(await page.evaluate(() => ({
      images: document.querySelectorAll('img').length,
      scripts: document.scripts.length,
      ran: window.__pwned ?? null,
      handlers: [...document.querySelectorAll('header *, footer *, #roasters *, #roasterList *, #best-value-container *')]
        .filter(node => [...node.attributes].some(a => a.name.startsWith('on'))).length,
      links: [...document.querySelectorAll('a[href]')].filter(a => !/^https?:/i.test(a.getAttribute('href'))).length,
    })), { images: 0, scripts: 1, ran: null, handlers: 0, links: 0 }, 'injected content');
  });
}

// ── Run ──

async function main() {
  const started = Date.now();
  const stop = async reason => {
    console.log(`FAIL  ${reason}`);
    await shutDown();
    process.exit(1);
  };
  const watchdog = setTimeout(() => stop('page check did not finish within 120 s'), 120000);
  for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, () => stop(`stopped by ${signal}`));
  try {
    const browser = await startBrowser();
    await checkSite(browser, 'index.html', ROOT);
    await checkSite(browser, 'hostile fixture', await buildHostileSite(), hostileChecks);
  } catch (error) {
    failures++;
    console.log(`FAIL  page check could not run: ${error.message}`);
  } finally {
    clearTimeout(watchdog);
    await shutDown();
  }
  console.log(`${failures ? `${failures} check(s) failed` : 'All page checks passed'} in `
              + `${((Date.now() - started) / 1000).toFixed(1)} s`);
  if (failures) process.exitCode = 1;
}

await main();
