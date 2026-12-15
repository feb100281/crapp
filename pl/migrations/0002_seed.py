"""Стартовые справочники P&L и две команды на странице «Команды»."""

from django.db import migrations

JOBS = [
    ("pl_import", "P&L: загрузить файлы 1С", "DATA",
     "Продажи, приходы, расчётные ведомости и взносы из папки (параметр folder). "
     "Каждый файл заменяет свой период. После загрузки P&L пересчитывается.",
     {"folder": "/Users/daria/Desktop/COSMO/08 1С для P&L"}),
    ("pl_build", "P&L: пересчитать", "ETL",
     "Пересобрать P&L после «ДДС и переоценка» или правок справочников "
     "(привязка статей, подразделения, посредники, сотрудники).",
     {}),
]


def forward(apps, schema_editor):
    from pl.services.seed import seed_all

    seed_all()

    Jobs = apps.get_model("core", "Jobs")
    for command, name, jobtype, description, param in JOBS:
        if not Jobs.objects.filter(command=command).exists():
            Jobs.objects.create(command=command, name=name, jobtype=jobtype,
                                description=description, param=param,
                                logfile=f"jobs/logs/{command}.log")


class Migration(migrations.Migration):
    dependencies = [
        ("pl", "0001_initial"),
        ("core", "0002_cash_desk_job"),
        ("dashboard", "0004_fxrate"),
    ]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
