// ==UserScript==
// @name         DoorDash price collector
// @license      MIT
// @namespace    grocery-price-compare
// @version      1.0.0
// @description  Collect rendered product cards locally; export only with a real user click.
// @match        https://www.doordash.com/*
// @match        https://doordash.com/*
// @run-at       document-idle
// @sandbox      DOM
// @grant        GM_info
// @noframes
// ==/UserScript==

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

/* Install in Tampermonkey with its DOM sandbox enabled. Only the documented
 * isolated "dom"/"js" sandbox modes permit collection; other modes show a
 * diagnostic panel. GM_info is read only to verify isolation; no network,
 * storage, cookie, clipboard, tab, or download extension APIs are requested.
 *
 * Only rendered product cards are read. Page JS state, inline JSON, forms,
 * account/cart/order panels, address fields and input values are not read.
 * Collection stays in bounded tab memory. Export requires a trusted user click;
 * Clear all erases captures and pauses collection. Closing the tab clears them.
 * Source URLs contain only the numeric public store ID. Export before closing.
 * Exact-host bootstrap covers SPA navigation from the DoorDash homepage. Off
 * store routes it only checks the URL; no product or private DOM is observed.
 *
 * This cannot verify the accuracy of a compromised site's product DOM. It does
 * not conceal browsing from DoorDash; optional scrolling lets the site load
 * more products normally. Page scaling is untouched.
 * No requests or uploads are made by the collector itself.
 */
(function () {
  'use strict';
  if (window.top !== window.self || location.protocol !== 'https:' ||
      !['www.doordash.com', 'doordash.com'].includes(location.hostname) ||
      location.port) return;

  const VERSION = 'tampermonkey-1.0.0';
  // Tampermonkey documents GM_info.sandboxMode as 'dom' | 'js' | 'raw'.
  // Never turn a missing isolation signal into silent failure or collection.
  const sandboxMode = typeof GM_info === 'object' && GM_info !== null &&
    typeof GM_info.sandboxMode === 'string' ? GM_info.sandboxMode : '';
  const isolated = sandboxMode === 'dom' || sandboxMode === 'js';
  let activeRoute = false, observing = false;
  const MAX_CARDS_PER_SCAN = 1000, MAX_SCAN_ELEMENTS = 12000;
  const MAX_CARD_NODES = 160, MAX_CARD_TEXT = 2000;
  const MAX_PRODUCTS_PER_STORE = 5000, MAX_STORES = 4, MAX_EXPORT_BYTES = 8 * 1024 * 1024;
  const MIN_SCAN_MS = 750, MAX_SCROLL_MS = 10 * 60 * 1000;
  const snapshots = new Map(), blobURLs = new Set();
  let current = null, pending = 0, scrolling = null, paused = false, disposed = false;
  let lastScanTime = -Infinity, limitReached = false;
  let scrollContext = null;
  let scanContinuation = 0, scanScope = null;
  let roundCards = new Set(), roundSignatures = new Map(), completedCards = [];
  let transitionCards = new Map(), previousCards = new Map();
  let scanCursor = null, scanCursorCard = null, firstPriceAnchor = null, lastDiagnostics = null;
  const cardSelector = '[data-item-id],[data-product-id],[data-testid*="ItemCard"],[data-testid*="item-card"],[data-testid*="StoreItem"],[data-testid*="MenuItem"],[data-testid*="RetailItem"],[data-anchor-id*="ItemCard"],[data-anchor-id*="MenuItem"],a[href*="item_id="],a[href*="itemId="],a[href*="/product/"]';
  // "order" also occurs in public "Border" / "ProductOrder" markers;
  // customer/consumer alone can name the whole storefront application.
  const privateNames = ['cart', 'checkout', 'account', 'profile', 'address', 'payment', 'receipt', 'history', 'wishlist', 'favorite', 'reward', 'recommend', 'suggest', 'order-summary', 'order_summary', 'ordersummary', 'order-details', 'order_details', 'orderdetails', 'ordered-on', 'ordered_on', 'orderedon', 'ordered-in', 'ordered_in', 'orderedin'];
  const privateSelector = 'form,dialog,[role="dialog"],input,textarea,select,[contenteditable],script,style,noscript,[hidden],[aria-hidden="true"],' +
    privateNames.flatMap(name => ['[id*="' + name + '" i]', '[data-testid*="' + name + '" i]', '[data-anchor-id*="' + name + '" i]']).join(',') +
    ',[id="orders" i],[data-testid="orders" i],[data-anchor-id="orders" i],[aria-label*="shopping cart" i],[aria-label*="account" i],[aria-label*="order history" i],[aria-label*="delivery address" i]';
  const unsafeText = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:https?:\/\/|www\.)|(?:bearer\s|authorization\s*[:=]|(?:access[_-]?token|session[_-]?id|password|secret|token)\s*[:=])|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/i;

  function clean(value, max = 220) {
    if (typeof value !== 'string' || value.length > max || unsafeText.test(value)) return '';
    return value.replace(/\s+/g, ' ').trim();
  }
  function identifier(value) {
    return typeof value === 'string' && value.length <= 128 && /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(value) &&
      !/^(?:(?:access|refresh|id)[_-]?token|token|password|passwd|secret|session|authorization|bearer|api[_-]?key)[_-]/i.test(value) ? value : null;
  }
  function allowedURL(value) {
    if (typeof value !== 'string' || value.length > 2048 || /[\u0000-\u0020\u007f\\]/.test(value)) return null;
    try {
      const url = new URL(value, location.href);
      if (url.protocol !== 'https:' || !['www.doordash.com', 'doordash.com'].includes(url.hostname) ||
          url.username || url.password || url.port) return null;
      return url;
    } catch (_) { return null; }
  }
  function storeFromURL(value) {
    const url = allowedURL(value);
    if (!url) return null;
    try {
      const parts = decodeURIComponent(url.pathname).split('/').filter(Boolean);
      let at = /^[a-z]{2}(?:-[A-Za-z]{2})?$/.test(parts[0]) ? 1 : 0;
      const convenience = parts[at] === 'convenience';
      if (convenience) at += 1;
      if (parts[at] !== 'store' || parts.length < at + 2 || parts.some(part => /^(?:cart|checkout|account|profile|orders?|payment|addresses?|login|logout)$/i.test(part))) return null;
      const slug = parts[at + 1];
      if (slug.length > 200) return null;
      const numeric = /^\d{1,18}$/.test(slug);
      const id = numeric ? slug : (slug.match(/-(\d{1,18})$/) || [])[1] || (/^\d{1,18}$/.test(parts[at + 2] || '') ? parts[at + 2] : null);
      if (!id) return null;
      return {id, routePrefix: convenience ? 'convenience/store' : 'store'};
    } catch (_) { return null; }
  }
  // Memoize only during one synchronous DOM read. Discard every entry before
  // yielding so visibility, private markers and ancestry cannot go stale when
  // DoorDash mutates or recycles a product card between collection slices.
  let domReadCache = null, scanCursorSkip = false;
  function withDOMReadCache(read) {
    if (domReadCache) return read();
    domReadCache = {private:new WeakMap(), ancestors:new WeakMap(), rendered:new WeakMap(), hidden:new WeakMap()};
    try { return read(); } finally { domReadCache = null; }
  }
  function visuallyHidden(element) {
    const cache = domReadCache && domReadCache.hidden;
    if (cache && cache.has(element)) return cache.get(element);
    const style = getComputedStyle(element);
    const hidden = style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' || style.opacity === '0';
    if (cache) cache.set(element,hidden);
    return hidden;
  }
  function sourceURL(context) {
    return 'https://www.doordash.com/' + context.routePrefix + '/' + context.id + '/';
  }
  // A public numeric store ID scopes the products independently of retailer names.
  function identifyStore() {
    const route = storeFromURL(location.href);
    return route && { store: 'DoorDash', id: route.id, key: 'store:' + route.id, routePrefix: route.routePrefix };
  }
  function hash(value) {
    let result = 2166136261;
    for (const c of value) result = Math.imul(result ^ c.charCodeAt(0), 16777619);
    return (result >>> 0).toString(16).padStart(8, '0');
  }
  function publicCardMarker(element) {
    const marker = ((element.getAttribute('data-testid') || '') + ' ' + (element.getAttribute('data-anchor-id') || '')).replace(/[^a-z]/gi,'');
    return Boolean(identifier(element.getAttribute('data-item-id')) || identifier(element.getAttribute('data-product-id')) || /(?:itemcard|productcard|legoflexibleitemsquarecontainer)/i.test(marker));
  }
  function priceField(element) {
    const marker = ((element.getAttribute('data-testid') || '') + ' ' + (element.getAttribute('data-anchor-id') || '')).replace(/[^a-z]/gi,'');
    return /^(?:productprice|retailprice|retailitemcardprice|currentprice|price|priceamount)$/i.test(marker);
  }
  function accessiblePrice(value, details = false) {
    const text = clean(value || '',128);
    const fields = text.split(/\s+on sale from\s+/i);
    if (!text || fields.length > 2) return null;
    function singlePrice(field) {
      const match = /^(?:(?:current\s+)?price\s*:?\s*)?(\$\s*\d+(?:\.\d{1,2})?|\d+(?:\.\d+)?\s*¢)(?:\s*(?:\/\s*(?:per\s+)?|per\s+)\s*([a-z][a-z ]{0,23}))?$/i.exec(field);
      if (!match || /^per\b/i.test(match[2] || '') || money(match[1]) === null) return null;
      const perUnit = match[2] ? unit(match[2]) : null;
      return match[2] && !perUnit ? null : {amount:match[1],unit:perUnit};
    }
    const current = singlePrice(fields[0]);
    if (!current) return null;
    let original = null;
    if (fields.length === 2) {
      const previous = singlePrice(fields[1]);
      if (!previous || previous.unit && previous.unit !== current.unit || money(previous.amount) < money(current.amount)) return null;
      // Sale and original prices can share a single unit label.
      original = previous.amount + (current.unit ? '/' + current.unit : '');
    }
    const price = current.amount + (current.unit ? '/' + current.unit : '');
    return details ? {price,original} : price;
  }
  function summaryPackage(value) {
    const text = clean(value || '',180);
    const fields = text.split(/\s*[•·]\s*/);
    if (!text || fields.length > 2) return null;
    const estimated = /^(?:est(?:imated)?\.?)\s+/i.test(fields[0]);
    const packageText = fields[0].replace(/^(?:est(?:imated)?\.?)\s+/i,'');
    const pack = packageToken(packageText,true);
    // These public badges do not describe food quantity. Retain the product's
    // explicit price while leaving its package measure unknown.
    const dimension = /^(\d+(?:\.\d+)?)\s+in(?:s|ch(?:es)?)?$/i.exec(packageText);
    const unspecified = /^(\d+)\s+N\/As?$/i.exec(packageText);
    const publicBadge = dimension || unspecified;
    const nonQuantity = !estimated && (/^Sold by weight$/i.test(packageText) ||
      publicBadge && publicBadge[1].length <= 12 && Number(publicBadge[1]) > 0 && Number(publicBadge[1]) <= 1000000);
    if (!pack && !nonQuantity) return null;
    let total = null, unitPrice = null;
    if (fields.length === 2) {
      const rate = accessiblePrice(fields[1],true);
      if (rate && !rate.original && rate.price.includes('/')) {
        // A size badge may quote a comparison rate, not another checkout
        // total. Keep the package charge distinct from comparison prices.
        unitPrice = '$' + money(rate.price).toFixed(2) + '/' + unit(rate.price.split('/')[1]);
      } else {
        // The trailing "s" occurs in DoorDash's public accessibility estimate.
        // Accept it only at the end of this bounded package/total field.
        const estimate = /^(\$\s*\d+(?:\.\d{1,2})?)s?$/i.exec(fields[1]);
        if (!estimate || (total = money(estimate[1])) === null) return null;
      }
    }
    return {package:pack, estimated, total, unitPrice};
  }
  function publicProductSummary(element) {
    const control = ((element.getAttribute('data-testid') || '') + ' ' + (element.getAttribute('data-anchor-id') || '')).replace(/[^a-z]/gi,'');
    if (/quantity|stepper|collapsed/i.test(control) || purchaseControl(element)) return {reason:'label'};
    if (!publicCardMarker(element)) return {reason:'label'};
    const raw = element.getAttribute('aria-label');
    if (typeof raw !== 'string' || raw.length > 512 || unsafeText.test(raw) || /ordered|recently sold|\bin cart\b|previously|purchased|bought on/i.test(raw)) return {reason:'label'};
    // DoorDash separates fields with " , "; ordinary commas can belong to
    // the product name. Older labels use a plain comma between two fields.
    const parts = raw.split(/\s+,\s+/.test(raw) ? /\s+,\s+/ : /\s*,\s*/).map(value => value.trim()).filter(Boolean);
    if (parts.length < 2 || parts.length > 4) return {reason:'label'};
    const prices = parts.filter(value => accessiblePrice(value));
    if (prices.length !== 1) return {reason:'price'};
    const isName = value => plausibleName(value) && !accessiblePrice(value) && !summaryPackage(value) && !/^(?:in stock|many in stock|sold out|out of stock|likely out of stock)$/i.test(value);
    const names = parts.filter(isName);
    if (names.length !== 1) {
      // DoorDash's observed order is price, name, then public package/stock
      // details. Attribute an unknown trailing detail to that field without
      // retaining its text or accepting a summary that was previously rejected.
      const unsupportedDetail = names.length > 1 && parts.length > 2 && accessiblePrice(parts[0]) && isName(parts[1]);
      return {reason:unsupportedDetail ? 'package' : 'name'};
    }
    const extras = parts.filter(value => value !== names[0] && value !== prices[0]);
    let pack = packageToken(names[0]), stock = '', estimated = false, estimatedTotal = null, unitPrice = null, packageSeen = false;
    for (const value of extras) {
      const detail = summaryPackage(value);
      if (detail) {
        if (packageSeen) return {reason:'package'};
        packageSeen = true; pack = detail.package; estimated = detail.estimated; estimatedTotal = detail.total; unitPrice = detail.unitPrice;
      }
      else if (/^(?:in stock|many in stock|sold out|out of stock|likely out of stock)$/i.test(value)) stock = value;
      else return {reason:'package'};
    }
    const price = accessiblePrice(prices[0],true);
    return {summary:{name:names[0], price:price.price, original:price.original, package:pack, stock, estimated, estimatedTotal, unitPrice}};
  }
  function summaryRouting(element) {
    const links = new Set(), scopes = new Set();
    let visited = 0;
    const limit = {};
    function record(node) {
      const scope = node.getAttribute('data-store-id');
      if (scope !== null) {
        if (!/^\d{1,18}$/.test(scope)) throw limit;
        scopes.add(scope);
      }
      if (node.matches('a[href]')) {
        const href = node.getAttribute('href');
        if (href.length > 2048) throw limit;
        links.add(href);
      }
    }
    // Keep public routing evidence when replacing the card's presentation.
    // A summary label must not bypass the normal store/link validation.
    const enclosingLink = element.closest('a[href]');
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_ELEMENT, {
      acceptNode(node) {
        if (++visited > MAX_CARD_NODES) throw limit;
        if (purchaseControl(node) || privateElement(node)) return NodeFilter.FILTER_REJECT;
        const style = getComputedStyle(node);
        if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' || style.opacity === '0') return NodeFilter.FILTER_REJECT;
        record(node);
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    try {
      if (enclosingLink) record(enclosingLink);
      record(element);
      while (walker.nextNode()) {}
    }
    catch (error) { if (error === limit) return null; throw error; }
    return {links,scopes};
  }
  function summaryCardView(element) {
    let content = element;
    const marker = element.getAttribute('data-testid') || '';
    // A product link can wrap the known public summary before DoorDash adds
    // its item-ID attributes. Find that summary before considering a generic
    // DOM copy, which would descend into its personal stock/history badges.
    const productLink = element.tagName === 'A' && element.matches('a[href*="item_id="],a[href*="itemId="],a[href*="/product/"]');
    if (productLink) {
      const url = allowedURL(element.getAttribute('href'));
      const route = url && storeFromURL(url.href);
      const linkId = url && (identifier(url.searchParams.get('item_id') || url.searchParams.get('itemId')) ||
        route && identifier((url.pathname.match(/\/(?:items?|products?)\/([A-Za-z0-9_-]{1,128})\/?$/) || [])[1]));
      const productPath = url && /^\/(?:[a-z]{2}(?:-[A-Za-z]{2})?\/)?(?:convenience\/)?products?\/(?:[^/]+\/)?(?:[^/]*?-)?\d+\/?$/.test(url.pathname);
      if (!url || !(route && linkId || productPath)) return {reason:'link',sealed:true};
    }
    if (!/^RetailItemCardCardContent$/i.test(marker) && (publicCardMarker(element) || productLink)) {
      const matches = [];
      let visited = 0;
      const limit = {};
      const walker = document.createTreeWalker(element, NodeFilter.SHOW_ELEMENT, {
        acceptNode(node) {
          if (++visited > MAX_CARD_NODES) throw limit;
          if (purchaseControl(node) || privateElement(node)) return NodeFilter.FILTER_REJECT;
          const nestedId = identifier(node.getAttribute('data-item-id')) || identifier(node.getAttribute('data-product-id'));
          if (nestedId) return NodeFilter.FILTER_REJECT;
          if (/^RetailItemCardCardContent$/i.test(node.getAttribute('data-testid') || '')) {
            matches.push(node); return NodeFilter.FILTER_REJECT;
          }
          return NodeFilter.FILTER_ACCEPT;
        }
      });
      try { while (matches.length < 2 && walker.nextNode()) {} }
      catch (error) { if (error === limit) return {reason:'bounds'}; throw error; }
      if (matches.length > 1) return null;
      if (matches.length === 1) {
        content = matches[0];
        const owner = content.closest('[data-item-id],[data-product-id]');
        if (owner && owner !== element) return null;
      }
    }
    if (!rendered(content)) return null;
    const result = publicProductSummary(content);
    if (!result.summary) return /^RetailItemCardCardContent$/i.test(content.getAttribute('data-testid') || '') ? {reason:result.reason,sealed:true,coverageTitle:coverageSummaryName(content)} : null;
    const summary = result.summary;
    const routing = summaryRouting(element);
    if (!routing) return {reason:'bounds',sealed:true};
    const view = document.createElement('div');
    const owner = content.closest('[data-item-id],[data-product-id]');
    const id = identifier(element.getAttribute('data-item-id')) || identifier(element.getAttribute('data-product-id')) ||
      owner && (identifier(owner.getAttribute('data-item-id')) || identifier(owner.getAttribute('data-product-id')));
    if (id) view.setAttribute('data-item-id',id);
    const packageText = summary.package ? (summary.estimated ? 'Estimated ' : '') + summary.package : '';
    const totalText = summary.estimatedTotal !== null ? '$' + summary.estimatedTotal.toFixed(2) : '';
    for (const [field,text] of [['name',summary.name],['price',summary.price],['package',packageText],['stock',summary.stock],['estimated-total',totalText],['unit-price',summary.unitPrice]]) {
      if (!text) continue;
      const span = document.createElement('span'); span.setAttribute('data-testid','collector-public-' + field); span.textContent = text; view.appendChild(span);
    }
    if (summary.original) {
      const strike = document.createElement('del'); strike.textContent = summary.original; view.appendChild(strike);
    }
    for (const href of routing.links) {
      const link = document.createElement('a'); link.setAttribute('href',href); view.appendChild(link);
    }
    for (const scope of routing.scopes) {
      const node = document.createElement('span'); node.setAttribute('data-store-id',scope); view.appendChild(node);
    }
    return {view,text:[summary.name,summary.price,packageText,summary.stock,totalText,summary.unitPrice,summary.original].filter(Boolean).join('\n'),skipped:0,accessible:1};
  }
  function purchaseControl(element) {
    const names = ['id', 'data-testid', 'data-anchor-id'].map(key => element.getAttribute(key) || '');
    return names.some(value => value.length <= 160 && /^(?:add(?:item|product)?tocart(?:button|control|wrapper|icon)?|quantity(?:stepper|selector|control))$/i.test(value.replace(/[^a-z]/gi, '')));
  }
  function cartStateControl(element) {
    return ['data-testid','data-anchor-id'].some(key => {
      const value = (element.getAttribute(key) || '').replace(/[^a-z]/gi,'');
      return /^(?:RetailItemCardStepperContainer|LegoButtonQuantityStepperContainer|QuantityContainer|CollapsedQuantity|QuantityStepper|CartQuantityControl|CartItemQuantity)$/i.test(value);
    });
  }
  function privateReason(element) {
    const cache = domReadCache && domReadCache.private;
    if (cache && cache.has(element)) return cache.get(element);
    const reason = readPrivateReason(element);
    if (cache) cache.set(element,reason);
    return reason;
  }
  function readPrivateReason(element) {
    if (element.matches('form,dialog,[role="dialog"],input,textarea,select,[contenteditable]')) return 'fields';
    if (element.hasAttribute('hidden')) return 'hidden';
    if (element.getAttribute('aria-hidden') === 'true') return 'aria';
    if (element.matches('script,style,noscript,svg,iframe,object,embed,canvas,video,audio')) return 'media';
    if (cartStateControl(element)) return 'quantity';
    if (!element.matches(privateSelector)) return null;
    if (!purchaseControl(element)) return 'panels';
    // Only cart/quantity control markers may be exempted. A purchase marker
    // never makes an account/history panel, hidden element or form public.
    const values = ['id','data-testid','data-anchor-id'].map(key => element.getAttribute(key) || '');
    if (values.some(value => /^orders$/i.test(value))) return 'panels';
    const markers = [...values, element.getAttribute('aria-label') || ''].join(' ');
    return /account|profile|address|payment|receipt|history|wishlist|favorite|reward|recommend|suggest|checkout|order[-_ ]?(?:summary|details)|ordered[-_ ]?(?:on|in)/i.test(markers) ? 'panels' : null;
  }
  function privateElement(element) {
    return privateReason(element) !== null;
  }
  function privateAncestor(element) {
    const cache = domReadCache && domReadCache.ancestors;
    if (cache && cache.has(element)) return cache.get(element);
    const result = readPrivateAncestor(element);
    if (cache) cache.set(element,result);
    return result;
  }
  function readPrivateAncestor(element) {
    let depth = 0;
    for (let node = element; node; node = node.parentElement) {
      if (++depth > 128 || privateElement(node)) return true;
      if (node === document.body) break;
    }
    return false;
  }
  function safeElementView(element) {
    if (!element || privateAncestor(element)) return {reason:'private'};
    // DoorDash exposes exact public product data in this accessibility label.
    // Read it before walking descendants containing cart/history badges.
    const summary = summaryCardView(element);
    if (summary) return summary;
    const publicScope = publicCardMarker(element);
    const safeTags = new Set(['a','article','b','button','del','div','em','h1','h2','h3','h4','header','i','img','label','li','p','picture','s','section','small','span','strong','sub','sup','ul']);
    const attributes = ['data-testid','data-anchor-id','data-item-id','data-product-id','data-store-id','aria-disabled','href','alt','role'];
    let nodes = 0, chars = 0, rejected = null, skipped = 0, accessible = 0;
    function copy(source) {
      if (++nodes > MAX_CARD_NODES) { rejected = 'bounds'; return null; }
      if (source.nodeType === 3) {
        if (source.length + chars > MAX_CARD_TEXT) { rejected = 'bounds'; return null; }
        const value = source.nodeValue;
        chars += value.length;
        // Unmarked purchase-history text may share a public card. It is never
        // a product field or an export field; labeled private badges are pruned
        // before their text is read at all.
        if (/^\s*(?:ordered (?:on|in)|previously ordered|purchased on|bought on)\b/i.test(value)) return null;
        return document.createTextNode(value);
      }
      if (source.nodeType !== 1) return null;
      const tag = source.tagName.toLowerCase();
      const presentationPrice = publicScope && priceField(source) && source.getAttribute('aria-hidden') === 'true' &&
        /^(?:SPAN|DIV|P|SMALL|B|STRONG|SUP)$/.test(source.tagName) && !source.matches('[role="dialog"],[contenteditable],[hidden]') &&
        !source.matches(privateNames.flatMap(name => ['[id*="'+name+'" i]','[data-testid*="'+name+'" i]','[data-anchor-id*="'+name+'" i]']).join(','));
      if (privateElement(source) && !presentationPrice || /^(?:svg|iframe|object|embed|canvas|video|audio)$/.test(tag)) { skipped += 1; return null; }
      const style = getComputedStyle(source);
      if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' || style.opacity === '0') { skipped += 1; return null; }
      // Never deep-clone page elements: input values, hidden content, URLs for
      // images, event handlers and custom-element callbacks stay on the page.
      const target = document.createElement(safeTags.has(tag) ? tag : 'div');
      for (const key of attributes) {
        const value = source.getAttribute(key);
        if (value !== null && value.length <= (key === 'href' ? 2048 : 256)) target.setAttribute(key, value);
      }
      if (priceField(source)) {
        const labelPrice = accessiblePrice(source.getAttribute('aria-label'));
        if (labelPrice) { target.textContent = labelPrice; accessible += 1; return target; }
      }
      if (tag === 'button' && source.disabled === true) target.disabled = true;
      for (const child of source.childNodes) {
        const clone = copy(child);
        if (rejected) return null;
        if (clone) target.appendChild(clone);
      }
      return target;
    }
    const view = copy(element);
    if (rejected || !view) return {reason:rejected || 'hidden'};
    const lines = [];
    function textLines(node) {
      if (node.nodeType === 3) { lines.push(node.nodeValue); return; }
      for (const child of node.childNodes) textLines(child);
      if (/^(?:DIV|P|H[1-4]|LI|BUTTON|ARTICLE|SECTION)$/.test(node.tagName)) lines.push('\n');
    }
    textLines(view);
    return {view, text:lines.join(' ').replace(/[ \t]+/g,' '), skipped, accessible};
  }
  function boundedText(element) {
    const safe = safeElementView(element);
    return safe.view ? safe.text : null;
  }
  function rendered(element) {
    const cache = domReadCache && domReadCache.rendered;
    if (cache && cache.has(element)) return cache.get(element);
    const result = readRendered(element);
    if (cache) cache.set(element,result);
    return result;
  }
  function readRendered(element) {
    if (!element.getClientRects().length || privateAncestor(element)) return false;
    let depth = 0;
    for (let node = element; node; node = node.parentElement) {
      if (++depth > 128) return false;
      if (visuallyHidden(node)) return false;
      if (node === document.body) break;
    }
    return true;
  }
  function plausibleName(value) {
    const name = clean(value || '');
    if (!name || !/\p{L}/u.test(name) || /[$¢]/.test(name)) return '';
    if (/^(?:image|photo|picture|thumbnail|item|product(?: image| photo)?)$/i.test(name)) return '';
    if (/^(?:add(?: to cart)?|remove|plus|minus|quantity|out of stock|sold out|many in stock|in stock|sponsored|with|dashpass|store home|delivery|subtotal|total|save |buy |ordered |purchased |bought )/i.test(name) || /recently sold|delivered by|save on orders|\bresults\b|\bmany in stock\b|\bordered (?:on|in)\b|\bdashpass\b|\d+\s*%\s*off/i.test(name)) return '';
    if (/^\d+(?:\.\d+)?\s*(?:fl\s?oz|lbs?|ounces?|oz|kg|g|ml|l|ct|count|each|pack|pt|qt|gal)$/i.test(name)) return '';
    return name;
  }
  function productName(view, text) {
    for (const element of view.querySelectorAll('[data-testid*="name" i],[data-testid*="title" i],[data-anchor-id*="name" i],[data-anchor-id*="title" i],h2,h3,h4')) {
      const name = plausibleName(element.textContent);
      if (name) return name;
    }
    for (const image of view.querySelectorAll('img[alt]')) {
      const name = plausibleName(image.getAttribute('alt'));
      if (name) return name;
    }
    const candidates = [];
    for (const element of view.querySelectorAll('p,span,div,label')) {
      const name = plausibleName(element.textContent);
      if (name) candidates.push(name);
    }
    candidates.sort((left,right) => right.length - left.length);
    if (candidates.length) return candidates[0];
    return text.split(/\n+/).map(plausibleName).find(Boolean) || '';
  }
  // Coverage contains only verified public product IDs for the current route.
  // Repeated DOM roots, rescans and recycled nodes cannot inflate these counts.
  let categoryCoverage = {scope:null, items:new Map(), limited:false};
  const coverageReasons = ['price','name','package','label','bounds','link','stale','limit','unreadable'];
  function resetCategoryCoverage(scope = null) {
    categoryCoverage = {scope, items:new Map(), limited:false};
  }
  function coverageSummaryName(element) {
    if (!/^RetailItemCardCardContent$/i.test(element.getAttribute('data-testid') || '')) return '';
    const raw = element.getAttribute('aria-label');
    if (typeof raw !== 'string' || raw.length > 512 || unsafeText.test(raw) || /ordered|recently sold|\bin cart\b|previously|purchased|bought on/i.test(raw)) return '';
    const parts = raw.split(/\s+,\s+/);
    if (parts.length < 2 || parts.length > 4 || !/^\$\s*\d/.test(parts[0])) return '';
    // Retain only the known public product-name field. Unknown package/sale
    // suffixes are not displayed, retained, copied or exported by diagnostics.
    return plausibleName(parts[1]) || '';
  }
  function coveragePublicId(element) {
    if (!current || !publicCardMarker(element)) return null;
    const owner = element.closest('[data-item-id],[data-product-id]');
    if (!owner || !rendered(owner)) return null;
    const id = identifier(owner.getAttribute('data-item-id')) || identifier(owner.getAttribute('data-product-id'));
    if (!id) return null;
    const ancestor = owner.closest('[data-store-id]');
    if (ancestor && ancestor.getAttribute('data-store-id') !== current.id) return null;
    // Failed summaries still need the same public routing checks as captures.
    // This bounded walk reads metadata only and prunes private descendants.
    const routing = summaryRouting(owner);
    if (!routing || [...routing.scopes].some(scope => scope !== current.id)) return null;
    for (const href of routing.links) {
      const url = allowedURL(href);
      if (!url) return null;
      const storeId = url.searchParams.get('store_id') || url.searchParams.get('storeId');
      if (storeId && storeId !== current.id) return null;
      const route = storeFromURL(url.href);
      if (route) {
        if (route.id !== current.id) return null;
      } else if (!/^\/(?:[a-z]{2}(?:-[A-Za-z]{2})?\/)?(?:convenience\/)?products?\/(?:[^/]+\/)?(?:[^/]*?-)?\d+\/?$/.test(url.pathname)) return null;
    }
    return id;
  }
  function observeCategoryId(id, reason = 'unreadable', captured = false, title = '') {
    if (!id || !current || categoryCoverage.scope !== current.key + '|' + location.pathname) return;
    const old = categoryCoverage.items.get(id);
    if (!old && categoryCoverage.items.size >= MAX_PRODUCTS_PER_STORE) { categoryCoverage.limited = true; return; }
    // A store capture remains available when its card is seen in another
    // category, even if that later presentation is incomplete while loading.
    const snapshot = snapshots.get(current.key);
    const success = Boolean(captured || old && old.captured || snapshot && snapshot.has(id));
    categoryCoverage.items.set(id, {captured:success, reason:success ? null : coverageReasons.includes(reason) ? reason : 'unreadable',
      title:success ? '' : plausibleName(title) || old && old.title || ''});
  }
  function candidateCards(report = false) {
    return withDOMReadCache(() => readCandidateCards(report));
  }
  function readCandidateCards(report) {
    const started = performance.now();
    const cards = [], accepted = new Set(), acceptedAncestors = new Set(), boundaries = new Set(), examined = new WeakMap(), coverageOwners = new WeakMap();
    const stats = {visited:0, priceAnchors:0, accessible:0, candidates:0, accepted:0, private:0, hidden:0, bounds:0, name:0, price:0, package:0, label:0, link:0, stale:0, budget:false, fallback:0,
      privateRules:{fields:0,hidden:0,aria:0,media:0,quantity:0,panels:0}};
    if (!document.body || !rendered(document.body)) {
      if (report) { scanCursor = null; scanCursorCard = null; scanCursorSkip = false; }
      stats.hidden = 1; cards.stats = stats; return cards;
    }
    let visited = 0;
    let lastProcessedNode = null, lastProcessedRejected = false, exhausted = false, skipSubtree = false;
    const budgetExhausted = {};
    function processed(node, rejected) {
      lastProcessedNode = node; lastProcessedRejected = rejected;
      return rejected ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
    }
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ALL, {
      acceptNode(node) {
        if (++visited > MAX_SCAN_ELEMENTS || report && lastProcessedNode && performance.now() - started >= 40) throw budgetExhausted;
        // Accepted summaries contain every permitted field. Rejected summaries
        // stay rejected; their quantity/history/visual descendants stay private.
        for (let parent = node.parentElement, depth = 0; parent && parent !== document.body && depth < 128; parent = parent.parentElement, depth += 1) {
          if (boundaries.has(parent)) return processed(node,true);
        }
        if (node.nodeType !== 1) return processed(node,false);
        if (node.id === 'dd-price-collector') return processed(node,true);
        const reason = privateReason(node);
        if (reason) { stats.private += 1; stats.privateRules[reason] += 1; return processed(node,true); }
        if (visuallyHidden(node)) { stats.hidden += 1; return processed(node,true); }
        return processed(node,false);
      }
    });
    if (report && scanCursor && scanCursor.isConnected && document.body.contains(scanCursor)) {
      let resume = scanCursor, rejectResume = scanCursorSkip, depth = 0;
      // A public ancestor may have become private/hidden while this slice was
      // pending. Skip its entire subtree using metadata alone, including when
      // the saved cursor itself is a rejected form field or hidden element.
      for (let element = resume.nodeType === 1 ? resume : resume.parentElement; element; element = element.parentElement) {
        if (++depth > 128) { resume = null; break; }
        if (privateElement(element) || visuallyHidden(element)) { resume = element; rejectResume = true; }
        if (element === document.body) break;
      }
      if (resume) {
        walker.currentNode = resume; skipSubtree = rejectResume;
        if (scanCursorCard && scanCursorCard.isConnected && (scanCursorCard === resume || scanCursorCard.contains(resume))) boundaries.add(scanCursorCard);
      }
    }
    function nextAfterSubtree() {
      // nextSibling applies the same filter while avoiding every descendant
      // of the rejected cursor. Ascend structurally when no sibling remains;
      // ancestors are already covered by the resume validation above.
      for (let cursor = walker.currentNode; cursor && cursor !== document.body; cursor = cursor.parentNode) {
        walker.currentNode = cursor;
        const sibling = walker.nextSibling();
        if (sibling) return sibling;
      }
      return null;
    }
    function viewOf(node) {
      if (!examined.has(node)) examined.set(node, safeElementView(node));
      return examined.get(node);
    }
    function coverageId(node) {
      const owner = node.closest('[data-item-id],[data-product-id]');
      if (!owner) return null;
      if (!coverageOwners.has(owner)) coverageOwners.set(owner,coveragePublicId(node));
      return coverageOwners.get(owner);
    }
    function add(node, fallback = false) {
      if (accepted.has(node)) return true;
      if (acceptedAncestors.has(node)) return true;
      for (let parent = node.parentElement, depth = 0; parent && depth < 128; parent = parent.parentElement, depth += 1) {
        if (accepted.has(parent)) return true;
        if (parent === document.body) break;
      }
      if (!rendered(node)) { stats.hidden += 1; return false; }
      const publicId = coverageId(node);
      const safe = viewOf(node);
      if (!safe.view) {
        if (safe.sealed) boundaries.add(node);
        if (safe.reason in stats) stats[safe.reason] += 1;
        if (!['private','hidden'].includes(safe.reason)) observeCategoryId(publicId,safe.reason,false,safe.coverageTitle);
        return false;
      }
      if (!/[$¢]/.test(safe.text)) { observeCategoryId(publicId,'price'); return false; }
      const images = safe.view.querySelectorAll('img');
      const name = productName(safe.view, safe.text);
      if (!name || fallback && images.length !== 1) { stats.name += 1; observeCategoryId(publicId,'name'); return false; }
      // Never collapse a list/grid into one product, even when names repeat.
      if (images.length > 1) return false;
      accepted.add(node); boundaries.add(node); stats.candidates += 1; stats.accessible += safe.accessible || 0; if (fallback) stats.fallback += 1;
      for (let parent = node.parentElement, depth = 0; parent && depth < 128; parent = parent.parentElement, depth += 1) {
        acceptedAncestors.add(parent);
        if (parent === document.body) break;
      }
      cards.push({node, view:safe.view, text:safe.text, coverageId:publicId});
      return true;
    }
    while (cards.length < MAX_CARDS_PER_SCAN) {
      if (report && lastProcessedNode && performance.now() - started >= 40) { stats.budget = true; exhausted = true; break; }
      let node;
      try {
        node = skipSubtree ? nextAfterSubtree() : walker.nextNode();
        skipSubtree = false;
      } catch (error) { if (error === budgetExhausted) { stats.budget = true; exhausted = true; break; } throw error; }
      if (!node) break;
      if (node.nodeType === 1) {
        const marker = ((node.getAttribute('data-testid') || '') + ' ' + (node.getAttribute('data-anchor-id') || '')).toLowerCase().replace(/[^a-z]/g,'');
        if (node.matches(cardSelector) || /(?:itemcard|productcard|retailitem|storeitem|menuitem)/.test(marker) || ['BUTTON','ARTICLE','LI'].includes(node.tagName) || ['button','listitem'].includes(node.getAttribute('role'))) add(node);
      } else if (node.nodeType === 3 && node.length <= 128 && /(?:\$\s*\d|^\s*\$\s*$|\d+\s*¢)/.test(node.nodeValue)) {
        stats.priceAnchors += 1;
        if (!firstPriceAnchor || !firstPriceAnchor.isConnected) firstPriceAnchor = node.parentElement;
        let ancestor = node.parentElement;
        for (let depth = 0; ancestor && ancestor !== document.body && depth < 8; depth += 1, ancestor = ancestor.parentElement) {
          if (privateElement(ancestor) || ancestor.matches('main,[role="main"],[role="grid"],[role="list"],ul,ol,nav,header')) break;
          const safe = viewOf(ancestor);
          if (!safe.view) { if (safe.reason in stats) stats[safe.reason] += 1; break; }
          if (safe.view.querySelectorAll('img').length > 1) break;
          if (add(ancestor,true)) break;
        }
      }
    }
    if (cards.length >= MAX_CARDS_PER_SCAN) { stats.budget = true; exhausted = true; }
    stats.visited = Math.min(visited,MAX_SCAN_ELEMENTS);
    if (report) {
      scanCursor = exhausted ? lastProcessedNode : null;
      scanCursorSkip = Boolean(scanCursor && lastProcessedRejected);
      scanCursorCard = scanCursor ? [...boundaries].find(node => node === scanCursor || node.contains(scanCursor)) || null : null;
    }
    cards.stats = stats;
    return cards;
  }
  function cardSignature(card) {
    return hash(card.text + '|' + (identifier(card.node.getAttribute('data-item-id')) || '') + '|' + (identifier(card.node.getAttribute('data-product-id')) || ''));
  }
  function unit(value) {
    const raw = clean(value || '', 20).toLowerCase().replace(/^(?:\/|per\s+)/, '');
    const aliases = {lbs:'lb', pound:'lb', pounds:'lb', ounce:'oz', ounces:'oz', kilogram:'kg', kilograms:'kg',
      gram:'g', grams:'g', liter:'l', liters:'l', litre:'l', litres:'l', milliliter:'ml', milliliters:'ml',
      millilitre:'ml', millilitres:'ml', 'fluid ounce':'fl oz', 'fluid ounces':'fl oz',
      pint:'pt', pints:'pt', quart:'qt', quarts:'qt', gallon:'gal', gallons:'gal',
      ea:'each', count:'ct', counts:'ct', packs:'pack', pk:'pack', bag:'pack', bags:'pack', bch:'bunch', bunches:'bunch', floz:'fl oz'};
    const result = aliases[raw] || raw;
    return /^(?:lb|oz|kg|g|l|ml|fl oz|each|ct|pack|bunch|pt|qt|gal)$/.test(result) ? result : null;
  }
  function money(value) {
    if (typeof value !== 'string' || value.length > 128) return null;
    const cents = /^\s*(\d+(?:\.\d+)?)\s*¢/.exec(value);
    if (cents) return Number(cents[1]) > 0 && Number(cents[1]) <= 10000000 ? Number(cents[1]) / 100 : null;
    const text = value.replace(/(\$\s*\d+)\s+(\d{2})(?=\s|\/|$)/, '$1.$2');
    const match = /^\s*\$\s*(\d[\d,]*(?:\.\d{1,2})?)/.exec(text);
    if (!match) return null;
    const digits = match[1].replace(/,/g, '');
    const amount = Number(digits) / (!digits.includes('.') && digits.length >= 3 ? 100 : 1);
    return Number.isFinite(amount) && amount > 0 && amount <= 100000 ? Math.round(amount * 100) / 100 : null;
  }
  function packageToken(value, whole = false) {
    if (typeof value !== 'string' || value.length > MAX_CARD_TEXT) return null;
    const units = '(fl\\s?oz|fluid\\s+ounces?|lbs?|pounds?|ounces?|oz|kilograms?|kg|grams?|g|millilit(?:er|re)s?|ml|lit(?:er|re)s?|l|ct|counts?|each|ea|packs?|pk|bags?|bch|bunch(?:es)?|pints?|pt|quarts?|qt|gallons?|gal)';
    const pattern = '(\\d+(?:\\.\\d+)?(?:\\s*[-–]\\s*\\d+(?:\\.\\d+)?)?)\\s*' + units + '\\b(?:(?:\\s*[x×]\\s*|\\s+)(\\d+(?:\\.\\d+)?)\\s*(ct|counts?|packs?)\\b)?';
    const match = new RegExp((whole ? '^' : '\\b') + pattern + (whole ? '$' : ''),'i').exec(value.trim());
    if (!match || match[1].length > 30) return null;
    const rawUnit = match[2].toLowerCase().replace(/\s+/g,' ');
    const normalized = rawUnit === 'count' ? 'count' : unit(rawUnit);
    const amounts = match[1].split(/\s*[-–]\s*/).map(Number);
    if (!normalized || amounts.some(amount => amount <= 0 || amount > 1000000) || amounts.length === 2 && amounts[1] < amounts[0]) return null;
    let token = match[1].replace(/\s*[-–]\s*/,'-') + ' ' + normalized;
    if (match[3]) {
      const count = Number(match[3]);
      if (!/^(?:lb|oz|kg|g|l|ml|fl oz|pt|qt|gal)$/.test(normalized) || amounts.length !== 1 || count <= 0 || count > 1000000) return null;
      token += ' x ' + match[3] + ' ' + (unit(match[4]) === 'pack' ? 'pack' : 'ct');
    }
    return token.length <= 80 ? token : null;
  }
  function monetaryText(element) {
    // Operate only on the detached, pruned view. Keep sibling fields apart so
    // a compact price '$209' cannot absorb the adjacent '1.89 L' package.
    function part(node, root = false) {
      if (node.nodeType === 3) return {text:node.nodeValue, block:false};
      if (!root && /^(?:S|DEL)$/.test(node.tagName)) return {text:'',block:false};
      const block = /^(?:DIV|P|H[1-4]|LI|BUTTON|ARTICLE|SECTION)$/.test(node.tagName);
      let text = '', previousBlock = false;
      for (const child of node.childNodes) {
        const value = part(child);
        if (!value.text.trim()) continue;
        const next = value.text.trim();
        if (!text) text = next;
        else if (!previousBlock && !value.block && /\$\s*$/.test(text) && /^\d+(?:\.\d{1,2})?$/.test(next)) text += next;
        else if (!previousBlock && !value.block && /\$\s*\d+$/.test(text) && /^\.?\d{2}$/.test(next)) text += '.' + next.replace(/^\./,'');
        else if (!previousBlock && !value.block && /\$\s*\d+(?:\.\d{1,2})?$/.test(text) && /^\/\s*[a-z ]+$/i.test(next)) text += next;
        else text += ' | ' + next;
        previousBlock = value.block;
      }
      if (/^(?:SUP|SUB)$/.test(node.tagName) && /^\d{2}$/.test(text)) text = '.' + text;
      return {text,block};
    }
    return part(element,true).text;
  }
  function productRecord(card, context, stats = null) {
    const sourceElement = card.node, element = card.view, text = card.text;
    const ancestor = sourceElement.closest('[data-store-id]');
    const scopes = [ancestor, element.matches('[data-store-id]') ? element : null, ...element.querySelectorAll('[data-store-id]')];
    if (scopes.some(node => node && node.getAttribute('data-store-id') !== context.id)) { if (stats) stats.link += 1; return null; }
    const links = [...(element.matches('a[href]') ? [element] : []), ...element.querySelectorAll('a[href]')];
    const linkIds = new Set();
    for (const link of links) {
      const url = allowedURL(link.getAttribute('href'));
      if (!url) { if (stats) stats.link += 1; return null; }
      const linkStore = url.searchParams.get('store_id') || url.searchParams.get('storeId');
      if (linkStore && linkStore !== context.id) { if (stats) stats.link += 1; return null; }
      const route = storeFromURL(url.href);
      let linkedId = null;
      if (route) {
        if (route.id !== context.id) { if (stats) stats.link += 1; return null; }
        linkedId = identifier(url.searchParams.get('item_id') || url.searchParams.get('itemId')) ||
          identifier((url.pathname.match(/\/(?:items?|products?)\/([A-Za-z0-9_-]{1,128})\/?$/) || [])[1]);
      } else {
        const productPath = /^\/(?:[a-z]{2}(?:-[A-Za-z]{2})?\/)?(?:convenience\/)?products?\/(?:[^/]+\/)?(?:[^/]*?-)?(\d+)\/?$/.exec(url.pathname);
        if (!productPath) { if (stats) stats.link += 1; return null; }
        linkedId = identifier(productPath[1]);
      }
      if (linkedId) linkIds.add(linkedId);
    }
    if (linkIds.size > 1) { if (stats) stats.link += 1; return null; }
    const linkId = linkIds.size ? [...linkIds][0] : null;
    const lines = text.split(/\n+/).map(value => value.trim()).filter(Boolean);
    const name = productName(element,text);
    if (!name) { if (stats) stats.name += 1; return null; }
    const priceNodes = Array.from(element.querySelectorAll('[data-testid*="price" i],[data-anchor-id*="price" i]')).filter(node =>
      !node.closest('s,del') && !/original|regular|unit/i.test((node.getAttribute('data-testid') || '') + ' ' + (node.getAttribute('data-anchor-id') || '')) && !node.querySelector('[data-testid*="price" i]'));
    const visiblePrice = priceNodes.find(node => /[$¢]/.test(node.textContent));
    const priceText = monetaryText(visiblePrice || element);
    const matches = Array.from(priceText.matchAll(/(?:\$\s*\d[\d,]*(?:\.\d{1,2}|\s+\d{2}(?=\s|\/|$))?|\d+(?:\.\d+)?\s*¢)(?:\s*\/\s*(?:fl\s?oz|lbs?|oz|each|ct|kg|g|ml|l|pt|qt|gal|pack|bunch|bch|pk|(?:per\s+)?bags?)\b)?/gi));
    const primary = matches.find(match => !/\//.test(match[0])) || matches[0];
    const price = primary ? money(primary[0]) : null;
    if (price === null) { if (stats) stats.price += 1; return null; }
    const id = identifier(element.getAttribute('data-item-id')) || identifier(element.getAttribute('data-product-id')) || linkId;
    const synthetic = !id;
    const packageLine = lines.find(line => !/[$¢]/.test(line) && line !== name && packageToken(line)) ||
      Array.from(element.querySelectorAll('p,span,small')).map(node => node.textContent.trim()).find(value => value.length <= 80 && !/[$¢]/.test(value) && value !== name && packageToken(value)) || name;
    const pkg = packageToken(packageLine);
    const comparisonPrice = element.querySelector('[data-testid="collector-public-unit-price"]');
    const upText = comparisonPrice ? comparisonPrice.textContent : text;
    const upMatch = upText.match(/(?:\$\s*\d[\d,.]*(?:\s+\d{2})?|\d+(?:\.\d+)?\s*¢)\s*\/\s*(?:fl\s?oz|lbs?|oz|each|ct|kg|g|ml|l|pt|qt|gal|pack|bunch|bch|pk|(?:per\s+)?bags?)\b/i);
    const upAmount = upMatch ? money(upMatch[0]) : null;
    const upUnit = upMatch ? unit(upMatch[0].split('/')[1]) : null;
    const currentUnit = /\//.test(primary[0]) ? unit(primary[0].split('/')[1]) : null;
    const strike = element.querySelector('s,del');
    const original = strike ? money(monetaryText(strike)) : null;
    const totalEstimate = element.querySelector('[data-testid="collector-public-estimated-total"]');
    const estimatedTotal = totalEstimate ? money(totalEstimate.textContent) : null;
    const unavailable = /sold out|out of stock|unavailable/i.test(text) || element.getAttribute('aria-disabled') === 'true';
    const add = Array.from(element.querySelectorAll('button,[role="button"]')).find(node => /\badd\b/i.test((node.getAttribute('aria-label') || '') + ' ' + node.textContent));
    const soldOut = Boolean(unavailable || add && (add.disabled || add.getAttribute('aria-disabled') === 'true'));
    const ambiguous = !visiblePrice && matches.filter(match => !/\//.test(match[0])).length > 1 || /^\$\s*[1-9]\d{2,}$/.test(primary[0].trim());
    const low = synthetic || ambiguous;
    return {
      version: VERSION, schema_version: 1, platform: 'doordash', store: context.store,
      store_id: context.id, location_id: context.id, location_name: context.store,
      fetched_at: new Date().toISOString(), source_url: sourceURL(context),
      external_id: id || 'synthetic:' + hash(context.key + '|' + name.toLowerCase() + '|' + (pkg || '')),
      sku: null, name, price, unit_price_display: upAmount !== null && upUnit ? '$' + upAmount.toFixed(2) + '/' + upUnit : null,
      unit: pkg, current_unit: currentUnit, package_value_estimated: /\best(?:imated)?\b/i.test(packageLine),
      estimated_total_price: estimatedTotal, original_price: original, sold_out: soldOut, promo_text: null,
      external_id_synthetic: synthetic, low_confidence: low, quarantine: low,
      extraction_strategy: 'dom',
      extraction_diagnostics: {schema_version: 1, collector: VERSION, store_scope: context.key,
        ambiguous_price: Boolean(ambiguous), stock_evidence: Boolean(unavailable || add), low_confidence: low, quarantine: low}
    };
  }
  function storeRows(context) {
    if (!snapshots.has(context.key)) {
      if (snapshots.size >= MAX_STORES) snapshots.delete(snapshots.keys().next().value);
      snapshots.set(context.key, new Map());
    }
    return snapshots.get(context.key);
  }
  function mergeRows(rows, context) {
    const snapshot = storeRows(context);
    for (const row of rows) {
      const old = snapshot.get(row.external_id);
      if (!old && snapshot.size >= MAX_PRODUCTS_PER_STORE) { limitReached = true; continue; }
      if (old && !row.extraction_diagnostics.stock_evidence && old.extraction_diagnostics.stock_evidence) {
        row.sold_out = old.sold_out;
        row.extraction_diagnostics.stock_evidence = true;
      }
      snapshot.set(row.external_id, row);
    }
  }

  const host = document.createElement('aside');
  host.id = 'dd-price-collector';
  host.style.cssText = 'position:fixed;bottom:14px;right:14px;z-index:2147483647;max-width:calc(100vw - 28px);';
  const shadow = host.attachShadow({mode: 'open'});
  function node(tag, parent, text, id) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (id) element.id = id;
    parent.appendChild(element);
    return element;
  }
  node('style', shadow, ':host{all:initial}section{--panel-scale:1;zoom:var(--panel-scale);font:13px/1.45 system-ui,sans-serif;color:#17212b;background:#fff;border:1px solid #cad3dc;box-shadow:0 4px 20px #0003;border-radius:10px;padding:12px;width:292px;max-width:calc((100vw - 28px)/var(--panel-scale));max-height:calc((100vh - 28px)/var(--panel-scale));overflow:auto;overflow-wrap:anywhere;box-sizing:border-box}strong{font-size:14px}p{margin:6px 0}small{display:block;color:#52606b}button,select{font:inherit;cursor:pointer;border:1px solid #acbac6;background:#f3f6f8;border-radius:6px;padding:5px 8px;margin:5px 3px 0 0}button:disabled{opacity:.5;cursor:default}#export{background:#12613b;color:white;border-color:#12613b}#details[hidden]{display:none}#minimize{float:right;margin:-3px -2px 0 0;border:0;background:none}#panelSizeControls{display:flex;align-items:center;flex-wrap:wrap;gap:3px;margin-top:4px}#panelSizeControls label{margin-right:2px}#panelSizeControls button,#panelSizeControls select{margin:0}#panelSizeHint{margin-top:3px}');
  const section = node('section', shadow);
  section.setAttribute('aria-label', 'DoorDash price collector');
  const minimize = node('button', section, '−', 'minimize');
  minimize.title = 'Collapse collector'; minimize.setAttribute('aria-expanded', 'true');
  const panelSizes = [100, 150, 200, 300, 400, 500];
  let panelSize = 100;
  const panelSizeControls = node('div', section, undefined, 'panelSizeControls');
  const panelSizeLabel = node('label', panelSizeControls, 'Panel size');
  panelSizeLabel.htmlFor = 'panelSize';
  const panelSmaller = node('button', panelSizeControls, '−', 'panelSmaller');
  panelSmaller.type = 'button'; panelSmaller.title = 'Decrease panel size';
  panelSmaller.setAttribute('aria-label', 'Decrease panel size'); panelSmaller.disabled = true;
  const panelSizeSelect = node('select', panelSizeControls, undefined, 'panelSize');
  panelSizeSelect.title = 'Panel size';
  for (const value of panelSizes) {
    const option = node('option', panelSizeSelect, value + '%'); option.value = String(value);
  }
  const panelLarger = node('button', panelSizeControls, '+', 'panelLarger');
  panelLarger.type = 'button'; panelLarger.title = 'Increase panel size';
  panelLarger.setAttribute('aria-label', 'Increase panel size');
  const panelSizeHint = node('small', section, 'Alt+Shift+P: toggle maximum size', 'panelSizeHint');
  section.setAttribute('aria-keyshortcuts', 'Alt+Shift+P');
  const details = node('div', section, undefined, 'details');
  const status = node('p', details, '', 'status');
  const exportButton = node('button', details, 'Export JSONL', 'export');
  const scrollButton = node('button', details, 'Start scrolling', 'scroll');
  const rescanButton = node('button', details, 'Rescan', 'scanNow');
  const fullScanButton = node('button', details, 'Scan from top', 'scanFromTop');
  const pauseButton = node('button', details, 'Pause', 'pause');
  const clearButton = node('button', details, 'Clear all', 'clear');
  const hint = node('small', details, '', 'hint');
  const diagnostics = node('small', details, '', 'scanDiagnostics');
  const categoryStatus = node('small', details, '', 'categoryCoverage');
  const categoryIssues = node('details', details, undefined, 'categoryIssues');
  node('summary', categoryIssues, 'Unresolved public products');
  const categoryIssueText = node('small', categoryIssues, '', 'categoryIssueIds');
  categoryIssues.hidden = true;

  function renderCategoryCoverage() {
    const valid = current && categoryCoverage.scope === current.key + '|' + location.pathname;
    if (!valid) { categoryStatus.textContent = ''; categoryIssues.hidden = true; categoryIssueText.textContent = ''; return; }
    let captured = 0;
    const failures = new Map(), unresolved = [];
    for (const [id,item] of categoryCoverage.items) {
      if (item.captured) { captured += 1; continue; }
      failures.set(item.reason,(failures.get(item.reason) || 0) + 1);
      if (unresolved.length < 20) unresolved.push((item.title ? item.title + ' · ' : '') + 'ID ' + id + ': ' + item.reason);
    }
    const seen = categoryCoverage.items.size, missing = seen - captured;
    const reasons = coverageReasons.filter(reason => failures.has(reason)).map(reason => reason + ' ' + failures.get(reason));
    categoryStatus.textContent = 'This category: ' + seen + ' unique public IDs seen · ' + captured + ' captured · ' + missing + ' unresolved' +
      (reasons.length ? ' (' + reasons.join(', ') + ')' : '') + '. Counts cover observed cards; DoorDash may list more results.' +
      (categoryCoverage.limited ? ' Coverage limit reached; these counts are incomplete.' : '');
    categoryIssues.hidden = !missing;
    categoryIssueText.textContent = unresolved.join('\n') + (missing > unresolved.length ? '\nShowing the first ' + unresolved.length + ' of ' + missing + ' unresolved IDs.' : '');
    categoryIssueText.style.whiteSpace = 'pre-line';
  }

  function stopScrolling(message) {
    if (scrolling !== null) clearInterval(scrolling);
    scrolling = null;
    scrollContext = null;
    scrollButton.textContent = 'Start scrolling';
    if (message) hint.textContent = message;
    else hint.textContent = '';
  }
  function render(message) {
    const rows = current && snapshots.get(current.key), count = rows ? rows.size : 0;
    const uncertain = rows ? Array.from(rows.values()).filter(row => row.quarantine).length : 0;
    const unidentified = 'Open a store with a numeric store ID.';
    const value = !isolated ? 'Collection blocked: browser isolation is not verified.' : message || (current ? `${current.store} · store ${current.id}: ${count} products${uncertain ? ` (${uncertain} need review)` : ''}${paused ? ' · Paused' : ''}` : unidentified);
    if (status.textContent !== value) status.textContent = value;
    exportButton.disabled = !isolated || !count || !current || !activeRoute;
    scrollButton.disabled = !isolated || paused || !current || !activeRoute;
    rescanButton.disabled = !isolated || paused || !current || !activeRoute;
    fullScanButton.disabled = !isolated || paused || !current || !activeRoute;
    pauseButton.disabled = !isolated;
    clearButton.disabled = !snapshots.size;
    pauseButton.textContent = paused ? 'Resume' : 'Pause';
    if (lastDiagnostics) {
      const d = lastDiagnostics;
      diagnostics.textContent = 'Scan: ' + d.visited + ' nodes · ' + d.priceAnchors + ' text price markers · ' + d.accessible + ' accessible prices · ' + d.candidates + ' cards · ' + d.accepted + ' readable products. Skipped: private ' + d.private + ', hidden ' + d.hidden + ', bounds ' + d.bounds + ', names ' + d.name + ', prices ' + d.price + ', packages ' + d.package + ', labels ' + d.label + ', links ' + d.link + ', stale ' + d.stale + '. Private rules: aria-hidden ' + d.privateRules.aria + ', media ' + d.privateRules.media + ', fields ' + d.privateRules.fields + ', panels ' + d.privateRules.panels + ', quantity ' + d.privateRules.quantity + '.';
    } else diagnostics.textContent = '';
    renderCategoryCoverage();
    if (!isolated) hint.textContent = 'In Tampermonkey settings, enable DOM sandbox isolation, then reload this page. Update Tampermonkey if the mode is unavailable.';
    else if (limitReached) hint.textContent = 'Capture limit reached. Export, then Clear all and Resume to collect another batch.';
  }
  function resetScanProgress() {
    clearTimeout(scanContinuation); scanContinuation = 0;
    scanCursor = null; scanCursorCard = null; scanCursorSkip = false; scanScope = null;
    roundCards = new Set(); roundSignatures = new Map(); completedCards = [];
  }
  function continueScan() {
    if (scanContinuation || !scanCursor || disposed || paused || !activeRoute || document.hidden) return;
    scanContinuation = setTimeout(() => {
      scanContinuation = 0;
      if (!storeFromURL(location.href)) { reconcile(); return; }
      scan();
    }, 25);
  }
  function scan(force = false) {
    // A trusted button can be clicked between pushState and the next URL poll.
    // Check the current route before reading any page DOM, including headings.
    if (disposed || !activeRoute || !isolated || paused || !storeFromURL(location.href) || document.hidden) return 'blocked';
    const now = performance.now();
    if (!force && scrollContext && scrollContext.ready && !scanCursor) return 'complete';
    if (!force && !scanCursor && now - lastScanTime < MIN_SCAN_MS) return 'waiting';
    lastScanTime = now;
    const next = identifyStore();
    if ((next && next.key) !== (current && current.key)) {
      stopScrolling();
      // Use the last observed DOM, not the new page's cards. Both URL and DOM
      // may have changed before a mutation/timer callback is delivered.
      if (previousCards.size) transitionCards = previousCards;
      previousCards = new Map();
      resetScanProgress();
      current = next;
      if (current) storeRows(current);
    } else if (next) {
      // Store identity survives switching between DoorDash's storefront routes;
      // newly observed rows keep the canonical URL for the current route family.
      current = next;
    }
    if (!current) {
      render();
      resetScanProgress();
      return 'blocked';
    }
    try {
      const scope = current.key + '|' + location.pathname;
      if (scanScope !== scope) { resetScanProgress(); scanScope = scope; }
      if (categoryCoverage.scope !== scope) resetCategoryCoverage(scope);
      if (!scanCursor) {
        roundCards = new Set();
        roundSignatures = new Map([...previousCards].filter(([node]) => node.isConnected));
      }
      const cards = candidateCards(true), rows = [], coverageRows = [];
      const stats = cards.stats;
      for (const card of cards) {
        const signature = cardSignature(card);
        if (roundSignatures.size < MAX_PRODUCTS_PER_STORE || roundSignatures.has(card.node)) roundSignatures.set(card.node, signature);
        if (transitionCards.get(card.node) === signature) { stats.stale += 1; continue; }
        const before = {link:stats.link, name:stats.name, price:stats.price};
        const row = productRecord(card, current, stats);
        if (row) {
          rows.push(row); stats.accepted += 1;
          // Successful records already passed routing and store validation at
          // their accepted card scope. A larger enclosing item-ID wrapper may
          // exceed the diagnostic walk budget without invalidating that card.
          coverageRows.push({id:row.external_id_synthetic ? card.coverageId : row.external_id, externalId:row.external_id});
          if (roundCards.size < MAX_PRODUCTS_PER_STORE) roundCards.add(card.node);
        } else if (stats.link === before.link) observeCategoryId(card.coverageId,stats.name > before.name ? 'name' : stats.price > before.price ? 'price' : 'unreadable');
      }
      lastDiagnostics = stats;
      previousCards = roundSignatures;
      mergeRows(rows, current);
      // Count a capture only after it is retained. Another category may have
      // filled the store snapshot before this category was visited.
      for (const row of coverageRows) observeCategoryId(row.id,row.id === row.externalId ? 'limit' : 'unreadable');
      render();
      if (scanCursor) { continueScan(); return 'pending'; }
      clearTimeout(scanContinuation); scanContinuation = 0;
      completedCards = [...roundCards];
      if (scrollContext) scrollContext.ready = true;
      return 'complete';
    } catch (_) {
      render('Could not read product cards. Check the store page.');
      return 'blocked';
    }
  }
  function schedule() {
    if (!pending && !disposed && activeRoute) pending = setTimeout(() => { pending = 0; reconcile(); }, MIN_SCAN_MS);
  }
  const observer = new MutationObserver(records => {
    // Only metadata is inspected here; page/product text is read by the guarded scan.
    if (disposed || !activeRoute || !storeFromURL(location.href)) { schedule(); return; }
    if (scrollContext && records.some(record => record.target !== host && !host.contains(record.target))) scrollContext.ready = false;
    schedule();
  });
  function reconcile() {
    if (disposed) return;
    if (scrollContext && (scrollContext.path !== location.pathname || scrollContext.root !== document.documentElement)) stopScrolling();
    const route = storeFromURL(location.href);
    if (!route) {
      activeRoute = false;
      if (observing) observer.disconnect();
      observing = false;
      clearTimeout(pending); pending = 0;
      stopScrolling();
      resetScanProgress();
      resetCategoryCoverage();
      host.remove();
      current = null;
      if (previousCards.size) transitionCards = previousCards;
      previousCards = new Map();
      return;
    }
    const entering = !activeRoute;
    activeRoute = true;
    // DOM is attached only on store routes, including a visible diagnostic
    // panel when collection is blocked. React/body replacement can remove it.
    if (!host.isConnected && document.body) document.body.appendChild(host);
    if (isolated && !observing && document.documentElement) {
      observer.observe(document.documentElement, {childList: true, subtree: true, characterData: true, attributes: true,
        attributeFilter: ['data-item-id', 'data-product-id', 'data-store-id', 'href', 'aria-label', 'aria-hidden', 'aria-disabled', 'disabled']});
      observing = true;
    }
    render();
    scan(entering);
  }
  // Reading the URL is sufficient to notice pushState without patching page
  // history functions or observing account, checkout, or homepage DOM.
  const timer = setInterval(reconcile, 1000);
  window.addEventListener('popstate', reconcile);
  document.addEventListener('visibilitychange', () => { if (document.hidden) stopScrolling(); else schedule(); });
  const trusted = event => event.isTrusted === true && !disposed && activeRoute;
  rescanButton.addEventListener('click', event => {
    if (trusted(event) && isolated && storeFromURL(location.href)) scan(true);
  });

  exportButton.addEventListener('click', event => {
    if (!trusted(event) || !isolated || !storeFromURL(location.href)) return;
    if (!paused) scan(true);
    if (!current || identifyStore()?.key !== current.key) return;
    const rows = Array.from(snapshots.get(current.key)?.values() || []).sort((a, b) => a.external_id.localeCompare(b.external_id));
    if (!rows.length) return;
    const body = rows.map(row => JSON.stringify(row)).join('\n') + '\n';
    const blob = new Blob([body], {type: 'application/x-ndjson;charset=utf-8'});
    if (blob.size > MAX_EXPORT_BYTES) { hint.textContent = 'Export is too large. Clear all and collect a smaller batch.'; return; }
    const url = URL.createObjectURL(blob);
    blobURLs.add(url);
    const link = document.createElement('a');
    link.href = url;
    link.download = `doordash_${current.id}_${new Date().toISOString().slice(0, 10)}.jsonl`;
    // Keep the Blob URL out of the shared DOM and its mutation observers.
    link.click();
    setTimeout(() => { URL.revokeObjectURL(url); blobURLs.delete(url); }, 1000);
  });
  function productScrollContainer() {
    const page = document.scrollingElement || document.documentElement;
    const scores = new Map(), checked = new WeakMap();
    const step = Math.max(1, Math.ceil(completedCards.length / 256));
    for (let index = 0; index < completedCards.length; index += step) {
      const card = completedCards[index];
      if (!card.isConnected) continue;
      let owner = page;
      for (let element = card.parentElement, depth = 0; element && element !== document.body && depth < 128; element = element.parentElement, depth += 1) {
        if (element === page || element === document.documentElement) break;
        if (!checked.has(element)) {
          const viewport = element.clientHeight, range = element.scrollHeight - viewport;
          const style = getComputedStyle(element);
          const horizontal = element.scrollWidth - element.clientWidth;
          checked.set(element, viewport > 0 && range > Math.max(8, viewport * 0.1) &&
            /(auto|scroll)/.test(style.overflowY) && !(horizontal > range * 2 && range < viewport * 0.5));
        }
        if (checked.get(element)) { owner = element; break; }
      }
      scores.set(owner, (scores.get(owner) || 0) + 1);
    }
    let best = page, bestCount = 0, bestRange = 0;
    for (const [element,count] of scores) {
      const range = element.scrollHeight - element.clientHeight;
      if (count > bestCount || count === bestCount && range > bestRange) { best = element; bestCount = count; bestRange = range; }
    }
    return best;
  }
  function scrollTick() {
    const context = scrollContext;
    if (!context) return;
    try {
      const route = storeFromURL(location.href);
      if (paused || disposed || document.hidden || !route || context.path !== location.pathname ||
          context.root !== document.documentElement || !current || current.key !== context.storeKey || current.id !== route.id) {
        stopScrolling(); return;
      }
      if (performance.now() - context.started >= MAX_SCROLL_MS) {
        stopScrolling('Scroll time limit reached. Start again to collect more.'); return;
      }
      if (limitReached) { stopScrolling('Capture limit reached. Export, then Clear all and Resume to collect another batch.'); return; }
      if (context.topSettling) {
        // Give the store a full tick to mount its top batch after the rewind,
        // then scan that DOM from the beginning before moving down again.
        context.topSettling = false;
        resetScanProgress();
        context.ready = false;
      }
      if (!context.ready || scanCursor) {
        scan(true);
        if (scrollContext !== context || !context.ready || scanCursor) {
          return;
        }
      }
      const mountedCards = completedCards.some(card => card.isConnected);
      // Keep the known scroller while a virtual list temporarily replaces its
      // cards with placeholders. An empty batch must not select the document
      // instead, or advance past the top before its public cards arrive.
      const container = mountedCards ? productScrollContainer() : context.container;
      if (!container || !container.isConnected || !mountedCards || container.getAttribute('aria-busy') === 'true') {
        context.ready = false; return;
      }
      if (container !== context.container) {
        context.container = container; context.lastNudge = performance.now(); context.bottomVisits = 0;
      }
      const pageScroll = container === document.scrollingElement || container === document.documentElement;
      const viewport = pageScroll ? window.innerHeight : container.clientHeight;
      const height = container.scrollHeight, offset = pageScroll ? window.scrollY : container.scrollTop;
      const target = pageScroll ? window : container;
      context.ready = false;
      if (context.fromTop) {
        context.fromTop = false;
        context.topSettling = true;
        target.scrollTo({top:0, behavior:'instant'});
        return;
      }
      if (offset + viewport >= height - 8) {
        context.bottomVisits += 1;
        // Flat height/count is not proof of completion: DoorDash may be loading
        // or recycling a virtual list. Retry its scroll sentinel periodically.
        if (performance.now() - context.lastNudge >= 8000 && offset > 0) {
          context.lastNudge = performance.now();
          target.scrollBy({top:-Math.max(1, Math.min(80, viewport * 0.15)), behavior:'instant'});
        } else target.scrollBy({top:Math.max(1, viewport * 0.65), behavior:'instant'});
      } else {
        context.bottomVisits = 0;
        target.scrollBy({top:Math.max(1, viewport * 0.65), behavior:'instant'});
      }
    } catch (_) { stopScrolling('Scrolling failed. Start again to retry.'); }
  }
  function startScrolling(fromTop = false) {
    if (!isolated || paused || !current || !storeFromURL(location.href)) return;
    if (scrolling !== null || scrollContext) stopScrolling();
    const outcome = scan(true);
    if (paused || !current) return;
    try {
      scrollContext = {root:document.documentElement, path:location.pathname, storeKey:current.key,
        started:performance.now(), ready:outcome === 'complete', container:null, lastNudge:performance.now(), bottomVisits:0,
        fromTop, topSettling:false};
      scrollButton.textContent = 'Stop scrolling';
      hint.textContent = '';
      scrolling = setInterval(scrollTick, 1300);
    } catch (_) { stopScrolling('Could not start scrolling.'); }
  }
  scrollButton.addEventListener('click', event => {
    if (!trusted(event) || !isolated || !storeFromURL(location.href)) return;
    if (scrolling !== null) { stopScrolling(); return; }
    startScrolling();
  });
  fullScanButton.addEventListener('click', event => {
    if (trusted(event) && isolated && storeFromURL(location.href)) startScrolling(true);
  });
  pauseButton.addEventListener('click', event => {
    if (!trusted(event)) return;
    paused = !paused;
    if (paused) { clearTimeout(scanContinuation); scanContinuation = 0; }
    stopScrolling();
    if (!paused) { scan(true); } else { render(); }
  });
  clearButton.addEventListener('click', event => {
    if (!trusted(event)) return;
    paused = true; stopScrolling();
    snapshots.clear(); previousCards.clear(); transitionCards.clear();
    resetScanProgress();
    resetCategoryCoverage();
    scanCursor = null; scanCursorCard = null; firstPriceAnchor = null; lastDiagnostics = null;
    current = null;
    for (const url of blobURLs) URL.revokeObjectURL(url);
    blobURLs.clear();
    limitReached = false;
    hint.textContent = '';
    render();
  });
  minimize.addEventListener('click', event => {
    if (!trusted(event)) return;
    details.hidden = !details.hidden;
    minimize.textContent = details.hidden ? '+' : '−';
    minimize.setAttribute('aria-expanded', String(!details.hidden));
  });
  function setPanelSize(value) {
    if (!panelSizes.includes(value)) return;
    panelSize = value;
    // Scale only this collector section. Browser/page zoom remains the user's.
    section.style.setProperty('--panel-scale', String(value / 100));
    panelSizeSelect.value = String(value);
    panelSmaller.disabled = value === panelSizes[0];
    panelLarger.disabled = value === panelSizes[panelSizes.length - 1];
  }
  panelSizeSelect.addEventListener('change', event => {
    if (!trusted(event)) { panelSizeSelect.value = String(panelSize); return; }
    setPanelSize(Number(panelSizeSelect.value));
  });
  panelSmaller.addEventListener('click', event => {
    if (trusted(event)) setPanelSize(panelSizes[panelSizes.indexOf(panelSize) - 1]);
  });
  panelLarger.addEventListener('click', event => {
    if (trusted(event)) setPanelSize(panelSizes[panelSizes.indexOf(panelSize) + 1]);
  });
  window.addEventListener('keydown', event => {
    if (!trusted(event) || !event.altKey || !event.shiftKey || event.ctrlKey || event.metaKey ||
        event.code !== 'KeyP' || event.repeat || event.composedPath().some(target =>
          target instanceof Element && (target.matches('input,textarea,select') || target.isContentEditable))) return;
    event.preventDefault();
    setPanelSize(panelSize === 500 ? 100 : 500);
  });
  window.addEventListener('pagehide', event => {
    if (!event.isTrusted) return;
    disposed = true; paused = true; stopScrolling(); clearInterval(timer); clearTimeout(pending);
    resetScanProgress();
    resetCategoryCoverage();
    observer.disconnect(); snapshots.clear(); previousCards.clear(); transitionCards.clear();
    scanCursor = null; scanCursorCard = null; firstPriceAnchor = null; lastDiagnostics = null;
    for (const url of blobURLs) URL.revokeObjectURL(url);
    blobURLs.clear();
    host.remove();
  });
  reconcile();
})();
