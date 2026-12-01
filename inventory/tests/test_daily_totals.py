"""Pagina Incassi (Scontrini → Incassi, solo titolari): l'incasso di tutti i centri giorno per giorno,
il totale del mese, il totale di ogni centro nel mese e gli ultimi 12 mesi."""
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .. import income_views
from ..models import DayClose, Franchise, FranchiseDay, Profile, Store
from .helpers import TEMP_MEDIA, make_user, store

INCOME = reverse("inventory:income")
RECEIPTS = reverse("inventory:receipts")
TODAY = date(2026, 11, 18)  # un mercoledì a metà mese


def close(day, store_name, receipts, yakuza="0"):
    return DayClose.objects.create(store=store(store_name), date=day, receipts_total=D(receipts), cash_excess=D(yakuza))


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
@mock.patch("django.utils.timezone.localdate", lambda *args, **kwargs: TODAY)
class IncomeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("tom", Profile.Role.OWNER)
        cls.manager = make_user("mario", Profile.Role.MANAGER, "Milanofiori")
        # 17 novembre: due centri su tre; 16 novembre: tutti e tre; ottobre: un giorno solo
        close(date(2026, 11, 17), "Globo", "300", "50")
        close(date(2026, 11, 17), "Milanofiori", "500")
        close(date(2026, 11, 16), "Globo", "200")
        close(date(2026, 11, 16), "Milanofiori", "100", "10")
        close(date(2026, 11, 16), "Tor Vergata", "400")
        close(date(2026, 10, 31), "Globo", "1000", "100")

    def setUp(self):
        self.client.force_login(self.owner)

    def page(self, **params):
        return self.client.get(INCOME, params)

    def test_each_day_adds_up_every_center(self):
        groups = self.page().context["day_groups"]
        self.assertEqual([group.date for group in groups], [date(2026, 11, 17), date(2026, 11, 16)])
        first, second = groups
        self.assertEqual((first.receipts, first.yakuza, first.total), (D("800.00"), D("50.00"), D("850.00")))
        self.assertEqual((second.receipts, second.yakuza, second.total), (D("700.00"), D("10.00"), D("710.00")))
        self.assertEqual([c.store.name for c in first.closes], ["Globo", "Milanofiori"])

    def test_the_month_total_and_each_center_in_the_month(self):
        context = self.page().context
        month = context["month"]
        self.assertEqual((month.receipts, month.yakuza, month.total, month.days), (D("1500.00"), D("60.00"), D("1560.00"), 2))
        by_store = {item.name: total for item, total in context["by_store"]}
        self.assertEqual(by_store["Globo"].total, D("550.00"))  # 350 + 200: ottobre non entra
        self.assertEqual((by_store["Milanofiori"].total, by_store["Milanofiori"].days), (D("610.00"), 2))
        self.assertEqual((by_store["Tor Vergata"].total, by_store["Tor Vergata"].days), (D("400.00"), 1))
        self.assertEqual(sum(t.total for t in by_store.values()), month.total)

    def test_the_page_shows_totals_details_and_who_is_missing(self):
        response = self.page()
        for text in ("Novembre 2026", "Totale del mese finora", "1.560,00 €", "850,00 €", "2 centri su 3", "Manca: Tor Vergata", "3 centri su 3"):
            self.assertContains(response, text)
        self.assertContains(response, "350,00 €")  # Globo il 17: 300 + 50 di Yakuza
        self.assertContains(response, f"centro={store('Globo').pk}")  # ogni chiusura si apre per correggerla

    def test_missing_centers_are_listed_by_name(self):
        Store.objects.create(name="Montebello", city="Montebello della Battaglia")
        response = self.page()
        self.assertContains(response, "Mancano: Montebello, Tor Vergata")
        self.assertContains(response, "3 centri su 4")

    def test_another_month_can_be_chosen(self):
        context = self.page(mese="2026-10").context
        self.assertEqual(context["first"], date(2026, 10, 1))
        self.assertEqual(context["month"].total, D("1100.00"))
        self.assertEqual([group.date for group in context["day_groups"]], [date(2026, 10, 31)])
        self.assertEqual(context["following"], date(2026, 11, 1))
        self.assertContains(self.page(mese="2026-10"), "Totale del mese")

    def test_a_bad_or_future_month_falls_back_to_the_current_one(self):
        for raw in ("2026-13", "domani", "2027-01", "", "1999-01"):
            with self.subTest(mese=raw):
                context = self.page(mese=raw).context
                self.assertEqual(context["first"], date(2026, 11, 1))
                self.assertIsNone(context["following"])

    def test_the_last_twelve_months(self):
        close(date(2025, 12, 5), "Globo", "70")  # dentro: dicembre 2025 è il dodicesimo mese
        close(date(2025, 11, 30), "Globo", "999")  # fuori
        months = self.page().context["months"]
        self.assertEqual(len(months), 12)
        self.assertEqual(months[0][0], date(2026, 11, 1))
        self.assertEqual(months[-1][0], date(2025, 12, 1))
        totals = {start: total.total for start, total in months}
        self.assertEqual(totals[date(2026, 11, 1)], D("1560.00"))
        self.assertEqual(totals[date(2026, 10, 1)], D("1100.00"))
        self.assertEqual(totals[date(2025, 12, 1)], D("70.00"))
        self.assertEqual(totals[date(2026, 5, 1)], D("0"))

    def test_franchise_points_are_not_in_these_totals(self):
        napoli = Franchise.objects.create(name="Punto Napoli", city="Napoli")
        FranchiseDay.objects.create(franchise=napoli, date=date(2026, 11, 17), receipts_total=D("5000"))
        self.assertEqual(self.page().context["month"].total, D("1560.00"))

    def test_only_owners_get_in(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.page().status_code, 403)
        napoli = Franchise.objects.create(name="Punto Napoli", city="Napoli")
        anna = make_user("anna")
        Profile.objects.create(user=anna, role=Profile.Role.FRANCHISE, franchise=napoli)
        self.client.force_login(anna)
        self.assertNotEqual(self.page().status_code, 200)
        self.client.logout()
        self.assertEqual(self.page().status_code, 302)

    def test_receipts_page_links_here_for_owners_only(self):
        self.assertContains(self.client.get(RECEIPTS), f'href="{INCOME}"')
        self.client.force_login(self.manager)
        self.assertNotContains(self.client.get(RECEIPTS), INCOME)

    def test_the_receipts_list_is_back_to_one_row_per_close(self):
        response = self.client.get(RECEIPTS, {"periodo": "sempre"})
        self.assertContains(response, "<h2>Giornate")
        self.assertContains(response, "· Globo")  # con tutti i centri ogni riga dice di quale centro è
        self.assertEqual(len(response.context["closes"]), 6)

    def test_the_queries_do_not_grow_with_the_days(self):
        self.page()  # riscalda sessione e cache dei template
        with CaptureQueriesContext(connection) as few:
            self.page()
        for day in range(1, 16):
            close(date(2026, 11, day), "Tor Vergata", "100")
            close(date(2026, 11, day), "Globo", "100")
        with CaptureQueriesContext(connection) as many:
            self.page()
        self.assertEqual(len(many), len(few))

    def test_month_helpers(self):
        self.assertEqual(income_views.add_months(date(2026, 1, 1), -1), date(2025, 12, 1))
        self.assertEqual(income_views.add_months(date(2026, 11, 1), 2), date(2027, 1, 1))
