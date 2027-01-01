"""Fill the money-tracker import template with one user's data (read from Postgres).

The importer is all or nothing, so rows it would reject are left out or
adjusted here, and each one is reported as a warning.
"""

from __future__ import annotations

import base64
import datetime
import io
import re
from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from django.utils import timezone
from openpyxl import load_workbook

from .auto_receipt import AUTO_RECEIPT_UNIT, EXCHANGE_SUB_CATEGORY
from .models import (
    Category,
    Giftcard,
    GiftcardPayment,
    Payment,
    ReceiptItem,
    Source,
    Transaction,
    User,
)

TEMPLATE_PATH = Path(__file__).parent / 'export_templates' / 'money-tracker-import-template.xlsx'
TODO = 'TODO'
GIFTCARD_SOURCE_NAME = 'Giftcard'

# Limits of the importer.
MAX_REF = 100
MAX_NAME = 200
MAX_SHORT_NAME = 100  # category and gift card names
MAX_LONG_TEXT = 10_000
MAX_ITEMS_PER_RECEIPT = 200
MAX_DATA_ROWS = 5_000
MAX_FILE_BYTES = 4 * 1024 * 1024

CENT = Decimal('0.01')
MILLI = Decimal('0.001')
ZERO = Decimal('0.00')
CONTROL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


def _clean(value) -> str:
    return CONTROL_CHARS.sub('', str(value or '')).strip()


def _cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _plain(value: Decimal) -> str:
    """1.5000 -> '1.5', 500.0000 -> '500'."""
    text = f'{value:f}'
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _split_comment(comment: str) -> tuple[str, str]:
    """(store, description) from 'store : description'."""
    if comment.endswith(' :'):
        return comment[:-2].strip(), ''
    store, sep, description = comment.partition(' : ')
    if not sep:
        return '', comment
    return store.strip(), description.strip()


class _Export:
    def __init__(self, user: User):
        self.user = user
        self.warnings: list[str] = []
        self.sheets: dict[str, list[dict]] = defaultdict(list)

    # -- helpers ---------------------------------------------------------

    def warn(self, date, amount: Decimal, text: str, reason: str) -> None:
        text = _clean(text)
        if len(text) > 80:
            text = text[:80] + '...'
        self.warnings.append(f'{date:%d/%m/%Y}, ${abs(amount):.2f}, "{text}": {reason}')

    def skip(self, tx: Transaction, reason: str) -> None:
        self.warn(tx.date, tx.change, tx.comment, f'{reason} Left out.')

    def fit(self, value, limit: int, what: str) -> str:
        text = _clean(value)
        if len(text) <= limit:
            return text
        self.warnings.append(f'{what} "{text[:40]}..." was shortened to {limit} characters.')
        return text[:limit].rstrip()

    # -- loading ---------------------------------------------------------

    def load(self) -> None:
        user = self.user
        self.transactions = list(
            Transaction.objects.filter(user=user)
            .select_related('category', 'receipt')
            .order_by('date', 'row_number')
        )
        self.payments: dict = defaultdict(list)
        for payment in (
            Payment.objects.filter(user=user).select_related('source').order_by('row_number')
        ):
            self.payments[payment.transaction_id].append(payment)
        self.card_payments: dict = defaultdict(list)
        self.card_spent: dict = defaultdict(lambda: ZERO)
        for payment in GiftcardPayment.objects.filter(user=user).order_by('row_number'):
            self.card_payments[payment.transaction_id].append(payment)
            self.card_spent[payment.giftcard_id] += payment.amount
        self.cards = list(Giftcard.objects.filter(user=user).order_by('date', 'row_number'))
        self.items: dict = defaultdict(list)
        # Items of one receipt can share a creation time; id keeps the order stable.
        for item in ReceiptItem.objects.filter(user=user).order_by('creation_date', 'id'):
            self.items[item.receipt_id].append(item)

    # -- reference sheets ------------------------------------------------

    def reference_sheets(self) -> None:
        self.sheets['Owners'].append({'name': TODO})
        self.sheets['Banks'].append({'name': TODO})

        # The importer matches names ignoring case, so duplicates share one row.
        self.category_names: dict = {}
        self.seen_categories: dict = {}
        for category in Category.objects.filter(user=self.user).order_by(
            'main_category', 'sub_category'
        ):
            kind = _clean(category.type).lower()
            if kind not in ('income', 'expense'):
                continue
            if _clean(category.sub_category) == EXCHANGE_SUB_CATEGORY:
                continue
            name = self.fit(
                f'{_clean(category.sub_category)} - {_clean(category.main_category)}',
                MAX_SHORT_NAME,
                'Category',
            )
            self.category_names[category.pk] = (self.add_category(name, kind), kind)

        self.account_names: dict = {}
        seen_accounts: dict = {}
        for source in Source.objects.filter(user=self.user).order_by('name'):
            if _clean(source.name).lower() == GIFTCARD_SOURCE_NAME.lower():
                continue
            name = self.fit(source.name, MAX_NAME, 'Account')
            if not name:
                continue
            if name.lower() not in seen_accounts:
                seen_accounts[name.lower()] = name
                self.sheets['Accounts'].append(
                    {'name': name, 'owner': TODO, 'bank': TODO, 'type': TODO}
                )
            self.account_names[source.pk] = seen_accounts[name.lower()]

    def add_category(self, name: str, kind: str) -> str:
        """List the category once and return the spelling that was listed."""
        key = (name.lower(), kind)
        if key not in self.seen_categories:
            self.seen_categories[key] = name
            self.sheets['Categories'].append({'name': name, 'type': kind})
        return self.seen_categories[key]

    # -- gift cards ------------------------------------------------------

    def match_purchases(self) -> dict:
        """card id -> its 'Buy giftcard' transaction. Exact amounts are claimed first."""
        candidates: dict = defaultdict(list)
        for tx in self.transactions:
            if self.is_exchange(tx) and tx.change < 0:
                candidates[(tx.date, _clean(tx.comment))].append(tx)
        matched: dict = {}
        used: set = set()
        for exact_only in (True, False):
            for card in self.cards:
                if card.pk in matched:
                    continue
                face = card.balance + self.card_spent[card.pk]
                key = (card.date, _clean(f'Buy giftcard: {_clean(card.shop)}'))
                for tx in candidates.get(key, []):
                    if tx.pk in used or (exact_only and abs(tx.change) != face):
                        continue
                    matched[card.pk] = tx
                    used.add(tx.pk)
                    break
        return matched

    def card_names_for_cards(self) -> dict:
        shops = {card.pk: _clean(card.shop) or 'Gift card' for card in self.cards}
        shared = Counter(shop.lower() for shop in shops.values())
        names: dict = {}
        taken: set = set()
        # Unshared shop names are reserved first so a dated name cannot collide with one.
        for card in sorted(self.cards, key=lambda c: shared[shops[c.pk].lower()] > 1):
            shop = shops[card.pk]
            suffix = f' ({card.date.isoformat()})' if shared[shop.lower()] > 1 else ''
            number = 1
            while True:
                extra = suffix + (f' #{number}' if number > 1 else '')
                name = shop[: MAX_SHORT_NAME - len(extra)].rstrip() + extra
                if name.lower() not in taken:
                    break
                number += 1
            if len(shop) + len(extra) > MAX_SHORT_NAME:
                self.warnings.append(f'Gift card "{shop[:40]}..." was shortened.')
            taken.add(name.lower())
            names[card.pk] = name
        return names

    def gift_cards(self) -> None:
        purchases = self.match_purchases()
        self.card_names = self.card_names_for_cards()
        self.card_dates = {card.pk: card.date for card in self.cards}
        self.purchase_ids = {tx.pk for tx in purchases.values()}
        for card in self.cards:
            face = card.balance + self.card_spent[card.pk]
            name = self.card_names[card.pk]
            purchase = purchases.get(card.pk)
            account = TODO
            if purchase is None:
                paid = face
                self.warn(
                    card.date, face, name,
                    'No purchase transaction found. Set from_account and check paid_amount.',
                )
            else:
                paid = abs(purchase.change)
                payments = self.payments[purchase.pk]
                source = (
                    self.account_names.get(payments[0].source_id) if len(payments) == 1 else None
                )
                if source:
                    account = source
                else:
                    self.warn(
                        card.date, paid, name,
                        'The purchase has no single account payment. Set from_account.',
                    )
            if face <= 0:
                self.warn(card.date, face, name, 'face_value is not positive. Fix it before importing.')
            elif face < paid:
                self.warn(
                    card.date, paid, name,
                    'face_value is less than paid_amount. Fix it before importing.',
                )
            self.sheets['GiftCards'].append(
                {
                    'ref': str(card.pk)[:MAX_REF],
                    'date': card.date,
                    'from_owner': TODO,
                    'from_bank': TODO,
                    'from_account': account,
                    'name': name,
                    'issuer': TODO,
                    'face_value': face,
                    'paid_amount': paid,
                }
            )

    # -- transactions ----------------------------------------------------

    def is_exchange(self, tx: Transaction) -> bool:
        return bool(tx.category) and _clean(tx.category.sub_category) == EXCHANGE_SUB_CATEGORY

    def funding_lines(self, tx: Transaction, kind: str) -> list[dict] | None:
        """One line per account or card, or None after reporting why the row is left out."""
        payments = self.payments[tx.pk]
        card_payments = self.card_payments[tx.pk]
        if not payments and not card_payments:
            self.skip(tx, 'No funding lines.')
            return None
        if card_payments and kind != 'expense':
            self.skip(tx, 'A gift card can only pay an expense.')
            return None
        amounts: dict = defaultdict(lambda: ZERO)
        for payment in payments:
            account = self.account_names.get(payment.source_id)
            if account is None:
                self.skip(tx, f'Paid from "{payment.source.name}", which is not an account.')
                return None
            amounts[('account', account)] += abs(payment.amount)
        for payment in card_payments:
            if tx.date < self.card_dates[payment.giftcard_id]:
                self.warn(
                    tx.date, tx.change, tx.comment,
                    'Dated before its gift card was bought. Fix the date before importing.',
                )
            amounts[('card', self.card_names[payment.giftcard_id])] += abs(payment.amount)

        lines = []
        for (line_type, name), amount in amounts.items():
            if amount <= 0:
                continue
            if line_type == 'account':
                lines.append({'owner': TODO, 'bank': TODO, 'account': name, 'amount': amount})
            else:
                lines.append({'gift_card': name, 'gift_card_issuer': TODO, 'amount': amount})
        if not lines:
            self.skip(tx, 'The amount is zero.')
            return None
        return lines

    def transaction_rows(self) -> None:
        for tx in self.transactions:
            if self.is_exchange(tx):
                continue
            if tx.category is None:
                self.skip(tx, 'No category.')
                continue
            if tx.category_id not in self.category_names:
                self.skip(tx, 'The category is neither Income nor Expense.')
                continue
            category, category_type = self.category_names[tx.category_id]
            kind = 'expense' if tx.change < 0 else 'income'
            lines = self.funding_lines(tx, kind)
            if lines is None:
                continue
            # The importer looks a category up by name and type together, so a
            # refund on an expense category needs the name under both types.
            if kind != category_type:
                self.add_category(category, kind)
                self.warn(
                    tx.date, tx.change, tx.comment,
                    f'An {kind} amount on an {category_type} category. '
                    f'"{category}" is also listed as an {kind} category.',
                )
            store, description = _split_comment(_clean(tx.comment))
            head = {
                'ref': str(tx.pk)[:MAX_REF],
                'date': tx.date,
                'type': kind,
                'category': category,
                'store': self.fit(store, MAX_NAME, 'Store'),
                'description': self.fit(description, MAX_LONG_TEXT, 'Description'),
            }
            self.sheets['Transactions'].extend({**head, **line} for line in lines)
            if kind == 'expense':
                self.receipt_rows(tx, sum(line['amount'] for line in lines))

    # -- receipt items ---------------------------------------------------

    def receipt_rows(self, tx: Transaction, total: Decimal) -> None:
        receipt = getattr(tx, 'receipt', None)
        items = self.items.get(receipt.pk, []) if receipt and receipt.user_id == self.user.pk else []
        if not items or self.is_auto_receipt(tx, items):
            return
        rows = []
        running = ZERO
        for item in items:
            name = _clean(item.name) or 'Item'
            if item.money == 0:
                self.warn(tx.date, tx.change, tx.comment, f'Item "{name}" is $0.00. Left out.')
                continue
            quantity = item.amount.quantize(MILLI, rounding=ROUND_HALF_UP)
            unit_price = _cents(item.money / quantity) if quantity > 0 else ZERO
            if quantity > 0 and quantity * unit_price == item.money:
                name = self.fit(name, MAX_NAME, 'Item')
            else:
                suffix = f' ({_plain(item.amount)} {_clean(item.unit)[:20]})'
                name = self.fit(name, MAX_NAME - len(suffix), 'Item') + suffix
                quantity, unit_price = Decimal(1), item.money
            rows.append({'name': name, 'quantity': quantity, 'unit_price': unit_price})
            running += item.money
        if not rows:
            return
        if len(rows) >= MAX_ITEMS_PER_RECEIPT and (len(rows) > MAX_ITEMS_PER_RECEIPT or running != total):
            # Keep one row free for the adjustment that carries the rest.
            rows = rows[: MAX_ITEMS_PER_RECEIPT - 1]
            running = sum((_cents(r['quantity'] * r['unit_price']) for r in rows), ZERO)
            self.warn(
                tx.date, tx.change, tx.comment,
                f'More than {MAX_ITEMS_PER_RECEIPT - 1} items; the rest are in one Adjustment row.',
            )
        if running != total:
            rows.append({'name': 'Adjustment', 'quantity': Decimal(1), 'unit_price': total - running})
        self.sheets['ReceiptItems'].extend({'ref': str(tx.pk)[:MAX_REF], **row} for row in rows)

    @staticmethod
    def is_auto_receipt(tx: Transaction, items: list[ReceiptItem]) -> bool:
        if len(items) != 1:
            return False
        item = items[0]
        return (
            item.amount == 1
            and item.unit == AUTO_RECEIPT_UNIT
            and _clean(item.name) == _clean(tx.comment)
            and item.money == abs(tx.change)
        )

    # -- transfers -------------------------------------------------------

    def transfers(self) -> None:
        legs = [
            tx for tx in self.transactions
            if self.is_exchange(tx) and tx.pk not in self.purchase_ids
        ]
        incoming: dict = defaultdict(list)
        for tx in legs:
            if tx.change > 0:
                incoming[(tx.date, tx.change, _clean(tx.comment))].append(tx)
        pairs = [
            (abs(out.row_number - into.row_number), out.row_number, into.row_number, out, into)
            for out in legs if out.change < 0
            for into in incoming.get((out.date, -out.change, _clean(out.comment)), [])
        ]
        paired: dict = {}
        used: set = set()
        for *_, out, into in sorted(pairs, key=lambda p: p[:3]):
            if out.pk not in used and into.pk not in used:
                paired[out.pk] = into
                used.update((out.pk, into.pk))

        for tx in legs:
            if tx.pk in paired:
                self.transfer_row(tx, paired[tx.pk])
            elif tx.pk not in used:
                if tx.change == 0:
                    self.skip(tx, 'The amount is zero.')
                else:
                    self.skip(tx, 'Unpaired transfer leg.')

    def transfer_row(self, out: Transaction, into: Transaction) -> None:
        accounts = []
        for leg in (out, into):
            payments = self.payments[leg.pk]
            account = (
                self.account_names.get(payments[0].source_id)
                if len(payments) == 1 and not self.card_payments[leg.pk]
                else None
            )
            accounts.append(account)
        source, target = accounts
        if source is None or target is None:
            self.skip(out, 'Each side of a transfer needs exactly one account payment.')
            return
        if source == target:
            self.skip(out, 'Both sides of the transfer use the same account.')
            return
        self.sheets['Transfers'].append(
            {
                'ref': str(out.pk)[:MAX_REF],
                'date': out.date,
                'description': self.fit(out.comment, MAX_LONG_TEXT, 'Description'),
                'from_owner': TODO,
                'from_bank': TODO,
                'from_account': source,
                'to_owner': TODO,
                'to_bank': TODO,
                'to_account': target,
                'amount': abs(out.change),
            }
        )

    # -- workbook --------------------------------------------------------

    def workbook(self) -> bytes:
        book = load_workbook(TEMPLATE_PATH)
        for sheet_name, rows in self.sheets.items():
            sheet = book[sheet_name]
            columns = [cell.value for cell in sheet[1]]
            for row_number, row in enumerate(rows, start=2):
                for column_number, column in enumerate(columns, start=1):
                    value = row.get(column)
                    if value is None or value == '':
                        continue
                    cell = sheet.cell(row=row_number, column=column_number)
                    if isinstance(value, str):
                        cell.value = value
                        cell.data_type = 's'  # never a formula, even with a leading '='
                    elif isinstance(value, datetime.date):
                        cell.value = value
                        cell.number_format = 'dd/mm/yyyy'
                    else:
                        cell.value = float(value)
                        cell.number_format = '0.000' if column == 'quantity' else '0.00'
        out = io.BytesIO()
        book.save(out)
        return out.getvalue()

    def run(self) -> bytes:
        self.load()
        self.reference_sheets()
        self.gift_cards()
        self.transaction_rows()
        self.transfers()
        data = self.workbook()
        row_count = sum(len(rows) for rows in self.sheets.values())
        if row_count > MAX_DATA_ROWS or len(data) > MAX_FILE_BYTES:
            self.warnings.insert(
                0,
                f'The file has {row_count} data rows ({len(data) // 1024} KB). money-tracker accepts '
                f'{MAX_DATA_ROWS} rows and 4 MB per file by default, so split it before importing.',
            )
        return data


def build_template_export(*, user: User) -> dict:
    export = _Export(user)
    data = export.run()
    return {
        'filename': f'money-tracker-import-{timezone.localdate().isoformat()}.xlsx',
        'fileBase64': base64.b64encode(data).decode('ascii'),
        'warnings': list(dict.fromkeys(export.warnings)),
    }
