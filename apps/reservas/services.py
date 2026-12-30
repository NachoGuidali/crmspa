from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from apps.circuitos.models import Circuito, Extra
from apps.configuracion.models import ConfiguracionNegocio
from apps.configuracion import avisos
from apps.configuracion.models import AvisoInterno
from apps.contactos.models import Contacto
from apps.turnero.models import Turno
from utils.phone import normalize_ar_phone

from .models import Pago, Reserva, ReservaExtra


class ReservaError(Exception):
    """Error de negocio al crear/modificar una reserva (cupo, día no habilitado, etc.)."""


# Ventana del dedup heurístico de reservas del bot (cuando n8n no manda idempotency_key).
VENTANA_DEDUP_BOT_MINUTOS = 5


def _lock_slot(circuito_id, turno_id, fecha):
    """
    Toma un advisory lock de transacción para serializar la validación de cupo. Sin esto,
    dos reservas concurrentes leen el mismo cupo disponible y ambas insertan → sobreventa.
    El lock se libera solo al terminar la transacción. DEBE llamarse dentro de @transaction.atomic.

    - Modo exclusivo: el lock es por (turno, fecha), sin circuito, para que dos reservas de
      circuitos distintos en el mismo horario también se serialicen entre sí.
    - Modo por circuito: el lock es por (circuito, turno, fecha).
    """
    if ConfiguracionNegocio.get_solo().reserva_exclusiva_por_turno:
        key = f'reserva-slot-excl:{turno_id}-{fecha.isoformat()}'
    else:
        key = f'reserva-slot:{circuito_id}-{turno_id}-{fecha.isoformat()}'
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', [key])


def _validar_fecha_futura(fecha):
    if fecha < timezone.localdate():
        raise ReservaError('fecha_en_el_pasado')


def _resolver_extras(circuito, extras_data):
    """Valida una lista de extras pedidos (`[{"extra_id": 3, "cantidad": 2}, ...]`) contra el
    catálogo: tienen que existir, estar activos, y aplicar a este circuito (globales o propios
    de él). Devuelve una lista de (Extra, cantidad)."""
    resueltos = []
    for item in extras_data or []:
        if not isinstance(item, dict):
            raise ReservaError(f'extra_invalido: {item}')
        extra_id = item.get('extra_id') or item.get('id')
        try:
            cantidad = int(item.get('cantidad') or 1)
        except (TypeError, ValueError):
            raise ReservaError(f'extra_cantidad_invalida: {extra_id}')
        if cantidad < 1:
            raise ReservaError(f'extra_cantidad_invalida: {extra_id}')
        try:
            extra = Extra.objects.get(pk=extra_id, activo=True)
        except (Extra.DoesNotExist, TypeError, ValueError):
            raise ReservaError(f'extra_not_found: {extra_id}')
        if extra.circuito_id and extra.circuito_id != circuito.id:
            raise ReservaError(f'extra_no_aplica_al_circuito: {extra_id}')
        resueltos.append((extra, cantidad))
    return resueltos


def calcular_totales(*, circuito_id, fecha, cantidad_personas=1, extras=None):
    """Cuánto saldría una reserva con estos datos, sin crearla.

    Es la misma cuenta que hace `crear_reserva`, para que el formulario de carga manual pueda
    mostrar el total y la seña antes de guardar. Si se calculara aparte en la vista, los dos
    números se irían separando con el tiempo.
    """
    circuito = Circuito.objects.get(pk=circuito_id, activo=True)
    extras_resueltos = _resolver_extras(circuito, extras)
    extras_total = sum((e.precio * cant for e, cant in extras_resueltos), Decimal('0'))
    total = circuito.precio_para(fecha, cantidad_personas) + extras_total
    return {
        'total': total,
        'sena': circuito.monto_sena_para(fecha, cantidad_personas, monto_adicional=extras_total),
        'extras': extras_total,
    }


@transaction.atomic
def crear_reserva(
    *, telefono, nombre_contacto, circuito_id, turno_id, fecha,
    cantidad_personas=1, acompanantes=None, notas='', extras=None, medio_pago='',
):
    from apps.turnero.services import dia_habilitado, turnos_bloqueados

    telefono = normalize_ar_phone(telefono)
    _validar_fecha_futura(fecha)
    try:
        circuito = Circuito.objects.get(pk=circuito_id, activo=True)
    except Circuito.DoesNotExist:
        raise ReservaError('circuito_not_found')

    try:
        turno = Turno.objects.get(pk=turno_id, activo=True)
    except Turno.DoesNotExist:
        raise ReservaError('turno_not_found')

    if not turno.aplica_en(fecha):
        raise ReservaError('turno_no_aplica_ese_dia')

    if not dia_habilitado(fecha):
        raise ReservaError('dia_no_habilitado')

    bloqueados_ids, dia_completo, _ = turnos_bloqueados(circuito, fecha)
    if dia_completo or turno.id in bloqueados_ids:
        raise ReservaError('turno_bloqueado')

    extras_resueltos = _resolver_extras(circuito, extras)
    extras_total = sum((e.precio * cant for e, cant in extras_resueltos), Decimal('0'))

    # Serializa la validación de cupo de este slot puntual (anti-sobreventa).
    _lock_slot(circuito.id, turno.id, fecha)

    contacto, _ = Contacto.objects.get_or_create(
        telefono=telefono, defaults={'nombre': nombre_contacto or telefono},
    )
    # El nombre que la persona dio en la charla le gana al `pushName` de WhatsApp (que es con
    # el que se creó el contacto cuando escribió por primera vez). Antes solo se completaba si
    # el contacto no tenía nombre, así que la reserva quedaba a nombre de "username.gabriela".
    if nombre_contacto:
        contacto.actualizar_nombre(nombre_contacto)

    config = ConfiguracionNegocio.get_solo()
    precio_total = circuito.precio_para(fecha, cantidad_personas)
    # La seña se calcula sobre circuito + extras (si el cliente pidió "menú sin TACC" u otro
    # opcional, se cubre con la misma seña, no queda afuera).
    monto_sena = circuito.monto_sena_para(fecha, cantidad_personas, monto_adicional=extras_total)

    reserva = Reserva(
        contacto=contacto,
        circuito=circuito,
        turno=turno,
        fecha=fecha,
        cantidad_personas=cantidad_personas,
        acompanantes=acompanantes or [],
        estado=Reserva.Estado.PENDIENTE_SENA,
        precio_total=precio_total,
        monto_sena=monto_sena,
        vencimiento_sena=timezone.now() + timedelta(hours=config.plazo_pago_sena_horas),
        notas=notas,
        # Si ya se sabe cómo va a pagar (carga manual), queda asentado desde el principio:
        # así, cuando la seña se acredite, el `Pago` sale con el medio real y no como "Otro".
        # El bot no lo manda acá: lo pone después, porque de él depende el estado inicial.
        medio_pago=medio_pago or '',
    )
    try:
        reserva.full_clean()
    except ValidationError as e:
        raise ReservaError('sin_cupo: ' + '; '.join(e.messages))

    reserva.save()

    for extra, cantidad in extras_resueltos:
        ReservaExtra.objects.create(
            reserva=reserva, extra=extra, nombre=extra.nombre,
            precio_unitario=extra.precio, cantidad=cantidad,
        )

    return reserva


def _mismos_datos(reserva, cantidad_personas, extras):
    """¿La reserva que ya existe es por lo mismo que está pidiendo ahora?

    La clave de idempotencia no incluye la cantidad de personas (es teléfono+fecha+circuito+
    turno), así que alguien que confirma para 4, antes de transferir dice "somos 5" y vuelve a
    confirmar, recibía la MISMA reserva con el precio de 4. Terminaba pagando de menos y el
    spa se enteraba el día del turno.
    """
    if int(reserva.cantidad_personas or 0) != int(cantidad_personas or 0):
        return False
    pedidos = {(int(e.get('extra_id')), int(e.get('cantidad') or 1)) for e in (extras or [])}
    actuales = {(re_.extra_id, int(re_.cantidad or 1)) for re_ in reserva.extras.all()}
    return pedidos == actuales


def _liberar_para_rearmar(reserva):
    """Cancela el hold y le saca la clave de idempotencia, para que la reserva nueva la use.

    Sin soltar la clave, la búsqueda siguiente volvía a encontrar esta misma reserva (ya
    cancelada) y la devolvía como si fuera la buena.
    """
    cancelar_reserva(reserva, motivo='Cambió los datos antes de transferir')
    if reserva.idempotency_key:
        reserva.idempotency_key = None
        reserva.save(update_fields=['idempotency_key'])


def _soltar_holds_viejos(telefono, excepto_id=None):
    """Cancela los holds sin pagar que esa persona dejó por el camino.

    Si cambió de fecha o de turno después de confirmar, la reserva anterior quedaba tomando un
    lugar que ya nadie quería hasta que se venciera el plazo. Solo toca reservas del bot que
    están esperando la seña: nunca una pagada, nunca una confirmada.
    """
    viejas = (Reserva.objects.filter(
        contacto__telefono=telefono, origen=Reserva.Origen.WHATSAPP_BOT,
        estado=Reserva.Estado.PENDIENTE_SENA, fecha__gte=timezone.localdate())
        .exclude(pk=excepto_id))
    for vieja in viejas:
        cancelar_reserva(vieja, motivo='Cambió los datos antes de transferir')


def _tomar_comprobante(reserva, comprobante, telefono):
    """La reserva ya existía (nació al confirmar el resumen) y ahora llega el comprobante.

    Hasta el 17/12/2026 la reserva nacía recién con la foto: entre que la persona confirmaba y
    pagaba, en el CRM no había NADA. Si algo se perdía en el medio —y se perdió tres veces en
    diez días— la venta se caía entera, y además el turno quedaba libre para que lo tomara
    otro. Ahora la reserva nace al confirmar, con hold, y acá solo se le pega el comprobante.
    """
    if reserva.estado not in Reserva.ESTADOS_HOLD_TEMPORAL:
        return reserva
    if comprobante is None:
        comprobante = _ultimo_comprobante_del_cliente(telefono)
    if comprobante is None:
        return reserva

    reserva.comprobante = comprobante
    reserva.estado = Reserva.Estado.PENDIENTE_APROBACION
    reserva.save(update_fields=['comprobante', 'estado'])
    avisos.disparar(AvisoInterno.Evento.COMPROBANTE_POR_VERIFICAR, avisos.contexto_reserva(reserva))
    return reserva


def _reserva_bot_duplicada(telefono, circuito_id, turno_id, fecha):
    """Red de contención para cuando n8n reintenta POST /reservas/bot/ (timeout, retry) sin
    mandar `idempotency_key`: si ya hay una reserva del bot para el mismo
    contacto+circuito+turno+fecha en una ventana corta, devolvemos esa en vez de duplicarla.
    Necesario sobre todo en modo por-circuito, donde el lock de cupo no evita el duplicado
    (dos reservas del mismo bot sí caben en el mismo slot).

    Es una heurística: solo cubre reintentos dentro de la ventana. La garantía real la da
    `idempotency_key` (unique en la DB), que no caduca."""
    ventana = timezone.now() - timedelta(minutes=VENTANA_DEDUP_BOT_MINUTOS)
    return (
        # `ocupando_cupo()` y no `estado__in=...`: si el hold anterior ya venció, el cliente
        # que reintenta necesita una reserva nueva, no que le devolvamos una muerta.
        Reserva.objects.ocupando_cupo()
        .filter(
            contacto__telefono=telefono, circuito_id=circuito_id, turno_id=turno_id, fecha=fecha,
            origen=Reserva.Origen.WHATSAPP_BOT, created_at__gte=ventana,
        )
        .order_by('-created_at').first()
    )


# Cuánto para atrás se busca en el chat la imagen del comprobante. El bot la pide y le
# llega en el acto (6 h es de sobra). Cuando la seña la sigue el equipo a mano pueden pasar
# horas entre "mandame el comprobante" y el momento en que carga la reserva, así que esa
# ventana es larga.
HORAS_COMPROBANTE_BOT = 6
HORAS_COMPROBANTE_MANUAL = 72

# Mismo tope que el POST del bot (ReservaBotCrearView.COMPROBANTE_MAX_BYTES).
COMPROBANTE_MAX_BYTES = 8 * 1024 * 1024


def imagenes_del_chat(telefono, horas=HORAS_COMPROBANTE_MANUAL, limite=6):
    """Las últimas imágenes que mandó el cliente por WhatsApp, de la más nueva a la más vieja.

    Es para que el equipo elija cuál es el comprobante: quedarse con "la última" alcanza
    para el bot (la pidió él y llegó al instante), pero en una charla seguida a mano la
    última imagen puede ser cualquier otra cosa.

    `horas=None` saca el filtro de tiempo: en la ficha el equipo ve la fecha de cada imagen
    y elige con el ojo, así que una reserva vieja igual tiene de dónde elegir. La ventana
    corta es para cuando el que elige es el código.
    """
    from apps.whatsapp.models import Mensaje

    qs = Mensaje.objects.filter(
        conversacion__telefono=normalize_ar_phone(telefono),
        direccion=Mensaje.Direccion.ENTRANTE,
        tipo=Mensaje.Tipo.IMAGEN,
    ).exclude(media_url='')
    if horas is not None:
        qs = qs.filter(timestamp__gte=timezone.now() - timedelta(hours=horas))
    return list(qs.order_by('-timestamp')[:limite])


def _archivo_de_mensaje(mensaje):
    """El archivo que el CRM ya bajó de un mensaje entrante, como ContentFile. None si no está."""
    import os

    from django.conf import settings
    from django.core.files.base import ContentFile

    if mensaje is None or not mensaje.media_url:
        return None
    # media_url es "/media/uploads/conv_N/archivo.jpg" → la ruta real en disco.
    rel = mensaje.media_url.replace(settings.MEDIA_URL, '', 1).lstrip('/')
    ruta = os.path.join(settings.MEDIA_ROOT, rel)
    if not os.path.exists(ruta):
        return None
    with open(ruta, 'rb') as f:
        return ContentFile(f.read(), name=os.path.basename(ruta))


def _ultimo_comprobante_del_cliente(telefono, desde_hace_horas=HORAS_COMPROBANTE_BOT):
    """La última imagen que mandó ese cliente, para usarla de comprobante.

    El bot manda el comprobante en base64, pero lo saca del payload crudo de Evolution
    (`data.message.base64`), que solo llega si Evolution está configurado para incluirlo — y
    con Meta ese campo directamente no existe. Cuando no viene, la reserva quedaba sin
    comprobante y había que ir a buscarlo a la conversación.

    El CRM ya descarga y guarda toda imagen entrante por su cuenta (`download_and_save_media`),
    así que la tenemos igual: la enganchamos desde acá y el staff la ve en la ficha.
    """
    imagenes = imagenes_del_chat(telefono, horas=desde_hace_horas, limite=1)
    return _archivo_de_mensaje(imagenes[0]) if imagenes else None


def adjuntar_comprobante(reserva, *, archivo=None, mensaje_id=None, autor=None):
    """Deja el comprobante de la seña pegado a la reserva y lo anota en el historial.

    Tres puertas: un archivo que sube el equipo, una imagen puntual del chat (`mensaje_id`)
    o la última que mandó el cliente. Hace falta porque el campo lo llenaba SOLO el bot
    (`crear_reserva_bot`): la reserva que el equipo sigue y carga a mano quedaba sin
    comprobante, la foto se quedaba suelta en el inbox y la seña no entraba ni en el informe
    de comprobantes ni en el ZIP de contabilidad, que filtran por este campo.

    Devuelve el texto de qué se adjuntó, o '' si no había ninguna imagen para enganchar.
    """
    from apps.whatsapp.models import Mensaje

    from .models import NotaReserva

    if archivo is not None:
        if archivo.size > COMPROBANTE_MAX_BYTES:
            raise ReservaError(
                f'El archivo pesa más de {COMPROBANTE_MAX_BYTES // (1024 * 1024)} MB.')
        tipo = (getattr(archivo, 'content_type', '') or '').lower()
        if tipo and not tipo.startswith('image/'):
            raise ReservaError('El comprobante tiene que ser una imagen (JPG o PNG). Si te lo '
                               'mandaron en PDF, subí una captura de pantalla.')
        reserva.comprobante = archivo
        detalle = f'archivo subido ({archivo.name})'
    else:
        if mensaje_id:
            # Atado a la conversación de ESTE cliente: el id viene del formulario.
            mensaje = Mensaje.objects.filter(
                pk=mensaje_id,
                conversacion__telefono=normalize_ar_phone(reserva.contacto.telefono),
                direccion=Mensaje.Direccion.ENTRANTE,
                tipo=Mensaje.Tipo.IMAGEN,
            ).first()
        else:
            imagenes = imagenes_del_chat(reserva.contacto.telefono, limite=1)
            mensaje = imagenes[0] if imagenes else None
        contenido = _archivo_de_mensaje(mensaje)
        if contenido is None:
            return ''
        reserva.comprobante = contenido
        detalle = ('imagen que mandó el cliente el '
                   f'{timezone.localtime(mensaje.timestamp):%d/%m a las %H:%M}')

    # El archivo viejo no se borra del disco a propósito: si el adjunto anterior era el
    # correcto y alguien se confundió, sigue estando.
    reserva.save(update_fields=['comprobante', 'updated_at'])
    NotaReserva.objects.create(
        reserva=reserva, autor=autor,
        origen=NotaReserva.Origen.STAFF if autor else NotaReserva.Origen.SISTEMA,
        texto=f'Se adjuntó el comprobante de la seña: {detalle}.',
    )
    return detalle


@transaction.atomic
def crear_reserva_bot(*, telefono, nombre_contacto, circuito_id, turno_id, fecha,
                      cantidad_personas=1, medio_pago='', resumen='',
                      comprobante=None, link_pago='', extras=None, idempotency_key=''):
    """Crea una reserva desde el bot de WhatsApp: valida cupo (estructurado) y setea el estado
    según el medio de pago.
      - transferencia → pendiente_aprobacion (el staff verifica el comprobante)
      - mercado_pago  → pendiente_pago (se confirma solo cuando MP avisa)

    Idempotente: si n8n manda `idempotency_key` y ya existe una reserva con esa clave,
    devuelve la que ya está creada sin tocar nada.
    """
    telefono_norm = normalize_ar_phone(telefono)
    key = (idempotency_key or '').strip() or None

    if key:
        existente = Reserva.objects.filter(idempotency_key=key).first()
        if existente is not None:
            if comprobante is None and existente.estado == Reserva.Estado.PENDIENTE_SENA \
                    and not _mismos_datos(existente, cantidad_personas, extras):
                _liberar_para_rearmar(existente)
            else:
                return _tomar_comprobante(existente, comprobante, telefono_norm)

    # El lock del slot se toma ACÁ, antes de buscar duplicados, y no solo dentro de
    # crear_reserva: si no, dos POST idénticos concurrentes leen los dos "no hay duplicado"
    # (READ COMMITTED, ninguno ve la fila del otro todavía) y recién después se serializan
    # para el cupo → terminan creando dos reservas. Con el lock adelantado, el segundo entra
    # cuando el primero ya commiteó y lo encuentra. Es reentrante: crear_reserva vuelve a
    # pedir el mismo lock dentro de la misma transacción sin bloquearse.
    _lock_slot(circuito_id, turno_id, fecha)

    if key:
        # Relectura con el lock tomado: el POST gemelo pudo crear la reserva mientras esperábamos.
        existente = Reserva.objects.filter(idempotency_key=key).first()
        if existente is not None:
            if comprobante is None and existente.estado == Reserva.Estado.PENDIENTE_SENA \
                    and not _mismos_datos(existente, cantidad_personas, extras):
                _liberar_para_rearmar(existente)
            else:
                return _tomar_comprobante(existente, comprobante, telefono_norm)

    existente = _reserva_bot_duplicada(telefono_norm, circuito_id, turno_id, fecha)
    if existente is not None:
        if comprobante is None and existente.estado == Reserva.Estado.PENDIENTE_SENA \
                and not _mismos_datos(existente, cantidad_personas, extras):
            _liberar_para_rearmar(existente)
        else:
            return _tomar_comprobante(existente, comprobante, telefono_norm)

    reserva = crear_reserva(
        telefono=telefono, nombre_contacto=nombre_contacto,
        circuito_id=circuito_id, turno_id=turno_id, fecha=fecha,
        cantidad_personas=cantidad_personas, extras=extras,
    )
    reserva.origen = Reserva.Origen.WHATSAPP_BOT
    reserva.resumen = resumen or ''
    reserva.idempotency_key = key
    reserva.medio_pago = medio_pago or ''

    if medio_pago == Reserva.MedioPago.TRANSFERENCIA:
        if comprobante is None:
            # El bot no lo mandó: buscamos la última imagen que mandó el cliente.
            comprobante = _ultimo_comprobante_del_cliente(telefono_norm)
        if comprobante is not None:
            reserva.estado = Reserva.Estado.PENDIENTE_APROBACION
            reserva.comprobante = comprobante
        else:
            # Todavía no pagó: la reserva nace con el cupo TOMADO y un plazo para transferir.
            # Es lo que evita que el turno se lo lleve otro mientras hace la transferencia, y
            # lo que hace que el reclamo de seña la persiga sola si no paga. Si el plazo vence,
            # el cupo se libera y la reserva se cancela, sin que nadie tenga que acordarse.
            from apps.configuracion.models import ConfiguracionNegocio

            horas = ConfiguracionNegocio.get_solo().plazo_pago_sena_horas or 2
            reserva.estado = Reserva.Estado.PENDIENTE_SENA
            reserva.vencimiento_sena = timezone.now() + timedelta(hours=int(horas))
    elif medio_pago == Reserva.MedioPago.MERCADO_PAGO:
        reserva.estado = Reserva.Estado.PENDIENTE_PAGO
        reserva.link_pago = link_pago or ''
    # otros medios quedan como pendiente_sena (el que puso crear_reserva)

    reserva.save()

    # Si venía de otro intento (cambió la fecha o el turno después de confirmar), ese hold
    # queda soltando el lugar que ya nadie quiere.
    _soltar_holds_viejos(telefono_norm, excepto_id=reserva.pk)

    datos = avisos.contexto_reserva(reserva)
    avisos.disparar(AvisoInterno.Evento.RESERVA_NUEVA, datos)
    # Una transferencia llega con el comprobante puesto y nadie la aprobó todavía: ese es un
    # aviso aparte, porque suele ir a quien verifica y no a quien mira las reservas nuevas.
    if reserva.estado == Reserva.Estado.PENDIENTE_APROBACION:
        avisos.disparar(AvisoInterno.Evento.COMPROBANTE_POR_VERIFICAR, datos)
    return reserva


def _revalidar_cupo_si_el_hold_vencio(reserva):
    """Antes de confirmar un hold vencido, chequea que el turno siga libre.

    Como el cupo se libera en el instante del vencimiento, entre que el hold venció y llega el
    pago alguien pudo haber tomado el turno. Confirmar a ciegas sería sobreventa: dos reservas
    activas en un slot exclusivo. Si el hold sigue vigente no hay nada que revisar."""
    vencido = (
        reserva.estado in Reserva.ESTADOS_HOLD_TEMPORAL
        and reserva.vencimiento_sena is not None
        and reserva.vencimiento_sena < timezone.now()
    )
    if not vencido:
        return
    try:
        reserva.full_clean(exclude=['idempotency_key'])
    except ValidationError as e:
        raise ReservaError(
            'hold_vencido_y_turno_tomado: venció el plazo de pago y el turno ya no está '
            'disponible. ' + '; '.join(e.messages)
        )


def _reactivar_bot(reserva):
    """Vuelve a prender el bot cuando la reserva queda confirmada.

    Al crear la reserva el bot se apaga y queda esperando que alguien verifique la
    transferencia. Una vez confirmada ya no hay nada que esperar: si el cliente escribe
    ("¿cómo llego?", "¿puedo llevar mascota?", o quiere reservar de nuevo), no tiene sentido
    que nadie le conteste hasta que un humano lea el inbox.

    NO se reactiva si la conversación estaba en atención humana de verdad — una queja, un
    pedido de cancelación, alguien que pidió hablar con una persona. Ahí hay alguien
    ocupándose y prender el bot sería pisarle la conversación.
    """
    from apps.whatsapp.models import Conversacion

    conv = Conversacion.objects.filter(telefono=reserva.contacto.telefono).first()
    if conv is None:
        return
    if conv.estado == Conversacion.Estado.REQUIERE_ATENCION_HUMANA:
        return

    estado = dict(conv.estado_bot or {})
    # `reserva_creada` es lo que mantiene el bot apagado: el CRM lo vuelve a apagar en cada
    # PATCH mientras siga en true. Sin limpiarlo, prender `bot_activo` no dura nada.
    estado['reserva_creada'] = False
    estado['estado_flujo'] = 'menu'
    # Se borra lo de ESTA reserva para que un pedido nuevo no herede fecha, turno ni menú
    # de la anterior. Los datos de contacto se conservan: ya nos los dio, no se los pedimos
    # de nuevo.
    for campo in ('fecha_solicitada', 'personas', 'tipo_propuesta', 'nivel', 'menu_especial',
                  'menu_especial_cantidad', 'extras_pedidos', 'medio_pago', 'horario_confirmado',
                  'turno_nombre', 'turno_horario', 'dias_ofrecidos', 'fallos_consecutivos'):
        estado.pop(campo, None)

    conv.estado_bot = estado
    conv.bot_activo = True
    conv.save(update_fields=['estado_bot', 'bot_activo'])


def avisar_reserva_confirmada(reserva):
    """Todo lo que pasa cuando una reserva queda confirmada, venga del camino que venga.

    Vive en una sola función porque hay CUATRO puertas de entrada (staff aprueba comprobante,
    Mercado Pago acredita, alguien cobra la seña a mano, se canjea un voucher de regalo) y
    las cuatro tienen que avisar igual. El canje era la que faltaba: hasta el 30/12/2026
    escribía el estado a mano y la persona no recibía absolutamente nada --ni la
    confirmación, ni cómo llegar, ni el horario-- y el equipo tampoco se enteraba.

    Son tres avisos distintos con destinatarios distintos:
      1. Al CLIENTE, por WhatsApp: la confirmación con los datos y cómo llegar.
      2. A n8n: por si el bot tiene que hacer algo extra con el evento (opcional).
      3. Al DUEÑO, por mail.
    """
    from apps.whatsapp.tasks import enviar_confirmacion_reserva, notificar_reserva_aprobada

    detalle = (
        f'{reserva.contacto.nombre} ({reserva.contacto.telefono}) — {reserva.circuito.nombre} — '
        f'{reserva.fecha} ({reserva.turno.nombre}).'
    )

    # Antes de avisar: el bot vuelve a estar disponible para este cliente.
    _reactivar_bot(reserva)

    def _disparar():
        enviar_confirmacion_reserva.delay(reserva.id)
        notificar_reserva_aprobada.delay(reserva.id)
        avisos.disparar(AvisoInterno.Evento.RESERVA_CONFIRMADA, avisos.contexto_reserva(reserva))

    # `on_commit` y no `.delay()` suelto: quien confirma está dentro de una transacción, y un
    # worker de Celery es otro proceso — si arranca antes del commit, lee la reserva todavía
    # sin confirmar y le manda al cliente un mensaje con datos viejos, o no la encuentra.
    # Fuera de transacción, `on_commit` ejecuta al toque, así que sirve igual en los dos casos.
    transaction.on_commit(_disparar)


def _registrar_sena_acreditada(reserva, monto=None):
    """Deja asentado el `Pago` de la seña que se acaba de acreditar.

    Sin esto, confirmar por transferencia o Mercado Pago dejaba la reserva en `monto_pagado=0`
    y sin ningún `Pago`. Consecuencias: al cliente le figuraba el total como saldo pendiente, y
    la caja del día y los ingresos del dashboard —que suman `Pago`— no contaban esas señas.

    El monto es `monto_sena`, que es lo que el CRM le pidió al cliente. El medio sale del que
    eligió al reservar.

    Idempotente: si ya hay una seña registrada no crea otra, así un reintento no duplica plata.
    """
    if reserva.pagos.filter(tipo=Pago.Tipo.SENA).exists():
        return None

    monto = monto if monto is not None else (reserva.monto_sena or Decimal('0'))
    if monto <= 0:
        return None

    pago = Pago.objects.create(
        reserva=reserva,
        monto=monto,
        medio_pago=reserva.medio_pago or Reserva.MedioPago.OTRO,
        tipo=Pago.Tipo.SENA,
    )
    reserva.monto_pagado = (reserva.monto_pagado or Decimal('0')) + monto
    return pago


@transaction.atomic
def confirmar_reserva(reserva, monto_sena=None):
    """Confirma la reserva: Mercado Pago acreditó, o el staff aprobó el comprobante de
    transferencia.

    Acá se acredita la seña: se registra el pago y arranca la ventana de reembolso.
    `monto_sena` permite pasar el monto real si difiere del esperado; por defecto usa el que
    la reserva tiene calculado.
    """
    if reserva.estado == Reserva.Estado.CONFIRMADO:
        # Ya estaba confirmada (doble clic en el botón, reintento de Mercado Pago): no la
        # volvemos a confirmar, ni registramos la seña dos veces, ni le mandamos al cliente
        # un segundo "reserva confirmada".
        return reserva

    _lock_slot(reserva.circuito_id, reserva.turno_id, reserva.fecha)
    _revalidar_cupo_si_el_hold_vencio(reserva)
    reserva.estado = Reserva.Estado.CONFIRMADO
    campos = ['estado', 'monto_pagado', 'updated_at']
    if reserva.sena_pagada_at is None:
        reserva.sena_pagada_at = timezone.now()
        campos.append('sena_pagada_at')
    _registrar_sena_acreditada(reserva, monto_sena)
    reserva.save(update_fields=campos)
    avisar_reserva_confirmada(reserva)
    return reserva


@transaction.atomic
def confirmar_sena(reserva, monto, medio_pago):
    _lock_slot(reserva.circuito_id, reserva.turno_id, reserva.fecha)
    _revalidar_cupo_si_el_hold_vencio(reserva)
    pago = Pago.objects.create(
        reserva=reserva, monto=monto, medio_pago=medio_pago, tipo=Pago.Tipo.SENA,
    )
    reserva.monto_pagado += monto
    # La ventana de reembolso se cuenta desde el pago de la seña. Si ya había una seña
    # registrada, mandan la primera: un segundo pago no reabre el plazo.
    if reserva.sena_pagada_at is None:
        reserva.sena_pagada_at = pago.fecha
    # Cobrar la seña también confirma, así que también le avisa al cliente. Antes este camino
    # no mandaba nada: quien pagaba en efectivo o por transferencia cargada a mano se quedaba
    # sin la confirmación.
    recien_confirmada = reserva.estado == Reserva.Estado.PENDIENTE_SENA
    if recien_confirmada:
        reserva.estado = Reserva.Estado.CONFIRMADO
    reserva.save()
    if recien_confirmada:
        avisar_reserva_confirmada(reserva)
    return reserva


@transaction.atomic
def registrar_pago_saldo(reserva, monto, medio_pago, autor=None):
    monto = Decimal(monto)
    if monto <= 0:
        raise ReservaError('El monto tiene que ser mayor a cero.')
    if medio_pago not in dict(Reserva.MedioPago.choices):
        raise ReservaError('El medio de pago elegido no es válido.')

    Pago.objects.create(reserva=reserva, monto=monto, medio_pago=medio_pago, tipo=Pago.Tipo.SALDO)
    reserva.monto_pagado = (reserva.monto_pagado or 0) + monto
    reserva.save()

    from .models import NotaReserva
    texto = (f'Cobro del saldo: ${monto:,.0f}'.replace(',', '.')
             + f' en {dict(Reserva.MedioPago.choices)[medio_pago]}.')
    if reserva.saldo > 0:
        texto += f' Queda ${reserva.saldo:,.0f}.'.replace(',', '.')
    NotaReserva.objects.create(
        reserva=reserva, autor=autor,
        origen=NotaReserva.Origen.STAFF if autor else NotaReserva.Origen.SISTEMA,
        texto=texto,
    )
    return reserva


@transaction.atomic
def reprogramar_reserva(reserva, *, nueva_fecha, nuevo_turno_id):
    """Mueve la reserva a otra fecha/turno. Libera el cupo viejo y valida el nuevo."""
    _validar_fecha_futura(nueva_fecha)
    turno = Turno.objects.filter(pk=nuevo_turno_id, activo=True).first()
    if not turno:
        raise ReservaError('turno_not_found')
    if not turno.aplica_en(nueva_fecha):
        raise ReservaError('turno_no_aplica_ese_dia')

    from apps.turnero.services import dia_habilitado, turnos_bloqueados
    if not dia_habilitado(nueva_fecha):
        raise ReservaError('dia_no_habilitado')
    bloqueados_ids, dia_completo, _ = turnos_bloqueados(reserva.circuito, nueva_fecha)
    if dia_completo or turno.id in bloqueados_ids:
        raise ReservaError('turno_bloqueado')

    # Serializa el cupo del nuevo slot (anti-sobreventa al reprogramar).
    _lock_slot(reserva.circuito_id, turno.id, nueva_fecha)

    # Al cambiar fecha/turno, clean() valida el cupo del nuevo slot (el viejo queda libre solo).
    reserva.fecha = nueva_fecha
    reserva.turno = turno
    try:
        reserva.full_clean(exclude=None)
    except ValidationError as e:
        raise ReservaError('sin_cupo: ' + '; '.join(e.messages))
    reserva.save()
    return reserva


@transaction.atomic
def marcar_asistio(reserva, *, monto_cobrado=None, medio_pago='', autor=None):
    """Cierre del día: el cliente asistió. Cobra lo que falte y pasa a completado.

    El cobro va acá y no en un paso aparte porque es el mismo momento real: la persona se
    va del spa y paga el saldo en el mostrador. Antes esto solo cambiaba el estado, así que
    una reserva atendida y cobrada seguía figurando con la mitad sin pagar — y por lo tanto
    seguía contando en "por cobrar" del dashboard y en los saldos pendientes.

    `monto_cobrado=None` o 0 cierra sin cobrar nada (el saldo queda y se ve en la ficha).
    """
    monto = Decimal(monto_cobrado or 0)
    if monto < 0:
        raise ReservaError('El monto cobrado no puede ser negativo.')
    if monto > 0 and not medio_pago:
        raise ReservaError('Elegí con qué medio pagó.')
    if medio_pago and medio_pago not in dict(Reserva.MedioPago.choices):
        raise ReservaError('El medio de pago elegido no es válido.')

    saldo_antes = reserva.saldo
    if monto > 0:
        # Tipo SALDO siempre, incluso si la seña nunca se había cobrado: `confirmar_sena`
        # le manda al cliente el WhatsApp de confirmación, y mandárselo cuando ya está
        # pagando y yéndose del spa no tiene ningún sentido.
        Pago.objects.create(
            reserva=reserva, monto=monto, medio_pago=medio_pago, tipo=Pago.Tipo.SALDO,
        )
        reserva.monto_pagado = (reserva.monto_pagado or 0) + monto

    reserva.estado = Reserva.Estado.COMPLETADO
    reserva.save()

    from .models import NotaReserva
    if monto > 0:
        detalle = (f'Asistió. Se cobró ${monto:,.0f}'.replace(',', '.')
                   + f' en {dict(Reserva.MedioPago.choices)[medio_pago]}.')
        if reserva.saldo > 0:
            detalle += f' Queda un saldo de ${reserva.saldo:,.0f}.'.replace(',', '.')
    elif saldo_antes > 0:
        detalle = f'Asistió. Quedó ${saldo_antes:,.0f} sin cobrar.'.replace(',', '.')
    else:
        detalle = 'Asistió. No quedaba nada por cobrar.'
    NotaReserva.objects.create(
        reserva=reserva, autor=autor,
        origen=NotaReserva.Origen.STAFF if autor else NotaReserva.Origen.SISTEMA,
        texto=detalle,
    )
    return reserva


def marcar_no_show(reserva):
    """Cierre del día: el cliente no vino. La seña ya pagada queda retenida (no se reembolsa)."""
    reserva.estado = Reserva.Estado.NO_SHOW
    nota = 'No-show: la seña abonada queda retenida.'
    reserva.notas = f'{reserva.notas}\n{nota}'.strip()
    reserva.save(update_fields=['estado', 'notas', 'updated_at'])
    return reserva


def evaluar_reembolso_sena(reserva, cuando=None):
    """
    Política de reembolso del negocio: **la seña se reembolsa solo si la reserva se cancela
    dentro de las N horas posteriores al pago de la seña** (config
    `horas_reembolso_desde_pago`, default 24). Pasado ese plazo la seña queda retenida.

    Ojo: el plazo se cuenta desde el PAGO, no desde la fecha del turno. Una reserva pagada hace
    tres meses para un turno de mañana está fuera de plazo, y una pagada hace dos horas está en
    plazo aunque el turno sea pasado mañana.

    Sin seña acreditada (`sena_pagada_at` nulo) no hay nada que reembolsar → False.
    """
    if reserva.sena_pagada_at is None:
        return False

    cuando = cuando or timezone.now()
    config = ConfiguracionNegocio.get_solo()
    horas_desde_pago = (cuando - reserva.sena_pagada_at).total_seconds() / 3600
    return 0 <= horas_desde_pago <= config.horas_reembolso_desde_pago


def cancelar_reserva(reserva, motivo=''):
    """
    Cancela la reserva, libera el cupo y deja asentada la política de seña:
    reembolsable solo si se cancela dentro de la ventana posterior al pago.
    """
    config = ConfiguracionNegocio.get_solo()
    reembolsa = evaluar_reembolso_sena(reserva)
    reserva.estado = Reserva.Estado.CANCELADO
    partes = [reserva.notas]
    if motivo:
        partes.append(f'Cancelado: {motivo}')
    if reserva.sena_pagada_at is not None:
        pagada = timezone.localtime(reserva.sena_pagada_at).strftime('%d/%m/%Y %H:%M')
        if reembolsa:
            partes.append(
                f'Cancelación dentro de las {config.horas_reembolso_desde_pago} hs del pago '
                f'(seña pagada el {pagada}): corresponde reembolsar la seña.'
            )
        else:
            horas = (timezone.now() - reserva.sena_pagada_at).total_seconds() / 3600
            partes.append(
                f'Cancelación fuera de plazo: pasaron {horas:.0f} hs desde el pago de la seña '
                f'({pagada}) y la política son {config.horas_reembolso_desde_pago} hs. '
                f'La seña queda retenida.'
            )
    else:
        partes.append('Sin seña acreditada al momento de cancelar: no hay reembolso que hacer.')
    reserva.notas = '\n'.join(p for p in partes if p).strip()
    reserva.sena_reembolsable = reembolsa
    reserva.save()
    if reserva.sena_pagada_at is None:
        destino_sena = 'No había seña acreditada.'
    elif reembolsa:
        destino_sena = 'CORRESPONDE REEMBOLSAR la seña (canceló dentro del plazo).'
    else:
        destino_sena = 'La seña queda RETENIDA (canceló fuera del plazo).'
    avisos.disparar(AvisoInterno.Evento.RESERVA_CANCELADA, avisos.contexto_reserva(
        reserva, motivo=motivo or 'no especificado', destino_sena=destino_sena,
    ))
    return reserva


def liberar_reservas_vencidas():
    """Cancela los holds temporales cuyo plazo de pago venció. Devuelve la lista liberada.

    Cubre `pendiente_sena` **y `pendiente_pago`**: los dos son holds que retienen el cupo
    mientras el cliente paga. La versión anterior miraba solo `pendiente_sena`, así que una
    reserva del bot con link de Mercado Pago que nunca se pagaba **bloqueaba el turno para
    siempre**.

    `pendiente_aprobacion` queda afuera a propósito: ahí el cliente ya transfirió y subió el
    comprobante; cancelarle la reserva por un plazo automático sería quedarse con la plata y
    el turno. Eso lo resuelve una persona.

    Ojo: el cupo ya se considera libre desde el instante del vencimiento
    (`Reserva.objects.ocupando_cupo()`), corra o no esta tarea. Esto es la limpieza que deja
    el estado prolijo, no lo que destraba el turno.
    """
    vencidas = Reserva.objects.holds_vencidos()
    liberadas = list(vencidas.select_related('contacto', 'circuito', 'turno'))
    for reserva in liberadas:
        nota = (f'Cupo liberado automáticamente: venció el plazo para pagar la seña '
                f'({timezone.localtime(reserva.vencimiento_sena):%d/%m/%Y %H:%M}).')
        reserva.notas = f'{reserva.notas}\n{nota}'.strip()
        reserva.estado = Reserva.Estado.CANCELADO
        reserva.save(update_fields=['estado', 'notas', 'updated_at'])
    return liberadas
