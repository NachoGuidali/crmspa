"""Exporta las conversaciones en texto, para analizarlas (por ejemplo, con Claude).

Sale por pantalla para poder mandarlo a un archivo y adjuntarlo:

    python manage.py exportar_conversaciones > charlas.md
    python manage.py exportar_conversaciones --perdidas > charlas-perdidas.md
    python manage.py exportar_conversaciones --desde 2026-11-01 --limite 40 > charlas.md

Por defecto va SIN datos personales: ni nombres ni teléfonos, porque para analizar cómo se
vende no hacen falta y el archivo termina en manos de un tercero. Con `--con-datos` salen
igual, pero es una decisión consciente del dueño de los datos.

Los mensajes largos del bot (la ficha de un circuito son 25 líneas) se recortan: lo que
importa es el ida y vuelta, no repetir el catálogo 80 veces.
"""
from collections import defaultdict
from datetime import datetime, timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.reservas.models import Reserva
from apps.whatsapp.models import Conversacion, Mensaje

LARGO_MAXIMO = 420


class Command(BaseCommand):
    help = 'Exporta las conversaciones en texto plano para analizarlas.'

    def add_arguments(self, parser):
        parser.add_argument('--desde', help='YYYY-MM-DD. Default: 60 días atrás.')
        parser.add_argument('--limite', type=int, default=120)
        parser.add_argument('--perdidas', action='store_true',
                            help='Solo las que NO terminaron en reserva, que son las que '
                                 'enseñan algo.')
        parser.add_argument('--con-datos', action='store_true',
                            help='Incluir nombres y teléfonos. Por defecto se omiten.')

    def handle(self, *args, **opciones):
        if opciones.get('desde'):
            desde = datetime.strptime(opciones['desde'], '%Y-%m-%d').date()
        else:
            desde = timezone.localdate() - timedelta(days=60)
        anonimo = not opciones['con_datos']

        # Qué teléfonos terminaron reservando, para marcar cada charla con su desenlace.
        reservaron = defaultdict(list)
        for r in Reserva.objects.select_related('contacto', 'circuito').all():
            reservaron[r.contacto.telefono].append(r)

        convs = (
            Conversacion.objects.filter(ultimo_mensaje_at__date__gte=desde)
            .order_by('ultimo_mensaje_at')
        )

        bloques = []
        totales = defaultdict(int)
        for conv in convs:
            mensajes = list(conv.mensajes.filter(eliminado=False)
                            .exclude(direccion=Mensaje.Direccion.SALIENTE,
                                     status=Mensaje.Status.FALLIDO)
                            .order_by('timestamp'))
            if not mensajes:
                continue
            reservas = reservaron.get(conv.telefono, [])
            if opciones['perdidas'] and reservas:
                continue

            totales['charlas'] += 1
            totales['con_reserva'] += 1 if reservas else 0
            paso = (conv.estado_bot or {}).get('estado_flujo') or 'nuevo'
            totales[f'paso:{paso}'] += 1

            quien = f'charla {totales["charlas"]}' if anonimo else conv.get_display_name()
            cabecera = [f'### {quien}']
            inicio = timezone.localtime(mensajes[0].timestamp)
            cabecera.append(f'- arrancó: {inicio.strftime("%d/%m/%Y %H:%M")} · '
                            f'{len(mensajes)} mensajes · quedó en el paso "{paso}"')
            if reservas:
                r = reservas[0]
                cabecera.append(f'- DESENLACE: **reservó** — {r.circuito.nombre}, '
                                f'{r.cantidad_personas} personas, {r.fecha}, {r.estado}, '
                                f'${r.total:,.0f}'.replace(',', '.') + f' ({r.origen})')
            else:
                cabecera.append('- DESENLACE: **no reservó**')

            lineas = []
            for m in mensajes:
                texto = (m.transcripcion or m.contenido or '').strip()
                if not texto:
                    texto = f'[{m.tipo}]'
                if len(texto) > LARGO_MAXIMO:
                    texto = texto[:LARGO_MAXIMO].rstrip() + f' […recortado, {len(texto)} caracteres]'
                texto = texto.replace('\n', ' ⏎ ')
                hora = timezone.localtime(m.timestamp).strftime('%d/%m %H:%M')
                quien_msg = 'CLIENTE' if m.direccion == Mensaje.Direccion.ENTRANTE else 'SPA'
                lineas.append(f'{hora}  {quien_msg}: {texto}')
            bloques.append('\n'.join(cabecera) + '\n\n```\n' + '\n'.join(lineas) + '\n```\n')

        bloques = bloques[-opciones['limite']:]

        self.stdout.write('# Conversaciones de WhatsApp — Spa de Campo Cuatro Raíces\n')
        self.stdout.write(
            f'Desde {desde}. {totales["charlas"]} charlas, {totales["con_reserva"]} terminaron '
            f'en reserva ({totales["con_reserva"] / max(totales["charlas"], 1) * 100:.0f}%).\n')
        self.stdout.write(
            'El spa es exclusivo: entra un solo grupo por turno. Experiencias: Spa de Parejas '
            '(2 personas), Spa Grupal (3 a 8) y Despedida de Soltera (4 a 12), cada una en '
            'versión clásica y premium. Turnos de 11 a 16 y de 16:30 a 21:30, todos los días. '
            'Se reserva con una seña del 50% por transferencia. "SPA" es el bot (se llama '
            'María) salvo cuando contesta alguien del equipo desde el inbox.\n')
        self.stdout.write('Dónde quedaron las charlas:\n')
        for clave, n in sorted(((k, v) for k, v in totales.items() if k.startswith('paso:')),
                               key=lambda x: -x[1]):
            self.stdout.write(f'- {clave[5:]}: {n}')
        self.stdout.write('\n---\n')
        for bloque in bloques:
            self.stdout.write(bloque)
