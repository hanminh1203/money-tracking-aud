import assert from 'node:assert/strict';
import { test } from 'node:test';
import { buildReceiptPrompt, parseReceiptJson } from './receiptImport.js';

const TODAY = '2026-12-25';
const sample = {
  store: ' Woolworths ',
  date: '2026-12-20',
  comment: ' weekly groceries ',
  items: [{ name: ' Milk ', amount: 2, unit: 'L', money: 4.5 }],
};
const expected = {
  store: 'Woolworths',
  date: '2026-12-20',
  comment: 'weekly groceries',
  items: [{ name: 'Milk', amount: '2', unit: 'l', money: '4.5' }],
};
const parse = (value) => parseReceiptJson(JSON.stringify(value), TODAY);

test('accepts raw and fenced JSON', () => {
  const json = JSON.stringify(sample, null, 2);
  for (const input of [
    json,
    `\`\`\`json\n${json}\n\`\`\``,
    `\`\`\`\r\n${json}\r\n\`\`\``,
    `Here it is:\n\n\`\`\`json\n${json}\n\`\`\`\nAnything else?`,
  ]) {
    assert.deepEqual(parseReceiptJson(input, TODAY), expected);
  }
});

test('rejects invalid input', () => {
  for (const input of [
    '',
    'not json',
    '```json\n{ oops\n```',
    '[]',
    'null',
    '"text"',
    '{}',
    '{"items": []}',
    '{"items": "milk"}',
    '{"items": [null]}',
  ]) {
    assert.throws(() => parseReceiptJson(input, TODAY), Error, input);
  }
});

test('maps unit aliases and falls back to piece', () => {
  const units = ['KG', 'kgs', 'grams', 'gm', 'mls', 'Litres', 'each', 'x', 'loaf', 'constructor', undefined];
  const result = parse({ items: units.map((unit) => ({ unit })) });
  assert.deepEqual(
    result.items.map((it) => it.unit),
    ['kg', 'kg', 'g', 'g', 'ml', 'l', 'piece', 'piece', 'piece', 'piece', 'piece']
  );
});

test('ignores subcategory keys', () => {
  const result = parse({ ...sample, subCategory: 'Rent', items: [{ ...sample.items[0], subCategory: 'Rent' }] });
  assert.deepEqual(result, expected);
});

test('defaults a missing or invalid date to today', () => {
  for (const date of [undefined, '', '20/12/2026', '2026-02-30', '2026-13-01', 20261220]) {
    assert.equal(parse({ ...sample, date }).date, TODAY, String(date));
  }
});

test('defaults amount to 1 and cleans money', () => {
  const amounts = [undefined, null, '', 0, -2, 'two', true, '0.5'];
  assert.deepEqual(
    parse({ items: amounts.map((amount) => ({ amount })) }).items.map((it) => it.amount),
    ['1', '1', '1', '1', '1', '1', '1', '0.5']
  );
  const money = [-3.2, '4.10', 'free', null, undefined, 0];
  assert.deepEqual(
    parse({ items: money.map((m) => ({ money: m })) }).items.map((it) => it.money),
    ['3.2', '4.1', '', '', '', '0']
  );
});

test('leaves missing text fields blank', () => {
  const result = parse({ items: [{}] });
  assert.equal(result.store, '');
  assert.equal(result.comment, '');
  assert.equal(result.items[0].name, '');
});

test('prompt carries today, asks for a comment and no subcategories', () => {
  const prompt = buildReceiptPrompt(TODAY);
  assert.match(prompt, /use 2026-12-25\./);
  assert.match(prompt, /"comment"/);
  assert.doesNotMatch(prompt, /sub[ _-]?categor/i);
});
