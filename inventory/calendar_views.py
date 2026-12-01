"""Calendario: le ore lavorate dai dipendenti dei centri commerciali.

- Il mese a griglia, con le ore di ogni giorno, e sotto il riepilogo del mese per centro e per dipendente
  (totali calcolati dal database, mai a mano).
- Il giorno: per ogni dipendente del centro ore e minuti lavorati.
- I dipendenti: aggiungere, rinominare, archiviare chi non lavora più (e per i titolari spostarli di centro).

Chi vede cosa lo decide `Scope`: lo store manager ha solo il suo centro, qualunque cosa arrivi nella
richiesta; il titolare tutti i centri e li sceglie con ?centro=. Lo store manager inserisce e corregge
solo nel mese in corso; ogni correzione di ore già salvate resta segnalata. Chi è in franchising qui non entra.
"""
import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q, Sum
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from .forms import EmployeeForm, HoursForm
from .income_views import add_months, month_start
from .models import Employee
from .templatetags.hours import hm


def parse_day(raw, today):
    """Il giorno chiesto con ?data=AAAA-MM-GG; senza una data valida o nel futuro, oggi."""
    try:
        day = date.fromisoformat(str(raw))
    except ValueError:
        return today
    return min(day, today)


def place_query(scope, store, **params):
    """I parametri di un link: il centro solo per il titolare (lo store manager ha sempre il suo)."""
    if scope.is_owner and store is not None:
        params["centro"] = store.pk
    return f"?{urlencode(params)}" if params else ""


@dataclass
class Cell:
    day: date
    in_month: bool
    minutes: int = 0
    changed: int = 0
    url: str | None = None
    today: bool = False


@dataclass
class Row:
    employee: Employee
    minutes: int = 0
    days: int = 0
    changed: int = 0


@dataclass
class Section:
    store: object
    rows: list = field(default_factory=list)

    @property
    def minutes(self):
        return sum(row.minutes for row in self.rows)

    @property
    def changed(self):
        return sum(row.changed for row in self.rows)


class CalendarView(TemplateView):
    """Il mese: griglia dei giorni con le ore e riepilogo per centro e dipendente."""

    template_name = "inventory/calendar.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scope = self.request.scope
        today = timezone.localdate()
        store = scope.resolve_store(self.request.GET.get("centro"))  # None = tutti i centri (solo titolari)
        first = month_start(self.request.GET.get("mese"), today)
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        entries = scope.work_entries().filter(date__range=(first, last))
        if store is not None:
            entries = entries.filter(store=store)

        # I totali hanno nomi diversi dai campi (minutes, changed): con lo stesso nome il database li confonderebbe.
        corrections = Count("id", filter=Q(changed=True))
        per_day = {
            row["date"]: row
            for row in entries.values("date").annotate(total=Sum("minutes"), corrections=corrections).order_by()
        }
        day_url = reverse("inventory:calendar_day")
        weeks = []
        for week in calendar.Calendar().monthdatescalendar(first.year, first.month):
            cells = []
            for day in week:
                info = per_day.get(day, {})
                in_month = day.month == first.month
                url = f"{day_url}{place_query(scope, store, data=day.isoformat())}" if in_month and day <= today else None
                cells.append(Cell(day, in_month, info.get("total") or 0, info.get("corrections") or 0, url, in_month and day == today))
            weeks.append(cells)

        stores = [store] if store is not None else list(scope.stores())
        per_employee = {
            (row["store_id"], row["employee_id"]): row
            for row in entries.values("store_id", "employee_id")
            .annotate(total=Sum("minutes"), worked_days=Count("id", filter=Q(minutes__gt=0)), corrections=corrections)
            .order_by()
        }
        # Nel riepilogo: chi è in servizio nel centro (anche a 0 ore) e chi ha fatto ore lì nel mese.
        ids = {employee_id for _, employee_id in per_employee}
        people = scope.employees().filter(store__in=stores, active=True) | Employee.objects.filter(pk__in=ids)
        people = {person.pk: person for person in people.distinct()}
        sections = []
        for item in stores:
            keys = {pk for (store_id, pk) in per_employee if store_id == item.pk}
            keys |= {pk for pk, person in people.items() if person.store_id == item.pk and person.active}
            rows = []
            for pk in keys:
                row = per_employee.get((item.pk, pk), {})
                rows.append(Row(people[pk], row.get("total") or 0, row.get("worked_days") or 0, row.get("corrections") or 0))
            rows.sort(key=lambda row: row.employee.name.lower())
            sections.append(Section(item, rows))

        following = add_months(first, 1)
        context.update(
            store=store,
            stores=scope.stores(),
            first=first,
            previous=add_months(first, -1),
            following=following if following <= today else None,
            weeks=weeks,
            weekdays=["lun", "mar", "mer", "gio", "ven", "sab", "dom"],
            sections=sections,
            total_minutes=sum(section.minutes for section in sections),
            total_changed=sum(section.changed for section in sections),
            today_url=f"{day_url}{place_query(scope, store)}" if store is not None else None,
            employees_url=f"{reverse('inventory:employees')}{place_query(scope, store)}",
            can_edit_month=scope.is_owner or (first.year, first.month) == (today.year, today.month),
        )
        return context


class DayHoursView(TemplateView):
    """Le ore di un giorno in un centro: si vedono sempre, si scrivono solo se il giorno è modificabile."""

    template_name = "inventory/calendar_day.html"

    def setup_day(self):
        scope = self.request.scope
        self.today = timezone.localdate()
        self.day = parse_day(self.request.GET.get("data"), self.today)
        self.store = scope.resolve_store(self.request.GET.get("centro"))
        self.editable = scope.can_edit_hours(self.day)

    def form_for(self, data=None):
        scope = self.request.scope
        entries = {
            entry.employee_id: entry
            for entry in scope.work_entries().filter(store=self.store, date=self.day).select_related("updated_by")
        }
        employees = scope.employees().filter(Q(store=self.store, active=True) | Q(pk__in=entries.keys())).order_by("name")
        return HoursForm(data, employees=employees, entries=entries)

    def get(self, request, *args, **kwargs):
        self.setup_day()
        if self.store is None:
            return self.choose_store()
        return self.render_to_response(self.get_context_data(form=self.form_for()))

    def post(self, request, *args, **kwargs):
        self.setup_day()
        if self.store is None or not self.editable:
            raise PermissionDenied  # nessun centro scelto, o giorno che questo utente non può più correggere
        form = self.form_for(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        saved, corrected, total = form.save(self.store, self.day, request.user)
        label = date_format(self.day, "l j F").lower()
        text = f"Ore di {label} salvate: {saved} dipendent{'e' if saved == 1 else 'i'}, {hm(total)} in tutto."
        if corrected:
            text += f" {corrected} correzion{'e' if corrected == 1 else 'i'}: rest{'a' if corrected == 1 else 'ano'} segnalat{'a' if corrected == 1 else 'e'}."
        messages.success(request, text)
        scope = request.scope
        month = f"{self.day.year}-{self.day.month:02d}"
        return HttpResponseRedirect(f"{reverse('inventory:calendar')}{place_query(scope, self.store, mese=month)}")

    def choose_store(self):
        """Il titolare senza un centro scelto: i centri con le ore di quel giorno, per aprirne uno."""
        scope = self.request.scope
        totals = {
            row["store_id"]: row["total"]
            for row in scope.work_entries().filter(date=self.day).values("store_id").annotate(total=Sum("minutes")).order_by()
        }
        url = reverse("inventory:calendar_day")
        choices = [(item, totals.get(item.pk, 0), f"{url}{place_query(scope, item, data=self.day.isoformat())}") for item in scope.stores()]
        return render(self.request, "inventory/calendar_choose.html", {"day": self.day, "choices": choices})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scope = self.request.scope
        url = reverse("inventory:calendar_day")
        previous = self.day - timedelta(days=1)
        following = self.day + timedelta(days=1)
        context.update(
            day=self.day,
            store=self.store,
            editable=self.editable,
            previous_url=f"{url}{place_query(scope, self.store, data=previous.isoformat())}",
            following_url=f"{url}{place_query(scope, self.store, data=following.isoformat())}" if following <= self.today else None,
            month_url=f"{reverse('inventory:calendar')}{place_query(scope, self.store, mese=f'{self.day.year}-{self.day.month:02d}')}",
            employees_url=f"{reverse('inventory:employees')}{place_query(scope, self.store)}",
        )
        return context


class EmployeesView(TemplateView):
    """I dipendenti del centro (o, per il titolare, di tutti i centri) e il modulo per aggiungerne uno."""

    template_name = "inventory/employees.html"

    def form_for(self, data=None):
        scope = self.request.scope
        store = scope.resolve_store(self.request.GET.get("centro"))
        fixed = None if scope.is_owner else scope.store
        initial = {"store": store} if scope.is_owner and store else None
        return EmployeeForm(data, stores=scope.stores(), fixed_store=fixed, initial=initial)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scope = self.request.scope
        store = scope.resolve_store(self.request.GET.get("centro"))
        employees = scope.employees().select_related("store").order_by("store__name", "name")
        if store is not None:
            employees = employees.filter(store=store)
        employees = list(employees)
        context.update(
            store=store,
            stores=scope.stores(),
            active=[item for item in employees if item.active],
            archived=[item for item in employees if not item.active],
            form=kwargs.get("form") or self.form_for(),
            calendar_url=f"{reverse('inventory:calendar')}{place_query(scope, store)}",
        )
        return context

    def post(self, request, *args, **kwargs):
        form = self.form_for(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        employee = form.save()
        messages.success(request, f"{employee.name} aggiunto ai dipendenti di {employee.store.name}.")
        return HttpResponseRedirect(f"{reverse('inventory:employees')}{place_query(request.scope, employee.store)}")


def employee_edit(request, pk):
    """Rinomina un dipendente; il titolare può anche spostarlo in un altro centro (le ore fatte restano dove sono)."""
    scope = request.scope
    employee = get_object_or_404(scope.employees().select_related("store"), pk=pk)
    fixed = None if scope.is_owner else scope.store
    form = EmployeeForm(request.POST or None, instance=employee, stores=scope.stores(), fixed_store=fixed)
    if request.method == "POST" and form.is_valid():
        employee = form.save()
        messages.success(request, f"Dati di {employee.name} aggiornati.")
        return HttpResponseRedirect(f"{reverse('inventory:employees')}{place_query(scope, employee.store)}")
    return render(request, "inventory/employee_form.html", {"form": form, "employee": employee})


@require_POST
def employee_toggle(request, pk):
    """Archivia chi non lavora più (sparisce dall'inserimento, le ore restano nei riepiloghi) o lo riattiva."""
    scope = request.scope
    employee = get_object_or_404(scope.employees().select_related("store"), pk=pk)
    employee.active = not employee.active
    employee.save(update_fields=["active"])
    if employee.active:
        messages.success(request, f"{employee.name} è di nuovo in servizio.")
    else:
        messages.success(request, f"{employee.name} archiviato: non compare più nelle ore da inserire, le sue ore restano.")
    return HttpResponseRedirect(f"{reverse('inventory:employees')}{place_query(scope, employee.store)}")
