/*!
MIT License

Copyright (c) 2026 Shopping Tools contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
*/

/* DoorDash store page JSONL extractor.
 * Use only on a public storefront in a fresh signed-out browser context.
 * Reads page state and rendered products. Review the local file before use.
 * No accounts, cookies or browser storage are required.
 */

(function () {
  'use strict';

  var SCRIPT_VERSION = '1.0';
  var SCHEMA_VERSION = 1;
  var fetchedAt = new Date().toISOString();
  var startedAt = Date.now();
  var centsAppliedCount = 0;


  function pad2(n) {
    return (n < 10 ? '0' : '') + n;
  }

  function todayStr() {
    var d = new Date();
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
  }

  function clip(s, n) {
    s = String(s);
    return s.length <= n ? s : s.slice(0, n) + '...';
  }

  function isPlainObj(v) {
    return !!v && typeof v === 'object' && !Array.isArray(v) && !(v instanceof Date) && !(v instanceof RegExp);
  }

  function isDomNode(v) {
    return !!v && typeof v === 'object' && (typeof v.nodeType === 'number' || typeof v.nodeName === 'string');
  }

  function slugify(s) {
    var t = String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
    return t || 'store';
  }

  function fmtMoney(n) {
    if (n == null || !isFinite(n)) { return null; }
    return '$' + (Math.round(n * 100) / 100).toFixed(2);
  }

  // Integer prices of at least three digits are interpreted as cents.
  // Review prices when working with an unfamiliar page schema.

  function numFromDigits(s) {
    var t = String(s).replace(/[^0-9.\-]/g, '');
    if (!t || t === '-' || t === '.') { return null; }
    if (t.indexOf('.') >= 0) {
      var f = parseFloat(t);
      if (!isFinite(f) || f <= 0) { return null; }
      return { value: f, cents: false };
    }
    var n = parseInt(t, 10);
    if (!isFinite(n) || n <= 0) { return null; }
    if (t.replace('-', '').length >= 3) {
      centsAppliedCount += 1;
      return { value: n / 100, cents: true };
    }
    return { value: n, cents: false };
  }

  function priceFromScalar(v) {
    if (typeof v === 'number' && isFinite(v)) {
      if (v <= 0) { return null; }
      if (Number.isInteger(v) && Math.abs(v) >= 100) {
        centsAppliedCount += 1;
        return { price: v / 100, unit: null };
      }
      return { price: v, unit: null };
    }
    if (typeof v === 'string') {
      var s = v.replace(/\s+/g, ' ').trim();
      if (!s || !/\d/.test(s)) { return null; }
      var um = s.match(/(?:\/|per\s+)\s*(lb|lbs|oz|fl ?oz|each|ct|qt|pt|gal|kg|g|ml|l|count)\b/i);
      var unit = um ? um[1].toLowerCase().replace(/\s+/g, '') : null;
      var m = numFromDigits(s);
      if (!m || m.value <= 0) { return null; }
      return { price: m.value, unit: unit };
    }
    return null;
  }

  function findUnitLabel(obj, depth) {
    var keys = ['unit', 'unitType', 'unitName', 'denomination', 'priceUnit', 'weightUnit', 'period', 'uom'];
    for (var i = 0; i < keys.length; i++) {
      var v = obj[keys[i]];
      if (typeof v === 'string' && v.length >= 1 && v.length <= 16) { return v; }
    }
    if (depth < 1 && isPlainObj(obj.unitPrice)) { return findUnitLabel(obj.unitPrice, depth + 1); }
    return null;
  }

  function priceFromObject(obj, depth) {
    var keys = ['finalPrice', 'price', 'currentPrice', 'displayPrice', 'marketplacePrice', 'basePrice', 'unitPrice', 'unitAmount', 'amount'];
    var unitLabel = findUnitLabel(obj, depth);
    for (var i = 0; i < keys.length; i++) {
      var k = keys[i];
      if (!Object.prototype.hasOwnProperty.call(obj, k)) { continue; }
      var v = obj[k];
      var r = null;
      if (typeof v === 'number' || typeof v === 'string') {
        r = priceFromScalar(v);
      } else if (isPlainObj(v) && depth < 2) {
        r = priceFromObject(v, depth + 1);
      }
      if (r && r.price != null) {
        if (unitLabel && k === 'unitPrice') { r.unit = unitLabel; }
        return r;
      }
    }
    return null;
  }

  function parsePriceValue(v) {
    var r = priceFromScalar(v);
    if (r) { return r; }
    if (isPlainObj(v)) { return priceFromObject(v, 0); }
    return null;
  }

  /* Package and weight estimates.
   * Catch-weight cards commonly expose the package amount under ``weight``
   * or ``estimatedWeight`` while the price is under a separate ``price``
   * field. Preserve that token in JSONL so the Python planner can distinguish
   * the listed rate from the estimated package charge.
   */
  var PACKAGE_KEYS = [
    'estimatedWeight', 'estimated_weight', 'estimatedQuantity',
    'estimated_quantity', 'package', 'packageSize', 'package_size',
    'packageWeight', 'package_weight', 'weight', 'size', 'unitLabel'
  ];
  var PACKAGE_UNIT_KEYS = ['packageUnit', 'package_unit', 'weightUnit', 'weight_unit', 'uom', 'unitLabel', 'unit'];
  var ESTIMATED_TOTAL_KEYS = [
    'estimatedTotalPrice', 'estimated_total_price', 'estimatedTotal',
    'catchWeightTotal', 'catch_weight_total', 'estimatedPrice', 'estimated_price'
  ];

  function packageTokenFromValue(value, fallbackUnit) {
    if (value == null) { return null; }
    if (typeof value === 'string') {
      var text = value.replace(/\s+/g, ' ').trim();
      var match = /(?:^|[^\d])((?:\d+(?:\.\d+)?)(?:\s*[-–]\s*\d+(?:\.\d+)?)?)\s*(lb|lbs|oz|ounces?|g|kg|ml|l|fl ?oz|ct|count|each|pack)\b/i.exec(text);
      if (match) { return match[1] + ' ' + match[2]; }
      if (fallbackUnit && /^\d+(?:\.\d+)?$/.test(text)) { return text + ' ' + fallbackUnit; }
      return null;
    }
    if (typeof value === 'number' && isFinite(value) && value > 0 && fallbackUnit) {
      return String(value) + ' ' + String(fallbackUnit);
    }
    if (isPlainObj(value)) {
      var unit = null;
      for (var ui = 0; ui < PACKAGE_UNIT_KEYS.length; ui++) {
        if (typeof value[PACKAGE_UNIT_KEYS[ui]] === 'string' && value[PACKAGE_UNIT_KEYS[ui]].trim()) {
          unit = value[PACKAGE_UNIT_KEYS[ui]].trim();
          break;
        }
      }
      var amountKeys = ['value', 'amount', 'quantity', 'weight', 'size', 'min', 'low'];
      for (var ai = 0; ai < amountKeys.length; ai++) {
        var amount = value[amountKeys[ai]];
        var nested = packageTokenFromValue(amount, unit || fallbackUnit);
        if (nested) { return nested; }
      }
    }
    return null;
  }

  function packageUnitForKey(obj, key) {
    var keys = /^estimatedWeight$|^estimated_weight$|^weight$/i.test(key)
      ? ['weightUnit', 'weight_unit', 'packageUnit', 'package_unit', 'uom', 'unitLabel', 'unit']
      : PACKAGE_UNIT_KEYS;
    for (var i = 0; i < keys.length; i++) {
      if (typeof obj[keys[i]] === 'string' && obj[keys[i]].trim()) {
        return obj[keys[i]].trim();
      }
    }
    return null;
  }

  function markerIsTrue(value) {
    if (value === true || value === 1) { return true; }
    if (value == null || value === false || value === 0) { return false; }
    return ['true', 'yes', '1', 'estimated'].indexOf(String(value).trim().toLowerCase()) >= 0;
  }

  function findPackageEvidence(obj, name) {
    if (!isPlainObj(obj)) { return { token: null, estimated: false }; }
    var explicitlyEstimated = markerIsTrue(
      obj.package_value_estimated != null ? obj.package_value_estimated : obj.packageValueEstimated
    );
    for (var i = 0; i < PACKAGE_KEYS.length; i++) {
      var key = PACKAGE_KEYS[i];
      if (!Object.prototype.hasOwnProperty.call(obj, key)) { continue; }
      var token = packageTokenFromValue(obj[key], packageUnitForKey(obj, key));
      if (token) {
        return {
          token: token,
          estimated: explicitlyEstimated || /^(?:estimatedWeight|estimated_weight|estimatedQuantity|estimated_quantity)$/i.test(key) ||
            (typeof obj[key] === 'string' && /^(?:est(?:imated)?\.?\s+)/i.test(obj[key].trim()))
        };
      }
    }
    /* Fall back to package details in the title. */
    return { token: packageTokenFromValue(name, null), estimated: explicitlyEstimated };
  }

  function canonicalCheckoutUnit(value) {
    if (value == null || typeof value === 'object') { return null; }
    var unit = String(value).trim().toLowerCase().replace(/^\s*(?:\/|per\s+)/, '').replace(/\s+/g, ' ');
    var aliases = {
      lbs: 'lb', pound: 'lb', pounds: 'lb', ounces: 'oz', ounce: 'oz',
      ea: 'each', count: 'ct', bch: 'bunch', pint: 'pt', pints: 'pt',
      floz: 'fl oz', 'fluid ounce': 'fl oz', 'fluid ounces': 'fl oz'
    };
    unit = aliases[unit] || unit;
    return /^(?:lb|oz|g|kg|ml|l|fl oz|pt|qt|gal|ct|each|bunch|pack)$/.test(unit) ? unit : null;
  }

  function unitFromPriceDisplay(value) {
    if (typeof value !== 'string') { return null; }
    var match = /(?:\/|per\s+)(lb|lbs|oz|fl ?oz|each|ea|ct|count|qt|pt|gal|kg|g|ml|l|bunch|bch|pack)\b/i.exec(value);
    return match ? canonicalCheckoutUnit(match[1]) : null;
  }

  function findCheckoutUnit(obj, main, unitPriceStr, packageToken) {
    var explicitKeys = [
      'current_unit', 'currentUnit', 'checkout_unit', 'checkoutUnit',
      'purchaseUnit', 'purchase_unit', 'soldByUnit', 'sold_by_unit',
      'pricingUnit', 'pricing_unit', 'priceUnit', 'price_unit', 'unit'
    ];
    for (var i = 0; i < explicitKeys.length; i++) {
      var explicit = canonicalCheckoutUnit(obj[explicitKeys[i]]);
      if (explicit) { return explicit; }
    }
    var mainUnit = canonicalCheckoutUnit(main && main.unit);
    if (mainUnit) { return mainUnit; }
    var basisUnit = unitFromPriceDisplay(unitPriceStr);
    var unitPrice = parsePriceValue(unitPriceStr);
    if (
      !packageToken && basisUnit && /^(?:lb|oz|g|kg|ml|l|fl oz)$/.test(basisUnit) &&
      unitPrice && unitPrice.price != null && main && main.price != null &&
      Math.abs(unitPrice.price - main.price) < 0.005
    ) {
      return basisUnit;
    }
    return null;
  }

  function findEstimatedTotal(obj) {
    if (!isPlainObj(obj)) { return null; }
    for (var i = 0; i < ESTIMATED_TOTAL_KEYS.length; i++) {
      var key = ESTIMATED_TOTAL_KEYS[i];
      if (!Object.prototype.hasOwnProperty.call(obj, key)) { continue; }
      var parsed = parsePriceValue(obj[key]);
      if (parsed && parsed.price != null) { return parsed.price; }
    }
    return null;
  }


  var NAME_KEYS = ['displayName', 'name', 'title', 'productName', 'itemDisplayName', 'displayLabel', 'header'];
  var PRICE_KEYS_DIRECT = ['finalPrice', 'price', 'currentPrice', 'displayPrice', 'marketplacePrice', 'basePrice', 'unitPrice', 'unitAmount', 'amount'];
  var ORIG_KEYS = ['originalPrice', 'beforePrice', 'listPrice', 'regularPrice', 'markup'];
  var SOLDOUT_KEYS = ['soldOut', 'outOfStock', 'isSoldOut', 'isOutOfStock', 'unavailable', 'isUnavailable'];
  var AVAILABLE_KEYS = ['inStock', 'available', 'isAvailable', 'orderable'];
  var PROMO_KEYS = ['promoText', 'promotionText', 'promo', 'dealText', 'badgeText', 'badge', 'specialText', 'subtitle'];
  var EXTERNAL_ID_KEYS = [
    'externalId', 'external_id', 'productId', 'product_id', 'itemId', 'item_id',
    'storeItemId', 'store_item_id', 'merchantProductId', 'merchant_product_id',
    'catalogItemId', 'catalog_item_id', 'upc', 'gtin'
  ];
  var SKU_KEYS = ['sku', 'SKU', 'merchantSku', 'merchant_sku', 'productSku', 'product_sku'];
  var NOISE_RE = /recently sold|ordered in|ordered on/i;

  function firstStringByKeys(obj, keys, minLen, maxLen) {
    for (var i = 0; i < keys.length; i++) {
      var v = obj[keys[i]];
      if (typeof v === 'string') {
        var t = v.replace(/\s+/g, ' ').trim();
        if (t.length >= minLen && t.length <= maxLen && /\p{L}/u.test(t) && !/^https?:/i.test(t)) {
          return t;
        }
      }
    }
    return null;
  }

  function normalizeIdentifier(value) {
    if (value == null || typeof value === 'object' || typeof value === 'function') { return null; }
    var text = String(value).replace(/\s+/g, ' ').trim();
    if (!text || text.length > 160 || /^(?:null|undefined|true|false)$/i.test(text)) { return null; }
    return text;
  }

  function findScalarByKeys(root, keys, maxDepth) {
    var wanted = {};
    for (var i = 0; i < keys.length; i++) { wanted[keys[i].toLowerCase()] = true; }
    var seen = new Set();
    var visited = 0;
    var found = null;
    function visit(node, depth) {
      if (found != null || !node || typeof node !== 'object' || seen.has(node) || depth > maxDepth || visited >= 8000 || isDomNode(node)) { return; }
      seen.add(node);
      visited += 1;
      var entries = Array.isArray(node) ? node.map(function (v, idx) { return [String(idx), v]; }) : Object.keys(node).map(function (k) { return [k, node[k]]; });
      for (var e = 0; e < entries.length; e++) {
        var key = entries[e][0];
        var value = entries[e][1];
        if (wanted[key.toLowerCase()]) {
          var normalized = normalizeIdentifier(value);
          if (normalized != null) { found = normalized; return; }
        }
        if (value && typeof value === 'object') { visit(value, depth + 1); }
        if (found != null) { return; }
      }
    }
    try { visit(root, 0); } catch (e) { /* inaccessible page state is optional metadata */ }
    return found;
  }

  function stableHash(text) {
    /* FNV-1a is small, deterministic, and available in every console runtime. */
    var hash = 2166136261;
    var value = String(text || '');
    for (var i = 0; i < value.length; i++) {
      hash ^= value.charCodeAt(i);
      hash = Math.imul(hash, 16777619);
    }
    return ('00000000' + (hash >>> 0).toString(16)).slice(-8);
  }

  function firstIdentifier(raw, keys, maxDepth) {
    return findScalarByKeys(raw, keys, maxDepth == null ? 2 : maxDepth);
  }

  function hasPriceEvidence(obj, depth) {
    var i, v;
    for (i = 0; i < PRICE_KEYS_DIRECT.length; i++) {
      v = obj[PRICE_KEYS_DIRECT[i]];
      if (typeof v === 'number' && isFinite(v) && v !== 0) { return true; }
      if (typeof v === 'string' && /\d/.test(v)) { return true; }
      if (isPlainObj(v) && depth < 2 && hasPriceEvidence(v, depth + 1)) { return true; }
    }
    if (depth === 0) {
      for (var k in obj) {
        if (!Object.prototype.hasOwnProperty.call(obj, k)) { continue; }
        if (isPlainObj(obj[k]) && hasPriceEvidence(obj[k], 1)) { return true; }
      }
    }
    return false;
  }

  function looksLikeItem(obj) {
    if (!isPlainObj(obj)) { return false; }
    if (!firstStringByKeys(obj, NAME_KEYS, 2, 200)) { return false; }
    return hasPriceEvidence(obj, 0);
  }

  function extractItem(obj) {
    var name = firstStringByKeys(obj, NAME_KEYS, 2, 200);
    if (!name) { return null; }

    var main = null;
    var mainKeys = ['finalPrice', 'price', 'currentPrice', 'displayPrice', 'marketplacePrice', 'basePrice', 'unitPrice', 'unitAmount', 'amount'];
    for (var i = 0; i < mainKeys.length; i++) {
      var key = mainKeys[i];
      if (!Object.prototype.hasOwnProperty.call(obj, key)) { continue; }
      var r = parsePriceValue(obj[key]);
      if (r && r.price != null) {
        main = { price: r.price, unit: r.unit || null, sourceKey: key };
        break;
      }
    }
    if (!main) {
      for (var pk in obj) {
        if (!Object.prototype.hasOwnProperty.call(obj, pk)) { continue; }
        if (isPlainObj(obj[pk])) {
          var r2 = priceFromObject(obj[pk], 0);
          if (r2 && r2.price != null) {
            main = { price: r2.price, unit: r2.unit || null, sourceKey: pk };
            break;
          }
        }
      }
    }
    if (!main) { return null; }

    var unitPriceStr = null;
    if (main.sourceKey === 'unitPrice') {
      var ul = isPlainObj(obj.unitPrice) ? findUnitLabel(obj, 0) : null;
      unitPriceStr = fmtMoney(main.price) + (ul ? '/' + String(ul).toLowerCase() : (main.unit ? '/' + main.unit : ''));
    } else if (Object.prototype.hasOwnProperty.call(obj, 'unitPrice')) {
      var ur = parsePriceValue(obj.unitPrice);
      if (ur && ur.price != null) {
        unitPriceStr = fmtMoney(ur.price) + (ur.unit ? '/' + ur.unit : '');
      }
    }
    if (unitPriceStr == null && main.unit) {
      unitPriceStr = fmtMoney(main.price) + '/' + main.unit;
    }

    var originalPrice = null;
    for (var j = 0; j < ORIG_KEYS.length; j++) {
      if (Object.prototype.hasOwnProperty.call(obj, ORIG_KEYS[j])) {
        var orp = parsePriceValue(obj[ORIG_KEYS[j]]);
        if (orp && orp.price != null) {
          originalPrice = orp.price;
          break;
        }
      }
    }
    var fp = obj.finalPrice;
    var bp = obj.basePrice;
    if (originalPrice == null && typeof fp === 'number' && typeof bp === 'number' && Number.isInteger(fp) && Number.isInteger(bp) && bp > fp && fp >= 100) {
      originalPrice = bp / 100;
      centsAppliedCount += 1;
    }

    var soldOut = false;
    for (var si = 0; si < SOLDOUT_KEYS.length; si++) {
      var sv = obj[SOLDOUT_KEYS[si]];
      if (sv === true || sv === 'true' || sv === 1 || (typeof sv === 'string' && /out_of_stock|sold_out|OUT_OF_STOCK/i.test(sv))) {
        soldOut = true;
        break;
      }
    }
    if (!soldOut) {
      for (var ai = 0; ai < AVAILABLE_KEYS.length; ai++) {
        var av = obj[AVAILABLE_KEYS[ai]];
        if (av === false || av === 'false') {
          soldOut = true;
          break;
        }
      }
    }

    var promoText = null;
    for (var pi = 0; pi < PROMO_KEYS.length; pi++) {
      var pvv = obj[PROMO_KEYS[pi]];
      if (typeof pvv === 'string') {
        var pt = pvv.replace(/\s+/g, ' ').trim();
        if (pt && pt !== name && pt.length <= 200 && !NOISE_RE.test(pt)) {
          promoText = pt.slice(0, 200);
          break;
        }
      }
    }

    var packageEvidence = findPackageEvidence(obj, name);
    return {
      name: name,
      price: main.price,
      unitPrice: unitPriceStr,
      unit: packageEvidence.token,
      current_unit: findCheckoutUnit(obj, main, unitPriceStr, packageEvidence.token),
      package_value_estimated: packageEvidence.estimated,
      estimated_total_price: findEstimatedTotal(obj),
      originalPrice: originalPrice,
      soldOut: soldOut,
      promoText: promoText,
      external_id: firstIdentifier(obj, EXTERNAL_ID_KEYS),
      sku: firstIdentifier(obj, SKU_KEYS)
    };
  }


  var MAX_NODES = 200000;

  function deepWalk(root, onItem) {
    var seen = new Set();
    var visited = 0;
    var truncated = false;
    var firstPaths = [];

    function visit(node, path, depth) {
      if (visited >= MAX_NODES) { truncated = true; return; }
      if (depth > 40) { return; }
      if (!node || typeof node !== 'object' || seen.has(node) || isDomNode(node)) { return; }
      seen.add(node);
      visited += 1;
      if (Array.isArray(node)) {
        for (var i = 0; i < node.length && i < 10000; i++) {
          visit(node[i], path + '[' + i + ']', depth + 1);
        }
        return;
      }
      if (isPlainObj(node) && looksLikeItem(node)) {
        if (firstPaths.length < 3) { firstPaths.push(path); }
        onItem(node, path);
      }
      for (var key in node) {
        if (!Object.prototype.hasOwnProperty.call(node, key)) { continue; }
        var v = null;
        try { v = node[key]; } catch (err) { continue; }
        if (v && typeof v === 'object' && !isDomNode(v)) {
          visit(v, path + '.' + key, depth + 1);
        }
      }
    }

    visit(root, 'root', 0);
    return { visited: visited, firstPaths: firstPaths, truncated: truncated };
  }

  function makeCollector(cap) {
    var items = [];
    return {
      items: items,
      onItem: function (raw, path) {
        if (items.length >= cap) { return; }
        var rec = extractItem(raw);
        if (rec) {
          rec.__path = path;
          rec.__raw = raw;
          items.push(rec);
        }
      }
    };
  }


  function strategyNextData() {
    var root = null;
    try { root = window.__NEXT_DATA__; } catch (e) { root = null; }
    if (!root) {
      return { items: [] };
    }
    var col = makeCollector(5000);
    var stats = deepWalk(root, col.onItem);
    var note = stats.truncated ? 'limit reached' : '';
    return { items: col.items, note: note };
  }


  function strategyApollo() {
    var re = /apollo|relay|__INITIAL|__DATA/i;
    var names = [];
    try {
      names = Object.getOwnPropertyNames(window).filter(function (k) { return re.test(k); });
    } catch (e) { names = []; }
    var roots = [];
    for (var i = 0; i < names.length; i++) {
      var v = null;
      try { v = window[names[i]]; } catch (err) { continue; }
      if (v && typeof v === 'object' && !isDomNode(v)) { roots.push({ key: names[i], value: v, visited: 0 }); }
    }
    if (!roots.length) {
      return { items: [] };
    }
    var col = makeCollector(8000);
    var keysHit = [];
    for (var r = 0; r < roots.length; r++) {
      var before = col.items.length;
      var stats = deepWalk(roots[r].value, col.onItem);
      roots[r].visited = stats.visited;
      if (col.items.length > before) { keysHit.push(roots[r].key); }
    }
    var note = '';
    return { items: col.items, note: note };
  }

  function findPackageTokenFromText(text, name) {
    var token = packageTokenFromValue(text, null);
    if (token) { return token; }
    return packageTokenFromValue(name, null);
  }

  function findEstimatedTotalFromText(text) {
    var match = /(?:estimated|est\.?|catch[-_ ]?weight)[^$0-9]{0,30}\$?\s*([0-9]+(?:\.[0-9]+)?)/i.exec(String(text || ''));
    if (!match) { return null; }
    var parsed = numFromDigits(match[1]);
    return parsed ? parsed.value : null;
  }


  function strategyScriptRegex() {
    var texts = [];
    var total = 0;
    var scripts = document.querySelectorAll('script');
    for (var i = 0; i < scripts.length; i++) {
      if (scripts[i].src) { continue; }
      var t = scripts[i].textContent || '';
      if (t) {
        texts.push(t);
        total += t.length;
      }
      if (total > 30 * 1000 * 1000) { break; }
    }
    var blob = texts.join('\n');
    if (!blob) {
      return { items: [] };
    }

    var nameRe = /"(displayName|name|title|productName)"\s*:\s*"((?:[^"\\]|\\.){2,200})"/g;
    var priceRe = /"(unitPrice|finalPrice|basePrice|price|marketplacePrice|currentPrice|displayPrice)"\s*:\s*(\{[^{}]{0,300}\}|"\$?[\d.,][^"]{0,24}"|\d+(?:\.\d+)?)/g;
    var origRe = /"(originalPrice|beforePrice|listPrice|regularPrice|markup)"\s*:\s*(\d+(?:\.\d+)?)/;
    var soldRe = /"(soldOut|outOfStock|isSoldOut|isOutOfStock|unavailable)"\s*:\s*(true|false)/;
    var promoRe = /"(promoText|promotionText|dealText|badgeText|subtitle)"\s*:\s*"((?:[^"\\]|\\.){1,200})"/;
    var externalIdRe = /"(externalId|external_id|productId|product_id|itemId|item_id|storeItemId|store_item_id|upc|gtin)"\s*:\s*("(?:[^"\\]|\\.)*"|\d+)/;
    var skuRe = /"(sku|SKU|merchantSku|merchant_sku|productSku|product_sku)"\s*:\s*("(?:[^"\\]|\\.)*"|\d+)/;

    var items = [];
    var seenKey = {};
    var m;
    while ((m = nameRe.exec(blob)) !== null) {
      if (items.length >= 4000) { break; }
      var name = null;
      try { name = JSON.parse('"' + m[2] + '"'); } catch (e) { name = m[2]; }
      name = String(name).replace(/\s+/g, ' ').trim();
      if (!name || name.length < 2) { continue; }

      var from = Math.max(0, m.index - 300);
      var to = Math.min(blob.length, m.index + m[0].length + 500);
      var winText = blob.slice(from, to);

      priceRe.lastIndex = 0;
      var pm = priceRe.exec(winText);
      if (!pm) { continue; }

      var frag = pm[2];
      var parsed = null;
      if (frag.charAt(0) === '{') {
        try { parsed = parsePriceValue(JSON.parse(frag)); } catch (e2) { parsed = null; }
      } else if (frag.charAt(0) === '"') {
        parsed = numFromDigits(frag.slice(1, -1));
      } else {
        parsed = numFromDigits(frag);
      }
      var parsedValue = parsed && parsed.value != null ? parsed.value : (parsed && parsed.price != null ? parsed.price : null);
      if (parsedValue == null) { continue; }

      var rec = { name: name, price: parsedValue, unitPrice: null, unit: null, current_unit: null, package_value_estimated: null, estimated_total_price: null, originalPrice: null, soldOut: false, promoText: null, external_id: null, sku: null };

      var eidMatch = externalIdRe.exec(winText);
      if (eidMatch) {
        try { rec.external_id = normalizeIdentifier(JSON.parse(eidMatch[2])); } catch (e4) { rec.external_id = normalizeIdentifier(eidMatch[2]); }
      }
      var skuMatch = skuRe.exec(winText);
      if (skuMatch) {
        try { rec.sku = normalizeIdentifier(JSON.parse(skuMatch[2])); } catch (e5) { rec.sku = normalizeIdentifier(skuMatch[2]); }
      }

      var om = origRe.exec(winText);
      if (om) {
        var op = numFromDigits(om[2]);
        if (op) { rec.originalPrice = op.value; }
      }

      var sm = soldRe.exec(winText);
      if (sm && sm[2] === 'true') { rec.soldOut = true; }

      var prm = promoRe.exec(winText);
      if (prm) {
        var pt = null;
        try { pt = JSON.parse('"' + prm[2] + '"'); } catch (e3) { pt = prm[2]; }
        pt = String(pt).replace(/\s+/g, ' ').trim().slice(0, 200);
        if (pt && !NOISE_RE.test(pt)) { rec.promoText = pt; }
      }

      if (pm[1] === 'unitPrice') {
        var tail = winText.slice(pm.index, pm.index + 80);
        var umm = /\/\s*(lb|lbs|oz|each|ct|qt|gal|kg|g|ml|l)\b/i.exec(tail);
        rec.unitPrice = fmtMoney(rec.price) + (umm ? '/' + umm[1].toLowerCase() : '');
      }
      rec.unit = findPackageTokenFromText(winText, name);
      rec.estimated_total_price = findEstimatedTotalFromText(winText);

    var key = rec.name.toLowerCase() + '|' + rec.price + '|' + (rec.unit || '');
      if (seenKey[key]) { continue; }
      seenKey[key] = true;
      rec.__path = 'script#' + m.index;
      rec.__raw = { name: name, priceKey: pm[1], priceFragment: frag, windowExcerpt: winText.slice(0, 200) };
      items.push(rec);
    }
    var note = '';
    return { items: items, note: note };
  }


  function strategyDom() {
    var all = document.querySelectorAll('body *');
    var limit = Math.min(all.length, 60000);
    var candidates = [];
    for (var i = 0; i < limit; i++) {
      var el = all[i];
      if (el.children.length !== 0) { continue; }
      var t = (el.textContent || '').trim();
      if (!/^\$\s?\d[\d,]*(?:\.\d{2})?$/.test(t)) { continue; }
      candidates.push(el);
      if (candidates.length >= 800) { break; }
    }
    if (!candidates.length) {
      return { items: [], lowConfidence: true };
    }

    var items = [];
    var seenKey = {};
    for (var c = 0; c < candidates.length; c++) {
      if (items.length >= 500) { break; }
      var card = candidates[c];
      for (var up = 0; up < 8; up++) {
        var parent = card.parentElement;
        if (!parent) { break; }
        var ptext = parent.innerText || parent.textContent || '';
        if (ptext.length > 500) { break; }
        card = parent;
      }
      var text = card.innerText || card.textContent || '';
      var lines = text.split(/\n+/).map(function (x) { return x.trim(); }).filter(function (x) { return x.length > 0; });
      var rec = parseDomCard(lines);
      if (!rec) { continue; }
      var key = rec.name.toLowerCase() + '|' + rec.price + '|' + (rec.unitPrice || '');
      if (seenKey[key]) { continue; }
      seenKey[key] = true;
      rec.__path = 'dom';
      rec.__raw = { name: rec.name, cardExcerpt: lines.join(' | ').slice(0, 200) };
      items.push(rec);
    }
    var note = '';
    return { items: items, note: note, lowConfidence: true };
  }

  function parseDomCard(lines) {
    var rec = { name: null, price: null, unitPrice: null, current_unit: null, package_value_estimated: null, originalPrice: null, soldOut: false, promoText: null, external_id: null, sku: null };
    var priceLineIdx = -1;
    for (var i = 0; i < lines.length; i++) {
      var ln = lines[i];
      var pm = /^\$\s?([\d,]+(?:\.\d{2})?|\d{3,4})$/.exec(ln);
      if (pm && priceLineIdx < 0) {
        var np = numFromDigits(pm[1]);
        if (np) {
          rec.price = np.value;
          priceLineIdx = i;
        }
        continue;
      }
      if (/out of stock|sold out/i.test(ln)) {
        rec.soldOut = true;
        continue;
      }
      if (rec.unitPrice == null) {
        var um = /\$\s?[\d.,]+\s*\/\s*(lb|lbs|oz|each|ct|qt|gal|kg|g|ml|l)\b/i.exec(ln);
        if (um) {
          var dollar = /\$\s?[\d.,]+/.exec(ln);
          rec.unitPrice = (dollar ? dollar[0] : '') + '/' + um[1].toLowerCase();
          continue;
        }
      }
      if (rec.promoText == null && ln.length <= 60 && /%|buy\s?\d|for\s?\$|free|deal|save/i.test(ln) && !NOISE_RE.test(ln)) {
        rec.promoText = ln;
      }
    }
    var bound = priceLineIdx < 0 ? lines.length : priceLineIdx;
    for (var j = 0; j < bound; j++) {
      var cand = lines[j];
      if (cand.length >= 3 && cand.length <= 120 && /\p{L}/u.test(cand) &&
        !/^(add|results|deals?|search|menu|store)/i.test(cand) && !NOISE_RE.test(cand)) {
        rec.name = cand;
        break;
      }
    }
    if (!rec.name || rec.price == null) { return null; }
    return rec;
  }

  function currentSourceUrl() {
    return 'https://www.doordash.com/store/' + storeId + '/';
  }

  function dedupe(items) {
    var seen = {};
    var out = [];
    for (var i = 0; i < items.length; i++) {
      var it = items[i];
      var identity = it.external_id || ((it.name || '').toLowerCase() + '|' + (it.unitPrice || ''));
      var key = identity + '|' + (it.price == null ? '' : it.price) + '|' + (it.unitPrice || '');
      if (seen[key]) { continue; }
      seen[key] = true;
      out.push(it);
    }
    return out;
  }

  function normalizeIdentityText(value) {
    return String(value == null ? '' : value)
      .toLowerCase()
      .replace(/[^\p{L}\p{N}]+/gu, ' ')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function itemPackageIdentity(item) {
    /* Include explicit weight/package evidence when available; unitPrice is
       retained as a fallback for older strategies. */
    return [
      normalizeIdentityText(item && item.unitPrice),
      normalizeIdentityText(item && item.unit),
      normalizeIdentityText(item && item.current_unit),
    ].filter(function (value) { return !!value; }).join('|');
  }

  function strategyIdentityKeys(item) {
    var keys = [];
    var external = normalizeIdentifier(item && item.external_id);
    var sku = normalizeIdentifier(item && item.sku);
    var authoritative = false;
    if (external && !(item && item.external_id_synthetic)) {
      keys.push('external:' + external);
      authoritative = true;
    }
    if (sku) {
      keys.push('sku:' + sku);
      authoritative = true;
    }
    var name = normalizeIdentityText(item && item.name);
    var pkg = itemPackageIdentity(item);
    /* Name/package is a fallback only. Including it alongside a real ID
       would merge two distinct SKUs that happen to share a display label. */
    if (!authoritative && name) { keys.push('namepkg:' + name + '|' + pkg); }
    return keys;
  }

  function mergeStrategyItems(rows, strategyPriority) {
    var groups = [];
    var keyOwners = {};
    var fields = ['name', 'price', 'unitPrice', 'unit', 'current_unit', 'package_value_estimated', 'estimated_total_price', 'originalPrice', 'soldOut', 'promoText', 'external_id', 'sku'];

    function mergeGroups(left, right) {
      if (left === right) { return left; }
      right.members.forEach(function (member) { left.members.push(member); });
      right.keys.forEach(function (key) {
        left.keys.push(key);
        keyOwners[key] = left;
      });
      right.strategyIds.forEach(function (id) {
        if (left.strategyIds.indexOf(id) < 0) { left.strategyIds.push(id); }
      });
      (right.namepkgKeys || []).forEach(function (key) {
        if (left.namepkgKeys.indexOf(key) < 0) { left.namepkgKeys.push(key); }
      });
      (right.strongKeys || []).forEach(function (key) {
        if (left.strongKeys.indexOf(key) < 0) { left.strongKeys.push(key); }
      });
      var idx = groups.indexOf(right);
      if (idx >= 0) { groups.splice(idx, 1); }
      return left;
    }

    rows.forEach(function (row) {
      var items = row.res.items || [];
      items.forEach(function (item) {
        var keys = strategyIdentityKeys(item);
        var owners = [];
        keys.forEach(function (key) {
          if (keyOwners[key] && owners.indexOf(keyOwners[key]) < 0) { owners.push(keyOwners[key]); }
        });
        var group = owners.length ? owners[0] : null;
        if (!group) {
          group = { members: [], keys: [], strategyIds: [], namepkgKeys: [], strongKeys: [] };
          groups.push(group);
        }
        for (var oi = 1; oi < owners.length; oi++) { group = mergeGroups(group, owners[oi]); }
        keys.forEach(function (key) {
          if (group.keys.indexOf(key) < 0) { group.keys.push(key); }
          keyOwners[key] = group;
        });
        var external = normalizeIdentifier(item && item.external_id);
        if (external && !(item && item.external_id_synthetic)) {
          var strongExternal = 'external:' + external;
          if (group.strongKeys.indexOf(strongExternal) < 0) { group.strongKeys.push(strongExternal); }
        }
        var sku = normalizeIdentifier(item && item.sku);
        if (sku) {
          var strongSku = 'sku:' + sku;
          if (group.strongKeys.indexOf(strongSku) < 0) { group.strongKeys.push(strongSku); }
        }
        var name = normalizeIdentityText(item && item.name);
        var pkg = itemPackageIdentity(item);
        if (name) {
          var fallbackKey = 'namepkg:' + name + '|' + pkg;
          if (group.namepkgKeys.indexOf(fallbackKey) < 0) { group.namepkgKeys.push(fallbackKey); }
        }
        if (group.strategyIds.indexOf(row.def.id) < 0) { group.strategyIds.push(row.def.id); }
        item.__strategy = row.def.id;
        item.__strategy_low_confidence = !!row.res.lowConfidence;
        group.members.push(item);
      });
    });

    /* Attach a no-ID/synthetic fallback group to a real-ID group only when the
       name/package maps to exactly one authoritative group. If two real SKUs
       share that label, keep all groups separate so neither package is lost. */
    var strongByNamepkg = {};
    groups.forEach(function (group) {
      if (!group.strongKeys || !group.strongKeys.length) { return; }
      (group.namepkgKeys || []).forEach(function (namepkg) {
        if (!strongByNamepkg[namepkg]) { strongByNamepkg[namepkg] = []; }
        if (strongByNamepkg[namepkg].indexOf(group) < 0) { strongByNamepkg[namepkg].push(group); }
      });
    });
    groups.slice().forEach(function (group) {
      if (group.strongKeys && group.strongKeys.length) { return; }
      var owners = [];
      (group.namepkgKeys || []).forEach(function (namepkg) {
        (strongByNamepkg[namepkg] || []).forEach(function (match) {
          if (owners.indexOf(match) < 0) { owners.push(match); }
        });
      });
      if (owners.length === 1) { mergeGroups(owners[0], group); }
    });

    var conflictCount = 0;
    var conflictFields = {};
    var uncorroboratedRegexCount = 0;
    var merged = groups.map(function (group) {
      var members = group.members.slice().sort(function (left, right) {
        var lp = strategyPriority[left.__strategy] || 0;
        var rp = strategyPriority[right.__strategy] || 0;
        if (rp !== lp) { return rp - lp; }
        var lc = Object.keys(left).filter(function (key) { return fields.indexOf(key) >= 0 && left[key] != null; }).length;
        var rc = Object.keys(right).filter(function (key) { return fields.indexOf(key) >= 0 && right[key] != null; }).length;
        return rc - lc;
      });
      var winner = members[0] || {};
      var out = {};
      fields.forEach(function (field) {
        var first = null;
        var values = [];
        members.forEach(function (member) {
          var value = member[field];
          if (value == null || value === '') { return; }
          /* Synthetic IDs are evidence for fallback identity, not a conflict
             with an authoritative ID discovered by another strategy. */
          if (field === 'external_id' && member.external_id_synthetic) { return; }
          if (first == null) { first = value; }
          var marker = typeof value === 'number' ? String(value) : String(value).toLowerCase();
          if (values.indexOf(marker) < 0) { values.push(marker); }
        });
        if (field === 'external_id') {
          /* Prefer an authoritative ID even when a higher-priority strategy
             supplied a synthetic fallback. */
          var authoritative = members.find(function (member) {
            return member.external_id != null && member.external_id !== '' && !member.external_id_synthetic;
          });
          out[field] = authoritative && authoritative.external_id != null
            ? authoritative.external_id
            : (winner[field] != null && winner[field] !== '' ? winner[field] : first);
        } else {
          out[field] = winner[field] != null && winner[field] !== '' ? winner[field] : first;
        }
        if (values.length > 1) {
          if (!out.merge_conflicts) { out.merge_conflicts = []; }
          out.merge_conflicts.push(field);
          conflictFields[field] = (conflictFields[field] || 0) + 1;
        }
      });
      out.external_id_synthetic = !members.some(function (member) {
        return member.external_id != null && member.external_id !== '' && !member.external_id_synthetic;
      }) && !!(out.external_id && (winner.external_id_synthetic || String(out.external_id).toLowerCase().indexOf('synthetic:') === 0));
      out.__path = winner.__path || null;
      out.__raw = winner.__raw || null;
      out.__strategy = winner.__strategy || null;
      out.__strategy_ids = group.strategyIds.slice().sort();
      var hasStateEvidence = group.strategyIds.indexOf('A') >= 0 || group.strategyIds.indexOf('B') >= 0;
      var regexOnlyEvidence = group.strategyIds.indexOf('C') >= 0 && !hasStateEvidence;
      if (regexOnlyEvidence) { uncorroboratedRegexCount += 1; }
      out.__strategy_low_confidence = !!winner.__strategy_low_confidence || regexOnlyEvidence;
      var conflicts = out.merge_conflicts || [];
      if (conflicts.length) { conflictCount += 1; }
      /* A DOM/regex duplicate inherits state evidence's confidence. A DOM-only
         or uncorroborated regex group remains quarantined in the export. */
      out.low_confidence = out.__strategy_low_confidence || conflicts.length > 0;
      out.quarantine = out.low_confidence;
      return out;
    });
    var strategyIds = groups.reduce(function (acc, group) {
      group.strategyIds.forEach(function (id) { if (acc.indexOf(id) < 0) { acc.push(id); } });
      return acc;
    }, []).sort();
    return {
      items: merged,
      conflict_count: conflictCount,
      conflict_fields: conflictFields,
      uncorroborated_regex_count: uncorroboratedRegexCount,
      strategy_ids: strategyIds,
      strategy_union_count: strategyIds.length
    };
  }

  function annotateStableIdentity(item, store, metadata) {
    var raw = item.__raw;
    var external = normalizeIdentifier(item.external_id) || firstIdentifier(raw, EXTERNAL_ID_KEYS, 2);
    var sku = normalizeIdentifier(item.sku) || firstIdentifier(raw, SKU_KEYS, 2);
    /* A plain `id` is only a last resort.  It is retained as evidence but is
       never synthesized from an array index or strategy order. */
    if (!external) { external = firstIdentifier(raw, ['id'], 1); }
    var synthetic = false;
    if (!external && sku) { external = 'sku:' + sku; }
    if (!external) {
      var basis = [store || '', metadata.location_id || '', item.name || '', item.unitPrice || ''].join('|').toLowerCase();
      external = 'synthetic:' + stableHash(basis);
      synthetic = true;
    }
    item.external_id = external;
    item.sku = sku || null;
    item.external_id_synthetic = synthetic;
    return item;
  }

  function itemIdentity(item) {
    /* Cross-strategy agreement uses display identity so an authoritative
       product ID and a synthetic fallback can still corroborate one item. */
    return [normalizeIdentityText(item.name), itemPackageIdentity(item)].join('|');
  }

  function strategyAgreement(results) {
    var nonEmpty = results.filter(function (row) { return row.res.count > 0; });
    if (nonEmpty.length < 2) {
      return { mismatch: false, coverage_gap: false, corroborated: false, pairwise: [] };
    }
    var pairs = [];
    var mismatch = false;
    var coverageGap = false;
    for (var i = 0; i < nonEmpty.length; i++) {
      var left = {};
      nonEmpty[i].res.items.forEach(function (item) { left[itemIdentity(item)] = true; });
      for (var j = i + 1; j < nonEmpty.length; j++) {
        var right = {};
        nonEmpty[j].res.items.forEach(function (item) { right[itemIdentity(item)] = true; });
        var intersection = 0;
        Object.keys(left).forEach(function (key) { if (right[key]) { intersection += 1; } });
        var union = Object.keys(left).length + Object.keys(right).length - intersection;
        var jaccard = union ? intersection / union : 0;
        var smaller = Math.min(Object.keys(left).length, Object.keys(right).length);
        var overlap = smaller ? intersection / smaller : 0;
        pairs.push({ left: nonEmpty[i].def.id, right: nonEmpty[j].def.id, overlap: Number(overlap.toFixed(3)), jaccard: Number(jaccard.toFixed(3)) });
        /* Low overlap is expected when strategies expose complementary lazy-
           loaded pages. Keep it as a diagnostic instead of quarantining the
           complete union; actual field conflicts are handled by the merger. */
        if (overlap < 0.5 || (jaccard < 0.35 && smaller >= 3)) { coverageGap = true; }
      }
    }
    return { mismatch: mismatch, coverage_gap: coverageGap, corroborated: true, pairwise: pairs };
  }

  function buildJsonl(items, store, metadata, diagnostics) {
    var lines = [];
    var sourceUrl = currentSourceUrl();
    for (var i = 0; i < items.length; i++) {
      var it = items[i];
      lines.push(JSON.stringify({
        version: SCRIPT_VERSION,
        schema_version: SCHEMA_VERSION,
        platform: 'doordash',
        store: store,
        store_id: metadata.store_id,
        location_id: metadata.location_id,
        location_name: metadata.location_name,
        fetched_at: fetchedAt,
        source_url: sourceUrl,
        external_id: it.external_id,
        sku: it.sku,
        name: it.name,
        price: it.price,
        unit_price_display: it.unitPrice,
        unit: it.unit || null,
        current_unit: it.current_unit || null,
        package_value_estimated: !!it.package_value_estimated,
        estimated_total_price: it.estimated_total_price == null ? null : it.estimated_total_price,
        original_price: it.originalPrice,
        sold_out: it.soldOut,
        promo_text: it.promoText,
        external_id_synthetic: !!it.external_id_synthetic,
        low_confidence: !!diagnostics.low_confidence || !!it.low_confidence,
        quarantine: !!diagnostics.quarantine || !!it.quarantine,
        extraction_strategy: it.__strategy || diagnostics.selected_strategy,
        extraction_strategies: it.__strategy_ids || [],
        merge_conflicts: it.merge_conflicts || [],
        extraction_diagnostics: diagnostics
      }));
    }
    return lines.length ? lines.join('\n') + '\n' : '';
  }

  function downloadJsonl(text, filename) {
    var blob = new Blob([text], { type: 'application/x-ndjson' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () {
      try { document.body.removeChild(a); } catch (e) { /* ignore */ }
      URL.revokeObjectURL(url);
    }, 2000);
  }

  var strategyDefs = [
    { id: 'A', label: 'Next data', fn: strategyNextData },
    { id: 'B', label: 'Product state', fn: strategyApollo },
    { id: 'C', label: 'Inline product data', fn: strategyScriptRegex },
    { id: 'D', label: 'Product cards', fn: strategyDom }
  ];

  var storeId;
  function run() {
    if (window.self !== window.top || location.protocol !== 'https:' || location.port ||
        !['doordash.com', 'www.doordash.com'].includes(location.hostname)) return;
    var path = decodeURIComponent(location.pathname);
    var match = /^\/(?:[a-z]{2}(?:-[A-Za-z]{2})?\/)?(?:convenience\/)?store\/(?:[^/]+-)?(\d{1,18})(?:\/|$)/.exec(path) ||
      /^\/(?:[a-z]{2}(?:-[A-Za-z]{2})?\/)?(?:convenience\/)?store\/[^/]+\/(\d{1,18})(?:\/|$)/.exec(path);
    if (!match || /\/(?:cart|checkout|account|profile|orders?|payment|addresses?|login|logout)(?:\/|$)/i.test(path)) return;
    storeId = match[1];
    var store = 'DoorDash';
    var storeMetadata = {store_id: storeId, location_id: storeId, location_name: store};
    var results = [];

    for (var i = 0; i < strategyDefs.length; i++) {
      var def = strategyDefs[i];
      var t0 = Date.now();
      var res = null;
      try {
        res = def.fn();
      } catch (err) {
        res = { items: [], note: 'extraction failed' };
      }
      res.ms = Date.now() - t0;
      res.items = (res.items || []).map(function (item) {
        var annotated = annotateStableIdentity(item, store, storeMetadata);
        annotated.__strategy = def.id;
        return annotated;
      });
      res.items = dedupe(res.items);
      res.count = res.items.length;
      results.push({ def: def, res: res });
    }

    var strategyPriority = { A: 4, B: 3, C: 2, D: 1 };
    var usable = results.filter(function (row) {
      return row.res.count >= 5 && !row.res.lowConfidence;
    });
    var ranked = (usable.length ? usable : results.filter(function (row) { return row.res.count > 0; })).sort(function (left, right) {
      if (right.res.count !== left.res.count) { return right.res.count - left.res.count; }
      return (strategyPriority[right.def.id] || 0) - (strategyPriority[left.def.id] || 0);
    });
    var picked = ranked.length ? ranked[0] : null;
    var agreement = strategyAgreement(results);

    /* Merge all non-DOM strategies so a larger page or a script-only card
       cannot hide products found by a complementary strategy. DOM rows are
       included only when no trusted strategy produced any item. */
    var trustedRows = results.filter(function (row) {
      return row.res.count > 0 && !row.res.lowConfidence;
    });
    var unionRows = trustedRows.length ? trustedRows : results.filter(function (row) { return row.res.count > 0; });
    var mergedResult = mergeStrategyItems(unionRows, strategyPriority);
    var items = mergedResult.items;
    var strategyMismatch = mergedResult.conflict_count > 0;

    var totalMs = Date.now() - startedAt;

    var strategyCounts = results.map(function (row) {
      return {
        id: row.def.id,
        label: row.def.label,
        count: row.res.count,
        ms: row.res.ms,
        low_confidence: !!row.res.lowConfidence,
        truncated: !!row.res.truncated,
      };
    });

    var selectedCount = picked ? picked.res.count : 0;
    var unionCount = items.length;
    var lowCoverage = unionCount < 5;
    /* A conflicting identity is quarantined on that merged row only. Keeping
       the batch-level flag clear lets unaffected products remain executable. */
    var lowConfidence = !picked || !unionRows.length || lowCoverage || !trustedRows.length;
    var quarantine = !picked || !unionRows.length || lowCoverage || !trustedRows.length;
    var selectionReasons = [];
    if (!picked) { selectionReasons.push('no_strategy_items'); }
    if (!usable.length && picked) { selectionReasons.push('no_strategy_reached_confident_coverage'); }
    if (lowCoverage) { selectionReasons.push('selected_count_below_5'); }
    if (picked && picked.res.lowConfidence) { selectionReasons.push('selected_strategy_low_confidence'); }
    if (strategyMismatch) { selectionReasons.push('strategy_field_conflict'); }
    if (agreement.coverage_gap) { selectionReasons.push('strategy_complementary_coverage'); }
    if (ranked.length === 1 && picked && selectedCount >= 5) { selectionReasons.push('single_strategy_evidence'); }
    var extractionDiagnostics = {
      schema_version: SCHEMA_VERSION,
      selected_strategy: picked ? picked.def.id : null,
      selected_strategy_label: picked ? picked.def.label : null,
      selected_count: selectedCount,
      union_count: unionCount,
      strategy_union_count: mergedResult.strategy_ids.length,
      strategy_union: mergedResult.strategy_ids,
      merge_conflict_count: mergedResult.conflict_count,
      merge_conflict_fields: Object.keys(mergedResult.conflict_fields),
      merge_conflict_field_counts: mergedResult.conflict_fields,
      uncorroborated_regex_count: mergedResult.uncorroborated_regex_count,
      coverage_threshold: 5,
      low_coverage: lowCoverage,
      low_confidence: lowConfidence,
      quarantine: quarantine,
      strategy_mismatch: strategyMismatch,
      strategy_corroborated: agreement.corroborated,
      strategy_agreement: agreement.pairwise,
      strategy_coverage_gap: !!agreement.coverage_gap,
      strategy_counts: strategyCounts,
      selection_reasons: selectionReasons,
      cents_prices: centsAppliedCount,
      duration_ms: totalMs
    };

    if (!items.length) {
      console.warn('No products identified. Check the store page and loaded cards.');
      return;
    }
    if (strategyMismatch || quarantine) {
      console.warn('Check flagged prices for missing or conflicting evidence.');
    }
    downloadJsonl(buildJsonl(items, store, storeMetadata, extractionDiagnostics),
      'doordash_' + storeId + '_' + todayStr() + '.jsonl');
  }

  try { run(); }
  catch (_) { console.error('Cannot export product data from this page.'); }
})();
