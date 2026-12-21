"""Готовые группы прав: выдайте сотруднику группу — меню и рабочий стол покажут только его разделы."""

from django.db import migrations

APPS = ("core", "cp", "macro", "treasury", "gl", "pl", "dashboard", "tgbot")
REPORT_APPS = ("pl", "dashboard", "treasury", "gl", "cp", "macro")
BUDGET_EDIT = ("budgetversion", "budgetline", "budgetcell", "budgetedit", "cashbudgetcell", "cashbudgetline",
               "cashterm", "marketingcampaign", "notifyrecipient", "asset", "assetpayment")
STORE_VIEW = ("pl.plline", "pl.budgetversion", "pl.marketingcampaign", "pl.department")


def groups(apps, schema_editor):
    from django.contrib.auth.management import create_permissions

    for cfg in apps.get_app_configs():        # права новых моделей — до того, как их раздавать
        cfg.models_module = True
        create_permissions(cfg, verbosity=0, apps=apps)
        cfg.models_module = None

    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    perms = Permission.objects.select_related("content_type")

    def by(pred):
        return [p for p in perms if pred(p.content_type.app_label, p.content_type.model, p.codename)]

    spec = {
        "Финансы — полный доступ": by(lambda a, m, c: a in APPS),
        "Отчёты и бюджет — просмотр": by(lambda a, m, c: a in REPORT_APPS and c.startswith("view_")),
        "Бюджет — редактирование": by(lambda a, m, c: (a in REPORT_APPS and c.startswith("view_"))
                                      or (a == "pl" and m in BUDGET_EDIT)),
        "Руководитель магазина": by(lambda a, m, c: c.startswith("view_") and f"{a}.{m}" in STORE_VIEW),
    }
    for name, plist in spec.items():
        g, _ = Group.objects.get_or_create(name=name)
        g.permissions.add(*plist)


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("pl", "0025_gph"),
        ("treasury", "0022_rule_cascade"),
    ]

    operations = [migrations.RunPython(groups, migrations.RunPython.noop)]
