"""Calendario: dipendenti e ore lavorate.

Regole controllate qui:
- lo store manager vede e tocca solo i dipendenti e le ore del suo centro, qualunque cosa chieda;
- inserisce e corregge le ore solo nel mese in corso (mai nei giorni futuri); il titolare anche prima;
- ogni correzione di ore già salvate resta segnalata con il valore inserito la prima volta;
- i totali del mese (dal primo all'ultimo giorno) li calcola il database, per centro e per dipendente;
- chi è in franchising e chi non è entrato non vedono niente.
"""
from datetime import date
from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ..models import Employee, Franchise, Profile, WorkEntry
from ..templatetags.hours import hm
from .helpers import TEMP_MEDIA, make_user, store

TODAY = date(2026, 11, 18)
CALENDAR = reverse("inventory:calendar")
DAY = reverse("inventory:calendar_day")
EMPLOYEES = reverse("inventory:employees")


def entry(employee, day, minutes, **extra):
    values = {"first_minutes": minutes, **extra}
    return WorkEntry.objects.create(employee=employee, store=employee.store, date=day, minutes=minutes, **values)


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class CalendarCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("tom", Profile.Role.OWNER)
        cls.manager = make_user("mario", Profile.Role.MANAGER, "Milanofiori")
        cls.other_manager = make_user("gigi", Profile.Role.MANAGER, "Globo")
        cls.luca = Employee.objects.create(name="Luca Bianchi", store=store("Milanofiori"))
        cls.sara = Employee.objects.create(name="Sara Verdi", store=store("Milanofiori"))
        cls.giulia = Employee.objects.create(name="Giulia Russo", store=store("Globo"))

    def setUp(self):
        # Oggi è il 18 novembre 2026 per tutti i test (anche per le sottoclassi).
        patcher = mock.patch("django.utils.timezone.localdate", return_value=TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.manager)

    def save_day(self, values, **params):
        return self.client.post(DAY + ("?" + "&".join(f"{k}={v}" for k, v in params.items()) if params else ""), values)

    def messages(self, response):
        return [str(m) for m in response.context["messages"]]


class EmployeeTests(CalendarCase):
    def test_a_manager_adds_to_the_own_center_only(self):
        response = self.client.post(EMPLOYEES, {"name": "  paolo   gallo ", "store": store("Globo").pk})
        self.assertEqual(response.status_code, 302)
        paolo = Employee.objects.get(name="paolo gallo")
        self.assertEqual(paolo.store, store("Milanofiori"))  # il centro che arriva dal modulo non conta
        self.assertTrue(paolo.active)
        self.assertNotContains(self.client.get(EMPLOYEES), 'name="store"')

    def test_names_are_unique_in_a_center_ignoring_case(self):
        response = self.client.post(EMPLOYEES, {"name": "luca BIANCHI"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("C'è già un dipendente con questo nome in Milanofiori.", response.context["form"].errors["name"])
        self.sara.active = False
        self.sara.save()
        response = self.client.post(EMPLOYEES, {"name": "Sara Verdi"})
        self.assertIn("riattivalo", response.context["form"].errors["name"][0])
        # lo stesso nome in un altro centro va bene
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(EMPLOYEES, {"name": "Luca Bianchi", "store": store("Globo").pk}).status_code, 302)

    def test_an_owner_chooses_the_center(self):
        self.client.force_login(self.owner)
        response = self.client.post(EMPLOYEES, {"name": "Marta Greco"})
        self.assertIn("store", response.context["form"].errors)
        self.client.post(EMPLOYEES, {"name": "Marta Greco", "store": store("Tor Vergata").pk})
        self.assertEqual(Employee.objects.get(name="Marta Greco").store, store("Tor Vergata"))

    def test_a_manager_never_sees_or_touches_another_center(self):
        page = self.client.get(EMPLOYEES, {"centro": store("Globo").pk})
        self.assertContains(page, "Luca Bianchi")
        self.assertNotContains(page, "Giulia Russo")
        edit = reverse("inventory:employee_edit", args=[self.giulia.pk])
        toggle = reverse("inventory:employee_toggle", args=[self.giulia.pk])
        self.assertEqual(self.client.get(edit).status_code, 404)
        self.assertEqual(self.client.post(edit, {"name": "X"}).status_code, 404)
        self.assertEqual(self.client.post(toggle).status_code, 404)
        self.giulia.refresh_from_db()
        self.assertEqual((self.giulia.name, self.giulia.active), ("Giulia Russo", True))

    def test_archive_and_restore(self):
        toggle = reverse("inventory:employee_toggle", args=[self.sara.pk])
        self.assertEqual(self.client.get(toggle).status_code, 405)  # solo con il pulsante (POST)
        self.client.post(toggle)
        self.sara.refresh_from_db()
        self.assertFalse(self.sara.active)
        page = self.client.get(EMPLOYEES)
        self.assertEqual([e.name for e in page.context["archived"]], ["Sara Verdi"])
        self.assertNotContains(self.client.get(DAY), "Sara Verdi")  # non compare più nelle ore da inserire
        self.client.post(toggle)
        self.sara.refresh_from_db()
        self.assertTrue(self.sara.active)

    def test_a_manager_renames_but_cannot_move(self):
        edit = reverse("inventory:employee_edit", args=[self.luca.pk])
        self.client.post(edit, {"name": "Luca Bianchi Rossi", "store": store("Globo").pk})
        self.luca.refresh_from_db()
        self.assertEqual((self.luca.name, self.luca.store), ("Luca Bianchi Rossi", store("Milanofiori")))

    def test_an_owner_moves_and_past_hours_stay_where_they_were_done(self):
        entry(self.luca, date(2026, 11, 3), 480)
        self.client.force_login(self.owner)
        edit = reverse("inventory:employee_edit", args=[self.luca.pk])
        self.client.post(edit, {"name": "Luca Bianchi", "store": store("Globo").pk})
        self.luca.refresh_from_db()
        self.assertEqual(self.luca.store, store("Globo"))
        self.assertEqual(WorkEntry.objects.get().store, store("Milanofiori"))
        section = {s.store.name: s for s in self.client.get(CALENDAR).context["sections"]}
        self.assertEqual(section["Milanofiori"].minutes, 480)
        self.assertContains(self.client.get(CALENDAR, {"centro": store("Milanofiori").pk}), "ora in un altro centro")


class HoursTests(CalendarCase):
    def test_saving_the_hours_of_today(self):
        response = self.save_day({f"h_{self.luca.pk}": "7", f"m_{self.luca.pk}": "30", f"h_{self.sara.pk}": "", f"m_{self.sara.pk}": ""})
        self.assertRedirects(response, f"{CALENDAR}?mese=2026-11", fetch_redirect_response=False)
        saved = WorkEntry.objects.get()
        self.assertEqual(
            (saved.employee, saved.store, saved.date, saved.minutes, saved.first_minutes, saved.changed, saved.created_by),
            (self.luca, store("Milanofiori"), TODAY, 450, 450, False, self.manager),
        )
        response = self.client.get(f"{CALENDAR}?mese=2026-11")
        self.assertIn("Ore di mercoledì 18 novembre salvate: 1 dipendente, 7:30 in tutto.", self.messages(response))

    def test_a_correction_is_flagged_with_the_first_value(self):
        self.save_day({f"h_{self.luca.pk}": "7", f"m_{self.luca.pk}": "30"})
        self.save_day({f"h_{self.luca.pk}": "7", f"m_{self.luca.pk}": "30"})  # uguale: niente da segnalare
        self.assertFalse(WorkEntry.objects.get().changed)
        response = self.client.post(DAY, {f"h_{self.luca.pk}": "6", f"m_{self.luca.pk}": "0"}, follow=True)
        fixed = WorkEntry.objects.get()
        self.assertEqual((fixed.minutes, fixed.first_minutes, fixed.changed, fixed.updated_by), (360, 450, True, self.manager))
        self.assertIn("Ore di mercoledì 18 novembre salvate: 1 dipendente, 6:00 in tutto. 1 correzione: resta segnalata.", self.messages(response))
        page = self.client.get(DAY)
        self.assertContains(page, "Corretta: prima 7:30")
        self.assertContains(page, "mario")

    def test_emptying_a_saved_row_means_zero_and_stays_flagged(self):
        entry(self.luca, TODAY, 480)
        self.save_day({f"h_{self.luca.pk}": "", f"m_{self.luca.pk}": ""})
        cleared = WorkEntry.objects.get()
        self.assertEqual((cleared.minutes, cleared.first_minutes, cleared.changed), (0, 480, True))

    def test_bad_values_save_nothing(self):
        cases = [
            ({f"h_{self.luca.pk}": "25"}, f"h_{self.luca.pk}"),
            ({f"h_{self.luca.pk}": "24", f"m_{self.luca.pk}": "30"}, f"h_{self.luca.pk}"),
            ({f"m_{self.luca.pk}": "60"}, f"m_{self.luca.pk}"),
            ({f"h_{self.luca.pk}": "-1"}, f"h_{self.luca.pk}"),
            ({f"h_{self.luca.pk}": "sette"}, f"h_{self.luca.pk}"),
        ]
        for data, field in cases:
            with self.subTest(data=data):
                response = self.save_day({**data, f"h_{self.sara.pk}": "8"})
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context["form"].errors)
                self.assertFalse(WorkEntry.objects.exists())
        self.assertIn("Al massimo 24 ore in un giorno.", self.save_day({f"h_{self.luca.pk}": "24", f"m_{self.luca.pk}": "1"}).context["form"].errors[f"h_{self.luca.pk}"])
        self.assertEqual(self.save_day({f"h_{self.luca.pk}": "24"}).status_code, 302)  # 24 ore esatte vanno bene

    def test_a_manager_edits_only_the_current_month(self):
        self.assertEqual(self.save_day({f"h_{self.luca.pk}": "5"}, data="2026-11-01").status_code, 302)
        self.assertEqual(WorkEntry.objects.get().date, date(2026, 11, 1))
        self.assertEqual(self.save_day({f"h_{self.luca.pk}": "5"}, data="2026-10-31").status_code, 403)
        page = self.client.get(DAY, {"data": "2026-10-31"})
        self.assertContains(page, "Questo giorno non si può più modificare")
        self.assertNotContains(page, f'name="h_{self.luca.pk}"')
        self.assertEqual(WorkEntry.objects.count(), 1)

    def test_the_future_is_never_editable(self):
        self.save_day({f"h_{self.luca.pk}": "5"}, data="2026-11-25")
        self.assertEqual(WorkEntry.objects.get().date, TODAY)  # un giorno futuro diventa oggi
        self.assertIsNone(self.client.get(DAY).context["following_url"])

    def test_owners_edit_past_months_too(self):
        self.client.force_login(self.owner)
        response = self.save_day({f"h_{self.luca.pk}": "6"}, data="2026-10-31", centro=store("Milanofiori").pk)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(WorkEntry.objects.get().date, date(2026, 10, 31))

    def test_a_manager_cannot_write_hours_for_another_center(self):
        response = self.save_day({f"h_{self.giulia.pk}": "8", f"h_{self.luca.pk}": "4"}, centro=store("Globo").pk)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(WorkEntry.objects.values_list("employee__name", "store__name")), [("Luca Bianchi", "Milanofiori")])
        self.assertNotContains(self.client.get(DAY, {"centro": store("Globo").pk}), "Giulia Russo")

    def test_archived_people_with_hours_that_day_still_show(self):
        entry(self.sara, TODAY, 300)
        self.sara.active = False
        self.sara.save()
        self.assertContains(self.client.get(DAY), "Sara Verdi")
        self.assertNotContains(self.client.get(DAY, {"data": "2026-11-17"}), "Sara Verdi")

    def test_an_owner_first_picks_the_center(self):
        self.client.force_login(self.owner)
        page = self.client.get(DAY)
        self.assertTemplateUsed(page, "inventory/calendar_choose.html")
        self.assertContains(page, f"centro={store('Globo').pk}")
        self.assertEqual(self.save_day({f"h_{self.luca.pk}": "8"}).status_code, 403)
        self.assertFalse(WorkEntry.objects.exists())


class MonthTests(CalendarCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        entry(cls.luca, date(2026, 11, 1), 480)
        entry(cls.luca, date(2026, 11, 2), 450, first_minutes=480, changed=True)
        entry(cls.sara, date(2026, 11, 2), 300)
        entry(cls.luca, date(2026, 11, 3), 0, first_minutes=240, changed=True)  # azzerata: non conta come giorno
        entry(cls.luca, date(2026, 10, 31), 600)  # fuori dal mese
        entry(cls.giulia, date(2026, 11, 2), 420)
        cls.paolo = Employee.objects.create(name="Paolo Gallo", store=store("Milanofiori"))  # nessuna ora

    def section(self, response, name):
        return {s.store.name: s for s in response.context["sections"]}[name]

    def test_the_month_summary_per_employee(self):
        response = self.client.get(CALENDAR)
        rows = {row.employee.name: row for row in self.section(response, "Milanofiori").rows}
        self.assertEqual((rows["Luca Bianchi"].minutes, rows["Luca Bianchi"].days, rows["Luca Bianchi"].changed), (930, 2, 2))
        self.assertEqual((rows["Sara Verdi"].minutes, rows["Sara Verdi"].days), (300, 1))
        self.assertEqual((rows["Paolo Gallo"].minutes, rows["Paolo Gallo"].days), (0, 0))  # in servizio, anche a zero
        self.assertEqual(self.section(response, "Milanofiori").minutes, 1230)
        self.assertContains(response, "15:30")  # Luca: 8:00 + 7:30
        self.assertContains(response, "20:30 ore")  # totale del centro

    def test_the_grid_shows_each_day_and_the_corrections(self):
        cells = {cell.day: cell for week in self.client.get(CALENDAR).context["weeks"] for cell in week}
        self.assertEqual((cells[date(2026, 11, 2)].minutes, cells[date(2026, 11, 2)].changed), (750, 1))
        self.assertEqual(cells[date(2026, 11, 1)].minutes, 480)
        self.assertEqual(cells[date(2026, 10, 31)].minutes, 0)  # il 31 ottobre è nella griglia ma fuori dal mese
        self.assertFalse(cells[date(2026, 10, 31)].in_month)
        self.assertIsNone(cells[date(2026, 11, 19)].url)  # domani: niente link
        self.assertTrue(cells[TODAY].today)

    def test_months_are_calendar_months(self):
        october = self.client.get(CALENDAR, {"mese": "2026-10"})
        self.assertEqual(self.section(october, "Milanofiori").minutes, 600)
        self.assertEqual(october.context["following"], date(2026, 11, 1))
        self.assertIsNone(self.client.get(CALENDAR).context["following"])
        self.assertEqual(self.client.get(CALENDAR, {"mese": "2027-01"}).context["first"], date(2026, 11, 1))

    def test_a_manager_sees_only_the_own_center(self):
        for params in ({}, {"centro": store("Globo").pk}):
            with self.subTest(params=params):
                response = self.client.get(CALENDAR, params)
                self.assertEqual([s.store.name for s in response.context["sections"]], ["Milanofiori"])
                self.assertNotContains(response, "Giulia Russo")
                cells = {cell.day: cell for week in response.context["weeks"] for cell in week}
                self.assertEqual(cells[date(2026, 11, 2)].minutes, 750)  # senza le 7 ore di Globo

    def test_owners_see_every_center_and_the_grand_total(self):
        self.client.force_login(self.owner)
        response = self.client.get(CALENDAR)
        self.assertEqual({s.store.name for s in response.context["sections"]}, {"Globo", "Milanofiori", "Tor Vergata"})
        self.assertEqual(response.context["total_minutes"], 1650)
        self.assertContains(response, "27:30 ore")
        one = self.client.get(CALENDAR, {"centro": store("Globo").pk})
        self.assertEqual([s.store.name for s in one.context["sections"]], ["Globo"])

    def test_archived_people_keep_their_hours_in_the_summary(self):
        self.sara.active = False
        self.sara.save()
        response = self.client.get(CALENDAR)
        self.assertIn("Sara Verdi", [row.employee.name for row in self.section(response, "Milanofiori").rows])
        self.assertContains(response, "archiviato")

    def test_the_queries_do_not_grow_with_people_and_days(self):
        self.client.get(CALENDAR)
        with CaptureQueriesContext(connection) as few:
            self.client.get(CALENDAR)
        for number in range(8):
            person = Employee.objects.create(name=f"Persona {number}", store=store("Milanofiori"))
            for day in range(1, 18):
                entry(person, date(2026, 11, day), 420)
        with CaptureQueriesContext(connection) as many:
            self.client.get(CALENDAR)
        self.assertEqual(len(many), len(few))


class AccessTests(CalendarCase):
    URLS = [CALENDAR, DAY, EMPLOYEES]

    def test_franchise_users_and_strangers_stay_out(self):
        napoli = Franchise.objects.create(name="Punto Napoli", city="Napoli")
        anna = make_user("anna")
        Profile.objects.create(user=anna, role=Profile.Role.FRANCHISE, franchise=napoli)
        self.client.force_login(anna)
        for url in self.URLS + [reverse("inventory:employee_edit", args=[self.luca.pk])]:
            with self.subTest(url=url):
                self.assertRedirects(self.client.get(url), reverse("inventory:franchise"), fetch_redirect_response=False)
        self.assertEqual(self.client.post(DAY, {f"h_{self.luca.pk}": "8"}).status_code, 302)
        self.assertFalse(WorkEntry.objects.exists())
        self.client.logout()
        for url in self.URLS:
            self.assertEqual(self.client.get(url).status_code, 302)

    def test_the_bottom_menu_has_the_calendar(self):
        self.assertContains(self.client.get(CALENDAR), f'href="{CALENDAR}" aria-current="page"')
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("inventory:dashboard")), f'href="{CALENDAR}"')

    def test_a_correction_from_the_admin_is_flagged_too(self):
        from django.contrib.auth import get_user_model
        saved = entry(self.luca, TODAY, 480)
        admin = get_user_model().objects.create_superuser("admin", password="una-password-lunga-123")
        self.client.force_login(admin)
        url = reverse("admin:inventory_workentry_change", args=[saved.pk])
        data = {"employee": self.luca.pk, "store": store("Milanofiori").pk, "date": "2026-11-18", "minutes": 420}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        saved.refresh_from_db()
        self.assertEqual((saved.minutes, saved.first_minutes, saved.changed, saved.updated_by), (420, 480, True, admin))

    def test_hours_format(self):
        self.assertEqual([hm(0), hm(450), hm(1440), hm(None), hm(65)], ["0:00", "7:30", "24:00", "0:00", "1:05"])
