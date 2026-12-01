from datetime import date
from decimal import Decimal

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import ocr
from .images import process_receipt, process_upload
from .models import MAX_DAY_MINUTES, Batch, DayClose, Employee, FranchiseDay, Package, ShopSettings, Store, SupplyStatus, WorkEntry

TOLERANCE_CHOICES = [
    (0, "Peso esatto"),
    (25, "± 25 g"),
    (50, "± 50 g"),
    (100, "± 100 g"),
    (250, "± 250 g"),
    (500, "± 500 g"),
]
DEFAULT_TOLERANCE_G = 50

MONEY_WIDGET_ATTRS = {"inputmode": "decimal", "placeholder": "0,00", "autocomplete": "off"}

# Il prezzo di vendita si può scrivere a mano (sconti, prezzi concordati), ma entro limiti ragionevoli:
# un errore di battitura come 5000 al posto di 50 non deve finire nel fatturato.
MAX_SALE_PRICE = Decimal("9999.99")


def check_sale_price(value):
    if value is not None and not Decimal("0") <= value <= MAX_SALE_PRICE:
        raise ValidationError("Il prezzo deve essere tra 0 e 9999,99 €.")
    return value


class PackageForm(forms.ModelForm):
    """Registra o modifica un pacco di un centro. Foto e lotto sono facoltativi.

    Su un pacco già venduto peso e premium non si toccano: il prezzo è già stato fissato
    (per correggere il peso si rimette il pacco in magazzino).
    """

    class Meta:
        model = Package
        fields = ["photo", "weight_kg", "premium", "batch", "notes"]
        localized_fields = ["weight_kg"]
        labels = {"photo": "Foto del pacco (facoltativa)", "batch": "Lotto (facoltativo)"}
        widgets = {
            # "capture" apre direttamente la fotocamera posteriore sul telefono.
            "photo": forms.FileInput(attrs={"accept": "image/*", "capture": "environment"}),
            "weight_kg": forms.TextInput(
                attrs={"inputmode": "decimal", "placeholder": "0,000", "autocomplete": "off"}
            ),
            "notes": forms.TextInput(
                attrs={"placeholder": "Es. scatola Amazon, etichetta rovinata", "autocomplete": "off"}
            ),
        }
        help_texts = {"notes": "Facoltative."}

    def __init__(self, *args, store, **kwargs):
        super().__init__(*args, **kwargs)
        # Si può scegliere solo tra i lotti del centro del pacco.
        self.fields["batch"].queryset = Batch.objects.filter(store=store)
        self.fields["batch"].empty_label = "Nessun lotto"
        if self.instance.is_sold:
            del self.fields["weight_kg"]
            del self.fields["premium"]
        self._images = None
        # Vanno ricordati qui: durante la validazione ModelForm sostituisce già
        # instance.photo con il nuovo file, e i vecchi nomi andrebbero persi.
        self._old_files = []
        if self.instance.pk:
            self._old_files = [
                (f.storage, f.name) for f in (self.instance.photo, self.instance.thumb) if f and f.name
            ]

    def clean_photo(self):
        photo = self.cleaned_data["photo"]
        # Su modifica senza nuova foto arriva il file già salvato: niente da rielaborare.
        if isinstance(photo, UploadedFile):
            limit = settings.MAX_UPLOAD_MB
            if photo.size > limit * 1024 * 1024:
                raise ValidationError(f"La foto supera {limit} MB. Riducila o scattala di nuovo.")
            self._images = process_upload(photo)
        return photo

    def save(self, commit=True):
        package = super().save(commit=False)

        replaced = []
        if self._images:
            photo, thumb = self._images
            package.photo.save("foto.jpg", photo, save=False)
            package.thumb.save("miniatura.jpg", thumb, save=False)
            replaced = self._old_files

        if commit:
            package.save()
            for storage, file_name in replaced:
                storage.delete(file_name)
        return package


class BatchForm(forms.ModelForm):
    expected_count = forms.IntegerField(
        label="Numero di pacchi del lotto (se lo sai)",
        help_text=(
            "Serve a vedere a che punto sei. Se non lo sai ancora, lascialo vuoto: "
            "puoi indicarlo o cambiarlo quando vuoi, anche mentre registri."
        ),
        required=False,
        min_value=1,
        max_value=2000,
        widget=forms.NumberInput(attrs={"inputmode": "numeric", "placeholder": "Es. 10, oppure vuoto"}),
    )

    def __init__(self, *args, store, **kwargs):
        super().__init__(*args, **kwargs)
        self.store = store

    class Meta:
        model = Batch
        fields = ["name", "expected_count"]
        labels = {"name": "Nome del lotto"}
        widgets = {"name": forms.TextInput(attrs={"placeholder": "Es. Lotto 1", "autocomplete": "off"})}

    def clean_expected_count(self):
        # Vuoto = "non lo so ancora": si salva 0, che l'app tratta come totale non indicato.
        value = self.cleaned_data.get("expected_count") or 0
        if value and self.instance.pk:
            registered = self.instance.packages.count()
            if value < registered:
                raise ValidationError(
                    f"Hai già registrato {registered} pacchi in questo lotto: il totale non può essere più basso."
                )
        return value

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        # Il nome è unico dentro il centro: un altro centro può avere lo stesso «Lotto 1».
        duplicates = Batch.objects.filter(store=self.store, name__iexact=name).exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise ValidationError("In questo centro esiste già un lotto con questo nome.")
        return name


class SaleForm(forms.ModelForm):
    """Conferma della vendita dal magazzino.

    Il prezzo parte da quello delle regole (peso, premium, pacco piccolo) ma chi vende può
    scriverne un altro: uno sconto, un prezzo concordato.
    """

    class Meta:
        model = Package
        fields = ["sold_price", "payment"]
        labels = {"sold_price": "Prezzo di vendita", "payment": "Pagamento"}
        localized_fields = ["sold_price"]
        widgets = {"sold_price": forms.TextInput(attrs=MONEY_WIDGET_ATTRS), "payment": forms.RadioSelect}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["sold_price"].required = True

    def clean_sold_price(self):
        return check_sale_price(self.cleaned_data["sold_price"])


class ClosingEntryForm(forms.Form):
    """Un pacco venduto, inserito a fine giornata: peso, premium, pagamento e (se serve) il prezzo."""

    weight_kg = forms.DecimalField(
        label="Peso",
        min_value=Decimal("0.001"),
        max_value=Decimal("1000"),
        max_digits=7,
        decimal_places=3,
        localize=True,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "0,000", "autocomplete": "off"}),
    )
    premium = forms.BooleanField(label="Pacco premium", required=False)
    payment = forms.ChoiceField(
        label="Pagamento",
        choices=Package.Payment.choices,
        initial=Package.Payment.CASH,
        widget=forms.RadioSelect,
    )
    # Vuoto = prezzo calcolato dalle regole. Il browser lo precompila e lo aggiorna da solo.
    price = forms.DecimalField(
        label="Prezzo",
        required=False,
        max_digits=7,
        decimal_places=2,
        localize=True,
        widget=forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
    )

    def clean_price(self):
        return check_sale_price(self.cleaned_data["price"])


MAX_CLOSE_AMOUNT = Decimal("9999999.99")


# Una giornata più vecchia di così è quasi certamente un anno sbagliato (0202, 2002…).
EARLIEST_CLOSE_DAY = date(2020, 1, 1)


class CloseDayForm(forms.Form):
    """La chiusura di una giornata: scontrini battuti (scritti o letti dalla foto), come si dividono tra
    contanti e carta, e l'eccesso cassa. Lo Yakuza non si scrive: lo calcola il modello (eccesso cassa meno
    contanti dello scontrino), per questo con un eccesso cassa servono anche i contanti.

    L'importo degli scontrini si può scrivere, oppure lasciare vuoto con la foto dello scontrino: allora
    lo si legge dalla foto (se la lettura è disponibile). Quello che resta salvato è sempre l'importo
    confermato da chi chiude; `detected_total` conserva ciò che era stato letto, per vedere le correzioni.

    `day` serve solo al titolare che aggiunge una giornata: la sceglie qui, dentro al modulo, così il giorno
    che vede è quello che viene salvato. Se usarlo (e come controllarlo) lo decide la vista.
    """

    day = forms.DateField(
        label="Giornata dello scontrino",
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    receipts_total = forms.DecimalField(
        label="Totale degli scontrini (€)",
        required=False,
        min_value=Decimal("0"),
        max_value=MAX_CLOSE_AMOUNT,
        max_digits=10,
        decimal_places=2,
        localize=True,
        widget=forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
    )
    cash_total = forms.DecimalField(
        label="Contanti dello scontrino (€)",
        required=False,
        min_value=Decimal("0"),
        max_value=MAX_CLOSE_AMOUNT,
        max_digits=10,
        decimal_places=2,
        localize=True,
        widget=forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
    )
    card_total = forms.DecimalField(
        label="Carta dello scontrino (€)",
        required=False,
        min_value=Decimal("0"),
        max_value=MAX_CLOSE_AMOUNT,
        max_digits=10,
        decimal_places=2,
        localize=True,
        widget=forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
    )
    cash_excess = forms.DecimalField(
        label="Totale contanti presenti in cassa (escluso fondo cassa)",
        required=False,
        min_value=Decimal("0"),
        max_value=MAX_CLOSE_AMOUNT,
        max_digits=10,
        decimal_places=2,
        localize=True,
        widget=forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
    )
    photo = forms.FileField(
        label="Foto dello scontrino (facoltativa)",
        required=False,
        # "capture" apre direttamente la fotocamera posteriore sul telefono. Il modulo ha anche un secondo
        # campo con lo stesso nome e senza "capture" (Scegli dalla galleria): arriva qui allo stesso modo.
        widget=forms.FileInput(attrs={"accept": "image/*", "capture": "environment", "data-photo-input": True}),
    )
    remove_photo = forms.BooleanField(label="Togli la foto", required=False)
    reading_token = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["day"].widget.attrs.update(min=EARLIEST_CLOSE_DAY.isoformat(), max=timezone.localdate().isoformat())
        self._receipt = None  # la foto nuova, già ricodificata (ContentFile JPEG)
        self.detected = None  # importo letto dalla nuova foto
        self.filled_from_photo = False  # l'importo è stato preso dalla foto perché non era scritto

    def clean_photo(self):
        photo = self.cleaned_data.get("photo")
        if isinstance(photo, UploadedFile):
            limit = settings.MAX_UPLOAD_MB
            if photo.size > limit * 1024 * 1024:
                raise ValidationError(f"La foto supera {limit} MB. Riducila o scattala di nuovo.")
            self._receipt = process_receipt(photo)
        return photo

    def _reading(self, data, token):
        """Cosa dice la foto: dal gettone di una lettura già fatta su questa stessa foto, o leggendola ora."""
        if token:
            valid, reading = ocr.verify_reading(token, self.user.pk, data)
            if valid:
                return reading
        return ocr.read_total(data)

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        if self._receipt is not None:
            data = self._receipt.read()
            self._receipt.seek(0)
            reading = self._reading(data, cleaned.get("reading_token"))
            self.detected = reading.amount if reading else None
            if cleaned.get("receipts_total") is None and reading:
                cleaned["receipts_total"] = reading.amount
                self.filled_from_photo = True
        if cleaned.get("receipts_total") is None:
            if self._receipt is not None and ocr.available():
                message = "Non riesco a leggere l'importo dalla foto: scrivilo a mano."
            else:
                message = "Scrivi il totale degli scontrini."
            self.add_error("receipts_total", message)
        cleaned["cash_excess"] = cleaned.get("cash_excess") or Decimal("0.00")
        if cleaned["cash_excess"] and cleaned.get("cash_total") is None:
            # Senza i contanti dello scontrino lo Yakuza sarebbe tutto l'eccesso: quei contanti conterebbero due volte.
            self.add_error("cash_total", "Scrivi i contanti dello scontrino (anche 0): si tolgono dai contanti presenti in cassa.")
        return cleaned

    def save(self, store, day):
        """Salva (o aggiorna) la chiusura di quel centro e giorno; ritorna l'oggetto DayClose."""
        return self.save_day(DayClose, {"store": store, "date": day})

    def extra_values(self):
        """Altri campi da salvare sulla giornata (le sottoclassi ne aggiungono)."""
        return {}

    def save_day(self, model, lookup):
        """Salva (o aggiorna) la giornata `model` individuata da `lookup` (centro o punto, e giorno)."""
        data = self.cleaned_data
        for attempt in (1, 2):
            close = model.objects.filter(**lookup).first() or model(**lookup)
            old = [(close.photo.storage, close.photo.name)] if close.photo else []
            close.receipts_total = data["receipts_total"]
            close.cash_total = data.get("cash_total")
            close.card_total = data.get("card_total")
            close.cash_excess = data["cash_excess"]  # lo Yakuza lo ricalcola il modello al salvataggio
            for name, value in self.extra_values().items():
                setattr(close, name, value)
            close.closed_by = self.user
            replaced = []
            if self._receipt is not None:
                close.photo.save("scontrino.jpg", self._receipt, save=False)
                close.detected_total = self.detected
                replaced = old
            elif data["remove_photo"] and close.photo:
                close.photo = ""
                close.detected_total = None
                replaced = old
            try:
                with transaction.atomic():
                    close.save()
            except IntegrityError:
                # Due invii quasi insieme: l'altro ha già creato la riga. Il file nuovo non serve più; si riprova una volta.
                if close.photo and self._receipt is not None:
                    close.photo.storage.delete(close.photo.name)
                    self._receipt.seek(0)
                if attempt == 2:
                    raise
                continue
            for storage, name in replaced:
                transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))
            return close


class FranchiseDayForm(CloseDayForm):
    """La giornata di un punto in franchising: come la chiusura di un centro, più le spese (importo e
    descrizione) e le note."""

    expenses = forms.DecimalField(
        label="Spese della giornata (€, facoltative)",
        required=False,
        min_value=Decimal("0"),
        max_value=MAX_CLOSE_AMOUNT,
        max_digits=10,
        decimal_places=2,
        localize=True,
        widget=forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
    )
    expenses_note = forms.CharField(
        label="Per cosa (facoltativo)",
        required=False,
        max_length=200,
        widget=forms.TextInput(attrs={"placeholder": "es. pulizie 30, cancelleria 12", "autocomplete": "off"}),
    )
    notes = forms.CharField(
        label="Note della giornata (facoltative)",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def clean(self):
        cleaned = super().clean()
        cleaned["expenses"] = cleaned.get("expenses") or Decimal("0.00")
        return cleaned

    def extra_values(self):
        data = self.cleaned_data
        return {
            "expenses": data.get("expenses") or Decimal("0.00"),
            "expenses_note": data.get("expenses_note", "").strip(),
            "notes": data.get("notes", "").strip(),
        }

    def save(self, franchise, day):
        """Salva (o aggiorna) la giornata di quel punto; ritorna l'oggetto FranchiseDay."""
        return self.save_day(FranchiseDay, {"franchise": franchise, "date": day})


class SupplyForm(forms.Form):
    """Le risorse di un centro o di un punto: per ognuna il semaforo, la nota e (se serve) la quantità.

    I campi si creano dalle risorse attive: `level_<id>`, `quantity_<id>`, `note_<id>`.
    """

    def __init__(self, *args, items, statuses, **kwargs):
        super().__init__(*args, **kwargs)
        self.items = list(items)
        self.statuses = statuses  # {id della risorsa: SupplyStatus}
        for item in self.items:
            current = statuses.get(item.pk)
            self.fields[f"level_{item.pk}"] = forms.ChoiceField(
                label=item.name,
                choices=SupplyStatus.Level.choices,
                required=False,
                widget=forms.RadioSelect,
                initial=current.level if current else None,
            )
            if item.has_quantity:
                self.fields[f"quantity_{item.pk}"] = forms.IntegerField(
                    label=f"Quantità{f' ({item.unit})' if item.unit else ''}",
                    required=False,
                    min_value=0,
                    max_value=100000,
                    initial=current.quantity if current else None,
                    widget=forms.NumberInput(attrs={"inputmode": "numeric", "autocomplete": "off"}),
                )
            self.fields[f"note_{item.pk}"] = forms.CharField(
                label="Nota (facoltativa)",
                required=False,
                max_length=200,
                initial=current.note if current else "",
                widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "es. ne servono 2 rotoli"}),
            )

    def rows(self):
        """Per il template: (risorsa, semaforo, quantità o None, nota, stato attuale o None)."""
        for item in self.items:
            yield (
                item,
                self[f"level_{item.pk}"],
                self[f"quantity_{item.pk}"] if item.has_quantity else None,
                self[f"note_{item.pk}"],
                self.statuses.get(item.pk),
            )

    def clean(self):
        cleaned = super().clean()
        for item in self.items:
            level = cleaned.get(f"level_{item.pk}")
            quantity = cleaned.get(f"quantity_{item.pk}")
            note = (cleaned.get(f"note_{item.pk}") or "").strip()
            if not level and (quantity is not None or note):
                self.add_error(f"level_{item.pk}", "Scegli il colore del semaforo.")
        return cleaned

    def save(self, place, user):
        """Salva le risorse cambiate; ritorna quante sono cambiate. Quelle uguali restano com'erano (con la loro data)."""
        changed = 0
        owner_field = "store" if isinstance(place, Store) else "franchise"
        for item in self.items:
            level = self.cleaned_data.get(f"level_{item.pk}")
            if not level:
                continue  # mai indicata: niente da salvare
            quantity = self.cleaned_data.get(f"quantity_{item.pk}") if item.has_quantity else None
            note = (self.cleaned_data.get(f"note_{item.pk}") or "").strip()
            status = self.statuses.get(item.pk) or SupplyStatus(item=item, **{owner_field: place})
            if status.pk and (status.level, status.quantity, status.note) == (level, quantity, note):
                continue
            status.level, status.quantity, status.note, status.updated_by = level, quantity, note, user
            try:
                with transaction.atomic():
                    status.save()
            except IntegrityError:
                # Due invii quasi insieme: l'altro l'ha appena creata. Si aggiorna quella.
                status = SupplyStatus.objects.get(item=item, **{owner_field: place})
                status.level, status.quantity, status.note, status.updated_by = level, quantity, note, user
                status.save()
            changed += 1
        return changed


class PriceForm(forms.ModelForm):
    class Meta:
        model = ShopSettings
        fields = ["price_per_kg", "premium_price_per_kg", "small_parcel_max_g", "small_parcel_price"]
        labels = {
            "price_per_kg": "Prezzo al kg",
            "premium_price_per_kg": "Prezzo al kg dei pacchi premium",
            "small_parcel_max_g": "Pacchi piccoli: fino a (grammi)",
            "small_parcel_price": "Pacchi piccoli: prezzo fisso",
        }
        help_texts = {
            "small_parcel_max_g": "Fino a questo peso ogni pacco costa il prezzo fisso, premium compresi.",
        }
        localized_fields = ["price_per_kg", "premium_price_per_kg", "small_parcel_price"]
        widgets = {
            "price_per_kg": forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
            "premium_price_per_kg": forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
            "small_parcel_price": forms.TextInput(attrs=MONEY_WIDGET_ATTRS),
            "small_parcel_max_g": forms.NumberInput(attrs={"inputmode": "numeric", "autocomplete": "off"}),
        }


class BatchChoiceField(forms.ModelChoiceField):
    """Per i titolari il lotto si riconosce dal centro: «Lotto 1 · Globo»."""

    show_store = False

    def label_from_instance(self, obj):
        return f"{obj.name} · {obj.store.name}" if self.show_store else obj.name


class SearchForm(forms.Form):
    peso = forms.DecimalField(
        label="Cerca per peso",
        required=False,
        min_value=Decimal("0"),
        max_digits=7,
        decimal_places=3,
        localize=True,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "0,000", "autocomplete": "off"}),
    )
    tolleranza = forms.TypedChoiceField(
        label="Tolleranza",
        required=False,
        choices=TOLERANCE_CHOICES,
        coerce=int,
        empty_value=DEFAULT_TOLERANCE_G,
        initial=DEFAULT_TOLERANCE_G,
    )
    batch = BatchChoiceField(label="Lotto", required=False, queryset=Batch.objects.none(), empty_label="Tutti i lotti")

    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["batch"].queryset = scope.batches().select_related("store")
        self.fields["batch"].show_store = scope.is_owner
        if scope.is_owner:
            # Solo i titolari vedono più centri, quindi solo loro possono filtrare per centro.
            self.fields["centro"] = forms.ModelChoiceField(
                label="Centro", required=False, queryset=scope.stores(), empty_label="Tutti i centri"
            )
            self.order_fields(["peso", "tolleranza", "centro", "batch"])


HOUR_INPUT_ATTRS = {"inputmode": "numeric", "pattern": "[0-9]*", "class": "hours-input"}


class HoursForm(forms.Form):
    """Le ore di un giorno in un centro: per ogni dipendente ore e minuti (tutti e due vuoti = non ha lavorato).

    Salva solo i dipendenti passati da chi chiama (quelli del centro visibili all'utente): un numero che
    arriva per un altro dipendente non ha un campo e viene ignorato. Se le ore di una riga già salvata
    cambiano, la riga resta segnalata come corretta con il valore inserito la prima volta.
    """

    def __init__(self, *args, employees, entries, **kwargs):
        super().__init__(*args, **kwargs)
        self.employees = list(employees)
        self.entries = entries  # {id del dipendente: WorkEntry di quel giorno}
        self.minutes = {}
        for employee in self.employees:
            entry = entries.get(employee.pk)
            hours, minutes = divmod(entry.minutes, 60) if entry else (None, None)
            self.fields[f"h_{employee.pk}"] = forms.IntegerField(
                label=f"Ore di {employee.name}", required=False, min_value=0, max_value=24, initial=hours,
                widget=forms.NumberInput(attrs={**HOUR_INPUT_ATTRS, "min": 0, "max": 24}),
            )
            self.fields[f"m_{employee.pk}"] = forms.IntegerField(
                label=f"Minuti di {employee.name}", required=False, min_value=0, max_value=59, initial=minutes,
                widget=forms.NumberInput(attrs={**HOUR_INPUT_ATTRS, "min": 0, "max": 59, "step": 5}),
            )

    def rows(self):
        for employee in self.employees:
            yield employee, self[f"h_{employee.pk}"], self[f"m_{employee.pk}"], self.entries.get(employee.pk)

    def clean(self):
        cleaned = super().clean()
        for employee in self.employees:
            hours, minutes = cleaned.get(f"h_{employee.pk}"), cleaned.get(f"m_{employee.pk}")
            if f"h_{employee.pk}" in self.errors or f"m_{employee.pk}" in self.errors:
                continue
            if hours is None and minutes is None:
                self.minutes[employee.pk] = None
                continue
            total = (hours or 0) * 60 + (minutes or 0)
            if total > MAX_DAY_MINUTES:
                self.add_error(f"h_{employee.pk}", "Al massimo 24 ore in un giorno.")
                continue
            self.minutes[employee.pk] = total
        return cleaned

    def save(self, store, day, user):
        """Salva le ore del giorno. Restituisce (dipendenti con ore, correzioni fatte ora, minuti in tutto)."""
        saved = corrected = total = 0
        with transaction.atomic():
            for employee in self.employees:
                minutes = self.minutes.get(employee.pk)
                entry = self.entries.get(employee.pk)
                if entry is None:
                    if not minutes:
                        continue  # nessuna ora: non si crea niente
                    entry = WorkEntry.objects.create(
                        employee=employee, store=store, date=day, minutes=minutes, first_minutes=minutes,
                        created_by=user, updated_by=user,
                    )
                    self.entries[employee.pk] = entry
                else:
                    minutes = minutes or 0  # svuotare una riga già salvata vuol dire 0 ore, e resta segnalato
                    if minutes != entry.minutes:
                        entry.minutes = minutes
                        entry.changed = True
                        entry.updated_by = user
                        entry.save(update_fields=["minutes", "changed", "updated_by", "updated_at"])
                        corrected += 1
                if entry.minutes:
                    saved += 1
                    total += entry.minutes
        return saved, corrected, total


class EmployeeForm(forms.ModelForm):
    """Aggiunge o rinomina un dipendente. Il centro lo sceglie solo il titolare (anche per spostarlo);
    per lo store manager è sempre il suo e il campo non c'è."""

    class Meta:
        model = Employee
        fields = ["name", "store"]
        widgets = {"name": forms.TextInput(attrs={"autocomplete": "off", "autocapitalize": "words", "maxlength": 80})}

    def __init__(self, *args, stores, fixed_store=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fixed_store = fixed_store
        if fixed_store is not None:
            del self.fields["store"]
        else:
            self.fields["store"].queryset = stores
            self.fields["store"].empty_label = "Scegli il centro"

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if not name:
            raise ValidationError("Scrivi il nome.")
        return name

    def clean(self):
        cleaned = super().clean()
        store = self.fixed_store or cleaned.get("store")
        name = cleaned.get("name")
        if store and name:
            same = Employee.objects.filter(store=store, name__iexact=name).exclude(pk=self.instance.pk).first()
            if same is not None:
                where = " tra gli archiviati: riattivalo invece di aggiungerlo di nuovo" if not same.active else ""
                self.add_error("name", f"C'è già un dipendente con questo nome in {store.name}{where}.")
        return cleaned

    def save(self, commit=True):
        if self.fixed_store is not None:
            self.instance.store = self.fixed_store
        return super().save(commit=commit)
