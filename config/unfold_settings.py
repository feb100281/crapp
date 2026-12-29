from django.urls import reverse_lazy
from django.templatetags.static import static

from config.perms import view

UNFOLD_SETTINGD = {
    "SITE_TITLE": "COSMORELAX",
    "SITE_HEADER": "COSMORELAX",
    "SITE_SUBHEADER": "Управленческий дашборд",
    # "SITE_ICON": lambda request: static("img/logo.svg"),
    "DASHBOARD_CALLBACK": "config.dashboard.dashboard_callback",

    # "SITE_SYMBOL": lambda request: static("img/logo.svg"),
    "SHOW_HISTORY": True,
    "SHOW_VIEW_ON_SITE": False,
    "SHOW_BACK_BUTTON": True,
    "BORDER_RADIUS": "10px",
    "COLORS": {
        # Кобальт логотипа COSMORELAX как primary; base/font — дефолтные Unfold
        "primary": {
            "50":  "#F6F8FD",
            "100": "#EEF1FB",
            "200": "#DFE4F1",
            "300": "#B4C0EC",
            "400": "#8193D9",
            "500": "#3A57D2",
            "600": "#102EA0",  # логотип
            "700": "#0D2687",
            "800": "#0B1F6A",
            "900": "#081753",
            "950": "#050E35",
        },
    },
    "STYLES": [
        lambda request: static("css/output.css"),
        lambda request: static("css/cosmo.css") + "?v=112",  # сбросить кэш браузера при правках
    ],
    "SIDEBAR": {
        "show_search": True,
        "show_all_applications": True,
        "navigation": [
            {
                "title": "Главная",
                "separator": False,
                "collapsible": False,
                "items": [
                    {
                        "title": "Рабочий стол",
                        "icon": "space_dashboard",
                        "link": reverse_lazy("admin:index"),
                    },
                ],
            },
            {
                "title": "Система",
                "separator": True,
                "collapsible": True,
                "items": [
                    {
                        "title": "Группы",
                        "icon": "group",
                        "link": reverse_lazy("admin:auth_group_changelist"),
                        "permission": view("auth.group"),
                    },
                    {
                        "title": "Пользователи",
                        "icon": "person_3",
                        "link": reverse_lazy("admin:auth_user_changelist"),
                        "permission": view("auth.user"),
                    },
                    {
                        "title": "Telegram-бот: пользователи",
                        "icon": "send",
                        "link": reverse_lazy("admin:tgbot_tguser_changelist"),
                        "permission": view("tgbot.tguser"),
                    },
                    {
                        "title": "Telegram-бот: приглашения",
                        "icon": "link",
                        "link": reverse_lazy("admin:tgbot_tginvite_changelist"),
                        "permission": view("tgbot.tginvite"),
                    },
                    {
                        "title": "Команды",
                        "icon": "wand_shine",
                        "link": reverse_lazy("admin:core_jobs_changelist"),
                        "permission": view("core.jobs"),
                    },
                ],
            },
            # Главная книга
            {
                "title": "Главная книга",
                "separator": True,
                "collapsible": True,
                "items": [
                    {
                        "title": "План счетов",
                        "icon": "account_tree",
                        "link": reverse_lazy("admin:gl_glaccount_changelist"),
                        "permission": view("gl.glaccount"),
                    },
                    {
                        "title": "Журнал проводок",
                        "icon": "menu_book",
                        "link": reverse_lazy("admin:gl_journalentry_changelist"),
                        "permission": view("gl.journalentry"),
                    },
                ],
            },
            # Дашборды
            {
                "title": "Дашборды",
                "separator": True,
                "collapsible": True,
                "items": [
                    {
                        "title": "Отчёт ДДС",
                        "icon": "table_chart",
                        "link": reverse_lazy("admin:dashboard_cashflow_changelist"),
                        "permission": view("dashboard.cashflow"),
                    },
                    {
                        "title": "Остатки по дням",
                        "icon": "account_balance_wallet",
                        "link": reverse_lazy("admin:dashboard_cashbalanceday_changelist"),
                        "permission": view("dashboard.cashbalanceday"),
                    },
                    {
                        "title": "P&L",
                        "icon": "monitoring",
                        "link": reverse_lazy("admin:pl_plline_changelist"),
                        "permission": view("pl.plline"),
                    },
                    {
                        "title": "Сверка с банком",
                        "icon": "fact_check",
                        "link": reverse_lazy("admin:dashboard_cashcheck_changelist"),
                        "permission": view("dashboard.cashcheck"),
                    },
                    {
                        "title": "Контрагенты и статьи",
                        "icon": "manage_search",
                        "link": reverse_lazy("admin:dashboard_cpaudit_changelist"),
                        "permission": view("dashboard.cpaudit"),
                    },
                ],
            },
            # Бюджет
            {
                "title": "Бюджет",
                "separator": True,
                "collapsible": True,
                "items": [
                    {"title": "Бюджеты и сценарии", "icon": "request_quote", "link": reverse_lazy("admin:pl_budgetversion_changelist"), "permission": view("pl.budgetversion")},
                    {"title": "Бюджетодержатели", "icon": "account_tree", "link": reverse_lazy("admin:pl_budgetowner_changelist"), "permission": view("pl.budgetowner")},
                    {"title": "Бюджеты держателей", "icon": "description", "link": reverse_lazy("admin:pl_budgetowner_book"), "permission": view("pl.budgetowner")},
                    {"title": "Календарь маркетинга", "icon": "calendar_month", "link": reverse_lazy("admin:pl_marketingcampaign_calendar"), "permission": view("pl.marketingcampaign")},
                    {"title": "Условия оплат", "icon": "schedule", "link": reverse_lazy("admin:pl_cashterm_changelist"), "permission": view("pl.cashterm")},
                    {"title": "Рассылка", "icon": "send", "link": reverse_lazy("admin:pl_pulse_send"), "permission": view("pl.notifyrecipient")},
                ],
            },
            # Капвложения
            {
                "title": "Капвложения",
                "separator": True,
                "collapsible": True,
                "items": [
                    {"title": "Реестр капвложений", "icon": "inventory_2", "link": reverse_lazy("admin:pl_asset_changelist"), "permission": view("pl.asset")},
                    {"title": "Разбор платежей", "icon": "inbox", "link": reverse_lazy("admin:pl_asset_inbox"), "permission": view("pl.asset")},
                    {"title": "Окупаемость магазинов", "icon": "savings", "link": reverse_lazy("admin:pl_asset_payback"), "permission": view("pl.asset")},
                ],
            },
            # P&L: справочники и данные 1С
            {
                "title": "P&L — настройки и данные",
                "separator": True,
                "collapsible": True,
                "items": [
                    {"title": "Настройки P&L", "icon": "tune", "link": reverse_lazy("admin:pl_plsettings_changelist"), "permission": view("pl.plsettings")},
                    {"title": "Привязка статей ДДС", "icon": "link", "link": reverse_lazy("admin:pl_cfplmap_changelist"), "permission": view("pl.cfplmap")},
                    {"title": "Правила подразделений", "icon": "call_split", "link": reverse_lazy("admin:pl_deptrule_changelist"), "permission": view("pl.deptrule")},
                    {"title": "Равномерные начисления", "icon": "date_range", "link": reverse_lazy("admin:pl_accrual_changelist"), "permission": view("pl.accrual")},
                    {"title": "Распределение общих расходов", "icon": "pie_chart", "link": reverse_lazy("admin:pl_allocrule_changelist"), "permission": view("pl.allocrule")},
                    {"title": "Продажи 1С", "icon": "shopping_cart", "link": reverse_lazy("admin:pl_saleline_changelist"), "permission": view("pl.saleline")},
                    {"title": "Приходы 1С", "icon": "inventory_2", "link": reverse_lazy("admin:pl_incomeline_changelist"), "permission": view("pl.incomeline")},
                    {"title": "Зарплата и взносы", "icon": "payments", "link": reverse_lazy("admin:pl_payrollline_changelist"), "permission": view("pl.payrollline")},
                    {"title": "Загруженные файлы 1С", "icon": "upload_file", "link": reverse_lazy("admin:pl_importedfile_changelist"), "permission": view("pl.importedfile")},
                ],
            },
            # Справочники
            {
                "title": "Справочники",
                "separator": True,
                "collapsible": True,
                "items": [
                    {
                        "title": "Контрагенты",
                        "icon": "groups",
                        "link": reverse_lazy("admin:cp_cp_changelist"),
                        "permission": view("cp.cp"),
                    },
                    {"title": "Подразделения", "icon": "storefront", "link": reverse_lazy("admin:pl_department_changelist"), "permission": view("pl.department")},
                    {"title": "Подразделения из 1С", "icon": "sync_alt", "link": reverse_lazy("admin:pl_department_match_1c"), "permission": view("pl.department")},
                    {"title": "Города", "icon": "location_city", "link": reverse_lazy("admin:pl_city_changelist"), "permission": view("pl.city")},
                    {"title": "Сотрудники", "icon": "badge", "link": reverse_lazy("admin:pl_employee_changelist"), "permission": view("pl.employee")},
                    {"title": "Комитенты", "icon": "inventory", "link": reverse_lazy("admin:pl_committent_changelist"), "permission": view("pl.committent")},
                    {"title": "Посредники и комиссионеры", "icon": "handshake", "link": reverse_lazy("admin:pl_intermediary_changelist"), "permission": view("pl.intermediary")},
                    {"title": "Ставки НДС", "icon": "percent", "link": reverse_lazy("admin:pl_vatrate_changelist"), "permission": view("pl.vatrate")},
                    {
                        "title": "Макро",
                        "icon": "candlestick_chart",
                        "link": reverse_lazy("admin:macro_fx_changelist"),
                        "permission": view("macro.fx"),
                    },
                ],
            },
            # Казначейство
            {
                "title": "Казначейство",
                "separator": True,
                "collapsible": True,
                "items": [
                    {
                        "title": "Банковские выписки",
                        "icon": "receipt",
                        "link": reverse_lazy("admin:treasury_statement_changelist"),
                        "permission": view("treasury.statement"),
                    },
                    {
                        "title": "Операции по выпискам",
                        "icon": "list_alt",
                        "link": reverse_lazy("admin:treasury_bsline_changelist"),
                        "permission": view("treasury.bsline"),
                    },
                    {
                        "title": "Банковские счета",
                        "icon": "account_balance_wallet",
                        "link": reverse_lazy("admin:treasury_bankaccount_changelist"),
                        "permission": view("treasury.bankaccount"),
                    },
                    {
                        "title": "Статьи ДДС",
                        "icon": "account_tree",
                        "link": reverse_lazy("admin:treasury_cfitem_tree"),
                        "permission": view("treasury.cfitem"),
                    },
                    {
                        "title": "Резолверы контрагентов",
                        "icon": "person_pin",
                        "link": reverse_lazy("admin:treasury_cpresolver_changelist"),
                        "permission": view("treasury.cpresolver"),
                    },
                    {
                        "title": "Резолверы КБК",
                        "icon": "rule",
                        "link": reverse_lazy("admin:treasury_kbkresolver_changelist"),
                        "permission": view("treasury.kbkresolver"),
                    },
                    {
                        "title": "Резолверы счетов",
                        "icon": "pin",
                        "link": reverse_lazy("admin:treasury_baresolver_changelist"),
                        "permission": view("treasury.baresolver"),
                    },
                    {
                        "title": "Резолверы: между своими",
                        "icon": "sync_alt",
                        "link": reverse_lazy("admin:treasury_icresolver_changelist"),
                        "permission": view("treasury.icresolver"),
                    },
                    {
                        "title": "Касса",
                        "icon": "point_of_sale",
                        "link": reverse_lazy("admin:treasury_cashline_changelist"),
                        "permission": view("treasury.cashline"),
                    },
                ],
            },
            
                      
        ],
    },
    "TABS": [
        {
            "models": ["cp.cp", "cp.gr", "cp.cpgroup"],
            "items": [
                {
                    "title": "Контрагенты",
                    "link": reverse_lazy("admin:cp_cp_changelist"),
                    "permission": view("cp.cp"),
                },
                {
                    "title": "Компании группы",
                    "link": reverse_lazy("admin:cp_gr_changelist"),
                    "permission": view("cp.gr"),
                },
                {
                    "title": "Группы контрагентов",
                    "link": reverse_lazy("admin:cp_cpgroup_changelist"),
                    "permission": view("cp.cpgroup"),
                },
            ],
        },
        {
            "models": [
                "treasury.statement",
                "treasury.bankaccount",
                "treasury.cfitem",
                "treasury.bsline",
                "treasury.cpresolver",
                "treasury.kbkresolver",
                "treasury.baresolver",
                "treasury.icresolver",
            ],
            "items": [
                {
                    "title": "Банковские выписки",
                    "link": reverse_lazy("admin:treasury_statement_changelist"),
                    "permission": view("treasury.statement"),
                },
                {
                    "title": "Операции по выпискам",
                    "link": reverse_lazy("admin:treasury_bsline_changelist"),
                    "permission": view("treasury.bsline"),
                },
                {
                    "title": "Банковские счета",
                    "link": reverse_lazy("admin:treasury_bankaccount_changelist"),
                    "permission": view("treasury.bankaccount"),
                },
                {
                    "title": "Статьи ДДС",
                    "link": reverse_lazy("admin:treasury_cfitem_tree"),
                    "permission": view("treasury.cfitem"),
                },
                {
                    "title": "Резолверы контрагентов",
                    "link": reverse_lazy("admin:treasury_cpresolver_changelist"),
                    "permission": view("treasury.cpresolver"),
                },
                {
                    "title": "Резолверы КБК",
                    "link": reverse_lazy("admin:treasury_kbkresolver_changelist"),
                    "permission": view("treasury.kbkresolver"),
                },
                {
                    "title": "Резолверы счетов",
                    "link": reverse_lazy("admin:treasury_baresolver_changelist"),
                    "permission": view("treasury.baresolver"),
                },
                {
                    "title": "Между своими",
                    "link": reverse_lazy("admin:treasury_icresolver_changelist"),
                    "permission": view("treasury.icresolver"),
                },
            ],
        },
        {
            "models": ["treasury.cashline", "treasury.cashtransfer", "treasury.cashresolver"],
            "items": [
                {
                    "title": "Операции по кассе",
                    "link": reverse_lazy("admin:treasury_cashline_changelist"),
                    "permission": view("treasury.cashline"),
                },
                {
                    "title": "Резолверы кассы",
                    "link": reverse_lazy("admin:treasury_cashresolver_changelist"),
                    "permission": view("treasury.cashresolver"),
                },
                {
                    "title": "Касса → банк",
                    "link": reverse_lazy("admin:treasury_cashtransfer_changelist"),
                    "permission": view("treasury.cashtransfer"),
                },
            ],
        },
    ],
    
    
}