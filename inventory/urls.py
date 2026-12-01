from django.urls import path

from . import calendar_views, franchise_views, income_views, supply_views, views

app_name = "inventory"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("centro/<int:pk>/", views.store_dashboard, name="store"),
    path("chiusura/", views.ClosingView.as_view(), name="closing"),
    path("chiusura/<int:pk>/elimina/", views.closing_entry_delete, name="closing_delete"),
    path("scontrini/", views.ReceiptsView.as_view(), name="receipts"),
    path("scontrini/giornata/", views.CloseDayView.as_view(), name="close_day"),
    path("scontrini/incassi/", income_views.IncomeView.as_view(), name="income"),
    path("scontrini/leggi/", views.receipt_read, name="receipt_read"),
    path("scontrini/<int:pk>/foto/", views.receipt_photo, name="receipt_photo"),
    path("scontrini/<int:pk>/elimina/", views.close_delete, name="close_delete"),
    path("franchising/", franchise_views.FranchiseView.as_view(), name="franchise"),
    path("franchising/giornata/", franchise_views.FranchiseDayView.as_view(), name="franchise_day"),
    path("franchising/<int:pk>/foto/", franchise_views.franchise_photo, name="franchise_photo"),
    path("franchising/<int:pk>/elimina/", franchise_views.franchise_delete, name="franchise_delete"),
    path("risorse/", supply_views.SuppliesView.as_view(), name="supplies"),
    path("calendario/", calendar_views.CalendarView.as_view(), name="calendar"),
    path("calendario/giorno/", calendar_views.DayHoursView.as_view(), name="calendar_day"),
    path("calendario/dipendenti/", calendar_views.EmployeesView.as_view(), name="employees"),
    path("calendario/dipendenti/<int:pk>/modifica/", calendar_views.employee_edit, name="employee_edit"),
    path("calendario/dipendenti/<int:pk>/archivia/", calendar_views.employee_toggle, name="employee_toggle"),
    path("magazzino/", views.PackageListView.as_view(), name="list"),
    path("storico/", views.PackageListView.as_view(history=True), name="history"),
    path("nuovo/", views.PackageCreateView.as_view(), name="create"),
    path("lotti/", views.BatchListView.as_view(), name="batch_list"),
    path("lotti/nuovo/", views.BatchCreateView.as_view(), name="batch_create"),
    path("lotti/<int:pk>/modifica/", views.BatchUpdateView.as_view(), name="batch_update"),
    path("prezzo/", views.PriceUpdateView.as_view(), name="price"),
    path("pacco/<int:pk>/", views.PackageDetailView.as_view(), name="detail"),
    path("pacco/<int:pk>/modifica/", views.PackageUpdateView.as_view(), name="update"),
    path("pacco/<int:pk>/vendi/", views.PackageSellView.as_view(), name="sell"),
    path("pacco/<int:pk>/ripristina/", views.package_restore, name="restore"),
    path("pacco/<int:pk>/elimina/", views.PackageDeleteView.as_view(), name="delete"),
    path("pacco/<int:pk>/img/<str:kind>/", views.package_image, name="image"),
]
