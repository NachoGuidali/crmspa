"""Informe diario de fallas del bot: lo que antes había que encontrar leyendo charlas.

    python manage.py informe_diario            # lo muestra
    python manage.py informe_diario --mail     # lo manda por mail al equipo

Lo corre Celery todas las mañanas (ver la migración que registra la tarea). Si no hay nada
que avisar, no manda mail: un informe que llega todos los días diciendo "todo bien" se deja
de leer a la semana.
"""
from django.core.management.base import BaseCommand

from apps.automations.revision import revisar


class Command(BaseCommand):
    help = 'Revisa las charlas del último día y lista las fallas del bot.'

    def add_arguments(self, parser):
        parser.add_argument('--horas', type=int, default=24)
        parser.add_argument('--mail', action='store_true', help='Mandarlo por mail al equipo.')

    def handle(self, *args, **opciones):
        hallazgos = revisar(opciones['horas'])
        if not hallazgos:
            self.stdout.write(self.style.SUCCESS(
                f'Sin novedades en las últimas {opciones["horas"]} horas.'))
            return

        lineas = [f'{len(hallazgos)} cosa(s) para mirar de las últimas {opciones["horas"]} horas:', '']
        for titulo, quien, telefono in hallazgos:
            lineas.append(f'• {titulo}')
            lineas.append(f'    {quien} — {telefono}')
        cuerpo = '\n'.join(lineas)
        self.stdout.write(cuerpo)

        if opciones['mail']:
            from apps.configuracion.tasks import notificar_evento

            notificar_evento.delay(f'Revisión del bot: {len(hallazgos)} cosa(s) para mirar', cuerpo)
            self.stdout.write(self.style.SUCCESS('\nMandado por mail.'))
