/* Smart browsing extractor (served by GET /v1/device/extractor.js; contract: docs/smart-browsing.md).
 *
 * Injected by the app into the invisible WebView after the store page loaded:
 *   const result = await window.__SA_EXTRACT(job.extractor, job);
 * Returns the Result the app posts to POST /v1/device/jobs/{id}/result:
 *   {ok, final_url, blocked, items: [...], page_language, page_currency, page_currency_source,
 *    requested_currency, duration_ms, bytes, error, html}
 *
 * Currency is read, not guessed, by the extractor: every item carries `currency_source`
 *   'page'    - a currency code from the page's own data (embedded state JSON, price objects)
 *   'meta'    - JSON-LD `priceCurrency` / `og:price:currency` / `product:price:currency`
 *   'symbol'  - the code or symbol inside the rendered price text ("MAD 45,90", "45,90 Dhs", "US $12.34")
 *   'unknown' - nothing on the page said which currency it is -> `currency: null`; the API then falls back to the host-native
 *              / canonical requested currency of the job (never the user's), else keeps the listing without a price
 * Shipping to the user's country (additive): every item may carry `ships_to_user` (true / false / null = the page did
 * not say) and `shipping_text` (the page's own wording), read from the page THIS phone loaded (the phone is in the
 * user's country, so stores render their own "ships to your location" state). Cues are language-agnostic
 * (EN / FR / DE / ES / IT / AR): see shippingSignal(). Google Shopping items may carry `merchant_url` (the real
 * merchant decoded from the Google redirect).
 * `page_currency` is what the store REALLY served, even when the job asked for another currency
 * (`requested_currency`): a mismatch is reported, never overridden.
 * Pure DOM, ES2017, no dependencies. Never throws (every extractor is wrapped); waits up to ~8 s for products to
 * render. Never interacts with captchas / bot checks: they are reported as `blocked: true`.
 */
(function (root) {
  'use strict';

  var MAX_ITEMS = 60;
  var WAIT_MS = 8000;
  var SEARCH_BUDGET_MS = 9500;  // total waiting for one search page of a local shop
  var PATIENT_MS = 16000;  // a shop that shows nothing yet; the phone stops a page after 28 s
  var STILL_ROUNDS = 6;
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
      var x = new URL(u, typeof location !== 'undefined' ? location.href : undefined);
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
    // image URLs may contain commas (Amazon "_CR0,0,789_"): a URL ends at white space, not at a comma
    (ss.match(/[^\s]+(\s+[\d.]+[wx])?/g) || []).forEach(function (part) {
      var bits = part.replace(/^,+|,+$/g, '').split(/\s+/);
      if (!bits[0]) return;
      var w = parseFloat(bits[1] || '1') || 1;
      if (w > bestW) { bestW = w; best = bits[0]; }
    });
    return best;
  }
  // largest URL of Amazon's data-a-dynamic-image='{"https://...":[w,h], ...}'
  function dynamicImage(img) {
    var d = safeJSON((img.getAttribute && img.getAttribute('data-a-dynamic-image')) || '');
    if (!d || typeof d !== 'object') return null;
    return Object.keys(d).sort(function (x, y) { return ((d[y] || [])[0] || 0) - ((d[x] || [])[0] || 0); })[0] || null;
  }
  // the first REAL photo URL of an <img>: a lazy image has a data: / blank src until it scrolls into view
  function imgSrc(img) {
    if (!img || !img.getAttribute) return null;
    var c = [largestFromSrcset(attr(img, ['srcset'])), largestFromSrcset(attr(img, ['data-srcset'])), dynamicImage(img)];
    ['data-old-hires', 'data-src', 'data-lazy-src', 'data-lazy', 'data-original', 'data-defer-load', 'data-image', 'src']
      .forEach(function (n) { c.push(img.getAttribute(n)); });
    for (var i = 0; i < c.length; i++) { var u = abs(c[i]); if (u && !junkImage(u)) return u; }
    return null;
  }
  // Pictures that are never a product photo: store logos, sprites, blank / tracking pixels, payment badges, icons.
  // Mirrored by schemas.junk_image on the server, which filters again (also what is already stored).
  var PLACEHOLDER_IMG = /transparent[-_]?(?:background|pixel)|gr[ea]y[-_]pixel|\/(?:(?:tracking[-_])?pixel|(?:blank|placeholder|spacer|loading|loader|lazy|no[-_]?(?:image|photo|picture)|default|dummy|1x1)(?:[-_](?:image|img|photo|product|\d+(?:x\d+)?))?)\.(?:gif|png|svg|jpe?g|webp)|\/(?:sprites?|logos?|favicons?|flags|icons?)\/|sprite[\w-]*\.(?:png|svg|webp)|\.svg(?:$|[?#])|\/tfs\/|fls-[a-z]+\.amazon|doubleclick|google-analytics|facebook\.com\/tr/i;
  var STORE_LOGOS = /\/images\/G\/|HTB18eCBQXXXXXXfXXXX760XFXXXa|Sbd1efe80605e4673a2ecb3cf4320df13C|S9e9c6a1256f14dfbab49944e1866d4516/;
  function junkImage(u) {
    if (!u) return true;
    if (PLACEHOLDER_IMG.test(u) || STORE_LOGOS.test(u)) return true;
    var path = u.split(/[?#]/)[0], file = path.slice(path.lastIndexOf('/') + 1).toLowerCase();
    var words = file.replace(/\.[a-z]+$/, '').split(/[-_.]+/).filter(Boolean);
    if (words.length <= 3 && (words[0] === 'logo' || words[words.length - 1] === 'logo')) return true;  // "store-logo.png", not "nike-big-logo-tee-black.jpg"
    var size = path.match(/\/(\d{1,4})x(\d{1,4})\.(?:png|jpe?g|webp|gif)$/i);  // AliExpress icons: /kf/<id>/48x48.png
    return !!size && badSize(+size[1], +size[2]);
  }
  function badSize(w, h) { return w > 0 && h > 0 && (w < 70 || h < 70 || w / h > 3.2 || h / w > 3.2); }
  // what only the page knows: a logo / icon by its class, a thin banner by its real size
  function junkNode(img) {
    if (/(?:^|[\s_-])(?:logo|icon|badge|flag|sprite|avatar)/i.test(attr(img, ['class']) || '') || /\blogo\b/i.test(attr(img, ['alt']) || '')) return true;
    for (var p = img.parentElement, d = 0; p && d < 3; p = p.parentElement, d++) {
      if (/(?:^|[\s_-])logo/i.test(attr(p, ['class', 'id']) || '')) return true;
    }
    return badSize(img.naturalWidth || 0, img.naturalHeight || 0);
  }
  // the photo of one card: every <img>, then <source>, lazy attributes and CSS backgrounds
  function cardPhoto(card, sels) {
    if (!card) return null;
    var imgs = [];
    (sels || []).concat(['img']).forEach(function (sl) { qa(sl, card).forEach(function (n) { if (imgs.indexOf(n) < 0) imgs.push(n); }); });
    for (var i = 0; i < imgs.length && i < 40; i++) {
      var u = imgSrc(imgs[i]);
      if (u && !junkNode(imgs[i])) return u;
    }
    var other = qa('source[srcset], source[data-srcset], [data-src], [data-bg], [data-background-image], [data-image], [style*="background"]', card);
    for (var j = 0; j < other.length && j < 40; j++) {
      var bg = /url\(\s*["']?([^"')]+)/i.exec(attr(other[j], ['style']) || '');
      var v = imgSrc(other[j]) || abs(attr(other[j], ['data-bg', 'data-background-image'])) || (bg && abs(bg[1]));
      if (v && !junkImage(v) && !junkNode(other[j])) return v;
    }
    return null;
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
    'KWD', 'ILS', 'RUB', 'NGN', 'KES', 'BHD', 'OMR', 'JOD', 'LBP', 'THB', 'MYR', 'IDR', 'PHP'];
  // Symbols / words, longest first (checked in order; case-sensitive unless noted). Arabic forms included.
  var SYMBOLS = [
    ['US$', 'USD'], ['CA$', 'CAD'], ['AU$', 'AUD'], ['NZ$', 'NZD'], ['HK$', 'HKD'], ['C$', 'CAD'], ['A$', 'AUD'],
    ['R$', 'BRL'], ['S$', 'SGD'], ['E\u00a3', 'EGP'],
    ['\u062f.\u0645.', 'MAD'], ['\u062f.\u0645', 'MAD'], ['\u062f.\u0625', 'AED'], ['\u062f.\u062c', 'DZD'],
    ['\u062f.\u062a', 'TND'], ['\u0631.\u0633', 'SAR'], ['\u062c.\u0645', 'EGP'],
    ['\u062f\u0631\u0647\u0645 \u0625\u0645\u0627\u0631\u0627\u062a\u064a', 'AED'],
    ['\u062f\u0631\u0647\u0645', 'MAD'], ['\u0631\u064a\u0627\u0644', 'SAR'], ['\u062c\u0646\u064a\u0647', 'EGP'],
    ['\u20ac', 'EUR'], ['\u00a3', 'GBP'], ['\u20b9', 'INR'], ['\u20a6', 'NGN'], ['\u20a9', 'KRW'],
    ['\u20ba', 'TRY'], ['\u5186', 'JPY'], ['\u00a5', 'JPY'], ['\uffe5', 'JPY'], ['\u5143', 'CNY'],
    ['z\u0142', 'PLN'], ['K\u010d', 'CZK'], ['Fr.', 'CHF'], ['\u20aa', 'ILS']
  ];
  var WORDS = [[/\bdhs?\b/i, 'MAD'], [/\bdirhams?\b/i, 'MAD'], [/\btl\b/i, 'TRY'], [/\bkr\.?(?=\s|\d|$)/i, 'SEK'],
    [/\brs\.?\s?(?=\d)|\d\s?rs\.?(?=\s|$)/i, 'INR'], [/\bz\u0142\b/i, 'PLN'], [/\bkc\b/i, 'CZK'],
    [/\brmb\b/i, 'CNY'], [/\bsh\.?\s?(?=\d)|\bksh\b/i, 'KES'], [/\brand\b/i, 'ZAR']];
  // "US $12", "C $12", "AU $12", "A $12", "CA $12" -> "US$12" ... (a space between the prefix and the dollar sign)
  var DOLLAR_PREFIX = /\b(US|CA|AU|NZ|HK|SG|C|A|S)\s?\$/;

  function dollarCurrency() {
    var h = typeof location !== 'undefined' ? location.hostname : '';
    if (/\.ca$/.test(h)) return 'CAD';
    if (/\.com\.au$/.test(h)) return 'AUD';
    if (/\.com\.mx$/.test(h)) return 'MXN';
    if (/\.com\.sg$/.test(h)) return 'SGD';
    var j = (root.__SA_JOB && root.__SA_JOB.currency) || '';
    return /^(USD|CAD|AUD|MXN|SGD|NZD|HKD)$/.test(j) ? j : 'USD';
  }

  // "DH41.76", "41.76DH", "Dhs41", "MAD41.76", "41,76MAD": a code / word glued to the number gets a space first
  function unglue(s) {
    return String(s).replace(/([A-Za-z\u00c0-\u024f\u0600-\u06ff])(\d)/g, '$1 $2').replace(/(\d)([A-Za-z\u00c0-\u024f\u0600-\u06ff])/g, '$1 $2');
  }

  function detectCurrency(s) {
    if (!s) return null;
    s = unglue(String(s).replace(DOLLAR_PREFIX, '$1$$'));
    var m = s.toUpperCase().match(/\b([A-Z]{3})\b/g);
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
    // Arabic-Indic digits and separators -> ASCII
    s = String(s).replace(/[\u0660-\u0669]/g, function (d) { return String(d.charCodeAt(0) - 0x660); })
      .replace(/[\u06f0-\u06f9]/g, function (d) { return String(d.charCodeAt(0) - 0x6f0); })
      .replace(/\u066b/g, '.').replace(/\u066c/g, ',').replace(/\u060c/g, ',');
    s = s.replace(/[,.][–—-]+/g, '').replace(/[\u00a0\u202f\u2009' ]/g, '');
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

  function asciiDigits(s) {
    return String(s).replace(/[\u0660-\u0669]/g, function (d) { return String(d.charCodeAt(0) - 0x660); })
      .replace(/[\u06f0-\u06f9]/g, function (d) { return String(d.charCodeAt(0) - 0x6f0); })
      .replace(/\u066b/g, '.').replace(/\u066c/g, ',').replace(/\u060c/g, ',');
  }

  function parsePrice(s) {
    var t = clean(s == null ? '' : asciiDigits(s));
    if (!t || !/\d/.test(t)) return { value: null, currency: detectCurrency(t) };
    // ranges ("10,00 € à 20,00 €", "$5 - $9"): the first price
    var range = t.split(/\s(?:-|–|à|to|bis|a)\s/i)[0];
    return { value: parseNumber(range), currency: detectCurrency(t) };
  }

  // ------------------------------------------------------------------ page state
  var BLOCK_URL = /\/sorry\/|captcha|_____tmd_____|\/punish|validatecaptcha|\/blocked(?:[?\/#]|$)|px-captcha|\/challenge|\/cdn-cgi\/challenge/i;
  var BLOCK_TEXT = /robot check|robot or human|verify you are human|unusual traffic|are you a robot|not a robot|enter the characters you see|saisissez les caract|geben sie die zeichen|introduce los caracteres|slide to verify|please slide|press (?:&|and) hold|pardon our interruption|request unsuccessful|attention required|just a moment\.\.\.|access denied|zugriff verweigert|accès refusé|bot detection|vérifiez que vous êtes humain/i;

  function isBlocked() {
    try {
      if (BLOCK_URL.test(location.href)) return true;
      if (q('form[action*="validateCaptcha"], #captchacharacters, #px-captcha, .g-recaptcha, iframe[src*="recaptcha"], ' +
        'iframe[src*="hcaptcha"], #nc_1_n1z, .nc_wrapper, #baxia-punish, [id*="captcha-container"], #challenge-form')) {
        return true;
      }
      var title = clean(document.title);
      if (/robot check|robot or human|captcha|access denied|just a moment|attention required/i.test(title)) return true;
      var body = document.body ? clean((document.body.innerText || '').slice(0, 4000)) : '';
      return body.length < 3000 && BLOCK_TEXT.test(body);
    } catch (e) { return false; }
  }

  // The store sends visitors to its sign-in page (Temu): reported, never filled in or gone around.
  var LOGIN_URL = /\/(?:[a-z-]{2,5}\/)?(?:user\/|account\/|customer\/account\/|auth\/)?(?:log-?in|sign-?in|connexion)(?:\.html?|\.php)?\/?$/i;
  var LOGIN_TITLE = /(?:^|[|\-\u2013\u2014:\u00b7])\s*(?:sign[ -]?in|log[ -]?in|login|connexion|se connecter|identifiez-vous|anmelden|einloggen|iniciar sesi[o\u00f3]n|accedi|\u062a\u0633\u062c\u064a\u0644 \u0627\u0644\u062f\u062e\u0648\u0644)\s*(?:$|[|\-\u2013\u2014:\u00b7])/i;
  function loginWall() {
    try { return LOGIN_URL.test(location.pathname) || LOGIN_TITLE.test(clean(document.title)); } catch (e) { return false; }
  }
  // A sign-in form shown over the page while its address stays the search page. Only asked when no product was read:
  // a "Sign in" link in the header is no wall, a visible password field or "Continue with Google" is.
  var LOGIN_TEXT = /(?:continue|sign in|log in) with (?:google|facebook|apple)|trouble signing in|(?:sign|log) in to (?:continue|see|view)|please (?:sign|log) in|continuer avec (?:google|facebook|apple)|connectez-vous pour|(?:weiter|anmelden) mit (?:google|facebook|apple)|(?:continuar|iniciar sesi[o\u00f3]n) con (?:google|facebook|apple)|\u0627\u0644\u0645\u062a\u0627\u0628\u0639\u0629 (?:\u0628\u0627\u0633\u062a\u062e\u062f\u0627\u0645|\u0639\u0628\u0631) (?:google|facebook|apple)/i;
  function loginForm() {
    try {
      if (qa('input[type="password"]').some(visible)) return true;
      return qa('button, h1, h2, h3, [role="button"], [role="dialog"], [class*="login" i], [class*="signin" i], [class*="sign-in" i]')
        .slice(0, 200).some(function (el) { return visible(el) && LOGIN_TEXT.test(txt(el).slice(0, 600)); });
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

  // ------------------------------------------------------------------ shipping to the user's country
  // NO beats YES: "Does not ship to Morocco" also contains "ship to".
  var SHIP_NO = /does(?:n['\u2019]t| not) (?:ship|deliver|post)|(?:can(?:not|['\u2019]t)|unable to|won['\u2019]t) (?:be )?(?:ship(?:ped|ping)?|deliver(?:ed)?|sent)|not (?:available|eligible|deliverable|shippable) (?:in|for|to) (?:your|this)|undeliverable|no international shipping|ne livre pas|ne (?:peut|pourra) pas \u00eatre (?:livr|exp\u00e9di)|impossible de (?:vous )?livrer|livraison (?:non disponible|impossible|indisponible)|n['\u2019]est pas (?:livrable|disponible dans)|pas de livraison vers|n['\u2019]exp\u00e9die pas|nicht lieferbar|liefert nicht|versendet nicht|kein versand|nicht (?:an (?:ihre|diese) )?(?:lieferadresse |adresse )?geliefert|nicht geliefert werden|lieferung nach .{0,40} nicht m\u00f6glich|no (?:se )?(?:env\u00eda|envia|realiza env\u00edos)|no podemos enviar|no se puede enviar|no es posible enviar|non (?:spedisce|spedibile)|non \u00e8 possibile spedire|non consegna|\u0644\u0627 \u064a\u062a\u0645 \u0627\u0644\u0634\u062d\u0646|\u0644\u0627 \u064a\u0634\u062d\u0646|\u0644\u0627 \u064a\u0645\u0643\u0646 (?:\u0627\u0644\u0634\u062d\u0646|\u0627\u0644\u062a\u0648\u0635\u064a\u0644)|\u063a\u064a\u0631 (?:\u0645\u062a\u0648\u0641\u0631|\u0645\u062a\u0627\u062d) \u0641\u064a (?:\u0628\u0644\u062f\u0643|\u0645\u0646\u0637\u0642\u062a\u0643)|\u0644\u0627 \u0646\u0634\u062d\u0646/i;
  var SHIP_YES = /free (?:shipping|delivery|postage|international shipping)|(?:shipping|delivery|postage|livraison|frais de (?:port|livraison)|versand|lieferung|env[i\u00ed]o|spedizione)\s*:?\s*(?:\+|plus)?\s*[^\s\d]{0,3}\s?\d|\d[\d.,\u00a0\u202f ]*[^\d]{0,24}?(?:shipping|delivery|postage|livraison|port\b|versand|lieferung|env[i\u00ed]o|spedizione)|\b(?:delivery|livraison|lieferung|entrega)\s+(?:mon|tue|wed|thu|fri|sat|sun|lun|mar|mer|jeu|ven|sam|dim|mo|di|mi|do|fr|sa|so|tomorrow|demain|morgen|ma\u00f1ana)|livraison (?:gratuite|offerte|estim\u00e9e|pr\u00e9vue|\u00e0 partir)|exp\u00e9dition gratuite|estimated delivery|get it (?:by|between)|delivery (?:by|on|between|from)|arrives? (?:by|on|between)|ships? to |(?:kostenlose|gratis) (?:lieferung|versand)|lieferung (?:bis|am|zwischen)|versandkosten|env\u00edo (?:gratis|gratuito)|entrega (?:gratis|el|entre)|consegna (?:gratuita|prevista|entro)|spedizione (?:gratuita|gratis)|\u0627\u0644\u0634\u062d\u0646 \u0625\u0644\u0649|\u0634\u062d\u0646 \u0645\u062c\u0627\u0646\u064a|\u062a\u0648\u0635\u064a\u0644 \u0645\u062c\u0627\u0646\u064a|\u0627\u0644\u062a\u0648\u0635\u064a\u0644 (?:\u064a\u0648\u0645|\u0628\u064a\u0646|\u062e\u0644\u0627\u0644)/i;

  function snippet(t, i) { return clean(t.slice(Math.max(0, i - 20), i + 110)).slice(0, 120); }
  // text from a shipping / delivery area of the page -> {ships: true|false|null, text}
  function shippingSignal(text) {
    var t = clean(text);
    if (!t) return { ships: null, text: '' };
    var no = SHIP_NO.exec(t);
    if (no) return { ships: false, text: snippet(t, no.index) };
    var yes = SHIP_YES.exec(t);
    if (yes) return { ships: true, text: snippet(t, yes.index) };
    return { ships: null, text: '' };
  }
  // the shipping / delivery area of one card (selectors first); a negative cue anywhere in the card still counts
  function cardShipping(card, sels) {
    var area = sels.map(function (sl) { return qa(sl, card).map(txt).join(' '); }).join(' ');
    var r = shippingSignal(area);
    if (r.ships === null) {
      var neg = SHIP_NO.exec(clean(card.textContent).slice(0, 700));
      if (neg) return { ships: false, text: snippet(clean(card.textContent), neg.index) };
    }
    return r;
  }
  function pageShipping(sels) {
    return shippingSignal(sels.map(function (sl) { return qa(sl).map(txt).join(' '); }).join(' ').slice(0, 1500));
  }
  function withShipping(o, sig) {
    if (sig && typeof sig.ships === 'boolean') { o.ships = sig.ships; o.shipping_text = sig.text; }
    return o;
  }

  function item(o) {
    var p = o.priceText != null ? parsePrice(o.priceText) : { value: o.price, currency: null };
    var op = o.originalText != null ? parsePrice(o.originalText) : { value: o.original_price, currency: null };
    var images = uniq((o.images || []).concat(o.image ? [o.image] : []).map(abs).filter(Boolean));
    if (o.image) { var main = abs(o.image); images = uniq([main].concat(images)); }
    images = images.filter(function (u) { return !junkImage(u); });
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
      title: stripAd(o.title).slice(0, 300), url: abs(o.url), price: price,
      currency: cur, currency_source: curSrc, original_price: orig,
      image: images[0] || null, images: images.slice(0, 12), rating: rating == null ? null : rating,
      review_count: typeof rc === 'number' && isFinite(rc) ? rc : null,
      ships_to_user: typeof o.ships === 'boolean' ? o.ships : null,
      shipping_text: o.shipping_text ? clean(o.shipping_text).slice(0, 160) : null,
      merchant_url: o.merchant_url ? abs(o.merchant_url) : null,
      price_min: typeof o.price_min === 'number' && o.price_min > 0 ? o.price_min : null,
      price_max: typeof o.price_max === 'number' && o.price_max > 0 ? o.price_max : null,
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
        var price = n.price != null || n.priceInfo || n.prices || n.currentPrice || n.salePrice || n.sellingPrice || n.finalPrice;
        return typeof name === 'string' && name.length > 2 && typeof url === 'string' && /^(\/|https?:)/.test(url) && !!price;
      }, found);
    });
    return found.map(function (n) {
      var name = n.name || n.title || n.productName || n.displayName;
      if (typeof name === 'object') name = name.displayTitle || name.title || name.value;
      var pr = n.priceInfo || n.prices || n;
      var cur = pr.currentPrice || pr.salePrice || pr.sellingPrice || pr.finalPrice || pr.price || pr.priceDisplay;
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
  var PRICE_RX = /(?:[€£$¥₹₩₺]|(?:^|[^A-Za-z])(?:EUR|USD|GBP|MAD|DH|Dhs|CHF|AED|SAR|EGP|INR|CAD|AUD|PLN|SEK|TRY|JPY|DZD|TND)(?![A-Za-z]))\s?\d|\d[\d.,\u00a0\u202f ]*\s?(?:[€£$¥₹]|(?:EUR|USD|GBP|MAD|DH|Dhs|CHF|AED|SAR|EGP|INR|CAD|AUD|zł|kr|TL)(?![A-Za-z]))/i;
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
      var title = chooseTitle(titleCandidates(c.el, [{ sel: 'h2' }, { sel: 'h3' }, { sel: 'h4' }, { sel: '[role="heading"]' }]).concat([c.a.getAttribute('title'), c.a.getAttribute('aria-label'), c.img.getAttribute('alt')]),
        firstText(c.el, ['h2', 'h3', 'h4', '[role="heading"]'])) || firstText(c.el, ['[class*="title" i]', '[class*="name" i]']) || clean(txt(c.a));
      return item({ title: title, url: c.a.getAttribute('href'), priceText: txt(c.priceEl), image: cardPhoto(c.el) });
    });
  }


  // ------------------------------------------------------------------ titles: several candidates, the best one wins
  // Search cards often carry the BRAND alone in their heading (Amazon: "adidas") and the real title elsewhere
  // (img alt, aria-label, title-recipe...). We collect every plausible candidate and pick the best one.
  var AD_PREFIX = /^(?:(?:sponsored|sponsoris[e\u00e9]e?|gesponsert|patrocinado|sponsorizzato|annonce|anzeige|publicidad|pubblicit[a\u00e0])(?:\s+ad)?|ad)\s*[:\-\u2013\u2014\u00b7|]\s*/i;
  var AD_WORD = /^(?:sponsored|sponsoris[e\u00e9]e?|gesponsert|patrocinado|sponsorizzato)\s+(?=\S{2})/i;
  var JUNK_TITLE = new RegExp([
    '^[\\s\\W]*(?:[a-z]{0,3}\\$?|\\u20ac|\\u00a3)?\\s*\\d[\\d\\s.,\\u00a0]*\\s*(?:\\u20ac|\\$|\\u00a3|eur|euros?|usd|mad|dh|dhs|gbp|chf)?[\\s\\W]*$',
    '\\d(?:[.,]\\d)?\\s*(?:out of|sur|von|de|su|\\u0645\\u0646)\\s*5\\b',
    '^\\s*\\(?\\d[\\d.,\\s]*[km]?\\)?\\s*(?:ratings?|reviews?|avis|bewertungen|valoraciones)?\\s*$',
    '\\b(?:livraison (?:gratuite|\\u00e0|le|par|pr\\u00e9vue)|free (?:delivery|shipping|returns)|delivery (?:by|on|from)|get it (?:by|as soon)|arrives? (?:by|on|before|tomorrow|today)|lieferung (?:bis|am|ab)|kostenlose (?:lieferung|retoure)|recevez-le|entrega (?:gratis|el|a partir)|consegna (?:gratuita|entro)|ships? (?:to|from)|exp\\u00e9di\\u00e9 par)\\b',
    '\\b(?:bought in past month|achet\\u00e9s? le mois|ajouter au panier|add to cart|in den einkaufswagen|more buying choices|options d.achat)\\b',
    '^\\s*(?:prime|bestseller|best seller|meilleure vente|choix amazon|amazon.s choice|limited time deal|offre|deal)\\s*$'
  ].join('|'), 'i');
  // the label is its own element, so textContent glues it to the title: "SponsoredFishing Lures" (case matters here:
  // "Sponsored" + a capital, a digit or a quote is never one word)
  var AD_GLUED = /^(?:Sponsored|SPONSORED|Sponsoris[\u00e9e]e?|Gesponsert|Patrocinado|Sponsorizzato|Gesponsord|Sponsorowane)(?=[A-Z0-9\u00c0-\u00de"'\u201c(\[\u0600-\u06ff])/;
  var AD_NOTE = /^you.re seeing this ad based on .{0,90}?(?:leave ad feedback|let us know)\.?\s*/i;
  var ENTITIES = { quot: '"', amp: '&', apos: "'", lt: '<', gt: '>', nbsp: ' ', rsquo: '\u2019', lsquo: '\u2018', rdquo: '\u201d', ldquo: '\u201c', ndash: '\u2013', mdash: '\u2014', eacute: '\u00e9', egrave: '\u00e8', agrave: '\u00e0', hellip: '\u2026', trade: '\u2122', reg: '\u00ae', deg: '\u00b0' };
  function decodeEntities(s) {
    return String(s).replace(/&(#x[0-9a-f]{1,6}|#\d{1,7}|[a-z]{2,8});/gi, function (m, e) {
      if (e.charAt(0) !== '#') return Object.prototype.hasOwnProperty.call(ENTITIES, e.toLowerCase()) ? ENTITIES[e.toLowerCase()] : m;
      var n = /^#x/i.test(e) ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10);
      return n >= 32 && n <= 0x10ffff ? String.fromCodePoint(n) : ' ';
    });
  }
  function stripAd(s) {
    var t = clean(s);
    if (t.indexOf('&') >= 0) t = clean(decodeEntities(decodeEntities(t)));  // some stores escape twice: "&amp;quot;"
    for (var i = 0; i < 3; i++) {
      t = t.replace(AD_GLUED, '').trim().replace(AD_PREFIX, '').replace(AD_WORD, '').replace(AD_NOTE, '').trim();
    }
    return t;
  }
  function cleanTitleCandidate(s) {
    var t = stripAd(s);
    if (!t) return '';
    t = t.replace(/\s+-\s+image \d{1,2}$/i, '');  // Jumia: alt of the 2nd, 3rd ... photo of the card
    t = t.replace(/\s*(?:sponsored|sponsoris[e\u00e9]e?|gesponsert)\s*$/i, '').trim();
    if (t.length < 2 || !/[a-z\u00c0-\u024f\u0600-\u06ff]{2}/i.test(t)) return '';
    if (JUNK_TITLE.test(t) && t.length < 60) return '';
    return t;
  }
  function wordCount(s) { return clean(s).split(' ').filter(Boolean).length; }
  // The best title among the candidates. `primary` = the heading text (often just the brand).
  function chooseTitle(cands, primary) {
    var list = [];
    (cands || []).forEach(function (c) { var t = cleanTitleCandidate(c); if (t && list.indexOf(t) < 0) list.push(t); });
    var head = cleanTitleCandidate(primary || '');
    if (!list.length) return head;
    var best = list.slice().sort(function (a, b) { return b.length - a.length; })[0];
    if (best.length > 300) best = best.slice(0, 300);
    if (head && wordCount(head) <= 2 && best.length > head.length &&
        best.toLowerCase().indexOf(head.toLowerCase()) < 0) {
      return clean(head + ' ' + best).slice(0, 300);
    }
    if (head && !(wordCount(head) <= 2) && head.length >= best.length) return head;
    return best;
  }
  // the parts of a title in their own elements ("HP" + "17.3 inch Laptop") with a space between them
  function spacedText(el) {
    var parts = [];
    (function walk(n) {
      if (!n.children || !n.children.length) { parts.push(n.textContent || ''); return; }
      Array.prototype.forEach.call(n.childNodes, walk);
    })(el);
    return clean(parts.join(' ')).replace(/\s+([,;:!?)])/g, '$1');
  }
  // specs: [{sel, attrs:[...], text:bool, spaced:bool}] -> every candidate string found in `el`
  function titleCandidates(el, specs) {
    var out = [];
    specs.forEach(function (sp) {
      qa(sp.sel, el).slice(0, 4).forEach(function (n) {
        (sp.attrs || []).forEach(function (a) { var v = n.getAttribute && n.getAttribute(a); if (v) out.push(v); });
        if (sp.text !== false) { var t = sp.spaced ? spacedText(n) : txt(n); if (t) out.push(t); }
      });
    });
    return out;
  }
  var AMAZON_TITLE_SPECS = [
    { sel: 'h2', attrs: ['aria-label'] }, { sel: 'h2 span' }, { sel: 'h2 a span' },
    { sel: 'h2', spaced: true }, { sel: '[data-cy="title-recipe"]', spaced: true },
    { sel: 'a.a-link-normal.s-no-outline', attrs: ['aria-label', 'title'], text: false },
    { sel: 'h2 a', attrs: ['aria-label', 'title'], text: false },
    { sel: 'img.s-image', attrs: ['alt'], text: false },
    { sel: '.a-size-base-plus' }, { sel: '.a-size-medium' }, { sel: '.a-text-normal' }
  ];
  function amazonCardTitle(card) {
    var h2 = q('h2', card);
    var primary = h2 ? (txt(q('span', h2)) || txt(h2)) : '';
    var cands = titleCandidates(card, AMAZON_TITLE_SPECS);
    return chooseTitle(cands, primary);
  }

  // ------------------------------------------------------------------ Amazon
  function amazonCardUrl(card, asin) {
    var a = first(card, ['a.a-link-normal.s-no-outline', 'h2 a', 'a[href*="/dp/"]']);
    var href = a ? a.getAttribute('href') : null;
    if (asin && /^[A-Z0-9]{10}$/.test(asin)) return location.origin + '/dp/' + asin;
    return href;
  }
  var AMAZON_CARDS = 'div.s-result-item[data-asin]:not([data-asin=""])[data-component-type="s-search-result"], div[data-asin]:not([data-asin=""]).s-result-item, [data-component-type="s-search-result"][data-asin]:not([data-asin=""])';
  var AMAZON_PHOTO = /https:\/\/[^"'\s\\()<>]+?\/images\/I\/[^"'\s\\()<>]+?\.(?:jpe?g|png|webp)/i;
  function amazonPhoto(card, asin) {
    var u = cardPhoto(card, ['img.s-image', 'img[src*="/images/I/"]']);
    if (u && /\/images\/I\//.test(u)) return u;
    var m = AMAZON_PHOTO.exec(card.innerHTML || '');  // still only in a lazy attribute / a <noscript>
    if (m && !junkImage(m[0])) return m[0];
    if (u || !/^[A-Z0-9]{10}$/.test(asin || '')) return u;
    // the photo is not inside the card box: the picture link of the same product, else the box around the card
    var links = qa('a[href*="/' + asin + '"]');
    for (var i = 0; i < links.length; i++) { u = cardPhoto(links[i]); if (u) return u; }
    for (var p = card.parentElement, d = 0; p && d < 3; p = p.parentElement, d++) {
      if (qa('[data-asin]', p).some(function (x) { var o = x.getAttribute('data-asin'); return o && o !== asin; })) break;
      u = cardPhoto(p);
      if (u) return u;
    }
    return null;
  }
  function amazonPrice(card) {
    var el = first(card, ['.a-price:not([data-a-strike]) .a-offscreen', '.a-price .a-offscreen', '[data-cy="price-recipe"] .a-offscreen']);
    if (el && /\d/.test(txt(el))) return txt(el);
    var whole = txt(q('.a-price-whole', card)).replace(/[.,\s]+$/, '');
    if (whole) return txt(q('.a-price-symbol', card)) + ' ' + whole + '.' + (txt(q('.a-price-fraction', card)) || '00');
    // no buy box: "More Buying Choices $12.99 (3 new offers)"
    var area = qa('[data-cy="price-recipe"], [data-cy="secondary-offer-recipe"], .a-color-price, .a-color-base', card).map(txt)
      .filter(function (t) { return t.length < 80 && PRICE_RX.test(t); })[0];
    return area ? PRICE_RX.exec(area)[0] + (area.slice(PRICE_RX.exec(area).index + PRICE_RX.exec(area)[0].length).match(/^[\d.,]*/) || [''])[0] : null;
  }
  function amazonCard(c) {
    var asin = c.getAttribute('data-asin');
    var origEl = first(c, ['.a-price[data-a-strike] .a-offscreen', '.a-text-price .a-offscreen']);
    var ratingText = firstText(c, ['.a-icon-star-small .a-icon-alt', '.a-icon-star-mini .a-icon-alt', 'i[class*="a-star"] .a-icon-alt', '.a-icon-alt']);
    var rcEl = first(c, ['a[href*="customerReviews"] span', '[data-csa-c-func-deps="aui-da-a-popover"] + span', 'span.s-underline-text', '[aria-label*="rating" i]']);
    var sig = cardShipping(c, ['[data-cy="delivery-recipe"]', '.udm-primary-delivery-message', '[class*="delivery" i]']);
    return item(withShipping({
      title: amazonCardTitle(c), url: amazonCardUrl(c, asin), priceText: amazonPrice(c),
      originalText: origEl ? txt(origEl) : null, image: amazonPhoto(c, asin), rating: ratingText || null,
      review_count: rcEl ? (rcEl.getAttribute('aria-label') || txt(rcEl)) : null
    }, sig));
  }
  // the second reading of a card fills what the first one missed (photo, price, full title)
  function fillItem(a, b) {
    if (!a) return b;
    if (!a.image && b.image) { a.image = b.image; a.images = b.images; }
    if (a.price == null && b.price != null) {
      ['price', 'currency', 'currency_source', 'original_price'].forEach(function (k) { a[k] = b[k]; });
    }
    if ((b.title || '').length > (a.title || '').length) a.title = b.title;
    ['rating', 'review_count', 'ships_to_user', 'shipping_text'].forEach(function (k) { if (a[k] == null) a[k] = b[k]; });
    return a;
  }
  function pageLoaded() { return !document.readyState || document.readyState === 'complete'; }
  // Amazon streams the result list and fills the cards while they scroll into view: reading at the first card gave 1-4
  // products without a photo. So: read, scroll, read again, until nothing new comes (at most ~9 s).
  async function amazonSearch() {
    function cards() {
      var c = qa(AMAZON_CARDS);
      return c.length ? c : qa('[data-asin]:not([data-asin=""])').filter(function (x) { return q('a[href*="/dp/"]', x) && q('img', x); });
    }
    await waitFor(function () { return cards().length > 0; });
    var byAsin = {}, order = [];
    function read() {
      cards().forEach(function (c) {
        if (isMediaCard(c)) return;
        var asin = c.getAttribute('data-asin');
        if (!byAsin[asin]) order.push(asin);
        byAsin[asin] = fillItem(byAsin[asin], amazonCard(c));
      });
      var full = order.filter(function (k) { return byAsin[k].image && byAsin[k].price != null; }).length;
      return { n: order.length, full: full, key: order.length + ':' + full };
    }
    var end = Date.now() + 9000, state = read(), same = 0;
    while (state.n && Date.now() < end && !isBlocked()) {
      if (pageLoaded() && same >= (state.n >= 10 ? (state.full >= state.n * 0.8 ? 1 : 4) : 6)) break;
      try { window.scrollBy(0, Math.max(700, window.innerHeight || 800)); } catch (e) { /* ignore */ }
      await sleep(400);
      var next = read();
      same = next.key === state.key ? same + 1 : 0;
      state = next;
    }
    return order.map(function (k) { return byAsin[k]; });
  }

  function amazonImages() {
    var out = [];
    var land = q('#landingImage, #imgBlkFront, #main-image, #ebooksImgBlkFront') ||
      q('#imageBlock img[data-a-dynamic-image], #image-block img, #main-image-container img, #imgTagWrapperId img, img[data-a-image-name="landingImage"]');
    if (land) {
      var dyn = safeJSON(land.getAttribute('data-a-dynamic-image') || '');
      if (dyn) {
        Object.keys(dyn).sort(function (a, b) { return (dyn[b][0] || 0) - (dyn[a][0] || 0); }).slice(0, 1).forEach(function (u) { out.push(u); });
      }
      out.push(land.getAttribute('data-old-hires'));
      out.push(imgSrc(land));
    }
    scriptsText().forEach(function (s) {
      if (s.indexOf('colorImages') < 0 && s.indexOf('"hiRes"') < 0 && s.indexOf('"mainUrl"') < 0) return;
      var rx = /"(?:hiRes|large|mainUrl)"\s*:\s*"(https:[^"]+)"/g, m;
      while ((m = rx.exec(s)) && out.length < 30) out.push(m[1]);
    });
    qa('#altImages img, .imageThumbnail img').forEach(function (img) {
      var u = imgSrc(img);
      if (u) out.push(u.replace(/\._[A-Za-z0-9,_-]+_\.(jpe?g|png|webp)/i, '.$1'));
    });
    if (!out.some(function (u) { return abs(u); })) {  // the mobile page: any big product photo, then the share image
      qa('[data-a-dynamic-image], img[src*="/images/I/"], img[data-src*="/images/I/"]').slice(0, 6).forEach(function (n) { if (!junkNode(n)) out.push(imgSrc(n)); });
      out.push(meta(['og:image']));
    }
    return uniq(out.map(abs).filter(Boolean)).filter(function (u) { return !junkImage(u); });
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
    await waitFor(function () { return amazonImages().length > 0; }, 2500);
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
    var amzShip = q('#exports_desktop_undeliverable_buybox, #undeliverable_buybox') ?
      { ships: false, text: txt(q('#exports_desktop_undeliverable_buybox, #undeliverable_buybox')).slice(0, 120) } :
      pageShipping(['#mir-layout-DELIVERY_BLOCK', '#deliveryBlockMessage', '#delivery-block-ags-dcp-wrapper-desktop', '#buybox [data-csa-c-content-id*="DELIVERY" i]', '#availability']);
    return [item(withShipping({
      title: txt(q('#productTitle')) || txt(q('#title')) || meta(['og:title']) || clean(document.title).replace(/^amazon[^:]*:\s*/i, ''), url: asin ? location.origin + '/dp/' + asin.toUpperCase() : (canonical && canonical.getAttribute('href')) || location.href,
      priceText: priceText, originalText: origEl ? txt(origEl) : null, images: amazonImages(),
      currency: amzCur ? (amzCur.currency || null) : null,
      currency_source: amzCur ? (amzCur.source || 'unknown') : null,
      rating: (q('#acrPopover') && q('#acrPopover').getAttribute('title')) || firstText(document, ['[data-hook="rating-out-of-text"]', '#acrPopover .a-icon-alt']) || null,
      review_count: firstText(document, ['#acrCustomerReviewText']) || null, in_stock: inStock,
      delivery_eta: firstText(document, ['#mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE_LARGE', '#deliveryBlockMessage .a-text-bold', '#deliveryBlockMessage']),
      brand: brand, model: specs['Model Number'] || specs['Item model number'] || specs['Numéro du modèle de l\'article'] || specs['Modellnummer'] || null,
      gtin: specs.EAN || specs.UPC || specs.GTIN || null, specs: specs,
      description: txt(q('#productDescription')) || null
    }, amzShip))];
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

  // The currency of ONE AliExpress price: what the rendered text shows ("DH41.76", "US $37.49", "MAD 41,76"), else the
  // currency code of that very price object in the page state. NEVER the page-level / requested currency: AliExpress
  // serves a Moroccan phone DH / MAD whatever the c_tp cookie asked (production: 41.76 MAD stored as 37.49 USD).
  // Nothing readable -> null (the API keeps the listing unpriced and the product page is read instead).
  function aliPriceCurrency(text, stateCode) {
    var t = text ? detectCurrency(String(text)) : null;
    if (t) return { currency: t, source: 'symbol' };
    var sc = isoCode(stateCode);
    return sc ? { currency: sc, source: 'page' } : { currency: null, source: 'unknown' };
  }
  function aliFromState() {
    var found = [];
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
      var priceText = sale.formattedPrice || (sale.minPrice != null ? String(sale.minPrice) : null);
      var pc = aliPriceCurrency(sale.formattedPrice, sale.currencyCode || sale.currency || pr.currencyCode || pr.currency);
      return item({
        title: t, url: aliItemUrl(n.productId),
        priceText: priceText,
        originalText: orig.formattedPrice || (orig.minPrice != null ? String(orig.minPrice) : null),
        currency: pc.currency, currency_source: pc.source,
        image: img ? aliFull(abs(img)) : null,
        rating: ev.starRating != null ? parseFloat(ev.starRating) : null,
        review_count: null, delivery_eta: ''
      });
    });
  }
  function aliFromDom() {
    var byId = {};
    qa('a[href*="/item/"]').forEach(function (a) {
      var m = (a.getAttribute('href') || '').match(/\/item\/(?:[^/]*\/)?(\d{6,})\.html/);
      if (!m || byId[m[1]]) return;
      var card = a;
      for (var d = 0; d < 4 && card && !q('img', card); d++) card = card.parentElement;
      card = card || a;
      var priceEl = first(card, ['[class*="price-sale"]', '[class*="price--current"]', '[class*="price_current"]', '[class*="multi--price-sale"]', '[class*="price"]']);
      var origEl = first(card, ['[class*="price-original"]', '[class*="price--original"]', '[class*="multi--price-original"]']);
      var title = chooseTitle(titleCandidates(card, [{ sel: 'h3' }, { sel: 'h1' }, { sel: '[class*="title" i]' },
        { sel: 'img', attrs: ['alt'], text: false }]).concat([a.getAttribute('title')]));
      var img = imgSrc(q('img[src*="alicdn"], img[data-src*="alicdn"], img', card));
      var pc = aliPriceCurrency(priceEl ? txt(priceEl) : null, null);
      byId[m[1]] = item({
        title: title, url: aliItemUrl(m[1]), priceText: priceEl ? txt(priceEl) : null, originalText: origEl ? txt(origEl) : null,
        currency: pc.currency, currency_source: pc.source,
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
  // Price range across the SKUs of an AliExpress product (runParams skuModule.skuPriceList / priceModule min / max), in
  // the same currency as the displayed price; {min: null, max: null} when the page gives none or the currencies differ.
  function aliPriceRange(rp, cur) {
    var out = { min: null, max: null };
    if (!rp || !cur) return out;
    var vals = [];
    function add(a) {
      if (a && typeof a === 'object' && typeof a.value === 'number' && a.value > 0 && (!a.currency || a.currency === cur)) vals.push(a.value);
    }
    try {
      var list = (rp.skuModule && rp.skuModule.skuPriceList) || [];
      list.slice(0, 400).forEach(function (sku) {
        var v = (sku && sku.skuVal) || {};
        add(v.skuActivityAmount || v.skuAmount);
      });
      var pm = rp.priceModule || {};
      [pm.minActivityAmount, pm.maxActivityAmount, pm.minAmount, pm.maxAmount].forEach(add);
    } catch (e) { /* the page has no usable range */ }
    if (vals.length) {
      out.min = Math.round(Math.min.apply(null, vals) * 100) / 100;
      out.max = Math.round(Math.max.apply(null, vals) * 100) / 100;
    }
    return out;
  }
  // [price, old price] of a box whose parts are glued together in textContent
  function gluedPrices(box) {
    if (!box) return [];
    var leaves = qa('*', box).filter(function (n) { return !n.children.length; }).map(txt)
      .filter(function (t) { return /^[^\d%]{0,6}\d[\d.,\s]*[^\d%]{0,6}$/.test(t) && detectCurrency(t); });
    if (leaves.length) return leaves.slice(0, 2);
    var m = /^[^\d%]{1,6}\d[\d.,\s]*?[.,]\d{2}(?=\d{1,2}\s?%|\D|$)/.exec(txt(box));
    return m ? [m[0]] : [];
  }
  async function aliexpressProduct() {
    await waitFor(function () { return q('h1, [data-pl="product-title"], [class*="titleText--"]'); });
    await waitFor(function () { return q('[class*="mediaSlide--"] img, img[class*="mainImage--"], [class*="slider--"] img, .images-view-item img') || aliStates().length; }, 3000);
    var rp = null;
    aliStates().forEach(function (s) { if (!rp && s && s.data) rp = s.data; });
    var imgs = [];
    if (rp && rp.imageModule && rp.imageModule.imagePathList) imgs = imgs.concat(rp.imageModule.imagePathList);
    scriptsText().forEach(function (s) {
      var m = s.match(/"imagePathList"\s*:\s*\[([^\]]+)\]/);
      if (m) (m[1].match(/"([^"]+)"/g) || []).forEach(function (x) { imgs.push(x.replace(/"/g, '')); });
    });
    qa('[class*="slider--img"] img, [class*="slider--item"] img, .images-view-item img, [class*="magnifier--image"], [class*="image-view--previewBox"] img, [class*="mediaSlide--"] img, img[class*="mainImage--"]')
      .forEach(function (img) { if (!junkNode(img)) imgs.push(imgSrc(img)); });
    if (!imgs.some(Boolean)) qa('[class*="skus--"] img, [class*="sku-item--image"] img').forEach(function (img) { imgs.push(imgSrc(img)); });
    if (!imgs.some(Boolean)) imgs.push(meta(['og:image']));  // often the AliExpress logo: only when there is nothing else
    var specs = {};
    qa('[class*="specification--prop"], .product-prop').forEach(function (row) {
      var k = firstText(row, ['[class*="specification--title"]', '.property-title']).replace(/:$/, '');
      var v = firstText(row, ['[class*="specification--desc"]', '.property-desc']);
      if (k && v) specs[k] = v;
    });
    var pm = (rp && rp.priceModule) || {};
    var wrap = gluedPrices(q('[class*="priceWrap--"]'));  // the phone page: "DH222.2550% offDH444.5"
    var priceText = wrap[0] || firstText(document, ['[class*="price--currentPriceText"]', '[class*="price-default--current"]', '[class*="price--current"]', '.product-price-current', '.uniform-banner-box-price']) ||
      pm.formatedActivityPrice || pm.formatedPrice || null;
    var origText = firstText(document, ['[class*="price--originalText"]', '[class*="price-default--original"]', '[class*="price--original"]', '.product-price-original']) || wrap[1] || pm.formatedPrice || null;
    var id = (location.pathname.match(/\/item\/(?:[^/]*\/)?(\d{6,})\.html/) || [])[1];
    var title = firstText(document, ['h1[data-pl="product-title"]', '[class*="title--wrap"] h1', '.product-title-text', '[class*="titleText--"]', 'h1']) ||
      (rp && rp.titleModule && rp.titleModule.subject) || meta(['og:title']);
    var pmCur = (pm.minActivityAmount && pm.minActivityAmount.currency) || (pm.minAmount && pm.minAmount.currency) ||
      (pm.maxAmount && pm.maxAmount.currency) || null;
    // the price the user SEES (default SKU) is the source of truth: its own text first ("DH41.76"), the priceModule
    // currency only when the price itself came from that module; never a page-level guess
    var shown = aliPriceCurrency(priceText, null);
    var aliCur = shown.currency ? shown : (pmCur && !firstText(document, ['[class*="price--currentPriceText"]', '[class*="price-default--current"]',
      '[class*="price--current"]', '.product-price-current']) && isoCode(pmCur) ? { currency: isoCode(pmCur), source: 'page' } : { currency: null, source: 'unknown' });
    var range = aliPriceRange(rp, aliCur.currency);
    var aliShip = pageShipping(['[class*="dynamic-shipping"]', '[class*="shipping--wrap"]', '[class*="delivery-v2"]', '[class*="shipping"]', '[class*="notAvailable" i]', '[class*="not-available" i]']);
    return [item(withShipping({
      title: title, url: id ? aliItemUrl(id) : location.href, priceText: priceText, originalText: origText,
      currency: aliCur.currency || null, currency_source: aliCur.source || 'unknown',
      price_min: range.min, price_max: range.max,
      images: uniq(imgs.map(function (u) { return aliFull(abs(u)); }).filter(Boolean)),
      rating: firstText(document, ['[class*="reviewer--rating"] strong', '.overview-rating-average', '[data-pl="product-reviewer"] strong']) || null,
      review_count: firstText(document, ['[class*="reviewer--reviews"]', 'a[href="#nav-review"]', '.product-reviewer-reviews']) || null,
      specs: specs, delivery_eta: firstText(document, ['[class*="delivery-v2--wrap"]', '[class*="dynamic-shipping-line"] strong'])
    }, aliShip))];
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
      var title = chooseTitle(titleCandidates(c, [{ sel: '.s-item__title span[role="heading"]' }, { sel: '.s-item__title' },
        { sel: '.s-card__title .su-styled-text' }, { sel: '.s-card__title' },
        { sel: 'a.s-item__link', attrs: ['aria-label', 'title'], text: false },
        { sel: 'img', attrs: ['alt'], text: false }]).map(function (t) {
        return t.replace(/^(new listing|nouvelle annonce|neues angebot|nuevo anuncio|nuova inserzione)\s*/i, '').replace(/\s*(opens in a new window or tab|s'ouvre dans une nouvelle fen\u00eatre ou un nouvel onglet)\s*$/i, '');
      }));
      if (/^shop on ebay$/i.test(title)) return null;
      var ebSig = cardShipping(c, ['.s-item__shipping', '.s-item__logisticsCost', '.s-item__freeXDays', '.s-item__dynamic', '[class*="shipping" i]', '[class*="logistics" i]', '[class*="delivery" i]']);
      return item(withShipping({
        title: title, url: location.origin + '/itm/' + m[1],
        priceText: firstText(c, ['.s-item__price', '.s-card__price']) || null,
        originalText: firstText(c, ['.s-item__trending-price .STRIKETHROUGH', '.s-item__additional-price .STRIKETHROUGH', '.s-card__price--original', '.STRIKETHROUGH']) || null,
        image: imgSrc(q('.s-item__image-wrapper img, .s-card__image img, img.s-card__image, img', c)),
        rating: firstText(c, ['.x-star-rating .clipped', '.s-card__reviews .clipped']) || null,
        review_count: firstText(c, ['.s-item__reviews-count span', '.s-card__reviews-count']) || null,
        delivery_eta: firstText(c, ['.s-item__shipping', '.s-item__logisticsCost'])
      }, ebSig));
    }).filter(Boolean);
  }
  // item page: the "Shipping" block says whether the seller ships to the visitor's location
  async function ebayProduct() {
    var items = await genericProduct();
    var sig = pageShipping(['.ux-labels-values--shipping', '[data-testid="ux-layout-section--shipping"]', '#SRPSection', '.d-shipping-minview', '#shippingSection', '[class*="shipping" i]']);
    items.forEach(function (it) { if (typeof sig.ships === 'boolean') { it.ships_to_user = sig.ships; it.shipping_text = sig.text; } });
    return items;
  }

  // ------------------------------------------------------------------ Google Shopping
  var PRICE_TOKEN = /(?:(?:[$\u20ac\u00a3\u00a5\u20b9]|US\$|CA\$|A\$|\b(?:MAD|EUR|USD|GBP|AED|SAR|EGP|CHF|DH|Dhs?)\b|\u062f\.\u0645\.?|\u062f\.\u0625|\u0631\.\u0633)\s?\d[\d.,\u00a0\u202f ]*|\d[\d.,\u00a0\u202f ]*\s?(?:[$\u20ac\u00a3\u00a5\u20b9]|\b(?:MAD|EUR|USD|GBP|AED|SAR|EGP|CHF|DH|Dhs?|z\u0142|kr)\b|\u062f\.\u0645\.?|\u062f\.\u0625|\u0631\.\u0633))/i;
  function isStruck(el) {
    try {
      for (var e = el, d = 0; e && d < 4; e = e.parentElement, d++) {
        if (/^(S|DEL|STRIKE)$/.test(e.tagName)) return true;
        if (/line-through/.test((root.getComputedStyle(e) || {}).textDecorationLine || '')) return true;
      }
    } catch (x) { /* ignore */ }
    return false;
  }
  // The price of one Google Shopping card: known classes, aria-labels ("Current price: $19.99"), then any short
  // leaf that is just a price (not struck through). Never the rating / review count.
  function googlePrice(c) {
    var el = first(c, ['.a8Pemb', '.kHxwFf span', '.T14wmb', '.lmQWe', '[data-price]', 'span[class*="price" i]']);
    var t = el ? (el.getAttribute('data-price') || txt(el)) : '';
    if (t && PRICE_TOKEN.test(t) && !isStruck(el)) return (t.match(PRICE_TOKEN) || [t])[0];
    var labelled = qa('[aria-label]', c).map(function (n) { return n.getAttribute('aria-label') || ''; })
      .filter(function (l) { return PRICE_TOKEN.test(l) && /price|prix|preis|precio|prezzo|\u0633\u0639\u0631|cost|from|\u00e0 partir/i.test(l); })[0];
    if (labelled) return (labelled.match(PRICE_TOKEN) || [''])[0];
    var leaves = qa('span, div, b, strong, ins', c).filter(function (n) {
      if (n.children.length > 1) return false;
      var x = txt(n);
      return x.length > 0 && x.length < 32 && PRICE_TOKEN.test(x) && !isStruck(n);
    });
    return leaves.length ? (txt(leaves[0]).match(PRICE_TOKEN) || [''])[0] : null;
  }
  // google.com/url?q=<merchant>, /goto?url=<merchant>, aclk?...&adurl=<merchant>
  function googleMerchant(href) {
    try {
      var u = new URL(href, typeof location !== 'undefined' ? location.href : undefined);
      if (!/(^|\.)google\./.test(u.hostname)) return null;
      var keys = ['url', 'q', 'adurl', 'dest'];
      for (var i = 0; i < keys.length; i++) {
        var v = u.searchParams.get(keys[i]);
        var t = v && abs(v);
        if (t && !/(^|\.)google\./.test(new URL(t).hostname)) return t;
      }
    } catch (e) { /* ignore */ }
    return null;
  }
  async function googleShopping() {
    if (/^consent\./.test(location.hostname)) return { error: 'consent_required' };
    var sel = '.sh-dgr__grid-result, .sh-dlr__list-result, [data-docid], .i0X6df, .KZmu8e, g-inner-card';
    await waitFor(function () { return qa(sel).length > 1 || qa('a[href*="/shopping/product/"]').length > 1; });
    var items = qa(sel).map(function (c) {
      var a = first(c, ['a[href*="/shopping/product/"]', 'a[href^="/url"]', 'a[href*="/goto"]', 'a[href*="aclk"]', 'a[href]']);
      var href = a ? a.getAttribute('href') : null;
      return item({
        title: firstText(c, ['h3', 'h4', '.tAxDx', '.Xjkr3b', '[role="heading"]']) || (a ? clean(a.getAttribute('aria-label')) : ''),
        url: href, merchant_url: href ? googleMerchant(href) : null, priceText: googlePrice(c), image: imgSrc(q('img', c)),
        rating: firstText(c, ['.Rsc7Yb', '[aria-label*="stars" i]', '[aria-label*="\u00e9toiles" i]']) || null
      });
    });
    items = finalize(items);
    if (!items.length) {
      items = finalize(heuristicCards(/\/shopping\/product\/|\/url\?|\/goto|aclk/));
      items.forEach(function (it) { if (it.url) it.merchant_url = googleMerchant(it.url); });
    }
    return items;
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
    return items.length ? items : linkCards(/\/product\/[^?#]+\/sku\/\d+|\/site\/[^?#]+\.p\b/, { title: ['.sku-title', 'h2', 'h3'],
      price: ['[data-testid="price-block-customer-price"]', '[data-testid="customer-price"]'], currency: 'USD' });
  }

  // Cards found through their product links: climb from the link to the smallest box that has a photo and a price and
  // still holds only this product.
  var PRODUCT_LINK = /-g-\d{6,}\.html|[?&]goods_id=\d+|-p-\d{5,}|\/ip\/|\/sku\/\d+|\/dp\/[A-Z0-9]{10}|\/p\/|\/itm\/|\/item\/\d+|\/products?\/[^\/?#]{4,}/i;
  function linkKey(href) { var x = parseUrl(href); return x ? x.pathname.replace(/\/+$/, '') + ((x.search.match(/goods_id=\d+/) || [''])[0]) : ''; }
  function priceLeaf(el) {
    var hit = qa('span, div, p, b, strong, ins', el).filter(function (n) {
      if (n.children.length > 3) return false;
      var t = txt(n);
      return t.length > 0 && t.length < 40 && PRICE_RX.test(t);
    })[0];
    return hit ? txt(hit) : null;
  }
  function linkCards(rx, o) {
    o = o || {};
    var out = [], seen = {};
    qa('a[href]').filter(function (a) { return rx.test(a.getAttribute('href') || ''); }).slice(0, 200).forEach(function (a) {
      var key = linkKey(a.getAttribute('href'));
      if (!key || seen[key]) return;
      var box = null, photo = null, price = null;
      for (var el = a, d = 0; el && el !== document.body && d < 7; el = el.parentElement, d++) {
        var others = qa('a[href]', el).some(function (x) { var h = x.getAttribute('href') || ''; return rx.test(h) && linkKey(h) !== key; });
        if (others) break;
        box = el;
        photo = cardPhoto(el);
        price = o.price ? firstText(el, o.price) : priceLeaf(el);
        if (photo && price) break;
      }
      if (!box) return;
      seen[key] = 1;
      var title = chooseTitle(titleCandidates(box, (o.title || ['h2', 'h3', 'h4', '[class*="title" i]', '[class*="name" i]']).map(function (x) { return { sel: x }; })
        .concat([{ sel: 'img', attrs: ['alt'], text: false }])).concat([a.getAttribute('title'), a.getAttribute('aria-label'), txt(a).length < 200 ? txt(a) : '']), '');
      if (!title) title = cleanTitleCandidate(clean(txt(box)).replace(price || '', '')).slice(0, 200);
      if (!title) return;
      var old = null;
      if (o.split && price) { var sp = o.split(price); price = sp[0]; old = sp[1]; }
      out.push(item({ title: title, url: a.getAttribute('href'), priceText: price || null, originalText: old || null, image: photo, currency: o.currency || null }));
    });
    return out;
  }

  // ------------------------------------------------------------------ Noon (Gulf + Egypt): the currency is not on the card
  var NOON_CURRENCY = { uae: 'AED', saudi: 'SAR', egypt: 'EGP', kuwait: 'KWD', qatar: 'QAR', bahrain: 'BHD', oman: 'OMR' };
  async function noonSearch() {
    var rx = /\/N[0-9A-Z]{6,}\/p\/|\/p\/\?|\/p\/?$/;
    await waitFor(function () { return qa('[data-qa="plp-product-box-name"], a[class*="productBoxLink"]').length > 3; });
    await nudgeLazy();
    var cc = NOON_CURRENCY[(location.pathname.split('/')[1] || '').split('-')[0]] || null;
    return linkCards(rx, {
      title: ['[data-qa="plp-product-box-name"]', 'h2'], price: ['[data-qa="plp-product-box-price"]'], currency: cc,
      split: function (t) {  // "27.6039.9930% Off": the price, the old price, the discount
        var m = clean(t).match(/\d[\d,]*\.\d{2}/g) || clean(t).match(/\d[\d,]*/g) || [];
        return [m[0] || null, m[1] || null];
      }
    });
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
  // ------------------------------------------------------------------ search pages are not products
  // A store's own search page ("Résultats de recherche pour « go pro camera » | Bricoma") carries JSON-LD / og tags
  // like a product page: the old generic extractor returned that PAGE as ONE product. Mirrored by
  // device_fetch.SEARCH_TITLE / is_search_url on the server, which drops them again.
  var SEARCH_TITLE_RX = /r[e\u00e9]sultats? (?:de (?:la )?recherche|pour)|search results?|results? for\b|suchergebnis|ergebnisse (?:f\u00fcr|fuer)|resultados? de (?:la )?b[u\u00fa]squeda|resultados para|risultati (?:della |di )?ricerca|zoekresultaten|wyniki wyszukiwania|arama sonu[c\u00e7]lar|s[o\u00f6]k(?:resultat|ning)|you searched for|vous avez recherch[e\u00e9]|nous avons trouv[e\u00e9] \d+|recherche\s*:|\u0646\u062a\u0627\u0626\u062c \u0627\u0644\u0628\u062d\u062b|\u0627\u0644\u0628\u062d\u062b \u0639\u0646/i;
  var SEARCH_SEG_RX = /(?:^|\/)(?:catalogsearch\/result|search|recherche|suche|buscar|cerca|zoeken|szukaj|arama|ara|sok|resultats|wholesale-[^\/]*|search[-_]results?|pdsearch|results?)(?:\/|$|\.html?$)/i;
  var SEARCH_QUERY_RX = /[?&](?:q|query|s|search|searchtext|searchterm|search_query|search_key|searchkey|keyword|keywords|text|k|_nkw|st|term|string|qs|searchstring|ntt)=|route=product\/search|controller=search/i;

  function looksLikeSearchTitle(t) { return !!t && SEARCH_TITLE_RX.test(String(t)); }
  function parseUrl(u, base) { try { return new URL(u, base || (typeof location !== 'undefined' ? location.href : undefined)); } catch (e) { return null; } }
  function pageKey(u, base) {
    var x = parseUrl(u, base);
    if (!x) return '';
    var qs = x.search.replace(/^\?/, '').split('&').filter(function (p) { return p && !/^(utm_|ref|fbclid)/i.test(p); }).sort().join('&');
    return x.hostname.replace(/^www\./, '').toLowerCase() + x.pathname.replace(/\/+$/, '') + '?' + qs;
  }
  function samePage(a, b, base) { var ka = pageKey(a, base); return !!ka && ka === pageKey(b, base); }
  // by URL shape: /catalogsearch/result/, /search, /recherche, /suche, route=product/search ... (Google Shopping excluded)
  function isSearchUrl(u, base) {
    var x = parseUrl(u, base);
    if (!x || /(^|\.)google\./.test(x.hostname)) return false;
    return SEARCH_SEG_RX.test(x.pathname) || /route=product\/search|controller=search/i.test(x.search) || x.pathname.replace(/\/+$/, '') === '/s';
  }
  // is the page we are on (still) the store's own search / listing page?
  function isSearchPage(job) {
    try {
      if (isSearchUrl(location.href) || SEARCH_QUERY_RX.test(location.search || '')) return true;
      if (looksLikeSearchTitle(document.title) || looksLikeSearchTitle(txt(q('h1')))) return true;
      if (job && job.url && samePage(job.url, location.href)) return true;  // we loaded the search URL and stayed on it
    } catch (e) { /* ignore */ }
    return false;
  }
  // keep one scraped card / node: a real listing has a URL that is not the page itself or any search page, and a
  // title of >= 3 words or a price
  function keepListingItem(it, pageHref, searchLike) {
    if (!it || !it.url || !it.title) return false;
    if (looksLikeSearchTitle(it.title)) return false;
    if (searchLike && samePage(it.url, pageHref)) return false;
    if (isSearchUrl(it.url)) return false;
    return wordCount(it.title) >= 3 || it.price != null;
  }
  function listing(items, searchLike) {
    var href = typeof location !== 'undefined' ? location.href : '';
    var out = (items || []).filter(function (it) { return keepListingItem(it, href, searchLike); });
    // a search page: priced cards win; unpriced ones (JSON-LD ItemList without offers) only when nothing is priced
    if (searchLike) {
      var priced = out.filter(function (it) { return it.price != null; });
      if (priced.length) return priced;
    }
    return out;
  }

  // repeated product cards of the usual shop platforms (Magento, PrestaShop, Shopify, WooCommerce, schema.org markup)
  var CARD_SELECTORS = ['.product-item', '.product-miniature', '.product-card', 'li.product', '.products .product',
    'article.product', 'article.product-miniature', '.product-grid-item', '.grid-product', '.product-box',
    '.item.product', '[itemprop="itemListElement"]', '[itemtype*="schema.org/Product" i]', '[data-product-id]',
    '[data-productid]', '.ProductCard'];
  function selectorCards() {
    var seen = [], out = [];
    CARD_SELECTORS.forEach(function (sel) {
      qa(sel).slice(0, 150).forEach(function (card) {
        if (seen.indexOf(card) >= 0 || txt(card).length > 2500) return;
        seen.push(card);
        var a = first(card, ['a.product-item-link', '.product-title a', '.product-name a', 'h2 a', 'h3 a', 'a[href]']);
        var priceEl = first(card, ['[itemprop="price"]', '.price-box .price', '.product-price', '.price', '[class*="price" i]']);
        var pt = priceEl ? (priceEl.getAttribute('content') || txt(priceEl)) : '';
        if (!a || !pt || !/\d/.test(pt)) return;
        var title = chooseTitle(titleCandidates(card, [{ sel: '.product-item-link' }, { sel: '.product-name' },
          { sel: '.product-title' }, { sel: 'h2' }, { sel: 'h3' }, { sel: 'h4' },
          { sel: 'img', attrs: ['alt'], text: false }]).concat([a.getAttribute('title'), a.getAttribute('aria-label')]), '');
        if (!title) return;
        out.push(item({ title: title, url: a.getAttribute('href'), priceText: pt, image: cardPhoto(card) }));
      });
    });
    return out;
  }

  // ------------------------------------------------------------------ store families
  // Shop platforms / store families whose search page we know the markup of (best effort, never verified against a
  // live page here): Jumia, Magento, PrestaShop, Shopify, WooCommerce, Decathlon, Sephora, Zara + Avito listings.
  // Every family falls back to embedded JSON state, JSON-LD and finally the generic extractor, so a layout change
  // degrades to "generic", never to nothing. The "search page is not a product" guards (listing()) apply to all.
  function S(sel, attrs) { return attrs ? { sel: sel, attrs: attrs, text: false } : { sel: sel }; }
  var FAMILY_SPECS = {
    jumia: {  // jumia.ma / .com.eg / .dz / .com.ng / .co.ke / .sn / .ci ...: article.prd > a.core
      card: 'article.prd, article.c-prd', link: ['a.core', 'a[href]'],
      title: [S('h3.name'), S('.name'), S('a.core', ['data-gtm-name', 'data-name']), S('img', ['alt'])],
      price: ['div.prc', '.prc', '[class~="prc"]'], old: ['div.old', '.old'], img: ['img.img', 'img'],
      priceAttr: ['data-gtm-price', 'data-price'], brandAttr: ['data-gtm-brand', 'data-brand']
    },
    magento: {  // electroplanet.ma, kitea.com, bricoma.ma, marjane.ma, hmall.ma ...
      card: 'li.product-item, .products-grid .product-item, .product-item, .pcard', link: ['.pcard-name a', 'a.product-item-link', '.product-item-photo', 'a[href]'],
      title: [S('.pcard-name'), S('.product-item-link'), S('.product-item-name'), S('img.product-image-photo', ['alt']), S('img', ['alt'])],
      price: ['.pcard-price', '[data-price-type="finalPrice"] .price', '.special-price .price', '.price-box .price', 'span.price', '.price',
        '[data-price-type="finalPrice"]'],
      old: ['.old-price .price', '[data-price-type="oldPrice"] .price', '.old-price', '.line-through'],
      img: ['img.product-image-photo', 'img'], priceAttr: ['data-price-amount']
    },
    prestashop: {
      card: 'article.product-miniature, .product-miniature, .js-product-miniature', link: ['.product-title a', 'h2 a', 'h3 a', 'a.thumbnail', 'a[href]'],
      title: [S('.product-title a'), S('.product-title'), S('h3'), S('h2'), S('img', ['alt'])],
      price: ['.product-price-and-shipping .price', 'span.price', '.price', '[itemprop="price"]'],
      old: ['.regular-price', '.product-price-and-shipping .regular-price'], img: ['img', '.thumbnail img'], priceAttr: ['content']
    },
    shopify: {
      card: '.product-card, .grid-product, .card-wrapper, .product-item, li.grid__item, .collection-product, .product-grid-item, .grid-view-item',
      link: ['a[href*="/products/"]'], urlRx: /\/products\//i,
      title: [S('.product-card__title'), S('.grid-product__title'), S('.card__heading'), S('.product-item__title'),
        S('.product-title'), S('h3'), S('h2'), S('img', ['alt'])],
      price: ['.price-item--sale', '.price__sale .price-item', '.price-item--regular', '.price__current', '.product-price', '.price', '.money'],
      old: ['.price__was', '.compare-price', '.price-item--regular s', 's .money', 's.price-item'], img: ['img']
    },
    woocommerce: {
      card: 'li.product, ul.products li, .products .product', link: ['a.woocommerce-LoopProduct-link', 'a[href]'],
      title: [S('.woocommerce-loop-product__title'), S('h2'), S('h3'), S('img', ['alt'])],
      price: ['.price ins .amount', '.price .woocommerce-Price-amount', '.price .amount', '.price'], old: ['.price del .amount', '.price del'], img: ['img']
    },
    decathlon: {
      card: '[data-testid="product-card"], .product-card, [class*="ProductCard"], article[class*="product" i], .dpb-models article',
      link: ['a[href*="/p/"]', 'a[href*="-p-"]', 'a[href]'],
      title: [S('[data-testid="product-title"]'), S('.product-title'), S('h2'), S('h3'), S('[class*="title" i]'), S('img', ['alt'])],
      price: ['[data-testid="current-price"]', '[data-testid="price"]', '[data-testid="product-price"]', '.price', '[class*="price" i]'], old: ['[class*="strike" i]', 's', 'del'],
      img: ['img']
    },
    sephora: {
      card: '[data-at="product_tile"], [data-comp*="ProductTile"], .product-tile, li.product-grid__item, .product-item',
      link: ['a[href*="/p/"]', 'a[href*="/product"]', 'a[href]'],
      title: [S('[data-at="sku_item_name"]'), S('.product-title'), S('.product-name'), S('h3'), S('h2'), S('[class*="name" i]'), S('img', ['alt'])],
      price: ['[data-at="price"]', '.product-price', '.price', '[class*="price" i]'], old: ['.old-price', 'del', 's'], img: ['img']
    },
    zara: {
      card: 'li.product-grid-product, .product-grid-product, li[class*="product-grid"]',
      link: ['a.product-link', 'a[href*="-p"]', 'a[href]'],
      title: [S('.product-grid-product-info__name'), S('h2'), S('h3'), S('a.product-link', ['aria-label']), S('img', ['alt'])],
      price: ['.price-current__amount', '.money-amount__main', '.price__amount', '[class*="price" i]'], old: ['.price-old__amount', 'del', 's'], img: ['img']
    }
  };
  // platforms recognised from the markup of ANY store (the generic extractor tries them first)
  var PLATFORM_ORDER = ['magento', 'prestashop', 'woocommerce', 'shopify', 'jumia'];

  function familyCards(spec) {
    var out = [], seen = [];
    qa(spec.card).slice(0, 150).forEach(function (card) {
      if (seen.indexOf(card) >= 0 || txt(card).length > 2500 || isMediaCard(card)) return;
      seen.push(card);
      var a = (card.tagName && String(card.tagName).toLowerCase() === 'a' && card.getAttribute('href')) ? card : first(card, spec.link || ['a[href]']);
      var href = a ? a.getAttribute('href') : null;
      if (!href || (spec.urlRx && !spec.urlRx.test(href))) return;
      var priceEl = first(card, spec.price || ['.price']);
      var pt = priceEl ? txt(priceEl) : '';
      if (priceEl && !/\d/.test(pt)) pt = attr(priceEl, ['content', 'data-price-amount', 'data-price']) || '';
      if (!/\d/.test(pt) && spec.priceAttr) pt = attr(priceEl, spec.priceAttr) || attr(a, spec.priceAttr) || attr(card, spec.priceAttr) || '';
      var oldEl = spec.old ? first(card, spec.old) : null;
      var title = chooseTitle(titleCandidates(card, spec.title || []).concat([a.getAttribute('title'), a.getAttribute('aria-label')]), '');
      if (!title) return;
      out.push(item({
        title: title, url: href, priceText: /\d/.test(pt) ? pt : null, originalText: oldEl ? txt(oldEl) : null,
        image: cardPhoto(card, spec.img), brand: spec.brandAttr ? (attr(a, spec.brandAttr) || attr(card, spec.brandAttr)) : null
      }));
    });
    return out;
  }
  // the platform whose cards the page really shows (most items win)
  function platformItems() {
    var best = [];
    PLATFORM_ORDER.forEach(function (k) {
      var spec = FAMILY_SPECS[k];
      if (qa(spec.card).length < 2) return;
      var its = finalize(familyCards(spec));
      if (its.length > best.length) best = its;
    });
    return best;
  }
  function platformCardCount() {
    var n = 0;
    PLATFORM_ORDER.forEach(function (k) { n = Math.max(n, qa(FAMILY_SPECS[k].card).length); });
    return n;
  }

  // embedded JSON state of the usual front-end frameworks: Next.js, Nuxt, Redux / Apollo state, plain JSON scripts
  var _states = { t: 0, v: null };
  function allStates() {
    if (_states.v && Date.now() - _states.t < 1500) return _states.v;  // the wait loops poll this every 300 ms
    var out = stateObjects();
    ['__NUXT__', '__INITIAL_STATE__', '__APOLLO_STATE__', '__REDUX_STATE__', '__INITIAL_DATA__'].forEach(function (k) {
      try { if (root[k] && typeof root[k] === 'object' && out.indexOf(root[k]) < 0) out.push(root[k]); } catch (e) { /* */ }
    });
    qa('script[type="application/json"]').slice(0, 8).forEach(function (sc) {
      var t = sc.textContent || '';
      if (t.length < 2000000 && sc.id !== '__NEXT_DATA__') { var j = safeJSON(t); if (j && typeof j === 'object') out.push(j); }
    });
    _states = { t: Date.now(), v: out };
    return out;
  }
  function stateItems() {
    try { return fromState(allStates()); } catch (e) { return []; }
  }

  // Avito: classified listings are links to /fr/<city>/<category>/<title>_<id>.htm whose card shows the price in DH
  var AVITO_LINK = /\/(?:fr|ar|en)\/[^?#]+\.htm(?:[?#]|$)|_\d{5,}\.htm/i;
  function avitoItems() {
    var out = [], seen = {};
    qa('a[href]').slice(0, 600).forEach(function (a) {
      var href = a.getAttribute('href') || '';
      if (!AVITO_LINK.test(href)) return;
      var key = abs(href);
      if (!key || seen[key]) return;
      var el = a, m = null;
      for (var d = 0; d < 4 && el && el !== document.body; d++) {
        m = PRICE_RX.exec(txt(el));
        if (m) break;
        el = el.parentElement;
        if (el && qa('a[href]', el).filter(function (x) { return AVITO_LINK.test(x.getAttribute('href') || '') && abs(x.getAttribute('href')) !== key; }).length) break;
      }
      if (!m) return;
      seen[key] = 1;
      var card = el || a;
      var title = chooseTitle(titleCandidates(card, [S('h3'), S('h2'), S('[class*="title" i]'), S('p'), S('img', ['alt'])])
        .concat([a.getAttribute('title'), a.getAttribute('aria-label')]), '');
      if (!title) title = clean(txt(a).replace(m[0], '')).slice(0, 120);
      if (!title) return;
      out.push(item({ title: title, url: href, priceText: m[0], image: cardPhoto(card) }));
    });
    return out;
  }

  // ------------------------------------------------------------------ "no results" and lost searches
  // The store itself says it found nothing: stop at once (waiting 8 + 6 s for cards that never come made the phone hit
  // its job timeout) and say so, instead of sending the page to the server as "unreadable".
  var NO_RESULT_RX = /aucun (?:r[e\u00e9]sultat|produit)|pas de r[e\u00e9]sultats?|no (?:search )?(?:results|products|items|matches)(?: were)?(?: found)?\b|(?:did not|didn['\u2019]t) match any|0 (?:r[e\u00e9]sultats?|results?)\b|keine (?:ergebnisse|treffer|produkte)|sin resultados|no se (?:han )?encontr|nessun risultato|geen resultaten|nenhum resultado|\u0644\u0627 \u062a\u0648\u062c\u062f \u0646\u062a\u0627\u0626\u062c/i;
  var NOT_SEARCH_RX = /panier|cart|basket|wish|favori|compar|warenkorb|carrito|avis|review/i;
  function visible(el) {  // a hidden template with the same words does not count (fake DOMs have no layout)
    return typeof el.offsetParent === 'undefined' || el.offsetParent !== null;
  }
  function saysNoResults() {
    var t = clean(document.title);
    if (NO_RESULT_RX.test(t) && !NOT_SEARCH_RX.test(t)) return true;
    return qa('h1, h2, h3, .message, [class*="no-result" i], [class*="noresult" i], [class*="empty-result" i], [class*="empty-search" i]')
      .slice(0, 120).some(function (el) {
        var x = txt(el).slice(0, 200);  // the message comes first (Bricoma has a whole script in the same box)
        var m = NO_RESULT_RX.exec(x);  // "aucun produit dans le panier" is about the cart: look right around the words
        return !!m && !NOT_SEARCH_RX.test(x.slice(0, m.index + m[0].length + 18)) && visible(el);
      });
  }
  // true once the text stayed for a moment (some shops render it for a blink before the products arrive)
  function noResultsWatcher() {
    var since = 0;
    return function (cards) {
      if (cards || !saysNoResults()) { since = 0; return false; }
      if (!since) since = Date.now();
      return Date.now() - since >= 1200;
    };
  }
  // the search URL ended on the home page (wrong URL / store moved): its cards have nothing to do with the query
  function wentHome(job) {
    try {
      var from = job && job.url ? parseUrl(job.url) : null;
      if (!from || !(isSearchUrl(job.url) || SEARCH_QUERY_RX.test(from.search))) return false;
      return /^\/(?:[a-z]{2}(?:[-_][a-z]{2})?\/?)?$/i.test(location.pathname) && !location.search && !location.hash &&
        !samePage(job.url, location.href);
    } catch (e) { return false; }
  }
  function timeLeft(max) {  // all the waits of one page share SEARCH_BUDGET_MS
    var used = Date.now() - (root.__SA_T0 || Date.now());
    return Math.max(300, Math.min(max, SEARCH_BUDGET_MS - used));
  }
  // cards of a layout we do not know: looked at every ~1.5 s only (it reads the whole page)
  function unknownCardsWatcher() {
    var start = Date.now(), last = 0;
    return function () {
      if (Date.now() - start < 2500 || Date.now() - last < 1500) return false;
      last = Date.now();
      return heuristicCards(null).length >= 4;
    };
  }

  function familySearch(key) {
    return async function (job) {
      job = job || root.__SA_JOB || {};
      var spec = FAMILY_SPECS[key];
      if (wentHome(job)) return { error: 'search_redirected_home' };
      var none = noResultsWatcher(), unknown = unknownCardsWatcher(), empty = false;
      await waitFor(function () {
        var cards = qa(spec.card).length > 0 || stateItems().length > 1;
        empty = none(cards);
        return cards || empty || unknown();
      }, timeLeft(8000));
      if (empty) return { error: 'no_results' };
      await nudgeLazy();
      var searchLike = isSearchPage(job);
      var items = listing(finalize(familyCards(spec)), searchLike);
      if (items.length < 2) items = listing(finalize(items.concat(platformItems())), searchLike);
      if (items.length < 2) items = listing(finalize(items.concat(stateItems())), searchLike);
      if (items.length < 2) items = listing(finalize(items.concat(fromLD())), searchLike);
      return items;
    };
  }
  async function avitoSearch(job) {
    job = job || root.__SA_JOB || {};
    var none = noResultsWatcher(), empty = false;
    await waitFor(function () {
      var cards = avitoItems().length > 0 || stateItems().length > 1;
      empty = none(cards);
      return cards || empty;
    }, timeLeft(8000));
    if (empty) return { error: 'no_results' };
    await nudgeLazy();
    var searchLike = isSearchPage(job);
    var items = listing(finalize(avitoItems()), searchLike);
    if (items.length < 2) items = listing(finalize(items.concat(stateItems())), searchLike);
    if (items.length < 2) items = listing(finalize(items.concat(fromLD())), searchLike);
    return items;
  }


  async function generic(job) {
    job = job || root.__SA_JOB || {};
    // wait for the product cards themselves: a page with JSON-LD / images but no cards yet is still rendering (the old
    // wait returned on the first JSON-LD block and read an empty skeleton: item_count 1 on Magento stores)
    if (wentHome(job)) return { error: 'search_redirected_home' };
    var none = noResultsWatcher(), empty = false;
    await waitFor(function () {
      var cards = platformCardCount() >= 2;
      empty = none(cards);
      return cards || empty || finalize(fromLD()).filter(function (it) { return it.price != null; }).length >= 2 ||
        stateItems().length >= 2 || qa('img').length > 12;
    }, timeLeft(6000));
    if (empty) return { error: 'no_results' };
    await nudgeLazy();
    var searchLike = isSearchPage(job), items = genericRead(searchLike);
    // Big shops (Temu) show many pictures long before the first product, so the wait above ends too early: scroll and
    // read again until products come, the page stops changing, or the time is over
    var until = (root.__SA_T0 || Date.now()) + PATIENT_MS, last = '', same = 0;
    while (items.length < 2 && (searchLike || !items.length) && Date.now() < until && !isBlocked() && !loginWall() && !loginForm()) {
      var key = qa('a[href]').length + ':' + qa('img').length;
      same = key === last && pageLoaded() ? same + 1 : 0;
      if (same >= STILL_ROUNDS) break;
      last = key;
      try { window.scrollBy(0, Math.max(600, window.innerHeight || 800)); } catch (e) { /* ignore */ }
      await sleep(600);
      if (none(items.length > 0)) return { error: 'no_results' };
      var next = genericRead(searchLike);
      if (next.length > items.length) items = next;
    }
    return items;
  }
  function genericRead(searchLike) {
    var items = listing(finalize(platformItems()), searchLike);
    if (items.length < 2) items = listing(finalize(items.concat(fromLD())), searchLike);
    if (items.length < 2) items = listing(finalize(items.concat(stateItems())), searchLike);
    if (items.length < 2) items = listing(finalize(items.concat(selectorCards())), searchLike);
    if (items.length < 2) items = listing(finalize(items.concat(heuristicCards(null))), searchLike);
    // JSON-LD lists often hold only names and links (Noon, Temu-like stores): the photo and the price are on the cards
    var good = function (it) { return it.image && it.price != null; };
    if (items.filter(good).length < Math.max(2, items.length / 2)) {
      var cards = listing(finalize(linkCards(PRODUCT_LINK).concat(selectorCards(), heuristicCards(null))), searchLike), byKey = {};
      cards.forEach(function (it) { byKey[linkKey(it.url)] = fillItem(byKey[linkKey(it.url)], it); });
      items.forEach(function (it) { var c = byKey[linkKey(it.url)]; if (c && c !== it) fillItem(it, c); });
      if (items.filter(good).length < 2) items = finalize(cards.filter(good).concat(items));
    }
    // a single product is only read from the page's own og / JSON-LD when this is NOT a search page (a store that
    // redirected the search straight to the one matching product)
    if (!items.length && !searchLike) items = listing(finalize(fromOG()), false);
    return items;
  }
  async function genericProduct() {
    await waitFor(function () { return ldNodes().length || meta(['og:title']); }, 5000);
    var lds = finalize(fromLD());
    var it = lds[0] || finalize(fromOG())[0];
    if (!it) return [];
    if ((it.images || []).length < 3) {
      var more = qa('img').filter(function (img) { return (img.naturalWidth || img.width || 0) >= 300 && !junkNode(img); }).map(imgSrc).filter(Boolean);
      it.images = uniq((it.images || []).concat(more)).slice(0, 12);
      it.image = it.images[0] || null;
    }
    if (!it.url) it.url = location.href;
    if (isSearchUrl(it.url) || isSearchUrl(location.href)) return [];  // the shop's search page is not a product
    return [it];
  }

  var EXTRACTORS = {
    amazon_search: amazonSearch, amazon_product: amazonProduct,
    aliexpress_search: aliexpressSearch, aliexpress_product: aliexpressProduct,
    ebay_search: ebaySearch, ebay_product: ebayProduct, google_shopping: googleShopping, walmart_search: walmartSearch,
    bestbuy_search: bestbuySearch, noon_search: noonSearch, mediamarkt_search: mediamarktSearch, otto_search: ottoSearch,
    steam_search: steamSearch, generic: generic, generic_product: genericProduct,
    jumia_search: familySearch('jumia'), magento_search: familySearch('magento'), prestashop_search: familySearch('prestashop'),
    shopify_search: familySearch('shopify'), woocommerce_search: familySearch('woocommerce'),
    decathlon_search: familySearch('decathlon'), sephora_search: familySearch('sephora'), zara_search: familySearch('zara'),
    avito_search: avitoSearch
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

  var FAMILY_IDS = { jumia_search: 1, magento_search: 1, prestashop_search: 1, shopify_search: 1, woocommerce_search: 1,
    decathlon_search: 1, sephora_search: 1, zara_search: 1, avito_search: 1, noon_search: 1, generic: 1 };

  // nothing readable: the app sends the page's HTML to the API (page_cards.py looks for products in it). Scripts,
  // styles and drawings are 80 % of the bytes and hold no product cards: dropped first (the page is thrown away after)
  function prune() {
    qa('style, noscript, iframe, svg, link, script').forEach(function (n) {
      try {
        if (/json/i.test(attr(n, ['type']) || '') || !n.parentNode || !n.parentNode.removeChild) return;
        n.parentNode.removeChild(n);
      } catch (e) { /* ignore */ }
    });
  }

  async function extract(extractorId, job) {
    var t0 = Date.now();
    root.__SA_T0 = t0;
    var res = { ok: false, final_url: location.href, blocked: false, items: [], page_language: null, page_currency: null,
      page_currency_source: null, requested_currency: (job && job.currency) || null,
      duration_ms: 0, bytes: 0, error: null, html: null };
    try {
      root.__SA_JOB = job || {};
      var fn = EXTRACTORS[extractorId] || (/_product$/.test(extractorId || '') ? genericProduct : generic);
      if (isBlocked()) {
        res.blocked = true;
      } else if (loginWall()) {
        res.error = 'login_required';
      } else {
        var out = await fn(job || {});
        if (out && !Array.isArray(out) && out.error) {
          res.error = out.error;
        } else {
          var items = finalize(out || []);
          if (!items.length && fn !== generic && fn !== genericProduct) {  // layout changed: the generic sources
            var more = await (/_product$/.test(extractorId || '') ? genericProduct() : generic());
            if (more && !Array.isArray(more)) {
              // only the store families say "no results": eBay / Amazon / Google pages have their own wording
              if (FAMILY_IDS[extractorId]) res.error = more.error;
              more = [];
            }
            items = finalize(more);
          }
          res.blocked = !items.length && isBlocked();
          if (!items.length && !res.blocked && (loginWall() || (res.error !== 'no_results' && loginForm()))) res.error = 'login_required';
          if (!items.length && !res.blocked && !res.error && FAMILY_IDS[extractorId] && saysNoResults()) res.error = 'no_results';
          // the page's own currency first; only then the currency the items agree on
          var sig = pageCurrency();
          var pc = sig ? sig.currency : null;
          var pcSrc = sig ? sig.source : null;
          if (!pc) {
            pc = majority(items);
            pcSrc = pc ? majoritySource(items, pc) : null;
          }
          // AliExpress prices without a currency of their own stay UNPRICED (never the page-level / requested one)
          var noFill = /^aliexpress/.test(extractorId || '');
          items.forEach(function (it) {
            if (!it.currency && pc && !noFill) { it.currency = pc; it.currency_source = pcSrc; }
            if (!it.currency && noFill && it.price != null) { it.price = null; it.original_price = null; }
          });
          res.items = items;
          res.page_currency = pc;
          res.page_currency_source = pc ? (pcSrc || 'unknown') : null;
          res.ok = !res.blocked && !res.error;
          if (res.ok && !items.length) {
            prune();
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
    module.exports = { chooseTitle: chooseTitle, cleanTitleCandidate: cleanTitleCandidate, junkImage: junkImage, amazonCardTitle: amazonCardTitle, parseNumber: parseNumber, parsePrice: parsePrice, detectCurrency: detectCurrency, parseCount: parseCount,
      shippingSignal: shippingSignal, looksLikeSearchTitle: looksLikeSearchTitle, isSearchUrl: isSearchUrl,
      samePage: samePage, keepListingItem: keepListingItem, aliPriceCurrency: aliPriceCurrency, googleMerchantUrl: googleMerchant, googlePriceToken: function (t) { var m = PRICE_TOKEN.exec(t || ''); return m ? m[0] : null; },
      extractors: EXTRACTORS, familySpecs: FAMILY_SPECS, extract: extract };
  }
})(typeof window !== 'undefined' ? window : this);
