"""Busca solo las fallas que hasta ahora encontrábamos leyendo conversaciones a mano.

Cada detector salió de un caso real. No reemplaza mirar una charla cuando hay una queja: lo
que hace es que no dependa de que alguien se queje. Los diez errores de diciembre de 2026
aparecieron todos porque el dueño pegó una conversación en un chat.

Devuelve una lista de hallazgos; `informe_diario` los manda por mail.
"""
import re
import unicodedata
from collections import Counter
from datetime import timedelta

from django.utils import timezone

PRECIO = re.compile(r'precio|cuanto (sale|cuesta|esta)|valor|cuesta|costo|tarifa|presupuesto|cotiz')
# Preguntas del bot agrupadas por TEMA: el modelo reformula cada vez, así que comparar el
# texto exacto no sirve. El 13/12/2026 le preguntó cuatro veces lo mismo a Carla con cuatro
# redacciones distintas, y la clienta terminó preguntando si hablaba con una IA.
TEMAS = {
    'confirmar la versión': re.compile(
        r'(confirm|vamos con|queres|elegis|preferis).{0,60}(clasic|premium)'),
    'para cuántas personas': re.compile(r'cuantas (personas|son|serian|van)'),
    'qué experiencia le interesa': re.compile(r'cual te interesa|que experiencia'),
    'confirmar la fecha': re.compile(r'confirm.{0,40}(fecha|dia|turno)'),
}


def _plano(texto):
    s = unicodedata.normalize('NFD', str(texto or ''))
    return ''.join(c for c in s if unicodedata.category(c) != 'Mn').lower()


def revisar(horas=24):
    """Las charlas con actividad en las últimas `horas`, una por una."""
    from apps.reservas.models import Reserva
    from apps.whatsapp.models import Conversacion, Mensaje

    desde = timezone.now() - timedelta(hours=horas)
    hallazgos = []

    for conv in (Conversacion.objects.filter(ultimo_mensaje_at__gte=desde)
                 .select_related('contacto').order_by('ultimo_mensaje_at')):
        mensajes = list(conv.mensajes.filter(eliminado=False).order_by('timestamp'))
        if not mensajes:
            continue
        quien = conv.get_display_name()
        nuestros = [m for m in mensajes if m.direccion == Mensaje.Direccion.SALIENTE]
        del_cliente = [m for m in mensajes if m.direccion == Mensaje.Direccion.ENTRANTE]
        texto_cliente = _plano(' | '.join(m.contenido or '' for m in del_cliente))

        # 1. Pidió el precio y nunca le llegó. Le pasó a Romina el 08/12 y se fue.
        if PRECIO.search(texto_cliente) and not any('$' in (m.contenido or '') for m in nuestros):
            hallazgos.append(('Pidió precio y no se lo mandamos', quien, conv.telefono))

        # 2. Mandó una imagen y no hay reserva ni voucher esperando revisión: el comprobante
        #    quedó en el inbox sin que nadie se entere. Carla y Damián, 16/12.
        imagenes = [m for m in del_cliente
                    if m.tipo in (Mensaje.Tipo.IMAGEN, Mensaje.Tipo.DOCUMENTO) and m.timestamp >= desde]
        if imagenes:
            tiene_reserva = Reserva.objects.filter(
                contacto__telefono=conv.telefono,
                estado__in=[Reserva.Estado.PENDIENTE_APROBACION, Reserva.Estado.CONFIRMADO],
            ).exists()
            if not tiene_reserva and conv.estado != Conversacion.Estado.REQUIERE_ATENCION_HUMANA:
                hallazgos.append(('Mandó un comprobante y no quedó pegado a nada', quien, conv.telefono))

        # 3. El bot repite la misma pregunta. Carla, Caro, Gabriela y Karylove.
        cuenta = Counter()
        for m in nuestros:
            for frag in re.findall(r'¿([^?]{8,160})\?', _plano(m.contenido)):
                for tema, rx in TEMAS.items():
                    if rx.search(frag):
                        cuenta[tema] += 1
        for tema, veces in cuenta.items():
            if veces >= 3:
                hallazgos.append((f'Preguntó {veces} veces lo mismo: {tema}', quien, conv.telefono))

        # 4. Charla avanzada sin nada anotado: no entra en el embudo y el bot arranca a ciegas.
        estado_bot = conv.estado_bot or {}
        if len(del_cliente) >= 4 and not estado_bot.get('tipo_propuesta'):
            hallazgos.append(('Habló 4+ veces y no quedó anotado qué quería', quien, conv.telefono))

    # 5. Señas por vencer: el cupo se libera solo, pero conviene saberlo antes.
    for r in Reserva.objects.filter(
            estado=Reserva.Estado.PENDIENTE_SENA,
            vencimiento_sena__lte=timezone.now() + timedelta(hours=6),
            vencimiento_sena__gte=timezone.now()).select_related('contacto'):
        hallazgos.append((f'Seña por vencer ({r.fecha}): se libera el cupo',
                          r.contacto.nombre, r.contacto.telefono))
    return hallazgos
