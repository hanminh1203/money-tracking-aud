import { localDateIso } from './transform.js';

const UNITS = ['kg', 'g', 'ml', 'l', 'piece'];

// Keep in step with normalize_unit in backend/finance/groq_client.py.
const UNIT_ALIASES = {
  pcs: 'piece',
  pc: 'piece',
  ea: 'piece',
  each: 'piece',
  unit: 'piece',
  units: 'piece',
  x: 'piece',
  kilogram: 'kg',
  kilograms: 'kg',
  kgs: 'kg',
  gram: 'g',
  grams: 'g',
  gm: 'g',
  millilitre: 'ml',
  milliliter: 'ml',
  millilitres: 'ml',
  milliliters: 'ml',
  mls: 'ml',
  litre: 'l',
  liter: 'l',
  litres: 'l',
  liters: 'l',
};

export function buildReceiptPrompt(today = localDateIso()) {
  return `Extract the data from the attached receipt photo.
Reply with only one JSON object in a json code block, using this structure:

{
  "store": "<merchant name as printed>",
  "date": "<YYYY-MM-DD>",
  "comment": "<short description of the purchase>",
  "items": [
    {
      "name": "<item name>",
      "amount": <quantity or weight as a number>,
      "unit": "<kg | g | ml | l | piece>",
      "money": <total paid for this line>
    }
  ]
}

Rules:
- Include every purchased item.
- comment: write it yourself from the items, in under 8 words, e.g. "weekly groceries". Do not repeat the store name.
- money is the line total, not the unit price, as a positive number.
- Do not add discounts as separate items. Subtract them from the item they apply to.
- Include surcharges and fees as items. Do not include subtotal, total, GST summary, change or payment lines.
- The item money values must add up to the amount paid.
- Dates on the receipt are day first (Australian). If the date is unreadable, use ${today}.`;
}

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/** Raw JSON first, then the first Markdown code fence (AI replies often add prose). */
function parseJson(text) {
  const raw = String(text ?? '').trim();
  if (!raw) throw new Error('Paste the JSON first.');
  try {
    return JSON.parse(raw);
  } catch {
    const fenced = raw.match(/```[\w-]*[ \t]*\r?\n?([\s\S]*?)```/);
    if (fenced) {
      try {
        return JSON.parse(fenced[1].trim());
      } catch {
        // Fall through to the shared message.
      }
    }
    throw new Error('This is not valid JSON. Copy the whole reply or code block and try again.');
  }
}

const toText = (value) => (typeof value === 'string' ? value.trim() : '');

function toNumber(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value !== 'string' || !value.trim()) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function normalizeUnit(unit) {
  const u = toText(unit).toLowerCase();
  if (UNITS.includes(u)) return u;
  return Object.hasOwn(UNIT_ALIASES, u) ? UNIT_ALIASES[u] : 'piece';
}

function isIsoDate(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const d = new Date(`${value}T00:00:00Z`);
  // Round trip rejects dates such as 2026-02-30.
  return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === value;
}

function toItem(item) {
  const amount = toNumber(item.amount);
  const money = toNumber(item.money);
  return {
    name: toText(item.name),
    amount: amount > 0 ? String(amount) : '1',
    unit: normalizeUnit(item.unit),
    money: money === null ? '' : String(Math.abs(money)),
  };
}

/**
 * Turns pasted JSON into receipt form values. Throws with a user-facing message.
 * Subcategories are never read; the user picks them in the form.
 */
export function parseReceiptJson(text, today = localDateIso()) {
  const data = parseJson(text);
  if (!isPlainObject(data)) {
    throw new Error('The JSON must be a single object with an "items" list.');
  }
  if (!Array.isArray(data.items) || data.items.length === 0) {
    throw new Error('The JSON has no items. Add at least one entry to "items".');
  }
  if (!data.items.every(isPlainObject)) {
    throw new Error('Every entry in "items" must be an object.');
  }
  const date = toText(data.date);
  return {
    store: toText(data.store),
    date: isIsoDate(date) ? date : today,
    comment: toText(data.comment),
    items: data.items.map(toItem),
  };
}
