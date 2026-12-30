"""Бюджетодержатели (центры ответственности): кто управляет какими статьями P&L."""

from django.db import models
from django.utils import timezone

from gl.models import GLAccount


class BudgetOwner(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Бюджетодержатель")
    person = models.CharField(max_length=200, blank=True, default="", verbose_name="Ответственный")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")
    sort = models.PositiveSmallIntegerField(default=100, verbose_name="Порядок")
    is_active = models.BooleanField(default=True, verbose_name="Активен")
    department = models.ForeignKey("pl.Department", null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="budget_owners", verbose_name="Подразделение",
                                   help_text="Для бюджета подразделения: держатель планирует любые статьи, "
                                             "но только этого подразделения. Пусто — обычный держатель по статьям.")

    class Meta:
        verbose_name = "Бюджетодержатель"
        verbose_name_plural = "Бюджетодержатели"
        ordering = ("sort", "name")

    def __str__(self):
        return self.name

    def codes(self) -> list[str]:
        """Счета держателя с подсчетами; подсчёт, закреплённый за другим держателем, — у того."""
        own = {oa.account_id for oa in OwnerAccount.objects.filter(owner=self)}
        taken = {} if self.department_id else dict(
            OwnerAccount.objects.exclude(owner=self).filter(owner__department__isnull=True)
            .values_list("account_id", "owner_id"))
        accs = {a.pk: a for a in GLAccount.objects.all()}
        kids = {}
        for a in accs.values():
            kids.setdefault(a.parent_id, []).append(a.pk)
        out, stack = [], list(own)
        while stack:
            pk = stack.pop()
            out.append(accs[pk].code)
            stack += [k for k in kids.get(pk, []) if k not in taken]
        return sorted(set(out))


class OwnerAccount(models.Model):
    """Статья P&L за держателем; счёт-группа — со всеми подсчетами.
    У держателей по статьям статья одна на всех; у держателей-подразделений — список статей для ввода."""

    owner = models.ForeignKey(BudgetOwner, on_delete=models.CASCADE, related_name="accounts",
                              verbose_name="Бюджетодержатель")
    account = models.ForeignKey(GLAccount, on_delete=models.CASCADE, related_name="owner_links",
                                verbose_name="Статья P&L", limit_choices_to={"section__gte": 20})

    class Meta:
        verbose_name = "Статья бюджетодержателя"
        verbose_name_plural = "Статьи бюджетодержателя"
        constraints = [models.UniqueConstraint(fields=["owner", "account"], name="uniq_owner_account")]

    def __str__(self):
        return f"{self.account} → {self.owner}"


class OwnerBudgetLine(models.Model):
    """Строка бюджета держателя в его терминах; суммы по статье идут в бюджет P&L ручными суммами по месяцам."""

    version = models.ForeignKey("pl.BudgetVersion", on_delete=models.CASCADE, related_name="owner_lines")
    owner = models.ForeignKey(BudgetOwner, on_delete=models.CASCADE, related_name="lines")
    name = models.CharField(max_length=200, verbose_name="Строка")
    account = models.ForeignKey(GLAccount, on_delete=models.PROTECT, related_name="+", verbose_name="Статья P&L")
    department = models.ForeignKey("pl.Department", on_delete=models.PROTECT, related_name="+",
                                   verbose_name="Подразделение")
    with_vat = models.BooleanField(default=True, verbose_name="Суммы с НДС")
    vat_free = models.BooleanField(default=False, verbose_name="НДС не облагается",
                                   help_text="Поставщик без НДС: в деньгах — ровно введённая сумма")
    months = models.JSONField(default=list, verbose_name="Суммы по месяцам")      # 12 чисел, как ввели
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")
    sort = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Строка бюджета держателя"
        verbose_name_plural = "Строки бюджета держателя"
        ordering = ("sort", "pk")

    def __str__(self):
        return f"{self.owner}: {self.name}"

    def values(self) -> list[float]:
        vals = [float(x or 0) for x in (self.months or [])][:12]
        return vals + [0.0] * (12 - len(vals))


class OwnerSkip(models.Model):
    """Статья, которую не планирует ни один держатель (ФОТ, себестоимость, амортизация) — план по правилам."""

    account = models.OneToOneField(GLAccount, on_delete=models.CASCADE, related_name="owner_skip",
                                   verbose_name="Статья P&L", limit_choices_to={"section__gte": 20})
    note = models.CharField(max_length=200, blank=True, default="", verbose_name="Почему")

    class Meta:
        verbose_name = "Статья без держателя"
        verbose_name_plural = "Статьи без держателя (план по правилам)"

    def __str__(self):
        return str(self.account)


class OwnerStatus(models.TextChoices):
    DRAFT = "DRAFT", "Черновик"
    SUBMITTED = "SUBMITTED", "Сдан на утверждение"
    APPROVED = "APPROVED", "Утверждён"


class OwnerApproval(models.Model):
    """Статус бюджета держателя в сценарии; утверждённый закрыт для правок."""

    version = models.ForeignKey("pl.BudgetVersion", on_delete=models.CASCADE, related_name="owner_approvals")
    owner = models.ForeignKey(BudgetOwner, on_delete=models.CASCADE, related_name="approvals")
    status = models.CharField(max_length=10, choices=OwnerStatus.choices, default=OwnerStatus.DRAFT,
                              verbose_name="Статус")
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name="Сдан")
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name="Утверждён")
    approved_by = models.CharField(max_length=150, blank=True, default="", verbose_name="Кем утверждён")

    class Meta:
        verbose_name = "Статус бюджета держателя"
        verbose_name_plural = "Статусы бюджетов держателей"
        constraints = [models.UniqueConstraint(fields=["version", "owner"], name="uniq_owner_approval")]
        permissions = [("approve_owner_budget", "Может утверждать бюджеты держателей")]

    @classmethod
    def of(cls, version, owner):
        return cls.objects.filter(version=version, owner=owner).first() or cls(version=version, owner=owner)

    def label(self) -> str:
        if self.status == OwnerStatus.APPROVED and self.approved_at:
            return f"утверждён {timezone.localtime(self.approved_at):%d.%m.%Y}"
        if self.status == OwnerStatus.SUBMITTED and self.submitted_at:
            return f"сдан на утверждение {timezone.localtime(self.submitted_at):%d.%m.%Y}"
        return "черновик"
