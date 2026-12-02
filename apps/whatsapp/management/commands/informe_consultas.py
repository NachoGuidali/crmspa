"""Cuántas consultas entraron, hasta dónde llegaron y cuántas terminaron en reserva.

Es la medida para saber si un cambio en el bot (o una campaña) sirvió. Las ventas tienen
demasiado ruido de por medio; esto mira el embudo, que se mueve antes.

    python manage.py informe_consultas                      # últimos 3 meses, por quincena
    python manage.py informe_consultas --por semana
    python manage.py informe_consultas --desde 2026-11-01 --por mes

Una "consulta" es una conversación nueva: el primer mensaje que entró de ese número. Se
cuentan también las archivadas, que si no el pasado parece más flaco de lo que fue.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta

from django.core.management.base import BaseCommand
from django.db.models import Min
from django.utils import timezone

from apps.reservas.models import Reserva
from apps.whatsapp.models import Mensaje, PasoConversacion


def _periodo(fecha, por):
    if por == 'semana':
        lunes = fecha - timedelta(days=fecha.weekday())
        return lunes, f'semana del {lunes.strftime("%d/%m")}'
    if por == 'mes':
        return fecha.replace(day=1), fecha.strftime('%m/%Y')
    inicio = fecha.replace(day=1 if fecha.day <= 15 else 16)
    return inicio, f'{fecha.strftime("%m/%Y")} {"1ª" if fecha.day <= 15 else "2ª"} quincena'


class Command(BaseCommand):
    help = 'Consultas nuevas, cuántas avanzaron y cuántas reservaron, por período.'

    def add_arguments(self, parser):
        parser.add_argument('--desde', help='YYYY-MM-DD. Default: 3 meses atrás.')
        parser.add_argument('--por', choices=['semana', 'quincena', 'mes'], default='quincena')

    def handle(self, *args, **opciones):
        por = opciones['por']
        if opciones.get('desde'):
            desde = datetime.strptime(opciones['desde'], '%Y-%m-%d').date()
        else:
            desde = timezone.localdate() - timedelta(days=90)

        # Una consulta nueva = el primer mensaje entrante de esa conversación.
        primeras = (
            Mensaje.objects.filter(direccion=Mensaje.Direccion.ENTRANTE)
            .values('conversacion_id')
            .annotate(primera=Min('timestamp'))
        )
        nuevas = defaultdict(int)
        conv_periodo = {}
        for fila in primeras:
            f = timezone.localtime(fila['primera']).date()
            if f < desde:
                continue
            clave, _ = _periodo(f, por)
            nuevas[clave] += 1
            conv_periodo[fila['conversacion_id']] = clave

        # De esas charlas, cuántas llegaron a algún paso de reserva (eligieron experiencia,
        # miraron fechas, dieron sus datos...). Sale del historial de pasos, no del estado
        # actual: una charla que avanzó y después volvió atrás igual avanzó.
        avanzaron = defaultdict(set)
        for paso in PasoConversacion.objects.filter(paso__startswith='turno_').values(
                'conversacion_id', 'paso'):
            clave = conv_periodo.get(paso['conversacion_id'])
            if clave:
                avanzaron[clave].add(paso['conversacion_id'])

        reservas = defaultdict(lambda: defaultdict(int))
        for r in Reserva.objects.filter(created_at__date__gte=desde).values('created_at', 'origen'):
            clave, _ = _periodo(timezone.localtime(r['created_at']).date(), por)
            reservas[clave][r['origen']] += 1

        claves = sorted(set(nuevas) | set(reservas))
        if not claves:
            self.stdout.write('No hay datos en ese rango.')
            return

        self.stdout.write(f'\nDesde {desde}, por {por}:\n')
        self.stdout.write(f'{"período":<24}{"consultas":>10}{"avanzaron":>11}{"reservas":>10}'
                          f'{"  (bot/manual)":<16}{"conversión":>11}')
        self.stdout.write('-' * 84)
        for clave in claves:
            _, etiqueta = _periodo(clave, por)
            n = nuevas.get(clave, 0)
            av = len(avanzaron.get(clave, ()))
            res = reservas.get(clave, {})
            total_res = sum(res.values())
            detalle = f"  ({res.get('whatsapp_bot', 0)}/{res.get('manual', 0)})"
            conv = f'{total_res / n * 100:.0f}%' if n else '—'
            self.stdout.write(f'{etiqueta:<24}{n:>10}{av:>11}{total_res:>10}{detalle:<16}{conv:>11}')
        self.stdout.write('-' * 84)
        self.stdout.write(
            f'{"TOTAL":<24}{sum(nuevas.values()):>10}'
            f'{sum(len(v) for v in avanzaron.values()):>11}'
            f'{sum(sum(v.values()) for v in reservas.values()):>10}\n')
        self.stdout.write(
            '\n"avanzaron" = charlas que llegaron a elegir experiencia, mirar fechas o dar sus '
            'datos.\n"reservas" cuenta por fecha de carga, no por fecha del turno.\n')
