/* Smart browsing extractor (served by GET /v1/device/extractor.js; contract: docs/smart-browsing.md).
 *
 * Injected by the app into the invisible WebView after the store page loaded:
 *   const result = await window.__SA_EXTRACT(job.extractor, job);
 * Returns the Result the app posts to POST /v1/device/jobs/{id}/result:
 *   {ok, final_url, blocked, items: [...], page_language, page_currency, page_currency_source,
 *    requested_currency, duration_ms, bytes, error, html}
 *
 * Currency is NEVER guessed: every item carries `currency_source`
 *   'page'    - a currency code from the page's own data (embedded state JSON, price objects)
 *   'meta'    - JSON-LD `priceCurrency` / `og:price:currency` / `product:price:currency`
 *   'symbol'  - the code or symbol inside the rendered price text ("MAD 45,90", "45,90 Dhs", "US $12.34")
 *   'unknown' - nothing on the page said which currency it is -> `currency: null` (the API then drops the price)
 * `page_currency` is what the store REALLY served, even when the job asked for another currency
 * (`requested_currency`): a mismatch is reported, never overridden.
 * Pure DOM, ES2017, no dependencies. Never throws (every extractor is wrapped); waits up to ~8 s for products to
 * render. Never interacts with captchas / bot checks: they are reported as `blocked: true`.
 */
(function (root) {
  'use strict';

  var MAX_ITEMS = 60;
  var WAIT_MS = 8000;
  var MAX_HTML = 1500000;

  // ------------------------------------------------------------------ small helpers
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function q(sel, el) { try { return (el || document).querySelector(sel); } catch (e) { return null; } }
  function qa(sel, el) {
    try { return Array.prototype.slice.call((el || document).querySelectorAll(sel)); } catch (e) { return []; }
  }
  function first(el, sels) {
    for (var i = 0; i < sels.length; i++) { var n = q(sels[i], el); if (n) return n; }
    return null;
  }
  function clean(s) { return (s == null ? '' : String(s)).replace(/[\s\u00a0\u202f]+/g, ' ').trim(); }
  function txt(el) { return el ? clean(el.textContent) : ''; }
  function firstText(el, sels) {
    for (var i = 0; i < sels.length; i++) { var t = txt(q(sels[i], el)); if (t) return t; }
    return '';
  }
  function abs(u) {
    if (!u || typeof u !== 'string') return null;
    u = u.trim();
    if (!u || /^(javascript|data|mailto|tel):/i.test(u)) return null;
    try {
      var x = new URL(u, location.href);
      if (x.protocol === 'http:') x.protocol = 'https:';
      return x.protocol === 'https:' ? x.href : null;
    } catch (e) { return null; }
  }
  function attr(el, names) {
    if (!el) return null;
    for (var i = 0; i < names.length; i++) { var v = el.getAttribute && el.getAttribute(names[i]); if (v) return v; }
    return null;
  }
  function largestFromSrcset(ss) {
    if (!ss) return null;
    var best = null, bestW = -1;
    ss.split(',').forEach(function (part) {
      var bits = part.trim().split(/\s+/);
      if (!bits[0]) return;
      var w = parseFloat(bits[1] || '1') || 1;
      if (w > bestW) { bestW = w; best = bits[0]; }
    });
    return best;
  }
  function imgSrc(img) {
    if (!img) return null;
    var u = largestFromSrcset(attr(img, ['srcset', 'data-srcset'])) ||
      attr(img, ['data-old-hires', 'data-src', 'data-lazy-src', 'data-original', 'data-defer-load', 'src']);
    u = abs(u);
    return u && !/^data:/.test(u) ? u : null;
  }
  function aliFull(u) { return u ? u.replace(/(\.(?:jpe?g|png|webp))_[^/?#]*$/i, '$1') : u; }
  function uniq(arr) {
    var seen = {}, out = [];
    (arr || []).forEach(function (x) { if (x && !seen[x]) { seen[x] = 1; out.push(x); } });
    return out;
  }
  function safeJSON(s) { try { return JSON.parse(s); } catch (e) { return null; } }

  // deep search a JSON tree for objects matching `test` (bounded)
  function deepFind(node, test, out, depth, seen) {
    out = out || []; depth = depth || 0; seen = seen || [];
    if (!node || typeof node !== 'object' || depth > 14 || out.length > 400) return out;
    if (seen.indexOf(node) >= 0) return out;
    seen.push(node);
    if (seen.length > 60000) return out;
    if (!Array.isArray(node) && test(node)) { out.push(node); return out; }
    var keys = Object.keys(node);
    for (var i = 0; i < keys.length; i++) {
      var v = node[keys[i]];
      if (v && typeof v === 'object') deepFind(v, test, out, depth + 1, seen);
    }
    return out;
  }
  function scriptJSON(id) { var s = q('script#' + id); return s ? safeJSON(s.textContent) : null; }
  function scriptsText() { return qa('script:not([src])').map(function (s) { return s.textContent || ''; }); }

  // ------------------------------------------------------------------ prices / currencies
  var ISO = ['EUR', 'USD', 'GBP', 'MAD', 'CHF', 'AED', 'SAR', 'EGP', 'INR', 'CAD', 'AUD', 'PLN', 'SEK', 'NOK', 'DKK',
    'TRY', 'JPY', 'DZD', 'TND', 'BRL', 'MXN', 'CNY', 'KRW', 'SGD', 'HKD', 'NZD', 'ZAR', 'CZK', 'HUF', 'RON', 'QAR',
    'KWD', 'ILS', 'RUB'];
  var SYMBOLS = [
    ['US$', 'USD'], ['C$', 'CAD'], ['CA$', 'CAD'], ['A$', 'AUD'], ['AU$', 'AUD'], ['R$', 'BRL'], ['S$', 'SGD'],
    ['HK$', 'HKD'], ['NZ$', 'NZD'], ['E£', 'EGP'], ['د.م.', 'MAD'], ['د.إ', 'AED'], ['ر.س', 'SAR'], ['ج.م', 'EGP'],
    ['€', 'EUR'], ['£', 'GBP'], ['₹', 'INR'], ['¥', 'JPY'], ['₩', 'KRW'], ['₺', 'TRY'], ['zł', 'PLN'], ['Kč', 'CZK'],
    ['Fr.', 'CHF']
  ];
  var WORDS = [[/\bdhs?\b/i, 'MAD'], [/\bdirhams?\b/i, 'MAD'], [/\btl\b/i, 'TRY'], [/\bkr\.?(?=\s|\d|$)/i, 'SEK'],
    [/\brs\.?\s?(?=\d)/i, 'INR']];

  function dollarCurrency() {
    var h = typeof location !== 'undefined' ? location.hostname : '';
    if (/\.ca$/.test(h)) return 'CAD';
    if (/\.com\.au$/.test(h)) return 'AUD';
    if (/\.com\.mx$/.test(h)) return 'MXN';
    if (/\.com\.sg$/.test(h)) return 'SGD';
    var j = (root.__SA_JOB && root.__SA_JOB.currency) || '';
    return /^(USD|CAD|AUD|MXN|SGD|NZD|HKD)$/.test(j) ? j : 'USD';
  }

  function detectCurrency(s) {
    if (!s) return null;
    var m = String(s).toUpperCase().match(/\b([A-Z]{3})\b/g);
    if (m) { for (var i = 0; i < m.length; i++) if (ISO.indexOf(m[i]) >= 0) return m[i]; }
    for (var j = 0; j < SYMBOLS.length; j++) if (s.indexOf(SYMBOLS[j][0]) >= 0) return SYMBOLS[j][1];
    for (var k = 0; k < WORDS.length; k++) if (WORDS[k][0].test(s)) return WORDS[k][1];
    if (s.indexOf('$') >= 0) return dollarCurrency();
    return null;
  }

  // "1.234,56 €" / "MAD 1,234.00" / "1 234,56 DH" / "199,–" / "$12" -> number (null when none)
  function parseNumber(s) {
    if (s == null) return null;
    if (typeof s === 'number') return isFinite(s) ? s : null;
    s = String(s).replace(/[,.][–—-]+/g, '').replace(/[\u00a0\u202f\u2009' ]/g, '');
    var m = s.match(/\d[\d.,]*/);
    if (!m) return null;
    var n = m[0].replace(/[.,]+$/, '');
    var hasDot = n.indexOf('.') >= 0, hasComma = n.indexOf(',') >= 0;
    if (hasDot && hasComma) {
      var dec = n.lastIndexOf('.') > n.lastIndexOf(',') ? '.' : ',';
      n = n.split(dec === '.' ? ',' : '.').join('');
      n = n.replace(dec, '.');
    } else if (hasComma) {
      var tail = n.split(',').pop();
      n = (tail.length === 1 || tail.length === 2) && n.split(',').length === 2 ? n.replace(',', '.') : n.split(',').join('');
    } else if (hasDot) {
      var parts = n.split('.');
      if (parts.length > 2 || parts[parts.length - 1].length === 3) n = parts.join('');
    }
    var v = parseFloat(n);
    return isFinite(v) ? Math.round(v * 100) / 100 : null;
  }

  function parsePrice(s) {
    var t = clean(s);
    if (!t || !/\d/.test(t)) return { value: null, currency: detectCurrency(t) };
    // ranges ("10,00 € à 20,00 €", "$5 - $9"): the first price
    var range = t.split(/\s(?:-|–|à|to|bis|a)\s/i)[0];
    return { value: parseNumber(range), currency: detectCurrency(t) };
  }

  // ------------------------------------------------------------------ page state
  var BLOCK_URL = /\/sorry\/|captcha|_____tmd_____|\/punish|validatecaptcha|\/blocked\?|px-captcha|\/challenge|\/cdn-cgi\/challenge/i;
  var BLOCK_TEXT = /robot check|verify you are human|unusual traffic|are you a robot|not a robot|enter the characters you see|saisissez les caract|geben sie die zeichen|introduce los caracteres|slide to verify|please slide|press (?:&|and) hold|pardon our interruption|request unsuccessful|attention required|just a moment\.\.\.|access denied|zugriff verweigert|accès refusé|bot detection|vérifiez que vous êtes humain/i;

  function isBlocked() {
    try {
      if (BLOCK_URL.test(location.href)) return true;
      if (q('form[action*="validateCaptcha"], #captchacharacters, #px-captcha, .g-recaptcha, iframe[src*="recaptcha"], ' +
        'iframe[src*="hcaptcha"], #nc_1_n1z, .nc_wrapper, #baxia-punish, [id*="captcha-container"], #challenge-form')) {
        return true;
      }
      var title = clean(document.title);
      if (/robot check|captcha|access denied|just a moment|attention required/i.test(title)) return true;
      var body = document.body ? clean((document.body.innerText || '').slice(0, 4000)) : '';
      return body.length < 3000 && BLOCK_TEXT.test(body);
    } catch (e) { return false; }
  }

  function pageLanguage() {
    var l = (document.documentElement.getAttribute('lang') || '').trim().toLowerCase();
    if (!l) { var m = q('meta[http-equiv="content-language"]'); l = m ? (m.getAttribute('content') || '').toLowerCase() : ''; }
    return l ? l.replace('_', '-').split('-')[0].slice(0, 8) : null;
  }

  // What currency the page REALLY shows. Only page-owned signals: never the currency the job asked for.
  // Returns {currency, source} ('meta' | 'page' | 'symbol') or null when the page says nothing.
  function stateObjects() {
    var out = aliStates();
    var nd = scriptJSON('__NEXT_DATA__');
    if (nd) out.push(nd);
    try { if (root.__PRELOADED_STATE__) out.push(root.__PRELOADED_STATE__); } catch (e) { /* */ }
    return out;
  }

  function isoCode(v) {
    if (typeof v !== 'string') return null;
    var c = clean(v).toUpperCase();
    return /^[A-Z]{3}$/.test(c) && ISO.indexOf(c) >= 0 ? c : null;
  }

  function pageCurrency() {
    try {
      var m = isoCode(meta(['product:price:currency', 'og:price:currency', 'priceCurrency']));
      if (m) return { currency: m, source: 'meta' };
      var ld = [];
      ldNodes().forEach(function (j) {
        deepFind(j, function (n) { return !!isoCode(n.priceCurrency); }, ld);
      });
      for (var i = 0; i < ld.length; i++) {
        var c = isoCode(ld[i].priceCurrency);
        if (c) return { currency: c, source: 'meta' };
      }
      var counts = {}, best = null;
      stateObjects().forEach(function (o) {
        var hits = [];
        deepFind(o, function (n) {
          return !!(isoCode(n.currencyCode) || isoCode(n.currency) || isoCode(n.currencyUnit));
        }, hits);
        hits.forEach(function (n) {
          var cc = isoCode(n.currencyCode) || isoCode(n.currency) || isoCode(n.currencyUnit);
          counts[cc] = (counts[cc] || 0) + 1;
          if (!best || counts[cc] > counts[best]) best = cc;
        });
      });
      if (best) return { currency: best, source: 'page' };
      var sym = txt(q('.a-price-symbol')) || (q('#twister-plus-price-data-price-unit') || {}).value || '';
      var sc = sym ? detectCurrency(sym) : null;
      if (sc) return { currency: sc, source: 'symbol' };
    } catch (e) { /* a page without any currency signal stays honest: null */ }
    return null;
  }

  function bytesLoaded() {
    try {
      var total = 0;
      (performance.getEntriesByType('navigation') || []).concat(performance.getEntriesByType('resource') || [])
        .forEach(function (e) { total += e.transferSize || 0; });
      return total;
    } catch (e) { return 0; }
  }

  async function waitFor(fn, ms) {
    var end = Date.now() + (ms || WAIT_MS);
    while (Date.now() < end) {
      try { if (isBlocked()) return false; var v = fn(); if (v) return v; } catch (e) { /* keep polling */ }
      await sleep(300);
    }
    try { return fn(); } catch (e) { return null; }
  }

  async function nudgeLazy() {  // scroll a little so lazy images / cards render
    try {
      for (var i = 0; i < 3; i++) { window.scrollBy(0, Math.max(600, window.innerHeight || 800)); await sleep(200); }
      window.scrollTo(0, 0);
      await sleep(150);
    } catch (e) { /* ignore */ }
  }

  function item(o) {
    var p = o.priceText != null ? parsePrice(o.priceText) : { value: o.price, currency: null };
    var op = o.originalText != null ? parsePrice(o.originalText) : { value: o.original_price, currency: null };
    var images = uniq((o.images || []).concat(o.image ? [o.image] : []).map(abs).filter(Boolean));
    if (o.image) { var main = abs(o.image); images = uniq([main].concat(images)); }
    var rating = o.rating;
    if (typeof rating === 'string') { var rm = rating.match(/\d+(?:[.,]\d+)?/); rating = rm ? parseFloat(rm[0].replace(',', '.')) : null; }
    if (rating != null && !(rating >= 0 && rating <= 5)) rating = null;
    var rc = o.review_count;
    if (typeof rc === 'string') rc = parseCount(rc);
    var price = typeof p.value === 'number' && p.value > 0 ? p.value : null;
    var orig = typeof op.value === 'number' && price && op.value > price ? op.value : null;
    // never guess: an explicit code from the page's data beats the symbol in the price text, and when neither
    // says anything the currency stays null (currency_source 'unknown')
    var cur = null, curSrc = 'unknown';
    if (typeof o.currency === 'string' && /^[A-Za-z]{3}$/.test(o.currency.trim())) {
      cur = o.currency.trim().toUpperCase();
      curSrc = o.currency_source || 'page';
    } else if (p.currency) {
      cur = p.currency;
      curSrc = 'symbol';
    }
    return {
      title: clean(o.title).slice(0, 300), url: abs(o.url), price: price,
      currency: cur, currency_source: curSrc, original_price: orig,
      image: images[0] || null, images: images.slice(0, 12), rating: rating == null ? null : rating,
      review_count: typeof rc === 'number' && isFinite(rc) ? rc : null,
      in_stock: typeof o.in_stock === 'boolean' ? o.in_stock : null, delivery_eta: o.delivery_eta ? clean(o.delivery_eta).slice(0, 120) : '',
      brand: o.brand ? clean(o.brand).slice(0, 120) : null, model: o.model ? clean(o.model).slice(0, 120) : null,
      gtin: o.gtin ? String(o.gtin).replace(/\D/g, '') || null : null, specs: o.specs || {},
      description: o.description ? clean(o.description).slice(0, 2000) : null
    };
  }

  function parseCount(s) {
    if (s == null) return null;
    if (typeof s === 'number') return Math.round(s);
    var t = clean(s).toLowerCase();
    var k = t.match(/(\d+(?:[.,]\d+)?)\s*([km])\b/);
    if (k) return Math.round(parseFloat(k[1].replace(',', '.')) * (k[2] === 'k' ? 1000 : 1000000));
    var d = (t.split('(')[0].match(/\d[\d.,\s\u00a0]*/) || t.match(/\d[\d.,\s\u00a0]*/) || [''])[0].replace(/\D/g, '');
    return d ? parseInt(d, 10) : null;
  }

  // This app sells PHYSICAL products: movies / series / e-books / audio pages are never results
  // (mirrored by relevance.MEDIA_URL on the server, which re-checks every item).
  var MEDIA_URL = /\/gp\/video\/|\/video\/detail|\/prime-?video|primevideo\.|\/amazon-video|ref=atv_|\/kindle-dbs\/|\/gp\/kindle|\/ebooks?\/|\/e-books?\/|\/audible|audible\.[a-z.]+\/|\/audiobooks?\/|netflix\.com|spotify\.com|\/movies?\/|\/tv-shows?\//i;
  var MEDIA_BADGE = /prime video|kindle edition|kindle ebook|audible|audiobook|amazon music|buy episodes|rent or buy/i;
  function isMediaCard(card) {
    if (!card) return false;
    var hit = qa('a[href]', card).some(function (a) { return MEDIA_URL.test(a.getAttribute('href') || ''); });
    return hit || MEDIA_BADGE.test(clean(card.textContent).slice(0, 600));
  }

  function finalize(items) {
    var seen = {}, out = [];
    (items || []).forEach(function (it) {
      if (!it || !it.url || !it.title || it.title.length < 2 || seen[it.url]) return;
      if (MEDIA_URL.test(it.url)) return;
      seen[it.url] = 1;
      out.push(it);
    });
    return out.slice(0, MAX_ITEMS);
  }

  // ------------------------------------------------------------------ generic sources
  function ldNodes() {
    var out = [];
    qa('script[type="application/ld+json"]').forEach(function (s) {
      var j = safeJSON((s.textContent || '').trim());
      if (j) out.push(j);
    });
    return out;
  }
  function types(n) { var t = n && n['@type']; return Array.isArray(t) ? t : (t ? [t] : []); }
  function ldProduct(n) {
    var off = Array.isArray(n.offers) ? n.offers[0] : n.offers;
    off = off || {};
    if (off['@type'] === 'AggregateOffer' && off.lowPrice != null && off.price == null) off = Object.assign({}, off, { price: off.lowPrice });
    var imgs = Array.isArray(n.image) ? n.image : (n.image ? [n.image] : []);
    imgs = imgs.map(function (x) { return typeof x === 'object' ? (x.url || x.contentUrl) : x; });
    var ar = n.aggregateRating || {};
    var avail = String(off.availability || '').toLowerCase();
    return item({
      title: n.name, url: n.url || off.url || location.href, price: parseNumber(off.price),
      currency: off.priceCurrency || null, currency_source: off.priceCurrency ? 'meta' : 'unknown',
      images: imgs, rating: ar.ratingValue != null ? parseFloat(ar.ratingValue) : null,
      review_count: ar.reviewCount || ar.ratingCount || null, brand: n.brand && (n.brand.name || n.brand),
      model: n.model || n.mpn, gtin: n.gtin13 || n.gtin12 || n.gtin || n.gtin14, description: n.description,
      in_stock: avail ? avail.indexOf('instock') >= 0 : null
    });
  }
  function fromLD() {
    var out = [];
    function walk(n, d) {
      if (!n || typeof n !== 'object' || d > 10 || out.length > MAX_ITEMS) return;
      if (Array.isArray(n)) { n.forEach(function (x) { walk(x, d + 1); }); return; }
      var t = types(n);
      if (t.indexOf('Product') >= 0) { out.push(ldProduct(n)); return; }
      if (t.indexOf('ListItem') >= 0) {
        if (n.item && typeof n.item === 'object') { walk(n.item, d + 1); return; }
        if (n.url && n.name) { out.push(item({ title: n.name, url: n.url })); return; }
      }
      Object.keys(n).forEach(function (k) { if (n[k] && typeof n[k] === 'object') walk(n[k], d + 1); });
    }
    ldNodes().forEach(function (j) { walk(j, 0); });
    return out;
  }
  function meta(names) {
    for (var i = 0; i < names.length; i++) {
      var m = q('meta[property="' + names[i] + '"], meta[name="' + names[i] + '"], meta[itemprop="' + names[i] + '"]');
      if (m && m.getAttribute('content')) return m.getAttribute('content');
    }
    return null;
  }
  function fromOG() {
    var title = meta(['og:title', 'twitter:title']) || document.title;
    if (!title) return [];
    var link = q('link[rel="canonical"]');
    return [item({
      title: title, url: (link && link.getAttribute('href')) || meta(['og:url']) || location.href,
      price: parseNumber(meta(['product:price:amount', 'og:price:amount', 'price'])),
      currency: meta(['product:price:currency', 'og:price:currency', 'priceCurrency']), currency_source: 'meta',
      images: [meta(['og:image', 'og:image:secure_url', 'twitter:image'])], description: meta(['og:description'])
    })];
  }

  // product-ish objects inside embedded JSON state (Next.js / Apollo / runParams)
  function fromState(objs) {
    var found = [];
    objs.forEach(function (o) {
      deepFind(o, function (n) {
        var name = n.name || n.title || n.productName || n.displayName;
        if (typeof name === 'object' && name) name = name.displayTitle || name.title || name.value;
        var url = n.canonicalUrl || n.url || n.productUrl || n.link || n.href || n.pdpUrl;
        var price = n.price != null || n.priceInfo || n.prices || n.currentPrice || n.salePrice;
        return typeof name === 'string' && name.length > 2 && typeof url === 'string' && /^(\/|https?:)/.test(url) && !!price;
      }, found);
    });
    return found.map(function (n) {
      var name = n.name || n.title || n.productName || n.displayName;
      if (typeof name === 'object') name = name.displayTitle || name.title || name.value;
      var pr = n.priceInfo || n.prices || n;
      var cur = pr.currentPrice || pr.salePrice || pr.price || pr.priceDisplay;
      var curText = cur && typeof cur === 'object' ? (cur.priceString || cur.formattedPrice || cur.price || cur.minPrice || cur.amount) : cur;
      var was = pr.wasPrice || pr.originalPrice || pr.listPrice || pr.strikethroughPrice;
      var wasText = was && typeof was === 'object' ? (was.priceString || was.formattedPrice || was.price || was.minPrice) : was;
      var img = n.image || n.imageUrl || n.thumbnailUrl || (n.imageInfo && n.imageInfo.thumbnailUrl) || n.mediaUrl || n.imgUrl;
      if (img && typeof img === 'object') img = img.url || img.imgUrl || img.src;
      var currency = (cur && typeof cur === 'object' && (cur.currencyUnit || cur.currencyCode || cur.currency)) || pr.currency || pr.currencyCode || null;
      return item({
        title: name, url: n.canonicalUrl || n.url || n.productUrl || n.link || n.href || n.pdpUrl,
        priceText: curText != null ? String(curText) : null, originalText: wasText != null ? String(wasText) : null,
        currency: typeof currency === 'string' && /^[A-Z]{3}$/.test(currency) ? currency : null,
        image: typeof img === 'string' ? img : null, rating: n.averageRating || n.rating || null,
        review_count: n.numberOfReviews || n.reviewCount || null, brand: typeof n.brand === 'string' ? n.brand : null
      });
    });
  }

  // generic DOM: elements showing a price, climbed up to a card holding a link + image
  var PRICE_RX = /(?:[€£$¥₹₩₺]|\b(?:EUR|USD|GBP|MAD|DH|CHF|AED|SAR|EGP|INR|CAD|AUD|PLN|SEK|TRY|JPY|DZD|TND)\b)\s?\d|\d[\d.,\u00a0\u202f ]*\s?(?:[€£$¥₹]|\b(?:EUR|USD|GBP|MAD|DH|Dhs|CHF|AED|SAR|EGP|INR|CAD|AUD|zł|kr|TL)\b)/i;
  function heuristicCards(linkRx) {
    var cards = [], seenCard = [];
    var leaves = qa('span, div, p, b, strong, ins').filter(function (el) {
      if (el.children.length > 3) return false;
      var t = txt(el);
      return t.length > 0 && t.length < 40 && PRICE_RX.test(t);
    }).slice(0, 600);
    leaves.forEach(function (leaf) {
      var el = leaf;
      for (var d = 0; d < 7 && el && el !== document.body; d++) {
        el = el.parentElement;
        if (!el) break;
        var a = qa('a[href]', el).filter(function (x) { return !linkRx || linkRx.test(x.getAttribute('href') || ''); })[0];
        var img = q('img', el);
        if (a && img) {
          if (seenCard.indexOf(el) < 0 && txt(el).length < 1500) { seenCard.push(el); cards.push({ el: el, a: a, img: img, priceEl: leaf }); }
          break;
        }
      }
    });
    return cards.map(function (c) {
      var title = firstText(c.el, ['h2', 'h3', 'h4', '[role="heading"]', '[class*="title" i]', '[class*="name" i]']) ||
        clean(c.a.getAttribute('title') || c.a.getAttribute('aria-label') || txt(c.a)) || clean(c.img.getAttribute('alt'));
      return item({ title: title, url: c.a.getAttribute('href'), priceText: txt(c.priceEl), image: imgSrc(c.img) });
    });
  }

  // ------------------------------------------------------------------ Amazon
  function amazonCardUrl(card, asin) {
    var a = first(card, ['a.a-link-normal.s-no-outline', 'h2 a', 'a[href*="/dp/"]']);
    var href = a ? a.getAttribute('href') : null;
    if (asin && /^[A-Z0-9]{10}$/.test(asin)) return location.origin + '/dp/' + asin;
    return href;
  }
  async function amazonSearch() {
    var sel = 'div.s-result-item[data-asin]:not([data-asin=""])[data-component-type="s-search-result"], div[data-asin]:not([data-asin=""]).s-result-item';
    await waitFor(function () { return qa(sel).length > 0; });
    var cards = qa(sel).filter(function (c) { return !isMediaCard(c); });
    return cards.map(function (c) {
      var asin = c.getAttribute('data-asin');
      var h2 = q('h2', c);
      var title = (h2 && (h2.getAttribute('aria-label') || txt(q('span', h2)) || txt(h2))) || firstText(c, ['[data-cy="title-recipe"] span']);
      var priceEl = first(c, ['.a-price:not([data-a-strike]) .a-offscreen', '.a-price .a-offscreen', '[data-cy="price-recipe"] .a-offscreen']);
      var origEl = first(c, ['.a-price[data-a-strike] .a-offscreen', '.a-text-price .a-offscreen']);
      var ratingText = firstText(c, ['.a-icon-star-small .a-icon-alt', '.a-icon-star-mini .a-icon-alt', 'i[class*="a-star"] .a-icon-alt', '.a-icon-alt']);
      var rcEl = first(c, ['a[href*="customerReviews"] span', '[data-csa-c-func-deps="aui-da-a-popover"] + span', 'span.s-underline-text', '[aria-label*="rating" i]']);
      return item({
        title: title, url: amazonCardUrl(c, asin), priceText: priceEl ? txt(priceEl) : null,
        originalText: origEl ? txt(origEl) : null, image: imgSrc(q('img.s-image', c)), rating: ratingText || null,
        review_count: rcEl ? (rcEl.getAttribute('aria-label') || txt(rcEl)) : null
      });
    });
  }

  function amazonImages() {
    var out = [];
    var land = q('#landingImage, #imgBlkFront, #main-image, #ebooksImgBlkFront');
    if (land) {
      var dyn = safeJSON(land.getAttribute('data-a-dynamic-image') || '');
      if (dyn) {
        Object.keys(dyn).sort(function (a, b) { return (dyn[b][0] || 0) - (dyn[a][0] || 0); }).slice(0, 1).forEach(function (u) { out.push(u); });
      }
      out.push(land.getAttribute('data-old-hires'));
    }
    scriptsText().forEach(function (s) {
      if (s.indexOf('colorImages') < 0 && s.indexOf('"hiRes"') < 0) return;
      var rx = /"(?:hiRes|large)"\s*:\s*"(https:[^"]+)"/g, m;
      while ((m = rx.exec(s)) && out.length < 30) out.push(m[1]);
    });
    qa('#altImages img, .imageThumbnail img').forEach(function (img) {
      var u = imgSrc(img);
      if (u) out.push(u.replace(/\._[A-Za-z0-9,_-]+_\.(jpe?g|png|webp)/i, '.$1'));
    });
    return uniq(out.map(abs).filter(Boolean)).filter(function (u) { return !/sprite|transparent-pixel|grey-pixel/.test(u); });
  }
  function rowsToSpecs(rows, specs) {
    rows.forEach(function (tr) {
      var k = txt(q('th, td.a-span3, td:first-child, .a-text-bold', tr));
      var v = txt(q('td:last-child, td.a-span9', tr));
      k = k.replace(/[:\u200f\u200e]+/g, '').trim();
      if (k && v && k !== v && k.length < 80) specs[k] = v.slice(0, 300);
    });
  }
  async function amazonProduct() {
    await waitFor(function () { return q('#productTitle, #title'); });
    var specs = {};
    rowsToSpecs(qa('#productOverview_feature_div tr, #poExpander tr'), specs);
    rowsToSpecs(qa('#productDetails_techSpec_section_1 tr, #productDetails_techSpec_section_2 tr, #productDetails_detailBullets_sections1 tr, #technicalSpecifications_section_1 tr'), specs);
    qa('#detailBullets_feature_div li').forEach(function (li) {
      var parts = txt(li).split(/\s*[:\u200f\u200e]+\s*/);
      if (parts.length >= 2 && parts[0].length < 80) specs[parts[0].replace(/[\u200f\u200e]/g, '')] = parts.slice(1).join(' ').slice(0, 300);
    });
    qa('#feature-bullets li span.a-list-item, #feature-bullets li').slice(0, 8).forEach(function (li, i) {
      var t = txt(li);
      if (t && !specs['Feature ' + (i + 1)]) specs['Feature ' + (i + 1)] = t.slice(0, 300);
    });
    var priceEl = first(document, ['#corePrice_feature_div .a-price:not([data-a-strike]) .a-offscreen', '#corePriceDisplay_desktop_feature_div .a-price:not([data-a-strike]) .a-offscreen',
      '#corePrice_mobile_feature_div .a-price .a-offscreen', '#apex_desktop .a-price .a-offscreen', '#tp_price_block_total_price_ww .a-offscreen',
      '#priceblock_dealprice', '#priceblock_ourprice', '#price_inside_buybox', '#newBuyBoxPrice', '#kindle-price', '.a-price .a-offscreen']);
    var priceText = priceEl ? txt(priceEl) : null;
    var hidden = q('#twister-plus-price-data-price');
    if ((!priceText || !/\d/.test(priceText)) && hidden) {
      var unit = q('#twister-plus-price-data-price-unit');
      priceText = (unit ? unit.value || '' : '') + ' ' + hidden.value;
    }
    var origEl = first(document, ['#corePriceDisplay_desktop_feature_div .basisPrice .a-offscreen', '.basisPrice .a-offscreen', '#corePrice_feature_div .a-price[data-a-strike] .a-offscreen', '.a-price[data-a-strike] .a-offscreen']);
    var avail = txt(q('#availability'));
    var inStock = q('#add-to-cart-button, #buy-now-button') ? true : (avail ? !/unavailable|indisponible|nicht verfügbar|no disponible|non disponibile|out of stock/i.test(avail) : null);
    var brand = txt(q('#bylineInfo')).replace(/^(visit the|visiter la boutique|besuche den|visita la tienda|visita lo store)\s*/i, '').replace(/\s*(store|boutique|-store|tienda)$/i, '') ||
      specs.Brand || specs.Marque || specs.Marke || specs.Marca || null;
    var canonical = q('link[rel="canonical"]');
    var asin = (location.pathname.match(/\/(?:dp|gp\/product)\/([A-Z0-9]{10})/i) || [])[1];
    // the price text usually carries the symbol / code; when it doesn't, the page's own signals decide
    var amzCur = (priceText ? detectCurrency(priceText) : null) ? null : (pageCurrency() || {});
    return [item({
      title: txt(q('#productTitle')) || txt(q('#title')), url: asin ? location.origin + '/dp/' + asin.toUpperCase() : (canonical && canonical.getAttribute('href')) || location.href,
      priceText: priceText, originalText: origEl ? txt(origEl) : null, images: amazonImages(),
      currency: amzCur ? (amzCur.currency || null) : null,
      currency_source: amzCur ? (amzCur.source || 'unknown') : null,
      rating: (q('#acrPopover') && q('#acrPopover').getAttribute('title')) || firstText(document, ['[data-hook="rating-out-of-text"]', '#acrPopover .a-icon-alt']) || null,
      review_count: firstText(document, ['#acrCustomerReviewText']) || null, in_stock: inStock,
      delivery_eta: firstText(document, ['#mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE_LARGE', '#deliveryBlockMessage .a-text-bold', '#deliveryBlockMessage']),
      brand: brand, model: specs['Model Number'] || specs['Item model number'] || specs['Numéro du modèle de l\'article'] || specs['Modellnummer'] || null,
      gtin: specs.EAN || specs.UPC || specs.GTIN || null, specs: specs,
      description: txt(q('#productDescription')) || null
    })];
  }

  // ------------------------------------------------------------------ AliExpress
  function aliStates() {
    var out = [];
    try { if (root._dida_config_ && root._dida_config_._init_data_) out.push(root._dida_config_._init_data_); } catch (e) { /* */ }
    try { if (root.runParams) out.push(root.runParams); } catch (e) { /* */ }
    try { if (root.__INIT_DATA__) out.push(root.__INIT_DATA__); } catch (e) { /* */ }
    if (!out.length) {
      scriptsText().forEach(function (s) {
        var m = s.match(/(?:_init_data_|runParams|__INIT_DATA__)\s*=\s*(\{[\s\S]*\})\s*;?\s*$/);
        if (m) { var j = safeJSON(m[1]); if (j) out.push(j); }
      });
    }
    return out;
  }
  function aliItemUrl(id) { return 'https://' + location.hostname + '/item/' + id + '.html'; }

  // AliExpress serves whatever `aep_usuc_f` it accepted - which is not always what we asked for. Read the real
  // currency from the page: runParams / __INIT_DATA__ price objects, og:price:currency, JSON-LD, else the symbol
  // or code inside the rendered price ("MAD 45,90", "45,90 Dhs", "DH 45,90", "US $12.34", "€12,34").
  function aliCurrency() {
    var sig = pageCurrency();
    if (sig) return sig;
    var t = firstText(document, ['[class*="price--currentPriceText"]', '[class*="price-default--current"]',
      '[class*="price--current"]', '[class*="price-sale"]', '[class*="multi--price-sale"]', '.product-price-current',
      '[class*="price"]']);
    var c = t ? detectCurrency(t) : null;
    return c ? { currency: c, source: 'symbol' } : null;
  }
  function aliFromState() {
    var found = [];
    var fallback = aliCurrency() || {};
    aliStates().forEach(function (st) {
      deepFind(st, function (n) { return n.productId && (n.title || n.prices || n.image); }, found);
    });
    return found.map(function (n) {
      var t = n.title && typeof n.title === 'object' ? (n.title.displayTitle || n.title.seoTitle) : n.title;
      var pr = n.prices || {};
      var sale = pr.salePrice || pr.price || {};
      var orig = pr.originalPrice || {};
      var img = n.image && (n.image.imgUrl || n.image.url) || n.imageUrl || n.imgUrl;
      var ev = n.evaluation || {};
      return item({
        title: t, url: aliItemUrl(n.productId),
        priceText: sale.formattedPrice || (sale.minPrice != null ? String(sale.minPrice) : null),
        originalText: orig.formattedPrice || (orig.minPrice != null ? String(orig.minPrice) : null),
        currency: sale.currencyCode || sale.currency || pr.currencyCode || pr.currency || fallback.currency || null,
        currency_source: (sale.currencyCode || sale.currency || pr.currencyCode || pr.currency) ? 'page'
          : (fallback.source || 'unknown'),
        image: img ? aliFull(abs(img)) : null,
        rating: ev.starRating != null ? parseFloat(ev.starRating) : null,
        review_count: null, delivery_eta: ''
      });
    });
  }
  function aliFromDom() {
    var byId = {};
    var fallback = aliCurrency() || {};
    qa('a[href*="/item/"]').forEach(function (a) {
      var m = (a.getAttribute('href') || '').match(/\/item\/(?:[^/]*\/)?(\d{6,})\.html/);
      if (!m || byId[m[1]]) return;
      var card = a;
      for (var d = 0; d < 4 && card && !q('img', card); d++) card = card.parentElement;
      card = card || a;
      var priceEl = first(card, ['[class*="price-sale"]', '[class*="price--current"]', '[class*="price_current"]', '[class*="multi--price-sale"]', '[class*="price"]']);
      var origEl = first(card, ['[class*="price-original"]', '[class*="price--original"]', '[class*="multi--price-original"]']);
      var title = firstText(card, ['h3', 'h1', '[class*="title" i]']) || clean(a.getAttribute('title')) || clean((q('img', card) || {}).alt);
      var img = imgSrc(q('img[src*="alicdn"], img[data-src*="alicdn"], img', card));
      var fromText = priceEl ? detectCurrency(txt(priceEl)) : null;
      byId[m[1]] = item({
        title: title, url: aliItemUrl(m[1]), priceText: priceEl ? txt(priceEl) : null, originalText: origEl ? txt(origEl) : null,
        currency: fromText || fallback.currency || null,
        currency_source: fromText ? 'symbol' : (fallback.source || 'unknown'),
        image: img ? aliFull(img) : null, rating: firstText(card, ['[class*="evaluation"]', '[class*="star"]']) || null
      });
    });
    return Object.keys(byId).map(function (k) { return byId[k]; });
  }
  async function aliexpressSearch() {
    await waitFor(function () { return aliStates().length || qa('a[href*="/item/"]').length > 3; });
    var items = finalize(aliFromState());
    if (items.length < 3) {
      await nudgeLazy();
      await waitFor(function () { return qa('a[href*="/item/"]').length > 3; }, 3000);
      items = finalize(items.concat(aliFromDom()));
    }
    return items;
  }
  async function aliexpressProduct() {
    await waitFor(function () { return q('h1, [data-pl="product-title"]'); });
    var rp = null;
    aliStates().forEach(function (s) { if (!rp && s && s.data) rp = s.data; });
    var imgs = [];
    if (rp && rp.imageModule && rp.imageModule.imagePathList) imgs = imgs.concat(rp.imageModule.imagePathList);
    scriptsText().forEach(function (s) {
      var m = s.match(/"imagePathList"\s*:\s*\[([^\]]+)\]/);
      if (m) (m[1].match(/"([^"]+)"/g) || []).forEach(function (x) { imgs.push(x.replace(/"/g, '')); });
    });
    qa('[class*="slider--img"] img, [class*="slider--item"] img, .images-view-item img, [class*="magnifier--image"], [class*="image-view--previewBox"] img')
      .forEach(function (img) { imgs.push(imgSrc(img)); });
    imgs.push(meta(['og:image']));
    var specs = {};
    qa('[class*="specification--prop"], .product-prop').forEach(function (row) {
      var k = firstText(row, ['[class*="specification--title"]', '.property-title']).replace(/:$/, '');
      var v = firstText(row, ['[class*="specification--desc"]', '.property-desc']);
      if (k && v) specs[k] = v;
    });
    var pm = (rp && rp.priceModule) || {};
    var priceText = firstText(document, ['[class*="price--currentPriceText"]', '[class*="price-default--current"]', '[class*="price--current"]', '.product-price-current', '.uniform-banner-box-price']) ||
      pm.formatedActivityPrice || pm.formatedPrice || null;
    var origText = firstText(document, ['[class*="price--originalText"]', '[class*="price-default--original"]', '[class*="price--original"]', '.product-price-original']) || pm.formatedPrice || null;
    var id = (location.pathname.match(/\/item\/(?:[^/]*\/)?(\d{6,})\.html/) || [])[1];
    var title = firstText(document, ['h1[data-pl="product-title"]', '[class*="title--wrap"] h1', '.product-title-text', 'h1']) ||
      (rp && rp.titleModule && rp.titleModule.subject) || meta(['og:title']);
    var pmCur = (pm.minActivityAmount && pm.minActivityAmount.currency) || (pm.minAmount && pm.minAmount.currency) ||
      (pm.maxAmount && pm.maxAmount.currency) || null;
    var aliCur = pmCur ? { currency: pmCur, source: 'page' } : (aliCurrency() || {});
    return [item({
      title: title, url: id ? aliItemUrl(id) : location.href, priceText: priceText, originalText: origText,
      currency: aliCur.currency || null, currency_source: aliCur.source || 'unknown',
      images: uniq(imgs.map(function (u) { return aliFull(abs(u)); }).filter(Boolean)),
      rating: firstText(document, ['[class*="reviewer--rating"] strong', '.overview-rating-average', '[data-pl="product-reviewer"] strong']) || null,
      review_count: firstText(document, ['[class*="reviewer--reviews"]', 'a[href="#nav-review"]', '.product-reviewer-reviews']) || null,
      specs: specs, delivery_eta: firstText(document, ['[class*="delivery-v2--wrap"]', '[class*="dynamic-shipping-line"] strong'])
    })];
  }

  // ------------------------------------------------------------------ eBay
  async function ebaySearch() {
    var sel = 'li.s-item, li.s-card, .srp-results .s-card';
    await waitFor(function () { return qa(sel).length > 1; });
    return qa(sel).map(function (c) {
      var a = first(c, ['a.s-item__link', 'a.su-link', 'a[href*="/itm/"]']);
      var href = a ? a.getAttribute('href') || '' : '';
      var m = href.match(/\/itm\/(?:[^/?]*\/)?(\d{9,})/);
      if (!m || m[1] === '123456') return null;
      var title = firstText(c, ['.s-item__title span[role="heading"]', '.s-item__title', '.s-card__title .su-styled-text', '.s-card__title']).replace(/^(new listing|nouvelle annonce|neues angebot)\s*/i, '');
      if (/^shop on ebay$/i.test(title)) return null;
      return item({
        title: title, url: location.origin + '/itm/' + m[1],
        priceText: firstText(c, ['.s-item__price', '.s-card__price']) || null,
        originalText: firstText(c, ['.s-item__trending-price .STRIKETHROUGH', '.s-item__additional-price .STRIKETHROUGH', '.s-card__price--original', '.STRIKETHROUGH']) || null,
        image: imgSrc(q('.s-item__image-wrapper img, .s-card__image img, img.s-card__image, img', c)),
        rating: firstText(c, ['.x-star-rating .clipped', '.s-card__reviews .clipped']) || null,
        review_count: firstText(c, ['.s-item__reviews-count span', '.s-card__reviews-count']) || null,
        delivery_eta: firstText(c, ['.s-item__shipping', '.s-item__logisticsCost'])
      });
    }).filter(Boolean);
  }

  // ------------------------------------------------------------------ Google Shopping
  async function googleShopping() {
    if (/^consent\./.test(location.hostname)) return { error: 'consent_required' };
    var sel = '.sh-dgr__grid-result, .sh-dlr__list-result, [data-docid], .i0X6df, .KZmu8e, g-inner-card';
    await waitFor(function () { return qa(sel).length > 1 || qa('a[href*="/shopping/product/"]').length > 1; });
    var items = qa(sel).map(function (c) {
      var a = first(c, ['a[href*="/shopping/product/"]', 'a[href^="/url"]', 'a[href*="aclk"]', 'a[href]']);
      var priceEl = first(c, ['.a8Pemb', '.kHxwFf span', '[aria-hidden="true"] .a8Pemb', 'span[class*="price" i]']);
      var priceText = priceEl ? txt(priceEl) : (txt(c).match(PRICE_RX) ? (txt(c).match(/[^\s]*\s?\d[\d.,\u00a0 ]*\s?[^\s\d]*/) || [''])[0] : null);
      return item({
        title: firstText(c, ['h3', 'h4', '.tAxDx', '.Xjkr3b', '[role="heading"]']) || (a ? clean(a.getAttribute('aria-label')) : ''),
        url: a ? a.getAttribute('href') : null, priceText: priceText, image: imgSrc(q('img', c)),
        rating: firstText(c, ['.Rsc7Yb', '[aria-label*="stars" i]', '[aria-label*="étoiles" i]']) || null
      });
    });
    items = finalize(items);
    return items.length ? items : finalize(heuristicCards(/\/shopping\/product\/|\/url\?|aclk/));
  }

  // ------------------------------------------------------------------ US stores
  async function walmartSearch() {
    await waitFor(function () { return q('script#__NEXT_DATA__') || q('[data-item-id]'); });
    var nd = scriptJSON('__NEXT_DATA__');
    var items = [];
    if (nd) {
      var found = deepFind(nd, function (n) { return n.usItemId && n.name && (n.canonicalUrl || n.productPageUrl); });
      items = found.map(function (n) {
        var pi = n.priceInfo || {};
        var cur = pi.currentPrice || {};
        var was = pi.wasPrice || {};
        var img = (n.imageInfo && n.imageInfo.thumbnailUrl) || n.image;
        return item({
          title: n.name, url: n.canonicalUrl || n.productPageUrl, priceText: cur.priceString || (cur.price != null ? String(cur.price) : (n.price != null ? String(n.price) : null)),
          originalText: was.priceString || null, currency: 'USD', image: typeof img === 'string' ? img : null,
          rating: n.averageRating || null, review_count: n.numberOfReviews || null, brand: n.brand || null,
          in_stock: n.availabilityStatusV2 && n.availabilityStatusV2.value ? n.availabilityStatusV2.value === 'IN_STOCK' : null
        });
      });
    }
    if (!items.length) {
      items = qa('[data-item-id]').map(function (c) {
        var a = q('a[href*="/ip/"]', c);
        return item({
          title: firstText(c, ['[data-automation-id="product-title"]', 'span.w_iUH7', 'a span']), url: a ? a.getAttribute('href') : null,
          priceText: firstText(c, ['[data-automation-id="product-price"] .w_iUH7', '[data-automation-id="product-price"]']) || null,
          image: imgSrc(q('img', c)), currency: 'USD'
        });
      });
    }
    return items;
  }
  async function bestbuySearch() {
    var sel = 'li.sku-item, li.product-list-item, .sku-item';
    await waitFor(function () { return qa(sel).length > 0; });
    var items = qa(sel).map(function (c) {
      var a = first(c, ['.sku-title a', 'h4 a', 'a.product-list-item-link', 'a[href*="/site/"]']);
      return item({
        title: a ? txt(a) : firstText(c, ['.product-title', 'h4']), url: a ? a.getAttribute('href') : null,
        priceText: firstText(c, ['.priceView-customer-price span:first-child', '[data-testid="customer-price"] span', '.customer-price']) || null,
        originalText: firstText(c, ['.pricing-price__regular-price', '[data-testid="regular-price"]']) || null,
        image: imgSrc(q('img.product-image, img', c)), currency: 'USD',
        rating: firstText(c, ['.c-ratings-reviews .visually-hidden', '.c-ratings-reviews p']) || null,
        review_count: firstText(c, ['.c-reviews', '.c-total-reviews']) || null
      });
    });
    return items.length ? items : heuristicCards(/\/site\//);
  }

  // ------------------------------------------------------------------ German stores
  async function mediamarktSearch() {
    var sel = '[data-test="mms-product-card"], [data-test="mms-search-srp-productlist-item"]';
    await waitFor(function () { return qa(sel).length > 0 || root.__PRELOADED_STATE__; });
    await nudgeLazy();
    var items = qa(sel).map(function (c) {
      var a = first(c, ['a[href*="/product/"]', 'a[href]']);
      var priceEl = first(c, ['[data-test="mms-price"] [aria-hidden="true"]', '[data-test="product-price"] [aria-hidden="true"]', '[data-test="mms-price"]', '[data-test="product-price"]']);
      return item({
        title: firstText(c, ['[data-test="product-title"]', 'h2', 'h3', 'p[class*="Title"]']), url: a ? a.getAttribute('href') : null,
        priceText: priceEl ? txt(priceEl) : null, image: imgSrc(q('img', c)), currency: 'EUR',
        rating: (q('[data-test="mms-customer-rating"]', c) || {}).getAttribute ? q('[data-test="mms-customer-rating"]', c).getAttribute('aria-label') : null
      });
    });
    if (!finalize(items).length) {
      try { if (root.__PRELOADED_STATE__) items = fromState([root.__PRELOADED_STATE__]); } catch (e) { /* */ }
    }
    return finalize(items).length ? items : fromLD().concat(heuristicCards(/\/product\//));
  }
  async function ottoSearch() {
    var sel = 'article.product, [data-qa="ftfind-product-tile"], article.find_tile, li.find_tile';
    await waitFor(function () { return qa(sel).length > 0; });
    await nudgeLazy();
    var items = qa(sel).map(function (c) {
      var a = first(c, ['a.find_tile__productLink', 'a[href*="/p/"]', 'a[href]']);
      return item({
        title: firstText(c, ['.find_tile__name', '[data-qa="ftfind-product-name"]', 'p.name', 'h2', 'h3']), url: a ? a.getAttribute('href') : null,
        priceText: firstText(c, ['.find_tile__retailPrice', '.find_tile__priceValue', '[data-qa="ftfind-product-price"]', '.price', '[class*="price" i]']) || null,
        originalText: firstText(c, ['.find_tile__previousPrice', '.oldPrice']) || null,
        image: imgSrc(q('img.find_tile__productImage, img', c)), currency: 'EUR',
        brand: firstText(c, ['.find_tile__brand']) || null
      });
    });
    return finalize(items).length ? items : fromLD().concat(heuristicCards(/\/p\//));
  }

  // ------------------------------------------------------------------ others
  async function steamSearch() {
    await waitFor(function () { return qa('#search_resultsRows a.search_result_row').length > 0; });
    return qa('#search_resultsRows a.search_result_row').map(function (a) {
      var final = firstText(a, ['.discount_final_price', '.search_price']);
      var free = /free|gratuit|kostenlos|gratis/i.test(final) || !/\d/.test(final);
      return item({
        title: firstText(a, ['.title']), url: (a.getAttribute('href') || '').split('?')[0],
        priceText: free ? null : final, originalText: firstText(a, ['.discount_original_price']) || null,
        image: imgSrc(q('.search_capsule img', a)), review_count: null
      });
    });
  }
  async function generic() {
    await waitFor(function () { return ldNodes().length || q('script#__NEXT_DATA__') || qa('img').length > 4; }, 5000);
    await nudgeLazy();
    var items = finalize(fromLD());
    if (items.length < 2) {
      var nd = scriptJSON('__NEXT_DATA__');
      if (nd) items = finalize(items.concat(fromState([nd])));
    }
    if (items.length < 2) items = finalize(items.concat(heuristicCards(null)));
    if (!items.length) items = finalize(fromOG());
    return items;
  }
  async function genericProduct() {
    await waitFor(function () { return ldNodes().length || meta(['og:title']); }, 5000);
    var lds = finalize(fromLD());
    var it = lds[0] || finalize(fromOG())[0];
    if (!it) return [];
    if ((it.images || []).length < 3) {
      var more = qa('img').filter(function (img) { return (img.naturalWidth || img.width || 0) >= 300; }).map(imgSrc).filter(Boolean);
      it.images = uniq((it.images || []).concat(more)).slice(0, 12);
      it.image = it.images[0] || null;
    }
    if (!it.url) it.url = location.href;
    return [it];
  }

  var EXTRACTORS = {
    amazon_search: amazonSearch, amazon_product: amazonProduct,
    aliexpress_search: aliexpressSearch, aliexpress_product: aliexpressProduct,
    ebay_search: ebaySearch, google_shopping: googleShopping, walmart_search: walmartSearch,
    bestbuy_search: bestbuySearch, mediamarkt_search: mediamarktSearch, otto_search: ottoSearch,
    steam_search: steamSearch, generic: generic, generic_product: genericProduct
  };

  var SRC_RANK = { page: 3, meta: 2, symbol: 1, unknown: 0 };

  function majority(items) {
    var c = {}, best = null;
    items.forEach(function (it) { if (it.currency) c[it.currency] = (c[it.currency] || 0) + 1; });
    Object.keys(c).forEach(function (k) { if (!best || c[k] > c[best]) best = k; });
    return best;
  }

  // strongest source among the items that carry `cur` (page > meta > symbol)
  function majoritySource(items, cur) {
    var best = 'symbol';
    items.forEach(function (it) {
      if (it.currency === cur && (SRC_RANK[it.currency_source] || 0) > (SRC_RANK[best] || 0)) best = it.currency_source;
    });
    return best;
  }

  async function extract(extractorId, job) {
    var t0 = Date.now();
    var res = { ok: false, final_url: location.href, blocked: false, items: [], page_language: null, page_currency: null,
      page_currency_source: null, requested_currency: (job && job.currency) || null,
      duration_ms: 0, bytes: 0, error: null, html: null };
    try {
      root.__SA_JOB = job || {};
      var fn = EXTRACTORS[extractorId] || (/_product$/.test(extractorId || '') ? genericProduct : generic);
      if (isBlocked()) {
        res.blocked = true;
      } else {
        var out = await fn(job || {});
        if (out && !Array.isArray(out) && out.error) {
          res.error = out.error;
        } else {
          var items = finalize(out || []);
          if (!items.length && fn !== generic && fn !== genericProduct) {  // layout changed: the generic sources
            items = finalize(await (/_product$/.test(extractorId || '') ? genericProduct() : generic()));
          }
          res.blocked = !items.length && isBlocked();
          // the page's own currency first; only then the currency the items agree on
          var sig = pageCurrency();
          var pc = sig ? sig.currency : null;
          var pcSrc = sig ? sig.source : null;
          if (!pc) {
            pc = majority(items);
            pcSrc = pc ? majoritySource(items, pc) : null;
          }
          items.forEach(function (it) {
            if (!it.currency && pc) { it.currency = pc; it.currency_source = pcSrc; }
          });
          res.items = items;
          res.page_currency = pc;
          res.page_currency_source = pc ? (pcSrc || 'unknown') : null;
          res.ok = !res.blocked;
          if (res.ok && !items.length) {
            var html = document.documentElement ? document.documentElement.outerHTML : '';
            res.html = html && html.length <= MAX_HTML ? html : null;
          }
        }
      }
    } catch (e) {
      res.ok = false;
      res.error = String((e && e.message) || e).slice(0, 300);
    }
    try {
      res.final_url = location.href;
      res.page_language = pageLanguage();
      res.bytes = bytesLoaded();
    } catch (e) { /* ignore */ }
    res.duration_ms = Date.now() - t0;
    return res;
  }

  root.__SA_EXTRACT = function (extractorId, job) {
    try { return extract(extractorId, job); } catch (e) {
      return Promise.resolve({ ok: false, final_url: '', blocked: false, items: [], page_language: null, page_currency: null,
        page_currency_source: null, requested_currency: (job && job.currency) || null,
        duration_ms: 0, bytes: 0, error: String(e).slice(0, 300), html: null });
    }
  };
  root.__SA_EXTRACTORS = Object.keys(EXTRACTORS);
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = { parseNumber: parseNumber, parsePrice: parsePrice, detectCurrency: detectCurrency, parseCount: parseCount };
  }
})(typeof window !== 'undefined' ? window : this);
