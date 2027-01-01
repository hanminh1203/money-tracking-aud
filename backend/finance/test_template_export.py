import base64
import io
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from openpyxl import load_workbook

from .models import (
    Category,
    Giftcard,
    GiftcardPayment,
    Payment,
    Receipt,
    ReceiptItem,
    Source,
    Transaction,
    User,
)
from .template_export import TEMPLATE_PATH, build_template_export

DAY = date(2026, 3, 5)


class Fixtures:
    def setup_user(self, email='a@example.com'):
        self.user = User.objects.create(email=email, sheet_id='s')
        self.row = 0
        self.groceries = self.category('Food', 'Groceries', 'Expense')
        self.salary = self.category('Work', 'Salary', 'Income')
        self.exchange = self.category('Transfer', 'Exchange (self)', '')
        self.bank = self.source('Bank')
        self.cash = self.source('Cash')
        self.source('Giftcard')

    def category(self, main, sub, kind):
        return Category.objects.create(user=self.user, main_category=main, sub_category=sub, type=kind)

    def source(self, name):
        return Source.objects.create(user=self.user, name=name)

    def next_row(self):
        self.row += 1
        return self.row

    def tx(self, change, comment, category=None, on=DAY, payments=(), cards=()):
        tx = Transaction.objects.create(
            user=self.user, row_number=self.next_row(), date=on,
            change=Decimal(change), comment=comment, category=category,
        )
        for source, amount in payments:
            Payment.objects.create(
                user=self.user, transaction=tx, source=source,
                amount=Decimal(amount), row_number=self.next_row(),
            )
        for card, amount in cards:
            GiftcardPayment.objects.create(
                user=self.user, transaction=tx, giftcard=card,
                amount=Decimal(amount), row_number=self.next_row(),
            )
        return tx

    def card(self, shop, balance, on=DAY):
        return Giftcard.objects.create(
            user=self.user, row_number=self.next_row(), shop=shop, date=on, balance=Decimal(balance)
        )

    def receipt(self, tx, *items):
        receipt = Receipt.objects.create(
            user=self.user, transaction=tx, date=tx.date, total=abs(tx.change)
        )
        for name, amount, unit, money in items:
            ReceiptItem.objects.create(
                user=self.user, receipt=receipt, name=name,
                amount=Decimal(amount), unit=unit, money=Decimal(money),
            )


class TemplateExportTests(Fixtures, TestCase):
    def setUp(self):
        self.setup_user()

    def export(self):
        result = build_template_export(user=self.user)
        self.warnings = result['warnings']
        self.book = load_workbook(io.BytesIO(base64.b64decode(result['fileBase64'])))
        return result

    def rows(self, sheet):
        values = self.book[sheet].iter_rows(values_only=True)
        header = next(values)
        return [dict(zip(header, row)) for row in values if any(v is not None for v in row)]

    def test_keeps_template_sheets_and_headers(self):
        result = self.export()
        blank = load_workbook(TEMPLATE_PATH)
        self.assertEqual(self.book.sheetnames, blank.sheetnames)
        for name in blank.sheetnames:
            self.assertEqual(
                [c.value for c in self.book[name][1]], [c.value for c in blank[name][1]]
            )
        self.assertTrue(result['filename'].endswith('.xlsx'))
        self.assertEqual(
            [r['name'] for r in self.rows('Accounts')], ['Bank', 'Cash']
        )
        self.assertEqual(
            {(r['name'], r['type']) for r in self.rows('Categories')},
            {('Groceries - Food', 'expense'), ('Salary - Work', 'income')},
        )

    def test_split_and_gift_card_payments_share_a_ref(self):
        card = self.card('Coles', '30.00')
        self.tx('-50.00', 'Buy giftcard: Coles', self.exchange, payments=[(self.bank, '50')])
        tx = self.tx(
            '-45.00', 'Coles : weekly', self.groceries,
            payments=[(self.bank, '15'), (self.cash, '5'), (self.cash, '5')],
            cards=[(card, '20')],
        )
        self.export()
        rows = self.rows('Transactions')
        self.assertEqual({r['ref'] for r in rows}, {str(tx.pk)})
        self.assertEqual(
            {(r['account'], r['gift_card'], r['amount']) for r in rows},
            {('Bank', None, 15), ('Cash', None, 10), (None, 'Coles', 20)},
        )
        for row in rows:
            self.assertEqual(
                (row['type'], row['category'], row['store'], row['description']),
                ('expense', 'Groceries - Food', 'Coles', 'weekly'),
            )
            self.assertEqual(row['date'], datetime(2026, 3, 5))
        gift = next(r for r in rows if r['gift_card'])
        self.assertEqual((gift['owner'], gift['bank'], gift['gift_card_issuer']), (None, None, 'TODO'))

    def test_comment_splitting_and_formula_safety(self):
        for comment in ('Aldi : milk : eggs', 'Aldi :', '=1+1'):
            self.tx('-1.00', comment, self.groceries, payments=[(self.bank, '1')])
        self.export()
        self.assertEqual(
            [(r['store'], r['description']) for r in self.rows('Transactions')],
            [('Aldi', 'milk : eggs'), ('Aldi', None), (None, '=1+1')],
        )
        cell = self.book['Transactions']['F4']
        self.assertEqual((cell.value, cell.data_type), ('=1+1', 's'))

    def test_transfers_pair_the_adjacent_leg(self):
        savings = self.source('Savings')
        first = self.tx('-10.00', 'move', self.exchange, payments=[(self.bank, '10')])
        self.tx('10.00', 'move', self.exchange, payments=[(self.cash, '10')])
        second = self.tx('-10.00', 'move', self.exchange, payments=[(self.cash, '10')])
        self.tx('10.00', 'move', self.exchange, payments=[(savings, '10')])
        self.tx('-7.00', 'lonely', self.exchange, payments=[(self.bank, '7')])
        self.export()
        self.assertEqual(
            [(r['ref'], r['from_account'], r['to_account']) for r in self.rows('Transfers')],
            [(str(first.pk), 'Bank', 'Cash'), (str(second.pk), 'Cash', 'Savings')],
        )
        self.assertEqual(len(self.warnings), 1)
        self.assertIn('Unpaired transfer leg', self.warnings[0])

    def test_gift_card_face_value_purchase_match_and_names(self):
        spent = self.card('Coles', '60.00')
        self.card('Coles', '25.00')
        self.card('Kmart', '10.00')
        self.tx('-25.00', 'Buy giftcard: Coles', self.exchange, payments=[(self.cash, '25')])
        self.tx('-95.00', 'Buy giftcard: Coles', self.exchange, payments=[(self.bank, '95')])
        self.tx('-40.00', 'use', self.groceries, cards=[(spent, '40')])
        self.export()
        cards = {r['name']: r for r in self.rows('GiftCards')}
        self.assertEqual(
            set(cards), {'Coles (2026-03-05)', 'Coles (2026-03-05) #2', 'Kmart'}
        )
        first = cards['Coles (2026-03-05)']
        self.assertEqual(
            (first['face_value'], first['paid_amount'], first['from_account']), (100, 95, 'Bank')
        )
        self.assertEqual(cards['Coles (2026-03-05) #2']['from_account'], 'Cash')
        kmart = cards['Kmart']
        self.assertEqual((kmart['from_account'], kmart['paid_amount']), ('TODO', 10))
        self.assertEqual(self.rows('Transfers'), [])
        self.assertTrue(any('No purchase transaction' in w for w in self.warnings))

    def test_auto_receipt_rounding_fallback_and_adjustment(self):
        auto = self.tx('-4.00', 'Milk', self.groceries, payments=[(self.bank, '4')])
        self.receipt(auto, ('Milk', '1', 'piece', '4.00'))
        shop = self.tx('-20.00', 'shop', self.groceries, payments=[(self.bank, '20')])
        self.receipt(
            shop,
            ('Apples', '2', 'kg', '9.00'),
            ('Ham', '0.3333', 'kg', '10.00'),
            ('Bag', '0', 'piece', '2.00'),
        )
        self.export()
        rows = self.rows('ReceiptItems')
        self.assertEqual({r['ref'] for r in rows}, {str(shop.pk)})
        self.assertCountEqual(
            [(r['name'], r['quantity'], r['unit_price']) for r in rows],
            [
                ('Apples', 2, 4.5),
                ('Ham (0.3333 kg)', 1, 10),
                ('Bag (0 piece)', 1, 2),
                ('Adjustment', 1, -1),
            ],
        )

    def test_rows_left_out_are_warned_with_their_items(self):
        other = self.category('Misc', 'Other', 'Adjust')
        no_category = self.tx('-1.00', 'none', None, payments=[(self.bank, '1')])
        self.receipt(no_category, ('x', '2', 'piece', '1.00'))
        self.tx('-2.00', 'odd', other, payments=[(self.bank, '2')])
        self.tx('-3.00', 'unfunded', self.groceries)
        self.export()
        self.assertEqual(self.rows('Transactions'), [])
        self.assertEqual(self.rows('ReceiptItems'), [])
        self.assertEqual(len(self.warnings), 3)
        self.assertIn('05/03/2026, $1.00, "none": No category.', self.warnings[0])

    def test_refund_lists_the_category_under_both_types(self):
        self.tx('4.00', 'refund', self.groceries, payments=[(self.bank, '4')])
        self.export()
        row = self.rows('Transactions')[0]
        self.assertEqual((row['type'], row['category']), ('income', 'Groceries - Food'))
        self.assertIn(
            ('Groceries - Food', 'income'),
            [(r['name'], r['type']) for r in self.rows('Categories')],
        )
        self.assertIn('also listed as an income category', self.warnings[0])

    def test_only_the_current_users_data(self):
        self.tx('-1.00', 'mine', self.groceries, payments=[(self.bank, '1')])
        mine = self.user
        self.setup_user('b@example.com')
        self.source('Their bank')
        card = self.card('Their shop', '5')
        tx = self.tx('-9.00', 'theirs', self.groceries, payments=[(self.bank, '9')])
        self.receipt(tx, ('secret', '2', 'piece', '9.00'))
        self.assertIsNotNone(card)
        self.user = mine
        self.export()
        self.assertEqual([r['description'] for r in self.rows('Transactions')], ['mine'])
        self.assertEqual([r['name'] for r in self.rows('Accounts')], ['Bank', 'Cash'])
        self.assertEqual(self.rows('GiftCards'), [])
        self.assertEqual(self.rows('ReceiptItems'), [])


class TemplateExportApiTests(TestCase):
    def test_requires_sign_in(self):
        response = self.client.get('/api/management/export-template')
        self.assertEqual(response.status_code, 401)

    def test_returns_file_for_signed_in_user(self):
        user = User.objects.create(email='c@example.com')
        with (
            patch('finance.api_views.oauth.get_access_token', return_value='t'),
            patch('finance.api_views.oauth.get_finance_user', return_value=user),
        ):
            response = self.client.get('/api/management/export-template')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {'filename', 'fileBase64', 'warnings'})
