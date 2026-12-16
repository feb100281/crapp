"""
Загрузка файлов 1С для P&L: продажи, приходы, расчётные ведомости, взносы.

Параметры задачи (Jobs.param):
    {"folder": "/Users/daria/Desktop/COSMO/08 1С для P&L"}   папка с файлами (ищет и во вложенных)
    {"force": true}                                        перезагрузить уже загруженные
После загрузки сразу пересобирает P&L (как «P&L: пересчитать»).
"""

from pathlib import Path

from django.core.management.base import BaseCommand
from django.utils import timezone

from core.models.jobs import Jobs

from ...services.build import build
from ...services.importers import load_folder
from .pl_build import report

LINE = "=" * 60


class Command(BaseCommand):
    help = "P&L: загрузить файлы 1С из папки и пересчитать"

    def add_arguments(self, parser):
        parser.add_argument("job_id", type=int)

    def handle(self, *args, **options):
        job = Jobs.objects.get(pk=options["job_id"])
        params = job.param or {}
        with open(job.logfile.path, "w", encoding="utf-8") as log:
            def writelog(text=""):
                log.write(str(text) + "\n")
                log.flush()
                self.stdout.write(str(text))

            writelog(f"{timezone.now()}: Start {job.command} ({job.name})")
            writelog(LINE)
            folder = params.get("folder")
            if not folder:
                writelog("ERROR: не задана папка — параметр folder")
                raise ValueError("не задана папка: параметр folder")
            root = Path(folder).expanduser()
            if not root.is_dir():
                writelog(f"ERROR: папки нет: {root}")
                raise FileNotFoundError(root)
            writelog(f"Папка: {root}")
            try:
                n = load_folder(root, writelog, force=bool(params.get("force")))
                writelog(f"Загружено файлов: {n}")
                writelog(LINE)
                report(build(writelog), writelog)
            except Exception as e:
                writelog(f"ERROR: {type(e).__name__}: {e}")
                if "no such column" in str(e) or "no such table" in str(e):
                    writelog("Похоже, не применены миграции: перезапустите Космо ярлыком «Космо — запустить».")
                raise
            writelog(LINE)
            writelog(f"{timezone.now()}: Done")
