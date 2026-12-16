"""
Стартовые справочники P&L. Всё идемпотентно: существующее не трогаем,
добавляем только недостающее — то, что Дарья поправила в админке, остаётся.

    ensure_accounts()     счета P&L в плане счетов (разделы 21–27)
    ensure_departments()  подразделения из отчёта продаж
    ensure_vat()          20 % до 2025, 22 % с 01.01.2026
    ensure_maps()         привязка статей ДДС к счетам P&L по умолчанию
    seed_all()            всё сразу
"""

from __future__ import annotations

from datetime import date

from gl.models import GLAccount, Nature, Section
from gl.services.chart import seed_chart

A, P, AP = Nature.ACTIVE, Nature.PASSIVE, Nature.BOTH

# (раздел, номер, название, характер, [(номер субсчёта, название)])
ACCOUNTS = [
    (Section.REVENUE, 1, "Выручка от продажи мебели", P, []),
    (Section.REVENUE, 2, "Комиссионное вознаграждение (товары комитентов)", P, []),
    (Section.REVENUE, 3, "Выручка от услуг (доставка, сборка, хранение)", P, []),
    (Section.REVENUE, 99, "Прочая выручка", P, []),

    (Section.DIRECT, 1, "Себестоимость товаров", A, [
        (1, "Стоимость закупки"),
        (2, "Доп. расходы и отклонения"),
        (3, "Расходы на продажу"),
        (4, "Оценка по доле группы (нет прихода)"),
        (5, "Таможенная пошлина"),
    ]),
    (Section.DIRECT, 2, "Доставка и логистика", A, []),
    (Section.DIRECT, 3, "Таможня и ВЭД", A, []),
    (Section.DIRECT, 4, "Вознаграждение посредникам", A, []),
    (Section.DIRECT, 5, "Реставрация и предпродажная подготовка", A, []),
    (Section.DIRECT, 6, "Упаковка и маркировка", A, []),

    (Section.OVERHEADS, 1, "Аренда", A, []),
    (Section.OVERHEADS, 2, "Коммунальные и электроэнергия", A, []),
    (Section.OVERHEADS, 3, "Связь, IT, офис", A, []),
    (Section.OVERHEADS, 4, "Содержание и охрана помещений", A, []),

    (Section.SGA, 1, "ФОТ и взносы", A, [
        (1, "Начисленная зарплата"),
        (2, "Страховые взносы"),
        (3, "Прочие расходы на персонал"),
    ]),
    (Section.SGA, 2, "Маркетинг и агенты", A, []),
    (Section.SGA, 3, "Банковские комиссии", A, []),
    (Section.SGA, 4, "Собственный транспорт", A, []),
    (Section.SGA, 5, "Страхование", A, []),
    (Section.SGA, 6, "Административные расходы", A, []),
    (Section.SGA, 7, "Компенсации покупателям", A, []),
    (Section.SGA, 8, "Налоги и сборы (кроме налога на прибыль)", A, []),
    (Section.SGA, 99, "Прочие расходы", A, []),

    (Section.OTHER, 1, "Курсовые разницы", AP, []),
    (Section.OTHER, 2, "Штрафы и пени", A, []),
    (Section.OTHER, 99, "Прочие доходы и расходы", AP, []),

    (Section.FINANCE, 1, "Проценты к уплате", A, []),
    (Section.FINANCE, 2, "Проценты к получению", P, []),

    (Section.TAX, 1, "Налог на прибыль", A, []),
]


def ensure_accounts() -> int:
    seed_chart()
    created = 0
    for section, number, name, nature, subs in ACCOUNTS:
        acc, new = GLAccount.objects.get_or_create(
            section=section, number=number, parent=None, defaults={"name": name, "nature": nature}
        )
        created += new
        for sub_number, sub_name in subs:
            _, new = GLAccount.objects.get_or_create(
                parent=acc, number=sub_number,
                defaults={"section": section, "name": sub_name, "nature": nature},
            )
            created += new
    return created


def account(code: str) -> GLAccount:
    """'2201001' или короткое '2201.1' / '2201' → счёт."""
    if "." in code:
        top, sub = code.split(".")
        code = f"{top}{int(sub):03}"
    elif len(code) == 4:
        code += "000"
    return GLAccount.objects.get(code=code)


# ----------------------------------------------------------------------

DEPARTMENTS = [
    # (название, другие написания, магазин, порядок)
    ("РигаМолл", ["Рига Молл"], True, 10),
    ("Европарк", [], True, 20),
    ("Капитолий Вернадского", ["Капитолий Вернандского"], True, 30),
    ("Гарден Сити", [], True, 40),
    ("Интернет-продажи", [], False, 50),
    ("Корпоративные продажи", [], False, 60),
    ("Дизайнеры и архитекторы", [], False, 70),
    ("Основной склад", ["ОСНОВНОЙ склад"], False, 80),
    ("Общие расходы", ["Офис"], False, 900),
    ("Не распределено", [], False, 990),
]

# «Общие расходы» — осознанно общие (офис, юрадрес, проценты, курсовые);
# «Не распределено» — куда попадает всё, для чего подразделение не определилось: это и проверяем
COMPANY = "Общие расходы"
COMMON = "Не распределено"


def ensure_departments() -> int:
    from ..models import Department

    created = 0
    for name, aliases, store, sort in DEPARTMENTS:
        _, new = Department.objects.get_or_create(
            name=name, defaults={"aliases": "\n".join(aliases), "is_store": store, "sort": sort}
        )
        created += new
    return created


def ensure_vat() -> int:
    from ..models import VatRate

    created = 0
    for d, rate, note in [
        (date(2019, 1, 1), 20, "НК РФ ст. 164 п. 3"),
        (date(2026, 1, 1), 22, "с 01.01.2026"),
    ]:
        _, new = VatRate.objects.get_or_create(date_from=d, defaults={"rate": rate, "note": note})
        created += new
    return created


# ----------------------------------------------------------------------
# Статьи ДДС → P&L. Ключ — код статьи или подстатьи (подстатьи наследуют
# привязку статьи, если своей нет). Значение: (режим, счёт, выделять НДС, комментарий)

PL, ACC, NONE = "PL", "ACCRUAL", "NONE"

DEFAULT_MAP = {
    # --- поступления ---
    "110100": (ACC, None, False, "Выручка — из продаж 1С"),
    "110108": (PL, "2103", True, ""),
    "110110": (ACC, None, False, "Отчёт комиссионера — в продажах 1С"),
    "110400": (PL, "2199", True, "Аренда — прочая выручка"),
    "119900": (PL, "2599", False, ""),
    "119901": (PL, "2199", True, ""),
    "119902": (PL, "2599", False, ""),
    "119903": (PL, "2599", True, ""),

    # --- товар, таможня ---
    "120100": (ACC, None, False, "Товар — через себестоимость продаж"),
    "120103": (ACC, None, False, "Комитентам — в продажах только наша комиссия"),
    "120201": (ACC, None, False, "Пошлина в себестоимости, НДС на ввоз — к вычету"),
    "120202": (PL, "2203", True, ""),
    "120203": (PL, "2203", True, ""),
    "120204": (PL, "2203", True, ""),

    # --- логистика, транспорт ---
    "120301": (PL, "2202", True, ""),
    "120302": (PL, "2404", True, ""),
    "120303": (PL, "2404", True, ""),
    "120304": (PL, "2404", True, ""),

    # --- помещения ---
    "120401": (PL, "2301", True, ""),
    "120402": (PL, "2301", True, ""),
    "120403": (PL, "2302", True, ""),
    "120404": (PL, "2304", True, ""),
    "120405": (NONE, None, False, "Обеспечительный платёж — возвратный"),
    "120406": (PL, "2301", True, ""),
    "120407": (PL, "2301", True, ""),
    "120408": (PL, "2301", True, ""),

    # --- маркетинг ---
    "120500": (PL, "2402", True, ""),

    # --- персонал ---
    "120601": (ACC, None, False, "Зарплата — из ведомостей"),
    "120602": (ACC, None, False, "Премии — из ведомостей"),
    "120603": (ACC, None, False, "Отпускные и расчёт — из ведомостей"),
    "120604": (PL, "2401.3", True, ""),
    "120605": (PL, "2401.3", False, "ГПХ — по оплате"),
    "120606": (PL, "2401.3", True, ""),
    "120607": (PL, "2401.3", True, ""),
    "120608": (PL, "2401.3", True, ""),
    "120609": (PL, "2401.3", False, ""),
    "120610": (PL, "2401.3", True, ""),
    "120611": (PL, "2401.3", True, ""),

    # --- налоги ---
    "120701": (NONE, None, False, "ЕНП: НДФЛ, взносы, НДС — взносы из ведомостей"),
    "120702": (ACC, None, False, "Взносы НС — из ведомостей"),
    "120704": (PL, "2408", False, ""),

    "120800": (PL, "2502", False, ""),
    "120900": (PL, "2303", True, ""),
    "121000": (PL, "2405", False, "Страхование НДС не облагается"),
    "121100": (PL, "2403", False, ""),
    "121200": (PL, "2407", False, ""),

    "121300": (PL, "2406", True, ""),
    "121302": (NONE, None, False, "Исполнительные листы — удержания из зарплаты"),
    "121307": (PL, "2408", False, ""),

    "121400": (PL, "2205", True, ""),
    "121600": (PL, "2206", True, ""),

    # --- инвестиционная ---
    "210100": (NONE, None, False, "Продажа ОС — не операционная выручка"),
    "220100": (NONE, None, False, "Капвложения — через амортизацию (пока не считаем)"),

    # --- финансовая ---
    "310100": (NONE, None, False, ""),
    "310200": (PL, "2602", False, "Проценты по депозитам"),
    "310300": (PL, "2599", False, "Субсидии"),
    "310400": (NONE, None, False, ""),
    "320100": (NONE, None, False, ""),
    "320200": (PL, "2601", False, ""),
    "320301": (NONE, None, False, ""),
    "320302": (PL, "2601", False, ""),
    "320400": (NONE, None, False, ""),
}


def _default_for(code: str):
    if code in DEFAULT_MAP:
        return DEFAULT_MAP[code]
    parent = code[:4] + "00"
    if parent in DEFAULT_MAP:
        return DEFAULT_MAP[parent]
    if code.startswith("4"):
        return (NONE, None, False, "Внутригрупповые")
    return None


# статьи зарплаты: если за месяц нет ведомости — берём оплату
PAYROLL_FALLBACK = {
    "120601": "2401.1",
    "120602": "2401.1",
    "120603": "2401.1",
    "120702": "2401.2",
}


def ensure_payroll_fallback() -> int:
    """Счёт «по оплате, если нет ведомости» для статей зарплаты — только где ещё не задан."""
    from ..models import CFPLMap

    n = 0
    for m in CFPLMap.objects.select_related("cf_item").filter(
        cf_item__code__in=PAYROLL_FALLBACK, fallback_account__isnull=True
    ):
        m.fallback_account = account(PAYROLL_FALLBACK[m.cf_item.code])
        if m.cf_item.code == "120603" and m.mode == NONE:
            m.mode, m.note = ACC, "Отпускные и расчёт — из ведомостей"
        m.save(update_fields=["fallback_account", "mode", "note"])
        n += 1
    return n


def ensure_maps() -> int:
    """Привязка для статей, у которых её ещё нет."""
    from treasury.models.cf_item_model import CFItem

    from ..models import CFPLMap

    created = 0
    for item in CFItem.objects.filter(pl_map__isnull=True):
        default = _default_for(item.code or "")
        if default is not None and (item.code or "") not in DEFAULT_MAP:
            mode, acc, vat, note = default          # счёт взят от группы — отметить как новую для проверки
            default = (mode, acc, vat, "Новая статья — счёт как у группы, проверьте")
        if default is None:
            # неизвестная операционная статья: расход — «Прочие расходы», поступление — «Прочие доходы»
            if (item.code or "").startswith("12"):
                default = (PL, "2499", True, "Новая статья — проверьте счёт")
            elif (item.code or "").startswith("11"):
                default = (PL, "2599", False, "Новая статья — проверьте счёт")
            else:
                default = (NONE, None, False, "")
        mode, acc, vat, note = default
        CFPLMap.objects.create(
            cf_item=item, mode=mode, account=account(acc) if acc else None, with_vat=vat, note=note
        )
        created += 1
    return created


def seed_all() -> dict:
    return {
        "accounts": ensure_accounts(),
        "departments": ensure_departments(),
        "vat": ensure_vat(),
        "maps": ensure_maps(),
    }
