"""
P&L (отчёт о прибылях и убытках) — справочники, загруженные данные 1С и витрина.

Справочники (заполняются в админке):
    Department      подразделения (магазины) + написания из 1С и ИНН арендодателей
    VatRate         ставка НДС с даты (20 % до 2025, 22 % с 01.01.2026)
    CFPLMap         статья ДДС → счёт P&L (или «не в P&L» / «из начислений»)
    Intermediary    посредники (Инмайрум, комиссионеры, агенты) и их % вознаграждения
    Employee        сотрудник → подразделение (для зарплаты)

Данные 1С (загружает команда pl_import, каждый файл заменяет свой период):
    SaleLine        продажи: выручка с НДС, себестоимость тремя частями
    IncomeLine      приходы товаров: цена закупки без НДС, пошлина
    PayrollLine     начисленная зарплата и взносы по сотрудникам за месяц

Витрина (собирает команда pl_build, целиком заново):
    PLLine          месяц × подразделение × счёт P&L, сумма без НДС;
                    + доход, − расход
"""

from __future__ import annotations

from django.db import models

from gl.models import GLAccount
from treasury.models.cf_item_model import CFItem


# ----------------------------------------------------------------------
# Справочники
# ----------------------------------------------------------------------


def split_aliases(raw: str) -> list[str]:
    """Написания по строкам; HTML из редактора (<div>, <br>, &nbsp;) убирается."""
    import html
    import re

    text = re.sub(r"<\s*(br|/div|/p)[^>]*>", "\n", raw or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return [a.strip() for a in re.split(r"[\n;]", text) if a.strip()]


class City(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Город")
    sort = models.PositiveSmallIntegerField(default=100, verbose_name="Порядок")

    class Meta:
        verbose_name = "Город"
        verbose_name_plural = "Города"
        ordering = ["sort", "name"]

    def __str__(self) -> str:
        return self.name


class DeptColor(models.TextChoices):
    NONE = "", "—"
    GREEN = "#2F855A", "Зелёный"
    BLUE = "#2B6CB0", "Синий"
    VIOLET = "#6B46C1", "Фиолетовый"
    ORANGE = "#C05621", "Оранжевый"
    PINK = "#B83280", "Розовый"
    TEAL = "#2C7A7B", "Бирюзовый"
    YELLOW = "#B7791F", "Горчичный"
    RED = "#C53030", "Красный"
    BROWN = "#8B5E3C", "Коричневый"
    GRAY = "#4A5568", "Серый"


class Department(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Подразделение")
    aliases = models.TextField(
        blank=True, default="", verbose_name="Другие написания",
        help_text="Как магазин называется в отчётах 1С и в назначениях платежей — по одному в строке "
                  "(например «Рига Молл», «РИГАМОЛЛ», «ТРЦ Рига»). Регистр, пробелы, кавычки и дефисы не важны; "
                  "короче 5 букв в назначении не ищется",
    )
    city = models.ForeignKey("City", on_delete=models.SET_NULL, null=True, blank=True, related_name="departments",
                             verbose_name="Город", help_text="Для анализа по городам; пусто — «Без города»")
    color = models.CharField(max_length=7, choices=DeptColor.choices, blank=True, default="",
                             verbose_name="Цвет", help_text="Подсветка подразделения в окне строк и в контроле")
    match_in_text = models.BooleanField(
        default=True, verbose_name="Искать в назначении",
        help_text="Платёж, в назначении которого есть название или другое написание, относится сюда",
    )
    is_store = models.BooleanField(default=False, verbose_name="Магазин")
    area = models.DecimalField(max_digits=9, decimal_places=1, null=True, blank=True,
                               verbose_name="Торговая площадь, м²",
                               help_text="Для показателей «выручка на м²» и «валовая прибыль на м²»")
    alloc_out = models.BooleanField(
        default=False, verbose_name="Распределять по магазинам",
        help_text="Обслуживающее подразделение (склад и т.п.): его результат разносится по продающим "
                  "подразделениям, само оно доли общих расходов не получает",
    )
    alloc_base = models.CharField(
        max_length=10, default="COGS", verbose_name="База распределения",
        choices=[("REVENUE", "Пропорционально выручке"), ("COGS", "Пропорционально себестоимости продаж")],
    )
    sort = models.PositiveSmallIntegerField(default=100, verbose_name="Порядок")
    is_active = models.BooleanField(default=True, verbose_name="Активно")
    lease_end = models.DateField(null=True, blank=True, verbose_name="Аренда до",
                                 help_text="Окончание договора аренды: до этой даты амортизируется ремонт помещения")
    closed_on = models.DateField(null=True, blank=True, verbose_name="Закрыт (последний месяц)",
                                 help_text="Последний месяц работы магазина. Несписанный остаток капвложений "
                                           "списывается в этом месяце.")

    class Meta:
        verbose_name = "Подразделение"
        verbose_name_plural = "Подразделения"
        ordering = ["sort", "name"]

    def __str__(self) -> str:
        return self.name

    def names(self) -> list[str]:
        return [self.name, *split_aliases(self.aliases)]

    def save(self, *args, **kwargs):
        self.aliases = "\n".join(split_aliases(self.aliases))
        super().save(*args, **kwargs)



class CostSource(models.TextChoices):
    RECEIPTS = "RECEIPTS", "По приходам (цена закупки без НДС + пошлина)"
    ONEC = "ONEC", "Из отчёта продаж 1С, где её нет — по приходам"


class CostMethod(models.TextChoices):
    AVG = "AVG", "Средняя по всем приходам до даты продажи"
    LAST = "LAST", "Последний приход до даты продажи"


class AllocBase(models.TextChoices):
    REVENUE = "REVENUE", "Пропорционально выручке"
    COGS = "COGS", "Пропорционально себестоимости продаж"
    ACCOUNT = "ACCOUNT", "Пропорционально выручке по счёту (только у кого она есть)"
    NONE = "NONE", "Не распределять"


class PLSettings(models.Model):
    """Настройки расчёта P&L — одна запись."""

    cost_source = models.CharField(max_length=10, choices=CostSource.choices, default=CostSource.RECEIPTS,
                                   verbose_name="Себестоимость продаж")
    cost_method = models.CharField(max_length=10, choices=CostMethod.choices, default=CostMethod.AVG,
                                   verbose_name="Цена из приходов",
                                   help_text="Если у товара прихода нет — доля себестоимости в выручке по группе (оценка)")
    alloc_base = models.CharField(
        max_length=10, choices=AllocBase.choices, default=AllocBase.REVENUE,
        verbose_name="Общие расходы: распределять по подразделениям",
        help_text="База по месяцу. Для отдельных счетов — «Распределение общих расходов»",
    )
    unalloc_to_common = models.BooleanField(
        default=True, verbose_name="«Не распределено» распределять как общие расходы",
        help_text="В режиме «До распределения» строка «Не распределено» остаётся видна — как список, "
                  "что привязать к магазину; в режиме «После» она делится по тем же правилам, что «Общие расходы»",
    )
    capex_small_limit = models.DecimalField(
        max_digits=12, decimal_places=2, default=40000, verbose_name="Капвложения: мелкие — до, ₽ без НДС",
        help_text="Платёж меньше этой суммы в «Разборе платежей» можно одной кнопкой списать в P&L сразу "
                  "(объект со сроком 1 месяц). 0 — не предлагать",
    )

    class Meta:
        verbose_name = "Настройки P&L"
        verbose_name_plural = "Настройки P&L"

    def __str__(self) -> str:
        return "Настройки P&L"

    @classmethod
    def get(cls) -> "PLSettings":
        return cls.objects.order_by("pk").first() or cls.objects.create()


class VatRate(models.Model):
    date_from = models.DateField(unique=True, verbose_name="Действует с")
    rate = models.DecimalField(max_digits=5, decimal_places=2, verbose_name="Ставка, %")
    note = models.CharField(max_length=200, blank=True, default="", verbose_name="Комментарий")

    class Meta:
        verbose_name = "Ставка НДС"
        verbose_name_plural = "Ставки НДС"
        ordering = ["-date_from"]

    def __str__(self) -> str:
        return f"{self.rate}% с {self.date_from:%d.%m.%Y}"


class PLMode(models.TextChoices):
    PL = "PL", "По оплате (ДДС)"
    ACCRUAL = "ACCRUAL", "Из начислений"
    NONE = "NONE", "Не в P&L"


class CFPLMap(models.Model):
    cf_item = models.OneToOneField(
        CFItem, on_delete=models.CASCADE, related_name="pl_map", verbose_name="Статья ДДС"
    )
    mode = models.CharField(max_length=10, choices=PLMode.choices, default=PLMode.NONE, verbose_name="Как в P&L")
    account = models.ForeignKey(
        GLAccount, on_delete=models.PROTECT, null=True, blank=True, related_name="pl_maps",
        limit_choices_to={"section__gte": 20}, verbose_name="Счёт P&L",
    )
    fallback_account = models.ForeignKey(
        GLAccount, on_delete=models.PROTECT, null=True, blank=True, related_name="pl_fallback_maps",
        limit_choices_to={"section__gte": 20}, verbose_name="Нет ведомости — по оплате на счёт",
        help_text="Только для «Из начислений»: в месяцах, за которые не загружена ведомость "
                  "(для счёта взносов — файл взносов), берётся оплата по этой статье",
    )
    with_vat = models.BooleanField(
        default=True, verbose_name="Выделять НДС",
        help_text="Если в назначении платежа нет суммы НДС — выделить по ставке на дату. «Без НДС» в назначении — не выделять",
    )
    department = models.ForeignKey(
        Department, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Подразделение",
        help_text="Для всех платежей статьи. Точнее — «Правила подразделений». Пусто — «Не распределено»",
    )
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")

    class Meta:
        verbose_name = "Статья ДДС → P&L"
        verbose_name_plural = "Привязка статей ДДС к P&L"
        ordering = ["cf_item__code"]

    def __str__(self) -> str:
        return f"{self.cf_item} → {self.get_mode_display()}"


class DeptRule(models.Model):
    """
    Правило: к какому подразделению относится платёж из ДДС.
    Условия необязательные, но хотя бы одно нужно. Срабатывает самое точное
    правило (больше условий), при равенстве — с более узким периодом.
    Важнее подразделения, указанного в привязке статьи ДДС.
    """

    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="rules",
                                   verbose_name="Подразделение")
    cp = models.ForeignKey("cp.CP", on_delete=models.CASCADE, null=True, blank=True, related_name="dept_rules",
                           verbose_name="Контрагент")
    cf_item = models.ForeignKey(CFItem, on_delete=models.CASCADE, null=True, blank=True, related_name="dept_rules",
                                verbose_name="Статья ДДС", help_text="Статья — со всеми её подстатьями")
    text = models.CharField(max_length=200, blank=True, default="", verbose_name="Текст в назначении",
                            help_text="Например номер договора «09/07» или «Рига Молл». Несколько вариантов — через «|»: "
                                      "«09/07 | 12/08». Регистр не важен")
    date_from = models.DateField(null=True, blank=True, verbose_name="С")
    date_to = models.DateField(null=True, blank=True, verbose_name="По")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")
    is_active = models.BooleanField(default=True, verbose_name="Активно")

    class Meta:
        verbose_name = "Правило подразделения"
        verbose_name_plural = "Правила подразделений"
        ordering = ["department__sort", "department__name", "cp__name"]

    def __str__(self) -> str:
        parts = [str(x) for x in (self.cp, self.cf_item) if x] + ([f"«{self.text}»"] if self.text else [])
        return " · ".join(parts) + f" → {self.department}"

    def clean(self):
        from django.core.exceptions import ValidationError

        if not (self.cp_id or self.cf_item_id or self.text.strip()):
            raise ValidationError("Укажите хотя бы одно условие: контрагента, статью или текст")


class DeptSplit(models.Model):
    """Часть одного платежа ДДС на подразделение: платёж делится на несколько подразделений. Важнее правил."""

    key = models.CharField(max_length=60, db_index=True, verbose_name="Ключ платежа")
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="splits",
                                   verbose_name="Подразделение")
    amount = models.FloatField(verbose_name="Сумма части, ₽", help_text="Без знака, в тех же единицах, что строка P&L")
    cp_name = models.CharField(max_length=500, blank=True, default="", verbose_name="Контрагент")
    date = models.DateField(null=True, blank=True, verbose_name="Дата платежа")
    text = models.TextField(blank=True, default="", verbose_name="Назначение")
    created_at = models.DateTimeField(auto_now=True, verbose_name="Изменено")

    class Meta:
        verbose_name = "Разделение платежа"
        verbose_name_plural = "Разделения платежей по подразделениям"
        unique_together = [("key", "department")]

    def __str__(self):
        return f"{self.key} → {self.department} {self.amount:,.0f}"


class DeptOverride(models.Model):
    """Подразделение, выбранное вручную для одного платежа ДДС. Важнее правил."""

    key = models.CharField(max_length=60, unique=True, verbose_name="Ключ платежа",
                           help_text="B:<строка выписки>, J:<строка проводки> или H:<отпечаток> для кассы")
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="overrides",
                                   verbose_name="Подразделение")
    inn = models.CharField(max_length=12, blank=True, default="", db_index=True, verbose_name="ИНН контрагента")
    date = models.DateField(null=True, blank=True, verbose_name="Дата платежа")
    amount = models.FloatField(null=True, blank=True, verbose_name="Сумма, ₽")
    cp_name = models.CharField(max_length=500, blank=True, default="", verbose_name="Контрагент")
    text = models.TextField(blank=True, default="", verbose_name="Назначение")
    created_at = models.DateTimeField(auto_now=True, verbose_name="Изменено")

    class Meta:
        verbose_name = "Подразделение платежа (вручную)"
        verbose_name_plural = "Подразделения платежей (вручную)"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.date} {self.cp_name} → {self.department}"


class MatchField(models.TextChoices):
    WAREHOUSE = "warehouse", "Склад"
    AGENT = "agent", "Агент"
    DEPARTMENT = "department", "Подразделение"
    DOC = "doc", "Документ (Регистратор)"


class Intermediary(models.Model):
    name = models.CharField(max_length=200, verbose_name="Посредник")
    match_field = models.CharField(
        max_length=20, choices=MatchField.choices, default=MatchField.WAREHOUSE, verbose_name="Где искать в продажах"
    )
    pattern = models.CharField(
        max_length=200, verbose_name="Текст",
        help_text="Строка продаж относится к посреднику, если поле содержит этот текст (без учёта регистра). «*» — любое непустое",
    )
    percent = models.DecimalField(
        max_digits=6, decimal_places=2, default=0, verbose_name="Вознаграждение, %",
        help_text="От выручки без НДС",
    )
    date_from = models.DateField(null=True, blank=True, verbose_name="С")
    date_to = models.DateField(null=True, blank=True, verbose_name="По")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Договор / комментарий")
    is_active = models.BooleanField(default=True, verbose_name="Активен")

    class Meta:
        verbose_name = "Посредник"
        verbose_name_plural = "Посредники и комиссионеры"
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.percent}%)"


class Committent(models.Model):
    """Комитент: чей товар мы продаём на комиссии и какой % от продажи остаётся нам."""

    name = models.CharField(
        max_length=300, unique=True, verbose_name="Комитент",
        help_text="Как поставщик называется в приходах 1С (операция «Приём на комиссию»)",
    )
    cp = models.ForeignKey(
        "cp.CP", on_delete=models.SET_NULL, null=True, blank=True, related_name="committents",
        verbose_name="Контрагент", help_text="Находится сам по названию; если не нашёлся — выберите",
    )
    percent = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True, verbose_name="Наше вознаграждение, %",
        help_text="От цены продажи. Пусто — считается как выручка минус себестоимость 1С (оценка)",
    )
    date_from = models.DateField(null=True, blank=True, verbose_name="С")
    date_to = models.DateField(null=True, blank=True, verbose_name="По")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Договор / комментарий")
    is_active = models.BooleanField(default=True, verbose_name="Активен")

    class Meta:
        verbose_name = "Комитент"
        verbose_name_plural = "Комитенты"
        ordering = ["name"]

    def __str__(self) -> str:
        return self.title

    @property
    def title(self) -> str:
        """Как в справочнике контрагентов; без привязки — как в приходах 1С."""
        if self.cp_id:
            return self.cp.title or self.cp.name or self.name
        return self.name


class Employee(models.Model):
    name = models.CharField(max_length=200, unique=True, verbose_name="Сотрудник",
                            help_text="Как в ведомости: «Фамилия И. О.»")
    full_name = models.CharField(max_length=300, blank=True, default="", verbose_name="ФИО полностью")
    position = models.CharField(max_length=300, blank=True, default="", verbose_name="Должность")
    department = models.ForeignKey(
        Department, on_delete=models.SET_NULL, null=True, blank=True, related_name="employees",
        verbose_name="Подразделение (вручную)",
        help_text="Нужно, только если в ведомости нет подразделения. Обычно подразделение берётся из анализа взносов",
    )

    class Meta:
        verbose_name = "Сотрудник"
        verbose_name_plural = "Сотрудники"
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


# ----------------------------------------------------------------------
# Загруженные файлы и данные 1С
# ----------------------------------------------------------------------


class FileKind(models.TextChoices):
    SALES = "SALES", "Продажи"
    INCOMES = "INCOMES", "Приходы"
    PAYROLL = "PAYROLL", "Расчётная ведомость"
    CONTRIB = "CONTRIB", "Взносы"
    ANALYSIS = "ANALYSIS", "Анализ взносов по подразделениям"


class ImportedFile(models.Model):
    kind = models.CharField(max_length=10, choices=FileKind.choices, verbose_name="Вид")
    name = models.CharField(max_length=500, verbose_name="Файл")
    md5 = models.CharField(max_length=32, unique=True, verbose_name="MD5")
    date_from = models.DateField(null=True, verbose_name="С")
    date_to = models.DateField(null=True, verbose_name="По")
    rows = models.IntegerField(default=0, verbose_name="Строк")
    loaded_at = models.DateTimeField(auto_now=True, verbose_name="Загружен")

    class Meta:
        verbose_name = "Загруженный файл"
        verbose_name_plural = "Загруженные файлы 1С"
        ordering = ["-loaded_at"]

    def __str__(self) -> str:
        return self.name


class SaleLine(models.Model):
    file = models.ForeignKey(ImportedFile, on_delete=models.CASCADE, related_name="sales", verbose_name="Файл")
    date = models.DateField(db_index=True, verbose_name="Дата")
    doc = models.CharField(max_length=300, verbose_name="Документ")
    doc_type = models.CharField(max_length=60, db_index=True, verbose_name="Вид документа")
    order = models.CharField(max_length=50, blank=True, default="", verbose_name="Заказ")
    manager = models.CharField(max_length=200, blank=True, default="", verbose_name="Менеджер")
    department_1c = models.CharField(max_length=200, blank=True, default="", verbose_name="Подразделение (1С)")
    agent = models.CharField(max_length=300, blank=True, default="", verbose_name="Агент")
    warehouse = models.CharField(max_length=200, blank=True, default="", verbose_name="Склад")
    group = models.CharField(max_length=200, blank=True, default="", verbose_name="Группа")
    kind = models.CharField(max_length=200, blank=True, default="", verbose_name="Вид номенклатуры")
    article = models.CharField(max_length=200, blank=True, default="", verbose_name="Артикул")
    barcode = models.CharField(max_length=50, blank=True, default="", db_index=True, verbose_name="Штрихкод")
    item_guid = models.CharField(max_length=40, blank=True, default="", verbose_name="GUID номенклатуры")
    char_guid = models.CharField(max_length=40, blank=True, default="", verbose_name="GUID характеристики")
    brand = models.CharField(max_length=200, blank=True, default="", verbose_name="Марка")
    item = models.CharField(max_length=500, blank=True, default="", verbose_name="Номенклатура")
    characteristic = models.CharField(max_length=500, blank=True, default="", verbose_name="Характеристика")
    qty = models.FloatField(default=0, verbose_name="Кол-во")
    revenue = models.FloatField(default=0, verbose_name="Выручка с НДС")
    cost_total = models.FloatField(default=0, verbose_name="Себестоимость всего")
    cost_purchase = models.FloatField(default=0, verbose_name="Стоимость закупки")
    cost_extra = models.FloatField(default=0, verbose_name="Доп. расходы и отклонения")
    cost_selling = models.FloatField(default=0, verbose_name="Расходы на продажу")

    # заполняет pl_build
    department = models.ForeignKey(Department, on_delete=models.SET_NULL, null=True, blank=True,
                                   verbose_name="Подразделение")
    vat_rate = models.FloatField(null=True, verbose_name="НДС, %")
    revenue_net = models.FloatField(null=True, verbose_name="Выручка без НДС")
    is_service = models.BooleanField(default=False, verbose_name="Услуга")
    is_consignment = models.BooleanField(default=False, verbose_name="Товар комитента")
    committent = models.ForeignKey(Committent, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="sales", verbose_name="Комитент")
    commission = models.FloatField(default=0, verbose_name="Наше вознаграждение без НДС")
    rc_net = models.FloatField(default=0, verbose_name="С/с по приходу: закупка без НДС")
    rc_duty = models.FloatField(default=0, verbose_name="С/с по приходу: пошлина")
    cost_est = models.FloatField(default=0, verbose_name="Себестоимость — оценка")
    est_method = models.CharField(max_length=20, blank=True, default="", verbose_name="Как оценена")
    est_note = models.CharField(max_length=300, blank=True, default="", verbose_name="Основание оценки")
    intermediary = models.ForeignKey(Intermediary, on_delete=models.SET_NULL, null=True, blank=True,
                                     verbose_name="Посредник")
    fee = models.FloatField(default=0, verbose_name="Вознаграждение посредника")

    class Meta:
        verbose_name = "Продажа (1С)"
        verbose_name_plural = "Продажи 1С"
        ordering = ["-date", "id"]

    def __str__(self) -> str:
        return f"{self.date} {self.item}"


class IncomeLine(models.Model):
    file = models.ForeignKey(ImportedFile, on_delete=models.CASCADE, related_name="incomes", verbose_name="Файл")
    date = models.DateField(db_index=True, verbose_name="Дата прихода")
    number = models.CharField(max_length=50, blank=True, default="", verbose_name="Номер прихода")
    supplier = models.CharField(max_length=300, blank=True, default="", verbose_name="Поставщик")
    barcode = models.CharField(max_length=50, blank=True, default="", db_index=True, verbose_name="Штрихкод")
    item_guid = models.CharField(max_length=40, blank=True, default="", verbose_name="GUID номенклатуры")
    char_guid = models.CharField(max_length=40, blank=True, default="", verbose_name="GUID характеристики")
    item = models.CharField(max_length=500, blank=True, default="", verbose_name="Номенклатура")
    characteristic = models.CharField(max_length=500, blank=True, default="", verbose_name="Характеристика")
    warehouse = models.CharField(max_length=200, blank=True, default="", verbose_name="Склад")
    qty = models.FloatField(default=0, verbose_name="Кол-во")
    amount_net = models.FloatField(default=0, verbose_name="Сумма без НДС")
    vat_customs = models.FloatField(default=0, verbose_name="НДС из ГТД")
    duty = models.FloatField(default=0, verbose_name="Пошлина")
    operation = models.CharField(max_length=100, blank=True, default="", verbose_name="Операция")

    class Meta:
        verbose_name = "Приход (1С)"
        verbose_name_plural = "Приходы 1С"
        ordering = ["-date", "id"]

    def __str__(self) -> str:
        return f"{self.date} {self.item}"

    @property
    def unit_cost(self) -> float | None:
        return (self.amount_net + self.duty) / self.qty if self.qty else None


class PayrollLine(models.Model):
    file = models.ForeignKey(ImportedFile, on_delete=models.CASCADE, related_name="payroll", verbose_name="Файл")
    period = models.DateField(db_index=True, verbose_name="Месяц", help_text="1-е число месяца")
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="payroll", verbose_name="Сотрудник")
    kind = models.CharField(max_length=10, choices=[(FileKind.PAYROLL, "Зарплата"), (FileKind.CONTRIB, "Взносы"),
                                                    ("GPH", "Договоры ГПХ"), ("GPH_FEE", "Взносы с ГПХ")],
                            verbose_name="Вид")
    amount = models.FloatField(default=0, verbose_name="Сумма")
    dept_1c = models.CharField(max_length=200, blank=True, default="", verbose_name="Подразделение (1С)")

    class Meta:
        verbose_name = "Зарплата (ведомость)"
        verbose_name_plural = "Зарплата и взносы"
        ordering = ["-period", "employee__name"]

    def __str__(self) -> str:
        return f"{self.period:%m.%Y} {self.employee} {self.amount}"


# ----------------------------------------------------------------------
# Витрина
# ----------------------------------------------------------------------


class PLSource(models.TextChoices):
    SALES = "SALES", "Продажи 1С"
    COGS = "COGS", "Себестоимость 1С"
    EST = "EST", "Себестоимость — оценка"
    FEE = "FEE", "Посредники"
    BANK = "BANK", "Банк / касса"
    PAYROLL = "PAYROLL", "Ведомости"
    FX = "FX", "Курсовые"
    ACCR = "ACCR", "Начисление"
    ALLOC = "ALLOC", "Распределение"
    DEPR = "DEPR", "Амортизация"


class PLLine(models.Model):
    period = models.DateField(db_index=True, verbose_name="Месяц")
    year = models.IntegerField(db_index=True, verbose_name="Год")
    month = models.IntegerField(verbose_name="Месяц №")
    department = models.CharField(max_length=100, db_index=True, verbose_name="Подразделение")
    section = models.IntegerField(verbose_name="Раздел")
    account_code = models.CharField(max_length=7, db_index=True, verbose_name="Код счёта")
    account_name = models.CharField(max_length=200, verbose_name="Счёт")
    group_code = models.CharField(max_length=7, verbose_name="Код счёта верхнего уровня")
    group_name = models.CharField(max_length=200, verbose_name="Счёт верхнего уровня")
    source = models.CharField(max_length=10, choices=PLSource.choices, verbose_name="Источник")
    amount = models.FloatField(verbose_name="Сумма без НДС, ₽")
    vat = models.FloatField(default=0, verbose_name="НДС, ₽")
    is_estimate = models.BooleanField(default=False, verbose_name="Оценка")
    ref = models.CharField(max_length=300, blank=True, default="", verbose_name="Основание")
    cp_name = models.CharField(max_length=500, blank=True, default="", verbose_name="Контрагент")
    cp_inn = models.CharField(max_length=12, blank=True, default="", verbose_name="ИНН")
    date = models.DateField(null=True, blank=True, verbose_name="Дата платежа")
    text = models.TextField(blank=True, default="", verbose_name="Назначение")
    src_key = models.CharField(max_length=60, blank=True, default="", db_index=True, verbose_name="Ключ платежа")
    dept_how = models.CharField(max_length=10, blank=True, default="", verbose_name="Откуда подразделение")
    cf_code = models.CharField(max_length=6, blank=True, default="", verbose_name="Статья ДДС")
    rows = models.IntegerField(default=1, verbose_name="Строк")

    class Meta:
        verbose_name = "Строка P&L"
        verbose_name_plural = "P&L"
        ordering = ["period", "account_code"]

    def __str__(self) -> str:
        return f"{self.period:%m.%Y} {self.account_name} {self.amount}"


class AllocRule(models.Model):
    """Исключение из общей базы распределения для счёта P&L или группы счетов."""

    account = models.OneToOneField(GLAccount, on_delete=models.CASCADE, related_name="+",
                                   verbose_name="Счёт P&L или группа")
    base = models.CharField(max_length=10, choices=AllocBase.choices, verbose_name="Как распределять")
    base_account = models.ForeignKey(GLAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                     verbose_name="Счёт выручки-основы",
                                     help_text="Для «по выручке по счёту»: например 2103 «Выручка от услуг» — "
                                               "расход получат только подразделения с этой выручкой")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")

    class Meta:
        verbose_name = "Распределение общих расходов"
        verbose_name_plural = "Распределение общих расходов"
        ordering = ["account__code"]

    def __str__(self) -> str:
        return f"{self.account} — {self.get_base_display()}"


class Accrual(models.Model):
    """Сумма за период, которая встаёт в P&L равными долями по месяцам (экосбор, страховка, годовые лицензии)."""

    name = models.CharField(max_length=200, verbose_name="Название")
    account = models.ForeignKey(GLAccount, on_delete=models.PROTECT, related_name="+", verbose_name="Счёт P&L")
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                                   verbose_name="Подразделение",
                                   help_text="Пусто — «Общие расходы» (дальше распределятся по подразделениям)")
    amount = models.DecimalField(max_digits=16, decimal_places=2, verbose_name="Сумма за период, ₽ без НДС")
    is_income = models.BooleanField(default=False, verbose_name="Это доход")
    date_from = models.DateField(verbose_name="С месяца")
    date_to = models.DateField(verbose_name="По месяц")
    cf_item = models.ForeignKey(CFItem, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                                verbose_name="Оплаты по статье ДДС",
                                help_text="Оплаты этой статьи не берутся в P&L — вместо них начисление")
    is_active = models.BooleanField(default=True, verbose_name="Активно")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")

    class Meta:
        verbose_name = "Равномерное начисление"
        verbose_name_plural = "Равномерные начисления"
        ordering = ["-date_from", "name"]

    def __str__(self) -> str:
        return self.name

    def months(self) -> list:
        from datetime import date

        out, y, m = [], self.date_from.year, self.date_from.month
        while (y, m) <= (self.date_to.year, self.date_to.month):
            out.append(date(y, m, 1))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return out

    def monthly(self) -> float:
        n = len(self.months())
        return float(self.amount) / n if n else 0.0


from .models_budget import (  # noqa: E402,F401 — бюджет и календарь маркетинга
    BudgetCell, BudgetEdit, BudgetLine, BudgetMethod, BudgetStatus, BudgetValue, BudgetVersion, CampaignChannel,
    CampaignStatus, CashBudgetCell, CashBudgetLine, CashTerm, MarketingCampaign,
)
from .models_notify import AlertSent, NotifyRecipient, NotifySend  # noqa: E402,F401
from .models_capex import Asset, AssetCategory, AssetPayment, LifeMode  # noqa: E402,F401
from .models_owner import BudgetOwner, OwnerAccount, OwnerApproval, OwnerBudgetLine, OwnerSkip  # noqa: E402,F401
