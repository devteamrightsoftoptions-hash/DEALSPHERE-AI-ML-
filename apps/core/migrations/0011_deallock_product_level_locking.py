from datetime import timedelta

from django.db import migrations, models
import django.db.models.deletion
from django.utils import timezone


def backfill_deal_lock_fields(apps, schema_editor):
    DealLock = apps.get_model("core", "DealLock")
    now = timezone.now()

    for lock in DealLock.objects.all().order_by("id"):
        if not lock.offer_id:
            lock.delete()
            continue

        locked_at = lock.created_at or now
        expiry_time = lock.locked_until or (locked_at + timedelta(hours=max(lock.lock_duration_hours or 24, 1)))
        is_active = bool(lock.status == "active" and expiry_time > now)

        lock.product_id = lock.offer.product_id
        lock.locked_at = locked_at
        lock.expiry_time = expiry_time
        lock.is_active = is_active
        if not is_active and lock.status == "active":
            lock.status = "expired"
        lock.save(
            update_fields=[
                "product",
                "locked_at",
                "expiry_time",
                "is_active",
                "status",
                "updated_at",
            ]
        )

    seen_active = set()
    for lock in (
        DealLock.objects.filter(is_active=True)
        .order_by("user_id", "product_id", "-locked_at", "-created_at", "-id")
    ):
        key = (lock.user_id, lock.product_id)
        if key in seen_active:
            lock.is_active = False
            lock.status = "expired"
            lock.save(update_fields=["is_active", "status", "updated_at"])
            continue
        seen_active.add(key)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0010_rename_deal_locks_user_status_idx_deal_locks_user_id_64a0c2_idx_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="deallock",
            name="product",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="deal_locks",
                to="core.product",
            ),
        ),
        migrations.AlterField(
            model_name="deallock",
            name="offer",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="locks",
                to="core.offer",
            ),
        ),
        migrations.AddField(
            model_name="deallock",
            name="locked_at",
            field=models.DateTimeField(auto_now_add=True, null=True),
        ),
        migrations.AddField(
            model_name="deallock",
            name="expiry_time",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="deallock",
            name="is_active",
            field=models.BooleanField(default=True),
        ),
        migrations.RunPython(backfill_deal_lock_fields, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="deallock",
            name="product",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="deal_locks",
                to="core.product",
            ),
        ),
        migrations.AlterField(
            model_name="deallock",
            name="locked_at",
            field=models.DateTimeField(auto_now_add=True),
        ),
        migrations.AlterField(
            model_name="deallock",
            name="expiry_time",
            field=models.DateTimeField(),
        ),
        migrations.AddIndex(
            model_name="deallock",
            index=models.Index(fields=["user", "product"], name="deal_locks_user_pr_734f4c_idx"),
        ),
        migrations.AddIndex(
            model_name="deallock",
            index=models.Index(fields=["expiry_time"], name="deal_locks_expiry__dd4644_idx"),
        ),
        migrations.AddConstraint(
            model_name="deallock",
            constraint=models.UniqueConstraint(
                condition=models.Q(is_active=True),
                fields=("user", "product"),
                name="unique_active_deal_lock_per_user_product",
            ),
        ),
    ]
