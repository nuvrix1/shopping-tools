// ==UserScript==
// @name         Product price rounder
// @license      MIT
// @namespace    grocery-price-compare
// @version      1.0.0
// @description  Approximate displayed product prices while preserving site values.
// @match        https://www.doordash.com/*
// @match        https://doordash.com/*
// @run-at       document-idle
// @noframes
// @sandbox      DOM
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @grant        window.onurlchange
// @updateURL    none
// @downloadURL  none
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

(() => {
  'use strict';

  const host = location.hostname;
  // Add only hosts for which you have verified the product price selectors.
  // Add matching userscript @match entries for each host.
  const extraHosts = [];
  const isCustom = extraHosts.includes(host);
  const isDoorDash = ['doordash.com', 'www.doordash.com'].includes(host);
  if (window.top !== window.self || location.port || location.protocol !== 'https:' || (!isCustom && !isDoorDash)) return;

  const CARD = '[data-testid="product-card-price"]';
  const PDP = '[data-testid="product-detail-price-left-part"]';
  const DD_CARD = '[data-testid="RetailItemCardPriceNameInfoBadgingFramework"]';
  const AUX = '[data-testid="product-card-base-price"],[data-testid="product-card-unit-price"],[data-testid="product-card-volume-pricing"] > :first-child,[data-testid="product-card-volume-pricing-for-one"],[data-testid="product-detail-base-price"],[data-testid="product-detail-unit-info-content"]';
  const PRICES = `${CARD},${PDP},${DD_CARD},${AUX}`;
  const GROUPS = '[data-role="product-price"],[data-testid="product-detail-price-section"]';
  const DISPLAY = 'data-rounded-price';
  const FONT = 'data-rounded-font';
  const PROTECTED = 'form,input,textarea,select,button,dialog,[role="dialog"],script,style,pre,code,noscript,template,[hidden],[contenteditable]:not([contenteditable="false"])';
  const SENSITIVE = /(?:^|[^a-z])(?:cart|checkout|basket|orders?|payments?|accounts?|login|signin)(?:$|[^a-z])/i;
  const ATTRS = ['id', 'class', 'data-testid', 'data-role', 'role', 'aria-label'];
  const WATCH_ATTRS = [...ATTRS, 'style', 'contenteditable', 'hidden', 'aria-hidden', 'title', DISPLAY, FONT];
  // Optional per-pound price conversion. Supply {code, rate, grams}.
  // Rate is a multiplier from the displayed dollar price to the chosen currency.
  const conversion = null;
  const GRAMS_PER_POUND = 453.59237;
  const POUND_UNIT = '(?:lbs?\\.?|pounds?)(?![\\p{L}\\p{N}_])';
  const POUND_SUFFIX = new RegExp(`^\\s*(?:/\\s*|per\\s+)${POUND_UNIT}`, 'iu');
  const POUND_PRICE = new RegExp(`\\$\\s*((?:\\d{1,3}(?:,\\d{3})+|\\d+)(?:\\.\\d{1,2})?)\\s*(?:/\\s*|per\\s+)${POUND_UNIT}`, 'giu');
  // Only our display attributes/title need restoration. Site-owned price text is never written.
  const displays = new Map();
  const roots = new Set();
  const stylesheet = document.createElement('style');
  stylesheet.id = 'price-rounder-style';
  document.head.append(stylesheet);
  let enabled = false;
  const quote = conversion && /^[A-Z]{3}$/.test(conversion.code) &&
      Number.isFinite(conversion.rate) && conversion.rate > 0 &&
      Number.isFinite(conversion.grams) && conversion.grams > 0 ? conversion : null;
  let scheduled = false;
  let suspended = document.hidden;
  let lastPath = location.pathname;
  let visibility = new WeakMap();

  try { enabled = GM_getValue('enabled', true) === true; } catch { /* Leave exact prices on read failure. */ }
  function protectedPage() {
    let path = location.pathname;
    try { path = decodeURIComponent(path); } catch { return true; }
    return SENSITIVE.test(path);
  }

  function protectedElement(element) {
    const blocked = element.closest(PROTECTED);
    const amountDialogButton = isDoorDash && element.closest(DD_CARD) &&
      element.closest('button[aria-haspopup="dialog"]');
    if (blocked && !(amountDialogButton && blocked === amountDialogButton)) return true;
    const allowDoorDashAriaHidden = isDoorDash && !!element.closest(DD_CARD);
    for (let parent = element; parent; parent = parent.parentElement) {
      if (parent.getAttribute('aria-hidden') === 'true' && !allowDoorDashAriaHidden) return true;
      if (ATTRS.some(name => SENSITIVE.test((parent.getAttribute(name) || '').replace(/([a-z])([A-Z])/g, '$1 $2')))) return true;
      if (!visibility.has(parent)) {
        const style = window.getComputedStyle(parent);
        visibility.set(parent, style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse');
      }
      if (visibility.get(parent)) return true;
    }
    return false;
  }

  function parse(text) {
    const match = /^(\s*)\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)?)(?:\.(\d{1,2}))?(\s*)$/.exec(text);
    if (!match || (!match[2] && !match[3])) return null;
    const whole = match[2].replace(/,/g, '') || '0';
    if (whole.length > 9) return null;
    const cents = Number(whole) * 100 + Number((match[3] || '').padEnd(2, '0'));
    return { cents, prefix: match[1], suffix: match[4] };
  }

  const roundUpNines = false;
  function rounded(cents) {
    // Never turn a positive price into "free". Keep prices below half a dime exact.
    if (cents > 0 && cents < 5) return null;
    let tenths = Math.floor((cents + 5) / 10);
    // Optional round-up for prices ending in nine tenths.
    if (roundUpNines && tenths % 10 === 9) tenths += 1;
    const whole = String(Math.floor(tenths / 10)).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return { whole, fraction: tenths % 10 ? `.${tenths % 10}` : '', cents: tenths * 10 };
  }

  function convertedAmount(cents) {
    // Convert the exact amount before rounding.
    if (!quote) return null;
    const convertedCents = cents * quote.rate * quote.grams / GRAMS_PER_POUND;
    if (!Number.isFinite(convertedCents) || (cents > 0 && convertedCents === 0)) return null;
    return rounded(convertedCents) || { whole: (convertedCents / 100).toPrecision(2), fraction: '' };
  }

  function convertedText(raw) {
    let converted = false;
    const display = raw.replace(POUND_PRICE, (match, amount) => {
      const price = parse(`$${amount}`);
      const value = price && convertedAmount(price.cents);
      if (!value) return match;
      converted = true;
      return `${quote.code} ${value.whole}${value.fraction}/${quote.grams}g`;
    });
    return converted ? display : null;
  }

  function textParts(element) {
    // Known text/comment layout only: do not flatten React's elements or nested prices.
    if (!element || [...element.childNodes].some(node => node.nodeType !== 3 && node.nodeType !== 8)) return null;
    const nodes = [...element.childNodes].filter(node => node.nodeType === 3);
    return nodes.length ? nodes.map(node => ({ node, before: node.nodeValue, after: node.nodeValue })) : null;
  }

  function writePlan(parts, text) {
    // Keep text node identities and comments, including "$<!-- -->3.99".
    let offset = 0;
    parts.forEach((part, index) => {
      part.after = index === parts.length - 1 ? text.slice(offset) : text.slice(offset, offset + part.before.length);
      offset += part.before.length;
    });
  }

  function simpleTextRecord(element, perPound = false) {
    const parts = textParts(element);
    if (!parts) return null;
    const raw = parts.map(part => part.before).join('');
    const exact = parse(raw);
    const conversion = convertedText(raw);
    if (conversion !== null || (exact && perPound && quote)) {
      const value = exact && perPound ? convertedAmount(exact.cents) : null;
      if (conversion === null && !value) return null;
      const display = conversion ?? `${exact.prefix}${quote.code} ${value.whole}${value.fraction}/${quote.grams}g${exact.suffix}`;
      writePlan(parts, display);
      return { parts, raw: `${raw.trim()}${exact && perPound ? '/lb' : ''}`, value,
        converted: true, targets: [{ element, display }] };
    }
    if (exact) {
      const value = rounded(exact.cents);
      if (!value) return null;
      const display = `${exact.prefix}$${value.whole}${value.fraction}${exact.suffix}`;
      writePlan(parts, display);
      return { parts, raw: raw.trim(), value, targets: [{ element, display }] };
    }
    // Keep quantity/unit wording intact while changing only a leading price:
    const leading = /^(\s*\$\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(\s+for.*|\s*\/\s*[\p{L}\w]+.*)$/iu.exec(raw);
    if (!leading) {
      const unitOnly = /\$\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?\s*\/\s*[\p{L}\w]+/iu;
      const embedded = /^(.*(?:\bfor\b|qty)\s*)\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(.*)$/iu.exec(raw);
      if (embedded) {
        const price = parse(`$${embedded[2]}`);
        const value = price && rounded(price.cents);
        if (!value) return null;
        const display = `${embedded[1]}$${value.whole}${value.fraction}${embedded[3]}`;
        writePlan(parts, display);
        return { parts, raw: raw.trim(), value, targets: [{ element, display }] };
      }
      if (!unitOnly.test(raw)) return null;
      const display = raw.replace(unitOnly, match => {
        const price = parse(match.match(/^\s*\$\s*[\d,]+(?:\.\d{1,2})?/)[0]);
        const value = price && rounded(price.cents);
        return value ? `$${value.whole}${value.fraction}${match.slice(match.indexOf('/'))}` : match;
      });
      if (display === raw) return null;
      const price = parse((raw.match(/^\s*\$\s*[\d,]+(?:\.\d{1,2})?/) || [])[0] || '');
      writePlan(parts, display);
      return { parts, raw: raw.trim(), value: price && rounded(price.cents), targets: [{ element, display }] };
    }
    const price = parse(leading[1]);
    const value = price && rounded(price.cents);
    if (!value) return null;
    const display = `${price.prefix}$${value.whole}${value.fraction}${leading[2]}`;
    writePlan(parts, display);
    return { parts, raw: raw.trim(), value, targets: [{ element, display }] };
  }

  function inspect(element) {
    if (isCustom && element.matches(CARD)) {
      const parts = textParts(element);
      if (!parts) return null;
      const raw = parts.map(part => part.before).join('');
      const price = parse(raw);
      if (!price) return simpleTextRecord(element);
      const value = rounded(price.cents);
      if (!value) return null;
      const display = `${price.prefix}$${value.whole}${value.fraction}${price.suffix}`;
      writePlan(parts, display);
      return { parts, raw: raw.trim(), value, targets: [{ element, display }] };
    }

    if (isDoorDash && element.matches(DD_CARD)) {
      const groups = [...element.querySelectorAll('*')].filter(node => {
        const children = [...node.children];
        if (![3, 4].includes(children.length) || children.some(child => child.tagName !== 'SPAN')) return false;
        if ([...node.childNodes].some(child => child.nodeType === 3 && child.nodeValue.trim())) return false;
        const texts = children.map(child => child.textContent.trim());
        return texts[0] === '$' && /^(?:\d{1,3}(?:,\d{3})+|\d+)$/.test(texts[1]) && /^\d{2}$/.test(texts[2]) &&
          (children.length === 3 || /^\s*\//.test(texts[3]) || POUND_SUFFIX.test(texts[3]));
      });
      // A fourth leaf supplies the unit for this split price.
      if (groups.length !== 1 || ![3, 4].includes(groups[0].children.length)) return null;
      const group = groups[0];
      // A second money phrase makes the card ambiguous.
      // Keep a standalone struck old price and per-unit evidence, but fail closed
      // on promotional/multibuy text instead of guessing which amount is current.
      for (const node of element.querySelectorAll('*')) {
        if (group.contains(node) || node.children.length || node === element) continue;
        const text = node.textContent.trim();
        if (/\$\s*\d/.test(text) && !/^\$\s*\d[\d,]*(?:\.\d{2})?$/.test(text) &&
            !/^\$\s*\d[\d,]*(?:\.\d{2})?\s*\/\s*\S+$/.test(text) && !simpleTextRecord(node)) return null;
      }
      const symbol = textParts(group.children[0]);
      const dollars = textParts(group.children[1]);
      const cents = textParts(group.children[2]);
      if (!symbol || !dollars || !cents) return null;
      const whole = group.children[1].textContent.trim();
      const fraction = group.children[2].textContent.trim();
      const price = parse(`$${whole}.${fraction}`);
      const unit = group.children[3]?.textContent || '';
      const perPound = POUND_SUFFIX.test(unit) && !!quote;
      const value = price && (perPound ? convertedAmount(price.cents) : rounded(price.cents));
      if (!value) return null;
      const displaySymbol = perPound ? quote.code + ' ' : '$';
      const displayUnit = perPound ? unit.replace(POUND_SUFFIX, '/' + quote.grams + 'g') : unit;
      writePlan(symbol, displaySymbol);
      writePlan(dollars, value.whole);
      writePlan(cents, value.fraction);
      const suffix = group.children[3] ? textParts(group.children[3]) : null;
      if (group.children[3] && !suffix) return null;
      if (suffix) writePlan(suffix, displayUnit);
      const extraTargets = [];
      const extraParts = [];
      const convertedOriginals = [];
      for (const node of element.querySelectorAll('*')) {
        if (node.children.length || group.contains(node)) continue;
        const text = node.textContent.trim();
        if (/\$\s*[\d,]+(?:\.\d{1,2})?\s*\/\s*[\p{L}\w]+/iu.test(text) || convertedText(text) !== null ||
            /(?:\bfor\b|qty)\s*\$\s*[\d,]+(?:\.\d{1,2})?/iu.test(text)) {
          const extra = simpleTextRecord(node);
          if (extra) {
            extraTargets.push(...extra.targets); extraParts.push(...extra.parts);
            if (extra.converted) convertedOriginals.push(extra.raw);
          }
        }
      }
      // DoorDash exposes the old price as a separate leaf. It is an independent
      // display amount, so round it too when it is unambiguously marked/declared.
      const card = element.closest('[data-testid="RetailItemCardCardContent"]');
      const label = card?.getAttribute('aria-label') || '';
      const oldMatch = /on sale from\s+\$\s*([\d,]+(?:\.\d{2})?)/i.exec(label);
      const oldText = oldMatch && `$${oldMatch[1]}`;
      for (const node of element.querySelectorAll('*')) {
        if (node.children.length || group.contains(node)) continue;
        const text = node.textContent.trim();
        const style = window.getComputedStyle(node);
        const looksStruck = node.matches('s,del') || style.textDecorationLine.includes('line-through') ||
          (node.style && String(node.style.textDecoration || '').includes('line-through')) || /strike|base|original/i.test(node.className);
        if (!looksStruck && text !== oldText) continue;
        if (!/^\$\s*[\d,]+(?:\.\d{1,2})?$/.test(text)) continue;
        const old = simpleTextRecord(node, perPound);
        if (old) {
          extraTargets.push(...old.targets); extraParts.push(...old.parts);
          if (old.converted) convertedOriginals.push(old.raw);
        }
      }
      return {
        parts: [...symbol, ...dollars, ...cents, ...(suffix || []), ...extraParts],
        raw: [`$${whole}.${fraction}${perPound ? unit : ''}`, ...convertedOriginals].join(', '),
        value,
        converted: perPound || convertedOriginals.length > 0,
        doorDashPriceGroup: element,
        targets: [
          { element: group.children[0], display: displaySymbol },
          { element: group.children[1], display: value.whole },
          { element: group.children[2], display: value.fraction },
          ...(suffix ? [{ element: group.children[3], display: displayUnit }] : []),
          ...extraTargets,
        ],
      };
    }

    if (isCustom && element.matches(AUX)) return simpleTextRecord(element);
    if (!isCustom) return null;
    const columns = [...element.children];
    const extraText = node => [...node.childNodes].some(child => child.nodeType === 3 && child.nodeValue.trim());
    if (columns.length !== 3 || extraText(element) || !textParts(columns[0]) || columns[0].textContent.trim() !== '$') return null;
    const integer = textParts(columns[1]);
    const centsGroup = columns[2].firstElementChild;
    if (!centsGroup || extraText(columns[2]) || columns[2].children.length > 2 ||
        (columns[2].children.length === 2 && !columns[2].children[1].querySelector('[data-testid="product-detail-base-price"],[data-testid="product-detail-unit-info-content"]')) ||
        centsGroup.children.length !== 1 || centsGroup.firstElementChild.tagName !== 'SPAN' || extraText(centsGroup)) return null;
    const decimal = textParts(centsGroup.firstElementChild);
    if (!integer || !decimal) return null;
    const whole = integer.map(part => part.before).join('');
    const fraction = decimal.map(part => part.before).join('');
    if (!/^(?:\d{1,3}(?:,\d{3})+|\d+)$/.test(whole) || !/^\d{2}$/.test(fraction)) return null;
    const raw = `$${whole}.${fraction}`;
    const price = parse(raw);
    const value = price && rounded(price.cents);
    if (!value) return null;
    writePlan(integer, value.whole);
    // Include the dot explicitly: a superscript "3" alone could be read as three cents.
    writePlan(decimal, value.fraction);
    return { parts: [...integer, ...decimal], raw, value, targets: [
      { element: columns[1], display: value.whole },
      { element: centsGroup.firstElementChild, display: value.fraction },
    ] };
  }

  function clearTarget(target) {
    for (const name of [DISPLAY, FONT]) {
      if (target.element.getAttribute(name) === target.written[name]) {
        const before = target.before[name];
        if (before === null) target.element.removeAttribute(name);
        else target.element.setAttribute(name, before);
      }
    }
  }

  function restore(element, record) {
    for (const target of record.targets) clearTarget(target);
    const titleElement = record.titleElement || element;
    if (titleElement.getAttribute('title') === record.title) {
      if (record.oldTitle === null) titleElement.removeAttribute('title');
      else titleElement.setAttribute('title', record.oldTitle);
    }
    displays.delete(element);
  }

  function apply(element) {
    const previous = displays.get(element);
    const eligible = element.isConnected && element.matches(PRICES) && !protectedElement(element);
    const record = eligible && inspect(element);
    if (!record ||
        record.parts.some(part => protectedElement(part.node.parentElement)) ||
        record.parts.every(part => part.before === part.after)) {
      if (previous) restore(element, previous);
      return;
    }
    // The real text stays intact for React hydration and screen readers. Generated text
    // participates in normal layout, so a longer price can fit the product page font.
    for (const target of record.targets) {
      const prior = previous?.targets.find(item => item.element === target.element);
      const inherited = prior && target.element.getAttribute(FONT) === prior.written[FONT]
        ? prior.written[FONT].split('/') : null;
      const font = inherited ? { fontSize: inherited[0], lineHeight: inherited[1] } : window.getComputedStyle(target.element);
      if (!/^\d+(?:\.\d+)?px$/.test(font.fontSize) || !/^(?:normal|\d+(?:\.\d+)?px)$/.test(font.lineHeight)) {
        if (previous) restore(element, previous);
        return;
      }
      target.fontSize = font.fontSize;
      target.lineHeight = font.lineHeight;
      target.written = { [DISPLAY]: target.display, [FONT]: `${font.fontSize}/${font.lineHeight}` };
      target.before = {};
    }
    if (previous) {
      for (const target of previous.targets) {
        if (!record.targets.some(next => next.element === target.element)) clearTarget(target);
      }
    }
    for (const target of record.targets) {
      const prior = previous?.targets.find(item => item.element === target.element);
      for (const name of [DISPLAY, FONT]) {
        const current = target.element.getAttribute(name);
        target.before[name] = prior && current === prior.written[name] ? prior.before[name] : current;
        if (current !== target.written[name]) target.element.setAttribute(name, target.written[name]);
      }
    }
    const titleElement = record.titleElement = record.doorDashPriceGroup || element;
    const currentTitle = titleElement.getAttribute('title');
    record.oldTitle = previous && currentTitle === previous.title ? previous.oldTitle : currentTitle;
    record.title = `${record.oldTitle ? record.oldTitle + '\n' : ''}Original price ${record.raw}` +
      (record.converted ? ` (rate ${quote.rate}, 1 lb = ${GRAMS_PER_POUND} g)` : '');
    if (currentTitle !== record.title) titleElement.setAttribute('title', record.title);
    displays.set(element, record);
  }

  function renderStyles() {
    const fonts = new Map();
    for (const record of displays.values()) for (const target of record.targets) fonts.set(target.written[FONT], target);
    const base = `[${DISPLAY}][${FONT}] { font-size: 0 !important; }\n` +
      `[${DISPLAY}][${FONT}]::after { content: attr(${DISPLAY}); }\n`;
    const rules = [...fonts].map(([key, target]) =>
      `[${DISPLAY}][${FONT}="${key}"]::after { font-size: ${target.fontSize} !important; line-height: ${target.lineHeight}; }`);
    const css = fonts.size ? base + rules.join('\n') : '';
    if (stylesheet.textContent !== css) stylesheet.textContent = css;
  }

  function addRoot(node) {
    const element = node.nodeType === 1 ? node : node.parentElement;
    if (!element) return;
    roots.add(element.closest(GROUPS) || element.closest(PRICES) || element);
    // A burst of unrelated DOM changes must not leave an unbounded work queue.
    if (roots.size > 100) { roots.clear(); roots.add(document.body); }
  }

  function collect(mutations) {
    for (const mutation of mutations) addRoot(mutation.target);
  }

  const observer = new MutationObserver(mutations => { collect(mutations); schedule(); });

  function observe() {
    if (enabled && !suspended && document.body) {
      observer.observe(document.body, { subtree: true, childList: true, characterData: true,
        attributes: true, attributeFilter: WATCH_ATTRS });
    }
  }

  function flush() {
    scheduled = false;
    collect(observer.takeRecords());
    observer.disconnect(); // Own writes do not trigger another observer pass.
    // Measure the site's actual font/visibility, not our font-size:0 display rule.
    // Both switches occur synchronously before paint; no original-price frame is exposed.
    if (stylesheet.sheet) stylesheet.sheet.disabled = true;
    visibility = new WeakMap();
    try {
      if (lastPath !== location.pathname) { lastPath = location.pathname; roots.add(document.body); }
      if (!enabled || suspended || protectedPage()) {
        for (const [element, record] of displays) restore(element, record);
      } else {
        for (const [element, record] of displays) if (!element.isConnected) restore(element, record);
        const candidates = new Set();
        for (const root of roots) {
          if (!root?.isConnected) continue;
          if (root.matches(PRICES)) candidates.add(root);
          for (const element of root.querySelectorAll(PRICES)) candidates.add(element);
          // An attribute change can remove a previously recognized price selector.
          for (const element of displays.keys()) if (root.contains(element)) candidates.add(element);
        }
        for (const element of candidates) apply(element);
      }
    } finally {
      roots.clear();
      renderStyles();
      if (stylesheet.sheet) stylesheet.sheet.disabled = false;
      observe();
    }
  }

  function schedule() {
    if (scheduled || suspended || document.hidden) return;
    scheduled = true;
    // MutationObserver batches each site DOM update. Finish in its microtask turn,
    // before painting, so a freshly written exact price need not flash for 60 ms.
    queueMicrotask(() => { if (scheduled) flush(); });
  }

  function refresh() {
    if (!enabled || suspended) return;
    roots.add(document.body);
    schedule();
  }

  const resume = refresh;

  function setEnabled(value) {
    try { GM_setValue('enabled', value); }
    catch { window.alert('Cannot save the rounding setting.'); return; }
    enabled = value;
    roots.add(document.body);
    flush();
  }

  GM_registerMenuCommand('Round displayed prices', () => setEnabled(true));
  GM_registerMenuCommand('Show exact prices', () => setEnabled(false));
  window.addEventListener('urlchange', resume);
  window.addEventListener('popstate', resume);
  window.addEventListener('hashchange', resume);
  window.addEventListener('resize', refresh);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      // Restore before suspending, so background site updates never inherit rounded cents.
      suspended = true;
      flush();
    } else { suspended = false; resume(); }
  });
  window.addEventListener('pagehide', () => {
    suspended = true;
    flush();
  });
  window.addEventListener('pageshow', () => { suspended = document.hidden; resume(); });
  roots.add(document.body);
  flush();
})();
