/* Minimal fake DOM for the extractor tests: a tolerant HTML parser + the CSS selector subset the extractors use
 * (tag, .class, #id, [attr], [attr=v|*=|^=|$=|~=] with an optional " i" flag, :not([...]), compounds, descendant and
 * ">" combinators, comma lists). Not a browser: just enough to run app/device/extractor.js on small fixtures. */
'use strict';
const VOID = new Set(['img', 'br', 'meta', 'link', 'input', 'hr', 'source', 'area', 'base', 'col', 'wbr']);

function decode(s) {
  return s.replace(/&nbsp;/g, '\u00a0').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&euro;/g, '\u20ac');
}

class Node {
  constructor(tag, attrs) {
    this.tagName = tag ? tag.toUpperCase() : '#text';
    this._tag = tag || '';
    this._attrs = attrs || {};
    this.children = [];
    this.childNodes = [];
    this.parentElement = null;
    this._text = '';
  }
  getAttribute(n) { return Object.prototype.hasOwnProperty.call(this._attrs, n) ? this._attrs[n] : null; }
  hasAttribute(n) { return Object.prototype.hasOwnProperty.call(this._attrs, n); }
  get id() { return this._attrs.id || ''; }
  get textContent() { return this.childNodes.map((c) => (c.tagName === '#text' ? c._text : c.textContent)).join(''); }
  get naturalWidth() { return 0; }
  get width() { return 0; }
  get innerText() { return this.textContent; }
  querySelectorAll(sel) { return query(this, sel); }
  querySelector(sel) { return query(this, sel)[0] || null; }
}

function parse(html) {
  const root = new Node('#root');
  let cur = root;
  const re = /<!--[\s\S]*?-->|<(\/?)([a-zA-Z][\w:-]*)((?:\s+[^\s=>\/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?)*)\s*(\/?)>|([^<]+)/g;
  let m;
  while ((m = re.exec(html))) {
    if (m[0].startsWith('<!--')) continue;
    if (m[5] !== undefined) {
      const t = new Node(null);
      t._text = decode(m[5]);
      cur.childNodes.push(t);
      continue;
    }
    const closing = m[1] === '/', tag = m[2].toLowerCase();
    if (closing) {
      let n = cur;
      while (n && n._tag !== tag) n = n.parentElement;
      if (n && n.parentElement) cur = n.parentElement;
      continue;
    }
    const attrs = {};
    const are = /([^\s=\/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
    let a;
    while ((a = are.exec(m[3] || ''))) attrs[a[1].toLowerCase()] = decode(a[2] ?? a[3] ?? a[4] ?? '');
    const node = new Node(tag, attrs);
    node.parentElement = cur._tag === '#root' ? null : cur;
    cur.children.push(node);
    cur.childNodes.push(node);
    if (tag === 'script' || tag === 'style') {  // raw text up to the closing tag
      const end = html.indexOf('</' + tag, re.lastIndex);
      const body = html.slice(re.lastIndex, end < 0 ? html.length : end);
      const t = new Node(null);
      t._text = body;
      node.childNodes.push(t);
      re.lastIndex = end < 0 ? html.length : html.indexOf('>', end) + 1;
      continue;
    }
    if (!VOID.has(tag) && !m[4]) cur = node;
  }
  return root;
}

// ---- selectors
function splitTop(s, sep) {
  const out = [];
  let depth = 0, q = null, cur = '';
  for (const ch of s) {
    if (q) { if (ch === q) q = null; cur += ch; continue; }
    if (ch === '"' || ch === "'") { q = ch; cur += ch; continue; }
    if (ch === '[' || ch === '(') depth++;
    if (ch === ']' || ch === ')') depth--;
    if (ch === sep && depth === 0) { out.push(cur); cur = ''; } else cur += ch;
  }
  out.push(cur);
  return out.map((x) => x.trim()).filter(Boolean);
}

function parseCompound(s) {
  const c = { tag: null, classes: [], id: null, attrs: [], nots: [] };
  let i = 0;
  const ident = () => { const m = /^[-\w\u00c0-\uffff]+/.exec(s.slice(i)); if (!m) return ''; i += m[0].length; return m[0]; };
  if (s[i] === '*') i++; else if (/[a-zA-Z]/.test(s[i] || '')) c.tag = ident().toLowerCase();
  while (i < s.length) {
    const ch = s[i];
    if (ch === '.') { i++; c.classes.push(ident()); }
    else if (ch === '#') { i++; c.id = ident(); }
    else if (ch === '[') {
      const end = s.indexOf(']', i);
      const body = s.slice(i + 1, end);
      i = end + 1;
      const m = /^([-\w:]+)\s*(?:([~|^$*]?=)\s*(?:"([^"]*)"|'([^']*)'|([^\s\]]+))(?:\s+([iI]))?)?$/.exec(body.trim());
      if (!m) throw new Error('bad attr selector: ' + body);
      c.attrs.push({ name: m[1], op: m[2] || null, val: m[3] ?? m[4] ?? m[5] ?? '', ci: !!m[6] });
    } else if (s.startsWith(':not(', i)) {
      let depth = 1, j = i + 5;
      while (j < s.length && depth) { if (s[j] === '(') depth++; if (s[j] === ')') depth--; j++; }
      c.nots.push(parseCompound(s.slice(i + 5, j - 1)));
      i = j;
    } else throw new Error('unsupported selector: ' + s);
  }
  return c;
}

function parseSelector(sel) {
  // -> array of [{compound, comb}] where comb is the combinator linking to the PREVIOUS compound
  const parts = [];
  let buf = '', comb = ' ', depth = 0, q = null;
  const flush = () => { if (buf) { parts.push({ c: parseCompound(buf), comb }); buf = ''; } };
  for (const ch of sel.trim()) {
    if (q) { if (ch === q) q = null; buf += ch; continue; }
    if (ch === '"' || ch === "'") { q = ch; buf += ch; continue; }
    if (ch === '[' || ch === '(') depth++;
    if (ch === ']' || ch === ')') depth--;
    if (depth === 0 && ch === '>') { flush(); comb = '>'; continue; }
    if (depth === 0 && /\s/.test(ch)) { flush(); if (comb !== '>') comb = ' '; continue; }
    buf += ch;
  }
  flush();
  return parts;
}

function matchCompound(el, c) {
  if (c.tag && el._tag !== c.tag) return false;
  if (c.id && el._attrs.id !== c.id) return false;
  const cls = (el._attrs.class || '').split(/\s+/);
  if (!c.classes.every((k) => cls.includes(k))) return false;
  for (const a of c.attrs) {
    if (!el.hasAttribute(a.name)) return false;
    if (!a.op) continue;
    let v = el.getAttribute(a.name), w = a.val;
    if (a.ci) { v = v.toLowerCase(); w = w.toLowerCase(); }
    if (a.op === '=' && v !== w) return false;
    if (a.op === '*=' && !v.includes(w)) return false;
    if (a.op === '^=' && !v.startsWith(w)) return false;
    if (a.op === '$=' && !v.endsWith(w)) return false;
    if (a.op === '~=' && !v.split(/\s+/).includes(w)) return false;
  }
  return !c.nots.some((n) => matchCompound(el, n));
}

function matchParts(el, parts, idx) {
  if (!matchCompound(el, parts[idx].c)) return false;
  if (idx === 0) return true;
  if (parts[idx].comb === '>') return !!el.parentElement && matchParts(el.parentElement, parts, idx - 1);
  for (let p = el.parentElement; p; p = p.parentElement) if (matchParts(p, parts, idx - 1)) return true;
  return false;
}

function allElements(root, out = []) {
  for (const c of root.children) { out.push(c); allElements(c, out); }
  return out;
}

function query(root, sel) {
  const groups = splitTop(sel, ',').map(parseSelector);
  return allElements(root).filter((el) => groups.some((parts) => parts.length && matchParts(el, parts, parts.length - 1)));
}

function makeDocument(html) {
  const root = parse(html);
  const htmlEl = allElements(root).find((e) => e._tag === 'html') || root;
  const titleEl = allElements(root).find((e) => e._tag === 'title');
  const body = allElements(root).find((e) => e._tag === 'body') || root;
  return {
    querySelector: (s) => query(root, s)[0] || null,
    querySelectorAll: (s) => query(root, s),
    documentElement: Object.assign(htmlEl, { outerHTML: html }),
    body,
    title: titleEl ? titleEl.textContent : '',
  };
}

module.exports = { makeDocument, parse, query };
