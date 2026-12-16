"""
Пересобрать витрину P&L из загруженных данных 1С, ведомостей и ДДС.

Запускать после «ДДС и переоценка» и после правок справочников
(привязка статей, подразделения, посредники, сотрудники).
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from core.models.jobs import Jobs

from ...services.build import build

LINE = "=" * 60


def _m(v) -> str:
    return f"{v:,.0f}".replace(",", " ")


def report(stats: dict, log) -> None:
    s, p, b = stats["sales"], stats["payroll"], stats["bank"]
    log(f"Продажи: {int(s.get('rows', 0))} строк, выручка без НДС {_m(s.get('revenue_net', 0))} ₽")
    if s.get("consignment_revenue"):
        log(f"  в т.ч. товары комитентов (в P&L только комиссия): {_m(s['consignment_revenue'])} ₽")
        if s.get("consignment_no_pct"):
            log(f"  ВНИМАНИЕ: у комитентов без % продажи на {_m(s['consignment_no_pct'])} ₽ — "
                f"вознаграждение оценено (выручка − цена комитента)")
    log(f"  себестоимость: {s.get('cost_source', '')}; {str(s.get('cost_method', '')).lower()}")
    if s.get("rc"):
        log(f"  по приходам: {int(s.get('rc_rows', 0))} строк на {_m(s['rc'])} ₽")
    if s.get("est_RATIO"):
        log(f"  оценка по доле группы (прихода нет): {int(s.get('est_rows', 0))} строк на {_m(s['est_RATIO'])} ₽")
    if s.get("no_cost_rows"):
        log(f"  ВНИМАНИЕ: не удалось определить себестоимость в {int(s['no_cost_rows'])} строках")
    log(f"Зарплата: начислено {_m(p.get('PAYROLL', 0))} ₽, взносы {_m(p.get('CONTRIB', 0))} ₽")
    if p.get("unknown_dept"):
        from ...services.build import unknown_payroll_depts

        names = ", ".join(n for n, _ in unknown_payroll_depts())
        log(f"  ВНИМАНИЕ: не распознаны подразделения из ведомостей ({names}) — начислено {_m(p['unknown_dept'])} ₽ "
            f"ушло в «Не распределено». Сопоставьте: Справочники → Подразделения → «Подразделения из 1С»")
    if p.get("no_dept"):
        log(f"  ВНИМАНИЕ: {_m(p['no_dept'])} ₽ у сотрудников без подразделения — ушло в «Не распределено»")
    if b.get("payroll_cash"):
        log(f"Зарплата по оплате (месяцы без ведомостей): {_m(-b['payroll_cash'])} ₽")
    log(f"Банк и касса в P&L: {_m(b.get('bank', 0))} ₽ без НДС, выделено НДС {_m(b.get('vat', 0))} ₽")
    if b.get("unallocated"):
        log(f"  ВНИМАНИЕ: не разнесено по статьям ДДС {_m(b['unallocated'])} ₽ — в P&L не попало")
    if b.get("no_map"):
        log(f"  ВНИМАНИЕ: статьи без привязки к P&L на {_m(b['no_map'])} ₽")
    log(f"Строк витрины: {stats['rows']}")


class Command(BaseCommand):
    help = "P&L: пересобрать витрину"

    def add_arguments(self, parser):
        parser.add_argument("job_id", type=int, nargs="?")

    def handle(self, *args, **options):
        if options.get("job_id") is None:
            report(build(self.stdout.write), self.stdout.write)
            return
        job = Jobs.objects.get(pk=options["job_id"])
        with open(job.logfile.path, "w", encoding="utf-8") as log:
            def writelog(text=""):
                log.write(str(text) + "\n")
                log.flush()
                self.stdout.write(str(text))

            writelog(f"{timezone.now()}: Start {job.command} ({job.name})")
            try:
                writelog(LINE)
                report(build(writelog), writelog)
            except Exception as e:
                writelog(f"ERROR: {type(e).__name__}: {e}")
                if "no such column" in str(e) or "no such table" in str(e):
                    writelog("Похоже, не применены миграции: перезапустите Космо ярлыком «Космо — запустить».")
                raise
            writelog(LINE)
            writelog(f"{timezone.now()}: Done")
