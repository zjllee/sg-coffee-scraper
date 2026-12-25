#!/usr/bin/env python3
"""Refresh the Singapore coffee price catalogue and render its report."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile

from fetcher import Fetcher, clean_url
from local_extractor import extract_roaster_local


BASE = Path(__file__).parent



def generate_report(data: dict):
    """Generate coffee_report.html with dynamic JS rendering and archive support."""
    inline_json = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")

    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Singapore Coffee Report</title>
<style>
  :root {
    --bg: #0f1114; --surface: #1a1d23; --surface2: #22262e;
    --border: #2d3139; --text: #e4e4e7; --muted: #9ca3af;
    --accent: #c8a97e; --accent2: #a67c52; --green: #6ee7b7;
    --blue: #93c5fd; --red: #fca5a5; --gold: #fbbf24;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.6;
  }
  .container { max-width: 1400px; margin: 0 auto; padding: 2rem 1rem; }
  header {
    text-align: center; padding: 3rem 1rem;
    border-bottom: 1px solid var(--border); margin-bottom: 2rem;
  }
  header h1 { font-size: 2.5rem; color: var(--accent); margin-bottom: 0.5rem; }
  header p { color: var(--muted); }
  .stats {
    display: flex; gap: 1rem; justify-content: center; flex-wrap: wrap; margin-bottom: 2rem;
  }
  .stat { background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 1.25rem 2rem; text-align: center; }
  .stat .num { font-size: 2rem; font-weight: 700; color: var(--accent); }
  .stat .lbl { color: var(--muted); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; }
  /* "of N" line, shown only while a filter is narrowing the stat above it */
  .stat .sub { color: var(--muted); font-size: 0.72rem; margin-top: 0.2rem; opacity: 0.75; min-height: 0.95rem; }
  .highlight-card {
    background: linear-gradient(135deg, rgba(251,191,36,0.1), rgba(200,169,126,0.1));
    border: 1px solid var(--gold); border-radius: 12px;
    padding: 1.5rem; text-align: center; margin-bottom: 2rem;
  }
  .highlight-label { color: var(--gold); font-size: 0.8rem; text-transform: uppercase;
    letter-spacing: 0.1em; font-weight: 600; }
  .highlight-name { font-size: 1.3rem; font-weight: 700; margin: 0.25rem 0; }
  .highlight-detail { color: var(--muted); }
  .filter-bar {
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 1rem 1.25rem; margin-bottom: 2rem; display: flex; gap: 1rem; flex-wrap: wrap;
    align-items: center;
  }
  .filter-bar input {
    flex: 1; min-width: 200px; padding: 0.6rem 1rem; border-radius: 8px;
    border: 1px solid var(--border); background: var(--surface2); color: var(--text);
    font-size: 0.95rem; outline: none;
  }
  .filter-bar input:focus { border-color: var(--accent); }
  .filter-group { display: flex; align-items: center; gap: 0.4rem; flex-wrap: wrap; }
  .filter-label { color: var(--muted); font-size: 0.8rem; text-transform: uppercase;
    letter-spacing: 0.05em; white-space: nowrap; }
  .filter-btn {
    padding: 0.4rem 0.85rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--muted); font-size: 0.82rem;
    cursor: pointer; transition: all 0.15s;
  }
  .filter-btn:hover { border-color: var(--accent); color: var(--accent); }
  .filter-btn.active { background: var(--accent); color: #000; border-color: var(--accent); font-weight: 600; }
  /* Price / 100g custom range inputs — override the wide .filter-bar input rule */
  .filter-bar input.price-input {
    flex: 0 0 auto; width: 68px; min-width: 0; padding: 0.35rem 0.5rem;
    border-radius: 6px; font-size: 0.82rem; text-align: right;
  }
  .price-sep { color: var(--muted); font-size: 0.82rem; }
  tr.hidden-row { display: none; }
  .roaster-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 12px; padding: 1.5rem; margin-bottom: 1.5rem;
  }
  .roaster-header {
    display: flex; justify-content: space-between; align-items: baseline;
    margin-bottom: 0.75rem;
  }
  .roaster-header h2 { font-size: 1.3rem; }
  .roaster-header a { color: var(--accent); text-decoration: none; font-size: 0.85rem; }
  .roaster-header a:hover { text-decoration: underline; }
  .count { color: var(--muted); font-weight: 400; font-size: 0.95rem; }
  .roaster-summary { color: var(--muted); font-style: italic; margin-bottom: 0.75rem; font-size: 0.9rem; }
  .error-msg { color: var(--red); font-size: 0.9rem; }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
  th { text-align: left; padding: 0.6rem 0.75rem; border-bottom: 2px solid var(--border);
    color: var(--muted); font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em; }
  td { padding: 0.5rem 0.75rem; border-bottom: 1px solid var(--border); vertical-align: top; }
  tr:hover { background: var(--surface2); }
  .best-value { background: rgba(251,191,36,0.06); }
  .best-tag {
    display: inline-block; background: var(--gold); color: #000; font-size: 0.65rem;
    padding: 0.1rem 0.4rem; border-radius: 4px; font-weight: 700; margin-left: 0.5rem;
    vertical-align: middle;
  }
  .notes { max-width: 200px; font-style: italic; color: var(--muted); }
  footer {
    text-align: center; padding: 2rem; border-top: 1px solid var(--border);
    color: var(--muted); font-size: 0.85rem; margin-top: 2rem;
  }
  /* Roaster dropdown */
  .roaster-dropdown-wrap { position: relative; }
  .roaster-dropdown-btn {
    padding: 0.4rem 0.85rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); font-size: 0.82rem;
    cursor: pointer; display: flex; align-items: center; gap: 0.4rem; white-space: nowrap;
    transition: border-color 0.15s;
  }
  .roaster-dropdown-btn:hover { border-color: var(--accent); }
  .roaster-dropdown-btn.has-filter { border-color: var(--accent); color: var(--accent); }
  .roaster-dropdown-panel {
    display: none; position: absolute; top: calc(100% + 6px); left: 0; z-index: 100;
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    padding: 0.5rem; min-width: 260px; max-height: 320px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.4);
  }
  .roaster-dropdown-panel.open { display: flex; flex-direction: column; gap: 0.25rem; }
  .roaster-dropdown-search {
    padding: 0.45rem 0.75rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); font-size: 0.82rem; outline: none;
    margin-bottom: 0.25rem;
  }
  .roaster-dropdown-search:focus { border-color: var(--accent); }
  .roaster-list {
    overflow-y: auto; max-height: 210px; display: flex; flex-direction: column; gap: 1px;
  }
  .roaster-list label {
    display: flex; align-items: center; gap: 0.5rem; padding: 0.35rem 0.5rem;
    border-radius: 5px; cursor: pointer; font-size: 0.82rem; color: var(--text);
    transition: background 0.1s;
  }
  .roaster-list label:hover { background: var(--surface2); }
  .roaster-list input[type=checkbox] { accent-color: var(--accent); width: 14px; height: 14px; flex-shrink: 0; }
  .dropdown-actions {
    display: flex; gap: 0.4rem; padding-top: 0.4rem;
    border-top: 1px solid var(--border); margin-top: 0.25rem;
  }
  .dropdown-action-btn {
    flex: 1; padding: 0.35rem; border-radius: 5px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--muted); font-size: 0.78rem;
    cursor: pointer; text-align: center; transition: all 0.15s;
  }
  .dropdown-action-btn:hover { border-color: var(--accent); color: var(--accent); }
  /* Archive select */
  .archive-select {
    padding: 0.4rem 0.85rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); font-size: 0.82rem;
    cursor: pointer; outline: none;
  }
  .archive-select:focus { border-color: var(--accent); }
  .archive-msg {
    color: var(--muted); font-size: 0.8rem; font-style: italic;
    text-align: center; padding: 0.5rem; display: none;
  }
  @media (max-width: 768px) {
    header h1 { font-size: 1.8rem; }
    .stats { flex-direction: column; align-items: center; }
    th, td { padding: 0.4rem 0.5rem; font-size: 0.8rem; }
  }
</style>
</head>
<body>
<header>
  <h1>Singapore Coffee Report</h1>
  <p id="subtitle"></p>
  <p id="scraped-date" style="margin-top:0.3rem; font-size:0.85rem;"></p>
</header>
<div class="container">
  <div class="stats" id="stats"></div>
  <div id="best-value-container"></div>
  <div class="filter-bar">
    <input type="text" id="search" placeholder="Search coffees, origins, tasting notes..." oninput="applyFilters()">
    <div class="filter-group">
      <span class="filter-label">Weight</span>
      <button class="filter-btn active" data-weight="all" onclick="setWeight(this,'all')">All</button>
      <button class="filter-btn" data-weight="small" onclick="setWeight(this,'small')">&lt; 400g</button>
      <button class="filter-btn" data-weight="large" onclick="setWeight(this,'large')">&gt; 400g</button>
    </div>
    <div class="filter-group">
      <span class="filter-label">Price / 100g</span>
      <button class="filter-btn active" data-price="all" onclick="setPriceBand(this,null,null)">All</button>
      <button class="filter-btn" data-price="b1" onclick="setPriceBand(this,null,5)">&lt; $5</button>
      <button class="filter-btn" data-price="b2" onclick="setPriceBand(this,5,10)">$5&ndash;10</button>
      <button class="filter-btn" data-price="b3" onclick="setPriceBand(this,10,20)">$10&ndash;20</button>
      <button class="filter-btn" data-price="b4" onclick="setPriceBand(this,20,null)">$20+</button>
      <input class="price-input" type="number" id="priceMin" min="0" step="0.5"
             placeholder="min" oninput="onPriceInput()" title="Minimum price per 100g">
      <span class="price-sep">&ndash;</span>
      <input class="price-input" type="number" id="priceMax" min="0" step="0.5"
             placeholder="max" oninput="onPriceInput()" title="Maximum price per 100g">
    </div>
    <div class="filter-group">
      <span class="filter-label">Sort rows by</span>
      <button class="filter-btn active" data-sort="default" onclick="setSort(this,'default')">Default</button>
      <button class="filter-btn" data-sort="price" onclick="setSort(this,'price')">Price / 100g &#8593;</button>
      <button class="filter-btn" data-sort="alpha" onclick="setSort(this,'alpha')">A &rarr; Z</button>
    </div>
    <div class="filter-group">
      <span class="filter-label">Roasters</span>
      <div class="roaster-dropdown-wrap" id="roasterDropdownWrap">
        <button class="roaster-dropdown-btn" id="roasterDropdownBtn" onclick="toggleRoasterDropdown(event)">
          <span id="roasterBtnLabel">All roasters</span> &#9660;
        </button>
        <div class="roaster-dropdown-panel" id="roasterDropdownPanel">
          <input class="roaster-dropdown-search" type="text" placeholder="Find roaster..." oninput="filterRoasterList(this)">
          <div class="roaster-list" id="roasterList"></div>
          <div class="dropdown-actions">
            <button class="dropdown-action-btn" onclick="selectAllRoasters()">Select all</button>
            <button class="dropdown-action-btn" onclick="deselectAllRoasters()">Deselect all</button>
          </div>
        </div>
      </div>
    </div>
    <div class="filter-group" id="archive-group">
      <span class="filter-label">Run</span>
      <select class="archive-select" id="archive-select">
        <option value="">Latest</option>
      </select>
    </div>
  </div>
  <p class="archive-msg" id="archive-msg">Archive browsing requires an HTTP server. Run: python -m http.server 8000</p>
  <div id="roasters"></div>
</div>
<footer id="footer"></footer>
<script>
const INLINE_DATA = """ + inline_json + """;

let currentData = null;
let currentWeight = 'all';
let currentSort = 'default';
let priceMin = null;   // inclusive lower bound on price per 100g (null = no bound)
let priceMax = null;   // exclusive upper bound on price per 100g (null = no bound)
let totalCoffees = 0;  // unfiltered totals for the current run, for the "of N" line
let totalRoasters = 0;
let hiddenRoasters = new Set();
let originalOrders = new WeakMap();

// ── Helpers ──
function esc(s) {
  if (!s) return '';
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function parseGrams(weightStr) {
  if (!weightStr || weightStr === '-') return null;
  const s = weightStr.toLowerCase().replace(/\\s/g, '');
  const kg = s.match(/^([\\d.]+)kg$/);
  if (kg) return parseFloat(kg[1]) * 1000;
  const g = s.match(/^([\\d.]+)g$/);
  if (g) return parseFloat(g[1]);
  return null;
}

function parsePricePer100g(str) {
  if (!str || str === '-') return Infinity;
  const m = str.match(/\\$?([\\d.]+)/);
  return m ? parseFloat(m[1]) : Infinity;
}

// ── Data Loading ──
function loadData(data) {
  currentData = data;
  hiddenRoasters.clear();
  originalOrders = new WeakMap();
  renderAll();
}

async function loadFromUrl(url) {
  try {
    const resp = await fetch(url);
    if (!resp.ok) throw new Error('fetch failed');
    const data = await resp.json();
    document.getElementById('archive-msg').style.display = 'none';
    loadData(data);
  } catch (e) {
    document.getElementById('archive-msg').style.display = 'block';
  }
}

async function loadArchiveList() {
  try {
    const resp = await fetch('archives/manifest.json');
    if (!resp.ok) return;
    const manifest = await resp.json();
    const select = document.getElementById('archive-select');
    (manifest.runs || []).forEach(run => {
      const opt = document.createElement('option');
      opt.value = 'archives/' + run.filename;
      const date = run.scraped_at || run.filename;
      const info = run.coffee_count + ' coffees, ' + (run.provider || '?');
      opt.textContent = date + ' (' + info + ')';
      select.appendChild(opt);
    });
  } catch (e) {
    // No archives yet or file:// — silently ignore
  }
}

document.getElementById('archive-select').addEventListener('change', function() {
  if (this.value) {
    loadFromUrl(this.value);
  } else {
    document.getElementById('archive-msg').style.display = 'none';
    loadData(INLINE_DATA);
  }
});

// ── Rendering ──
function renderAll() {
  const data = currentData;
  const roasters = (data.roasters || []).slice().sort((a, b) => a.name.localeCompare(b.name));

  totalCoffees = roasters.reduce((s, r) => s + (r.coffees || []).length, 0);
  totalRoasters = roasters.filter(r => r.coffees && r.coffees.length > 0).length;

  // Stats. The Coffees/Roasters numbers are filled in by updateStats() so they
  // track the filters; Attempted is a property of the run, so it stays fixed.
  document.getElementById('stats').innerHTML =
    '<div class="stat"><div class="num" id="stat-coffees"></div><div class="lbl">Coffees</div>' +
      '<div class="sub" id="stat-coffees-sub"></div></div>' +
    '<div class="stat"><div class="num" id="stat-roasters"></div><div class="lbl">Roasters</div>' +
      '<div class="sub" id="stat-roasters-sub"></div></div>' +
    '<div class="stat"><div class="num">' + roasters.length + '</div><div class="lbl">Attempted</div>' +
      '<div class="sub"></div></div>';

  // Roaster cards (best-value highlight is applied by applyFilters, below)
  const container = document.getElementById('roasters');
  container.innerHTML = roasters.map((r, i) => renderRoasterCard(r, i)).join('');

  // Header
  const provider = data.provider || 'Claude API';
  document.getElementById('subtitle').textContent =
    'Extracted via ' + provider + ' from ' + roasters.length + ' roasters';
  document.getElementById('scraped-date').textContent = 'Scraped: ' + (data.scraped_at || '');
  document.getElementById('footer').innerHTML =
    '<p>Generated by coffee_agent.py using ' + esc(provider) + '</p>';

  // Rebuild filters
  buildRoasterDropdown();
  applyFilters();
}

function renderRoasterCard(r, index) {
  const coffees = r.coffees || [];
  const error = r.error;
  const name = r.name;
  const url = r.url;

  if (error && !coffees.length) {
    return '<div class="roaster-card">' +
      '<div class="roaster-header"><h2>' + esc(name) + '</h2>' +
      '<a href="' + esc(url) + '" target="_blank">Visit Shop</a></div>' +
      '<p class="error-msg">Error: ' + esc(error) + '</p></div>';
  }

  if (!coffees.length) return '';

  const summaryHtml = r.summary
    ? '<p class="roaster-summary">' + esc(r.summary) + '</p>'
    : '';

  const rows = coffees.map(c => {
    return '<tr>' +
      '<td>' + esc(c.name) + '</td>' +
      '<td>' + esc(c.origin || '-') + '</td>' +
      '<td>' + esc(c.process || '-') + '</td>' +
      '<td>' + esc(c.roast_level || '-') + '</td>' +
      '<td class="notes">' + esc(c.tasting_notes || '-') + '</td>' +
      '<td>' + esc(c.price || '-') + '</td>' +
      '<td>' + esc(c.weight || '-') + '</td>' +
      '<td>' + esc(c.price_per_100g || '-') + '</td>' +
      '</tr>';
  }).join('');

  return '<div class="roaster-card">' +
    '<div class="roaster-header">' +
    '<h2>' + esc(name) + ' <span class="count">(' + coffees.length + ' coffees)</span></h2>' +
    '<a href="' + esc(url) + '" target="_blank">Visit Shop</a></div>' +
    summaryHtml +
    '<div class="table-wrap"><table><thead><tr>' +
    '<th>Name</th><th>Origin</th><th>Process</th><th>Roast</th>' +
    '<th>Tasting Notes</th><th>Price</th><th>Weight</th><th>Per 100g</th>' +
    '</tr></thead><tbody>' + rows + '</tbody></table></div></div>';
}

// ── Filter buttons ──
function setWeight(btn, val) {
  currentWeight = val;
  document.querySelectorAll('[data-weight]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}

// Price/100g band presets fill the min/max boxes, which stay the source of truth.
function setPriceBand(btn, min, max) {
  priceMin = min;
  priceMax = max;
  document.getElementById('priceMin').value = (min === null ? '' : min);
  document.getElementById('priceMax').value = (max === null ? '' : max);
  document.querySelectorAll('[data-price]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}

// Typing a custom bound drops the preset highlight (unless it matches one).
function onPriceInput() {
  const rawMin = document.getElementById('priceMin').value.trim();
  const rawMax = document.getElementById('priceMax').value.trim();
  priceMin = rawMin === '' ? null : parseFloat(rawMin);
  priceMax = rawMax === '' ? null : parseFloat(rawMax);
  if (isNaN(priceMin)) priceMin = null;
  if (isNaN(priceMax)) priceMax = null;
  document.querySelectorAll('[data-price]').forEach(b => b.classList.remove('active'));
  const match = { 'all': [null, null], 'b1': [null, 5], 'b2': [5, 10],
                  'b3': [10, 20], 'b4': [20, null] };
  document.querySelectorAll('[data-price]').forEach(b => {
    const [m, x] = match[b.dataset.price];
    if (m === priceMin && x === priceMax) b.classList.add('active');
  });
  applyFilters();
}

function setSort(btn, val) {
  currentSort = val;
  document.querySelectorAll('[data-sort]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}

// ── Roaster dropdown ──
function buildRoasterDropdown() {
  hiddenRoasters.clear();
  const list = document.getElementById('roasterList');
  list.innerHTML = '';
  document.querySelectorAll('.roaster-card').forEach((card, i) => {
    const id = 'rc-' + i;
    card.dataset.rcid = id;
    const h2 = card.querySelector('h2');
    if (!h2) return;
    const name = h2.childNodes[0].textContent.trim();
    const label = document.createElement('label');
    label.dataset.name = name.toLowerCase();
    label.innerHTML = '<input type="checkbox" checked onchange="toggleRoaster(\\'' + id + '\\', this.checked)"> ' + name;
    list.appendChild(label);
  });
  updateRoasterBtnLabel();
}

function toggleRoasterDropdown(e) {
  e.stopPropagation();
  document.getElementById('roasterDropdownPanel').classList.toggle('open');
}

function filterRoasterList(input) {
  const q = input.value.toLowerCase();
  document.querySelectorAll('#roasterList label').forEach(lbl => {
    lbl.style.display = lbl.dataset.name.includes(q) ? '' : 'none';
  });
}

function toggleRoaster(id, checked) {
  if (checked) hiddenRoasters.delete(id);
  else hiddenRoasters.add(id);
  updateRoasterBtnLabel();
  applyFilters();
}

function selectAllRoasters() {
  hiddenRoasters.clear();
  document.querySelectorAll('#roasterList input').forEach(cb => cb.checked = true);
  updateRoasterBtnLabel();
  applyFilters();
}

function deselectAllRoasters() {
  document.querySelectorAll('.roaster-card').forEach(c => hiddenRoasters.add(c.dataset.rcid));
  document.querySelectorAll('#roasterList input').forEach(cb => cb.checked = false);
  updateRoasterBtnLabel();
  applyFilters();
}

function updateRoasterBtnLabel() {
  const total = document.querySelectorAll('.roaster-card').length;
  const hidden = hiddenRoasters.size;
  const btn = document.getElementById('roasterDropdownBtn');
  const lbl = document.getElementById('roasterBtnLabel');
  if (hidden === 0) {
    lbl.textContent = 'All roasters';
    btn.classList.remove('has-filter');
  } else {
    lbl.textContent = (total - hidden) + ' / ' + total + ' roasters';
    btn.classList.add('has-filter');
  }
}

document.addEventListener('click', e => {
  const wrap = document.getElementById('roasterDropdownWrap');
  if (wrap && !wrap.contains(e.target)) {
    document.getElementById('roasterDropdownPanel').classList.remove('open');
  }
});

// ── Core filter + sort ──
function applyFilters() {
  const q = document.getElementById('search').value.toLowerCase().trim();
  let shownCoffees = 0, shownRoasters = 0;

  document.querySelectorAll('.roaster-card').forEach(card => {
    if (hiddenRoasters.has(card.dataset.rcid)) {
      card.style.display = 'none';
      return;
    }

    const tbody = card.querySelector('tbody');
    if (!tbody) { card.style.display = ''; return; }

    if (!originalOrders.has(tbody)) {
      originalOrders.set(tbody, Array.from(tbody.rows));
    }

    const rows = Array.from(tbody.rows);
    let visibleCount = 0;

    rows.forEach(row => {
      const cells = Array.from(row.cells).map(c => c.textContent.toLowerCase());
      const weightCell = row.cells[6] ? row.cells[6].textContent.trim() : '';
      const grams = parseGrams(weightCell);

      const matchesSearch = !q || cells.some(c => c.includes(q));
      const matchesWeight =
        currentWeight === 'all' ? true :
        currentWeight === 'small' ? (grams === null || grams < 400) :
        (grams !== null && grams > 400);

      // Price / 100g band. Unpriced rows are dropped whenever a bound is set —
      // they can't satisfy a price question either way.
      let matchesPrice = true;
      if (priceMin !== null || priceMax !== null) {
        const per = parsePricePer100g(row.cells[7] ? row.cells[7].textContent : '');
        matchesPrice = isFinite(per)
          && (priceMin === null || per >= priceMin)
          && (priceMax === null || per < priceMax);
      }

      const visible = matchesSearch && matchesWeight && matchesPrice;
      row.classList.toggle('hidden-row', !visible);
      if (visible) visibleCount++;
    });

    const visibleRows = rows.filter(r => !r.classList.contains('hidden-row'));
    const hiddenRows = rows.filter(r => r.classList.contains('hidden-row'));

    if (currentSort === 'price') {
      visibleRows.sort((a, b) => {
        const pa = parsePricePer100g(a.cells[7] ? a.cells[7].textContent : '');
        const pb = parsePricePer100g(b.cells[7] ? b.cells[7].textContent : '');
        return pa - pb;
      });
    } else if (currentSort === 'alpha') {
      visibleRows.sort((a, b) =>
        (a.cells[0] ? a.cells[0].textContent : '').localeCompare(
         b.cells[0] ? b.cells[0].textContent : ''));
    } else {
      const orig = originalOrders.get(tbody);
      visibleRows.sort((a, b) => orig.indexOf(a) - orig.indexOf(b));
    }

    [...visibleRows, ...hiddenRows].forEach(r => tbody.appendChild(r));
    // Hide a roaster whose every row was filtered out. Roasters that scraped
    // zero coffees (errors) have no rows at all and stay visible.
    card.style.display = (rows.length > 0 && visibleCount === 0) ? 'none' : '';

    // Keep each card's own "(N coffees)" header in step with the top stats.
    const countEl = card.querySelector('h2 .count');
    if (countEl) {
      countEl.textContent = (visibleCount === rows.length)
        ? '(' + rows.length + ' coffees)'
        : '(' + visibleCount + ' of ' + rows.length + ' coffees)';
    }

    shownCoffees += visibleCount;
    if (visibleCount > 0) shownRoasters++;
  });

  updateStats(shownCoffees, shownRoasters);
  updateBestValue();
}

// Coffees/Roasters stats track the visible set; the "of N" line appears only
// when a filter is actually hiding something.
function updateStats(shownCoffees, shownRoasters) {
  const pairs = [
    ['stat-coffees', shownCoffees, totalCoffees],
    ['stat-roasters', shownRoasters, totalRoasters],
  ];
  pairs.forEach(([id, shown, total]) => {
    const num = document.getElementById(id);
    const sub = document.getElementById(id + '-sub');
    if (!num) return;
    num.textContent = shown;
    if (sub) sub.textContent = (shown === total) ? '' : 'of ' + total;
  });
}

// Recompute the Best Value box + row tag over whatever is currently visible
// (respects the roaster, search, weight and price filters). Reads the rendered DOM
// directly, so it needs no mapping back to the source data.
function updateBestValue() {
  document.querySelectorAll('tr.best-value').forEach(r => r.classList.remove('best-value'));
  document.querySelectorAll('span.best-tag').forEach(s => s.remove());

  let best = null;
  let bestVal = Infinity;
  document.querySelectorAll('.roaster-card').forEach(card => {
    if (card.style.display === 'none') return;
    const h2 = card.querySelector('h2');
    const roaster = (h2 && h2.childNodes[0]) ? h2.childNodes[0].textContent.trim() : '';
    const tbody = card.querySelector('tbody');
    if (!tbody) return;
    Array.from(tbody.rows).forEach(row => {
      if (row.classList.contains('hidden-row')) return;
      const per = parsePricePer100g(row.cells[7] ? row.cells[7].textContent : '');
      if (per > 0 && per < bestVal) {
        bestVal = per;
        best = {
          row: row,
          roaster: roaster,
          coffee: row.cells[0] ? row.cells[0].textContent.trim() : '',
          per100g: row.cells[7] ? row.cells[7].textContent.trim() : ''
        };
      }
    });
  });

  const bv = document.getElementById('best-value-container');
  if (best) {
    best.row.classList.add('best-value');
    if (best.row.cells[0]) {
      best.row.cells[0].insertAdjacentHTML('beforeend', ' <span class="best-tag">BEST VALUE</span>');
    }
    bv.innerHTML =
      '<div class="highlight-card">' +
      '<div class="highlight-label">Best Value</div>' +
      '<div class="highlight-name">' + esc(best.coffee) + '</div>' +
      '<div class="highlight-detail">' + esc(best.roaster) + ' &mdash; ' + esc(best.per100g) + '/100g</div>' +
      '</div>';
  } else {
    bv.innerHTML = '';
  }
}

// ── Init ──
loadData(INLINE_DATA);
loadArchiveList();
</script>
</body>
</html>"""

    out_path = BASE / "coffee_report.html"
    out_path.write_text(html, encoding="utf-8")



def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write_json(path, data):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                            prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _legacy_roaster(roaster):
    rows = [{"url": None, "available": None, "currency": None, **row}
            for row in roaster.get("coffees", [])]
    default_status = ("stale" if rows else "failed") if roaster.get("error") else (
        "fresh" if rows else "failed")
    return {"checked_at": None, "status": default_status, **roaster, "coffees": rows}


def _timestamp(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _refresh_one(bookmark, old, fetcher, now, strict_beans):
    name, url = bookmark["name"], clean_url(bookmark["url"])
    coffees, summary, error, method = extract_roaster_local(
        name, url, fetcher, platform=bookmark.get("platform"), strict_beans=strict_beans,
        beans_only=bookmark.get("beans_only", False),
    )
    if old and old["coffees"] and (error or not coffees):
        return {**old, "url": url, "status": "stale",
                "error": error or "Shop returned zero coffees after previously listing coffees"}
    checked_at = now.astimezone(timezone.utc).isoformat(timespec="seconds") if error is None else (old or {}).get("checked_at")
    return {
        "name": name, "url": url, "coffees": coffees, "summary": summary,
        "error": error, "method": method, "status": "failed" if error else "fresh",
        "checked_at": checked_at,
    }


def refresh(bookmarks, previous, fetcher, *, now, max_age=24, force=False, only=None,
            strict_beans=True):
    """Return refreshed catalogue data, retaining usable previous rows on failure."""
    old = {roaster["name"]: _legacy_roaster(roaster) for roaster in previous.get("roasters", [])}
    results = {}
    with (ThreadPoolExecutor(max_workers=1) as shopify,
          ThreadPoolExecutor(max_workers=8) as other):
        for bookmark in bookmarks:
            name = bookmark["name"]
            prior = old.get(name)
            if only is not None and name not in only:
                if prior:
                    results[name] = prior
                continue
            checked = _timestamp(prior["checked_at"]) if prior else None
            if checked and not force and 0 <= (now - checked).total_seconds() / 3600 < max_age:
                results[name] = prior
                continue
            queue = shopify if bookmark.get("platform") == "shopify" else other
            results[name] = queue.submit(_refresh_one, bookmark, prior, fetcher, now, strict_beans)

        roasters = [result if isinstance(result, dict) else result.result() for result in results.values()]
    return {"scraped_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"), "provider": "local", "roasters": roasters}


def _coffee_data(data):
    return {roaster["name"]: sorted(json.dumps(row, sort_keys=True, ensure_ascii=False)
                                    for row in _legacy_roaster(roaster)["coffees"])
            for roaster in data.get("roasters", []) if roaster.get("coffees")}


def archive_previous_run(base, previous):
    scraped_at = previous.get("scraped_at") or "unknown"
    directory = base / "archives"
    filename = f"{scraped_at.replace(':', '-')}.json"
    directory.mkdir(exist_ok=True)
    archive = directory / filename
    manifest_path = directory / "manifest.json"
    manifest = _read_json(manifest_path, {"runs": []})
    if not archive.exists():
        _write_json(archive, previous)
    if any(run.get("filename") == filename for run in manifest["runs"]):
        return
    roasters = previous.get("roasters", [])
    manifest["runs"].append({
        "filename": filename, "scraped_at": scraped_at,
        "coffee_count": sum(len(roaster.get("coffees", [])) for roaster in roasters),
        "roaster_count": len(roasters), "provider": previous.get("provider", "unknown"),
    })
    manifest["runs"].sort(key=lambda run: run["scraped_at"], reverse=True)
    _write_json(manifest_path, manifest)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Refresh the Singapore coffee price catalogue.")
    parser.add_argument("--max-age", type=float, default=24, metavar="HOURS")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--only", action="append", metavar="NAME",
                        help="Refresh a named roaster. Repeat for multiple roasters.")
    parser.add_argument("--keep-formats", action="store_true",
                        help="Include drip bags, capsules and instant coffee.")
    args = parser.parse_args(argv)
    if not math.isfinite(args.max_age) or args.max_age < 0:
        parser.error("--max-age must be a finite, non-negative duration")
    bookmarks = _read_json(BASE / "roasters.json", [])
    names = {bookmark["name"].casefold(): bookmark["name"] for bookmark in bookmarks}
    only = None
    if args.only:
        unknown = [name for name in args.only if name.casefold() not in names]
        if unknown:
            parser.error(f"unknown roaster(s): {', '.join(unknown)}")
        only = {names[name.casefold()] for name in args.only}
    data_path = BASE / "roaster_data.json"
    previous = _read_json(data_path, {})
    output = refresh(bookmarks, previous, Fetcher(), now=datetime.now(timezone.utc),
                     max_age=args.max_age, force=args.force, only=only,
                     strict_beans=not args.keep_formats)
    if previous and _coffee_data(previous) != _coffee_data(output):
        archive_previous_run(BASE, previous)
    _write_json(data_path, output)
    generate_report(output)
    shutil.copy2(BASE / "coffee_report.html", BASE / "index.html")

    total = 0
    for roaster in output["roasters"]:
        count = len(roaster["coffees"])
        total += count
        error = f" ({roaster['error']})" if roaster.get("error") else ""
        print(f"{roaster['name']}: {count} rows, {roaster['status']}{error}")
    print(f"{total} coffee rows across {len(output['roasters'])} roasters")
    return 0 if total else 1


if __name__ == "__main__":
    raise SystemExit(main())

