"""Incassi di tutti i centri commerciali, giorno per giorno e mese per mese (solo titolari).

L'incasso di una giornata di un centro è la sua chiusura: scontrini più Yakuza. Qui le chiusure si
sommano tra i centri: per ogni giorno del mese scelto, per ogni centro nel mese e per gli ultimi 12 mesi.
Niente si scrive a mano: tutto viene dalle chiusure, e le somme le fa il database.
I punti in franchising sono a parte (sezione Franchising) e non entrano in questi totali.
"""
import calendar
from dataclasses import dataclass
from datetime import date

from django.core.exceptions import PermissionDenied
from django.db.models import Count, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone
from django.views.generic import TemplateView

from . import averages
from .stats import ZERO
from .views import ReceiptsView

MONTHS_BACK = 12  # mesi nel riepilogo «ultimi mesi», compreso quello in corso


def month_start(raw, today):
    """Il primo giorno del mese chiesto con ?mese=AAAA-MM; senza una scelta valida, il mese in corso."""
    try:
        year, month = (int(part) for part in str(raw).split("-"))
        chosen = date(year, month, 1)
    except (TypeError, ValueError):
        return today.replace(day=1)
    if chosen > today.replace(day=1) or chosen.year < 2000:
        return today.replace(day=1)
    return chosen


def add_months(day, months):
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


@dataclass
class Total:
    receipts: object = ZERO
    yakuza: object = ZERO
    days: int = 0

    @property
    def total(self):
        return self.receipts + self.yakuza


class IncomeView(TemplateView):
    template_name = "inventory/income.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scope = self.request.scope
        if not scope.is_owner:
            raise PermissionDenied  # gli incassi di tutti i centri sono solo per i titolari
        today = timezone.localdate()
        first = month_start(self.request.GET.get("mese"), today)
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        stores = list(scope.stores())
        in_month = scope.closes().filter(date__range=(first, last))

        totals = sums(in_month.values("store_id"))
        by_store = [(store, totals.get(store.pk, Total())) for store in stores]
        month = Total(
            receipts=sum((item.receipts for item in totals.values()), ZERO),
            yakuza=sum((item.yakuza for item in totals.values()), ZERO),
            days=in_month.values("date").distinct().count(),
        )

        since = add_months(today.replace(day=1), -(MONTHS_BACK - 1))
        recent = scope.closes().filter(date__gte=since).annotate(month=TruncMonth("date"))
        by_month = sums(recent.values("month"), key="month")
        months = [(start, by_month.get(start, Total())) for start in (add_months(since, i) for i in range(MONTHS_BACK))]
        months.reverse()

        groups = averages.day_groups(in_month, stores)
        for group in groups:
            ReceiptsView.with_links(group.closes, scope)

        context.update(
            first=first,
            previous=add_months(first, -1),
            following=add_months(first, 1) if add_months(first, 1) <= today else None,
            is_current=first == today.replace(day=1),
            month=month,
            by_store=by_store,
            day_groups=groups,
            months=months,
            stores_count=len(stores),
        )
        return context


def sums(rows, key="store_id"):
    """{chiave: Total} dalle chiusure raggruppate per `key` (un centro o un mese): somme fatte dal database."""
    result = {}
    for row in rows.annotate(receipts=Sum("receipts_total"), yakuza=Sum("yakuza_cash"), days=Count("id")).order_by():
        value = row[key]
        if hasattr(value, "date") and callable(value.date):
            value = value.date()
        result[value] = Total(receipts=row["receipts"] or ZERO, yakuza=row["yakuza"] or ZERO, days=row["days"])
    return result
