from django.db import migrations


def registrar(apps, schema_editor):
    try:
        CrontabSchedule = apps.get_model('django_celery_beat', 'CrontabSchedule')
        PeriodicTask = apps.get_model('django_celery_beat', 'PeriodicTask')
        # 9 de la mañana, hora local del spa: el equipo lo ve al abrir.
        horario, _ = CrontabSchedule.objects.get_or_create(
            minute='0', hour='9', day_of_week='*', day_of_month='*', month_of_year='*')
        PeriodicTask.objects.get_or_create(
            name='Revisión diaria del bot',
            defaults={'crontab': horario, 'task': 'apps.automations.tasks.informe_diario_bot',
                      'enabled': True},
        )
    except Exception:
        pass


def quitar(apps, schema_editor):
    try:
        PeriodicTask = apps.get_model('django_celery_beat', 'PeriodicTask')
        PeriodicTask.objects.filter(name='Revisión diaria del bot').delete()
    except Exception:
        pass


class Migration(migrations.Migration):
    dependencies = [
        ('automations', '0007_alter_automatizacion_tipo'),
        ('django_celery_beat', '0001_initial'),
    ]
    operations = [migrations.RunPython(registrar, quitar)]
