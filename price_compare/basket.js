'use strict';

const byId = id => document.getElementById(id);
const rows = byId('rows');
const results = byId('results');
const error = byId('error');
let offers = [];
let revision = 0;

function append(parent, tag, text = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  parent.append(node);
  return node;
}
function invalidate() {
  revision++;
  results.replaceChildren();
  error.textContent = '';
  byId('compare').disabled = !rows.childElementCount;
}
function addOffer(offer = {}) {
  const row = append(rows, 'div');
  row.className = 'row';
  for (const [key, label, value] of [
    ['item', 'Item', offer.description], ['store', 'Store', offer.merchant],
    ['price', 'Price', offer.unit_price], ['quantity', 'Quantity', 1]
  ]) {
    const input = append(append(row, 'label', label), 'input');
    input.name = key;
    input.spellcheck = false;
    input.required = true;
    input.maxLength = 256;
    if (key === 'quantity' || key === 'price') {
      input.type = 'number';
      input.min = key === 'quantity' ? '1' : '0';
      input.step = key === 'quantity' ? '1' : '0.01';
    }
    input.value = value ?? '';
  }
  const remove = append(row, 'button', 'Remove');
  remove.type = 'button';
  remove.onclick = () => { row.remove(); invalidate(); };
  invalidate();
}
async function request(path, data) {
  const response = await fetch(path, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || 'Check the local server and inputs.');
  return result;
}
function displayPlans(plans) {
  results.replaceChildren();
  for (const plan of plans) {
    const section = append(results, 'section');
    append(section, 'strong', plan.label + ' · ' + plan.expected_net);
    const list = append(section, 'ul');
    for (const item of plan.assignments) {
      append(list, 'li', item.merchant + ' · ' + item.canonical_id + ' · ' + item.quantity + ' × ' + item.unit_price);
    }
    for (const warning of plan.warnings) append(section, 'p', warning);
  }
}
function showProducts() {
  const query = byId('search').value.trim().toLowerCase();
  const matches = offers.filter(row => row.description.toLowerCase().includes(query));
  const products = byId('products');
  products.replaceChildren();
  append(products, 'p', matches.length > 20 ? 'First 20 of ' + matches.length + ' matches' : matches.length + ' matches');
  for (const offer of matches.slice(0, 20)) {
    const line = append(products, 'div');
    line.className = 'option';
    const amount = offer.estimated_total_price ? 'estimated ' + offer.unit_price : offer.unit_price;
    const size = offer.package_value ? ' · ' + offer.package_value + ' ' + offer.package_unit : '';
    append(line, 'span', offer.description + size + ' · ' + amount);
    append(line, 'button', 'Add').onclick = () => {
      if (rows.childElementCount === 1 && ![...rows.querySelectorAll('input:not([name="quantity"])')].some(el => el.value)) {
        rows.replaceChildren();
      }
      addOffer(offer);
    };
  }
}
byId('search').oninput = showProducts;
byId('file').onchange = async event => {
  const file = event.target.files[0];
  offers = [];
  byId('choices').hidden = true;
  error.textContent = '';
  if (!file) return;
  try {
    if (file.size > 8 * 1024 * 1024) throw new Error('Select a JSONL file under 8 MiB.');
    const data = await request('/ingest', await file.text());
    if (file !== byId('file').files[0]) return;
    offers = data.filter(row => row.unit_price && !row.sold_out && !row.quarantine && !row.external_id_synthetic);
    if (!offers.length) throw new Error('No eligible package prices. Check the exported file.');
    byId('choices').hidden = false;
    showProducts();
  } catch (err) { error.textContent = err.message; }
};
byId('add').onclick = () => addOffer();
rows.oninput = invalidate;
byId('form').onsubmit = async event => {
  event.preventDefault();
  invalidate();
  const current = revision;
  const data = [...rows.children].map(row =>
    Object.fromEntries([...row.querySelectorAll('input')].map(input => [input.name, input.value])));
  byId('compare').disabled = true;
  try {
    const plans = await request('/plan', data);
    if (current === revision) displayPlans(plans);
  } catch (err) {
    if (current === revision) error.textContent = err.message;
  } finally {
    if (current === revision) byId('compare').disabled = false;
  }
};
addOffer();
