import json
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.circuitos.models import Circuito
from apps.contactos.models import Contacto
from apps.turnero.models import Turno

from . import services
from .models import ListaEspera, NotaReserva, Reserva


@login_required
def kanban(request):
    columnas = []
    for value, label in Reserva.Estado.choices:
        columnas.append({
            'estado': value,
            'label': label,
            'reservas': Reserva.objects.filter(estado=value).select_related('contacto', 'circuito', 'turno').order_by('fecha')[:100],
        })
    return render(request, 'reservas/kanban.html', {'columnas': columnas})


# Arrastrar la tarjeta tiene que hacer EXACTAMENTE lo mismo que apretar el botón
# equivalente en la ficha. Antes esta vista escribía `reserva.estado` a mano y guardaba,
# salteándose los servicios: mover una tarjeta a "Confirmado" no le avisaba al cliente, no
# registraba la seña (con lo cual no entraba a la caja), no arrancaba la ventana de
# reembolso y no le mandaba el mail al dueño. Cambiaba el color de la tarjeta y nada más.
MOVIMIENTOS_KANBAN = {
    Reserva.Estado.CONFIRMADO: services.confirmar_reserva,
    Reserva.Estado.CANCELADO: services.cancelar_reserva,
    Reserva.Estado.COMPLETADO: services.marcar_asistio,
    Reserva.Estado.NO_SHOW: services.marcar_no_show,
}


@login_required
@require_POST
def kanban_move(request, pk):
    reserva = get_object_or_404(Reserva, pk=pk)
    data = json.loads(request.body or '{}')
    nuevo_estado = data.get('estado')
    if nuevo_estado not in dict(Reserva.Estado.choices):
        return JsonResponse({'error': 'estado_invalido'}, status=400)

    anterior = reserva.estado
    if nuevo_estado == anterior:
        return JsonResponse({'ok': True, 'anterior': anterior})

    # Arrastrar a "Completado" con saldo pendiente no cierra la reserva de una: eso es
    # exactamente lo que dejaba reservas atendidas y cobradas figurando como impagas. La
    # tarjeta se queda donde está y el navegador va a la pantalla de cobro, que la cierra
    # al confirmar.
    if nuevo_estado == Reserva.Estado.COMPLETADO and reserva.saldo > 0:
        return JsonResponse({
            'ok': False,
            'error': f'Falta cobrar ${reserva.saldo:,.0f}.'.replace(',', '.'),
            'redirigir': (reverse('reservas:asistio', args=[reserva.pk])
                          + f'?next={reverse("reservas:kanban")}'),
        })

    accion = MOVIMIENTOS_KANBAN.get(nuevo_estado)
    if accion is not None:
        try:
            accion(reserva)
        except services.ReservaError as e:
            return JsonResponse({'error': str(e)}, status=422)
        except ValidationError as e:
            return JsonResponse({'error': '; '.join(e.messages)}, status=422)
        return JsonResponse({'ok': True, 'anterior': anterior})

    # Los estados que no tienen un servicio propio (volver a "pendiente de seña", por
    # ejemplo) siguen siendo un cambio de estado simple.
    reserva.estado = nuevo_estado
    try:
        reserva.full_clean()
    except ValidationError as e:
        return JsonResponse({'error': '; '.join(e.messages)}, status=422)
    reserva.save()
    return JsonResponse({'ok': True, 'anterior': anterior})


def _nueva_reserva_context(extra=None):
    from apps.circuitos.models import Extra

    ctx = {
        'circuitos': Circuito.objects.filter(activo=True),
        'turnos': Turno.objects.filter(activo=True),
        'contactos': list(Contacto.objects.order_by('nombre').values('id', 'nombre', 'telefono')),
        # Se ofrecen todos los activos; crear_reserva descarta los que no apliquen al circuito.
        'extras_disponibles': Extra.objects.filter(activo=True).select_related('circuito'),
        'medios_pago': Reserva.MedioPago.choices,
    }
    if extra:
        ctx.update(extra)
    return ctx


def _extras_del_formulario(request):
    """Los extras tildados, con su cantidad. Formato que espera `crear_reserva`."""
    elegidos = []
    for extra_id in request.POST.getlist('extras'):
        try:
            cantidad = max(int(request.POST.get(f'cantidad_extra_{extra_id}', 1) or 1), 1)
        except ValueError:
            cantidad = 1
        elegidos.append({'extra_id': int(extra_id), 'cantidad': cantidad})
    return elegidos


@login_required
def nueva_reserva(request):
    if request.method == 'POST':
        # El cliente puede venir de un contacto existente (contacto_id) o cargarse nuevo
        # con teléfono + nombre. En ambos casos la reserva queda asociada a un contacto:
        # si el teléfono no existe todavía, crear_reserva lo crea.
        telefono = request.POST.get('telefono', '').strip()
        nombre = request.POST.get('nombre_contacto', '').strip()
        contacto_id = request.POST.get('contacto_id')
        if contacto_id:
            contacto = Contacto.objects.filter(pk=contacto_id).first()
            if contacto:
                telefono = contacto.telefono
                nombre = contacto.nombre

        if not telefono:
            return render(request, 'reservas/nueva.html', _nueva_reserva_context({
                'error': 'Elegí un contacto existente o ingresá teléfono y nombre del cliente.',
            }))

        # La seña: si la persona ya pagó, la reserva nace confirmada y le sale el mensaje de
        # confirmación. Si no, queda en "pendiente de seña" como siempre, pero igual se guarda
        # el medio para que después el `Pago` no entre como "Otro".
        ya_abono = request.POST.get('sena_abonada') == '1'
        medio_pago = request.POST.get('medio_pago', '').strip()
        monto_sena = None

        def _error(msg):
            return render(request, 'reservas/nueva.html', _nueva_reserva_context({'error': msg}))

        if medio_pago and medio_pago not in dict(Reserva.MedioPago.choices):
            return _error('El medio de pago elegido no es válido.')
        if ya_abono:
            if not medio_pago:
                return _error('Marcaste que ya abonó la seña: elegí con qué medio la pagó.')
            if request.POST.get('monto_sena_opcion') == 'otro':
                try:
                    monto_sena = Decimal(request.POST.get('monto_sena', '').strip())
                except (InvalidOperation, ValueError):
                    return _error('El monto de la seña no es un número válido.')
                if monto_sena <= 0:
                    return _error('El monto de la seña tiene que ser mayor a cero.')

        try:
            reserva = services.crear_reserva(
                telefono=telefono,
                nombre_contacto=nombre,
                circuito_id=request.POST['circuito_id'],
                turno_id=request.POST['turno_id'],
                fecha=date.fromisoformat(request.POST['fecha']),
                cantidad_personas=int(request.POST.get('cantidad_personas', 1)),
                notas=request.POST.get('notas', ''),
                extras=_extras_del_formulario(request),
                medio_pago=medio_pago,
            )
        except services.ReservaError as e:
            return _error(str(e))

        # El comprobante: si la seña se siguió a mano por WhatsApp, la foto ya la tenemos
        # bajada en el chat. Antes esto lo hacía SOLO el bot, así que la reserva cargada a
        # mano quedaba sin comprobante y la seña no aparecía en el informe de comprobantes.
        comprobante_detalle = ''
        if ya_abono and medio_pago == Reserva.MedioPago.TRANSFERENCIA:
            try:
                comprobante_detalle = services.adjuntar_comprobante(reserva, autor=request.user)
            except services.ReservaError:
                comprobante_detalle = ''

        if not ya_abono:
            return redirect('reservas:kanban')

        # Cobrar la seña confirma la reserva, deja el Pago en la caja con el medio real,
        # arranca la ventana de reembolso y le manda la confirmación al cliente.
        from django.contrib import messages
        try:
            services.confirmar_sena(
                reserva, monto_sena if monto_sena is not None else reserva.monto_sena, medio_pago,
            )
            aviso = ('Reserva creada y confirmada. Se registró la seña y se le mandó la '
                     'confirmación al cliente.')
            if comprobante_detalle:
                aviso += f' Se adjuntó como comprobante la {comprobante_detalle}.'
            messages.success(request, aviso)
            if medio_pago == Reserva.MedioPago.TRANSFERENCIA and not comprobante_detalle:
                messages.error(
                    request,
                    'No encontré ninguna imagen del cliente en las últimas 72 h para usar de '
                    'comprobante. Adjuntalo acá abajo, en "Pago / Aprobación".',
                )
        except services.ReservaError as e:
            # La reserva ya existe: no se pierde. Queda en "pendiente de seña" para resolverla
            # a mano, y por eso vamos a la ficha en vez de volver al kanban.
            messages.error(
                request,
                f'La reserva se creó, pero no se pudo registrar la seña: {e} '
                f'Quedó en "pendiente de seña".',
            )
        return redirect('reservas:detalle', pk=reserva.pk)

    return render(request, 'reservas/nueva.html', _nueva_reserva_context())


@login_required
def calcular_sena(request):
    """Total y seña para lo que hay cargado en el formulario, sin crear la reserva.

    Lo usa el JS de "Nueva reserva" para mostrar el monto del 50% ya calculado, así no hay
    que adivinarlo ni escribirlo a mano.
    """
    try:
        fecha = date.fromisoformat(request.GET.get('fecha', ''))
    except ValueError:
        return JsonResponse({'error': 'fecha_invalida'}, status=400)
    try:
        personas = max(int(request.GET.get('cantidad_personas') or 1), 1)
        datos = services.calcular_totales(
            circuito_id=request.GET.get('circuito_id'),
            fecha=fecha,
            cantidad_personas=personas,
            extras=json.loads(request.GET.get('extras') or '[]'),
        )
    except Circuito.DoesNotExist:
        return JsonResponse({'error': 'circuito_not_found'}, status=400)
    except (services.ReservaError, ValueError, TypeError, json.JSONDecodeError) as e:
        return JsonResponse({'error': str(e)}, status=400)
    return JsonResponse({k: int(v) for k, v in datos.items()})


@login_required
def detalle(request, pk):
    reserva = get_object_or_404(Reserva.objects.select_related('contacto', 'circuito', 'turno'), pk=pk)
    from apps.circuitos.models import Extra
    from django.db.models import Q
    extras_disponibles = Extra.objects.filter(activo=True).filter(
        Q(circuito__isnull=True) | Q(circuito=reserva.circuito)
    )
    # Los que son de otro circuito no se ofrecen primero, pero tampoco se esconden: el equipo
    # puede querer cobrarle a una clienta algo que normalmente va con otra experiencia.
    extras_otros = Extra.objects.filter(activo=True).exclude(
        Q(circuito__isnull=True) | Q(circuito=reserva.circuito)
    ).select_related('circuito')
    from apps.configuracion.models import ConfiguracionNegocio
    return render(request, 'reservas/detalle.html', {
        'reserva': reserva,
        # Para elegir el comprobante sin salir de la ficha cuando la seña se siguió a mano.
        'imagenes_chat': services.imagenes_del_chat(reserva.contacto.telefono, horas=None),
        'turnos': Turno.objects.filter(activo=True),
        'extras_disponibles': extras_disponibles,
        'extras_otros': extras_otros,
        'extras_reserva': reserva.extras.all(),
        'historial': reserva.historial.select_related('autor'),
        'medios_pago': Reserva.MedioPago.choices,
        'horas_reembolso': ConfiguracionNegocio.get_solo().horas_reembolso_desde_pago,
    })


@login_required
def agregar_nota(request, pk):
    """Suma una nota al historial de la reserva ("volvió a escribir preguntando por...")."""
    from django.contrib import messages

    reserva = get_object_or_404(Reserva, pk=pk)
    texto = (request.POST.get('texto') or '').strip()
    if texto:
        NotaReserva.objects.create(
            reserva=reserva, autor=request.user, origen=NotaReserva.Origen.STAFF, texto=texto,
        )
        messages.success(request, 'Nota agregada.')
    return redirect('reservas:detalle', pk=pk)


@login_required
@require_POST
def adjuntar_comprobante(request, pk):
    """Pega el comprobante de la seña a una reserva: un archivo, o una imagen del chat."""
    from django.contrib import messages

    reserva = get_object_or_404(Reserva.objects.select_related('contacto'), pk=pk)
    try:
        detalle = services.adjuntar_comprobante(
            reserva,
            archivo=request.FILES.get('archivo'),
            mensaje_id=(request.POST.get('mensaje_id') or '').strip(),
            autor=request.user,
        )
    except services.ReservaError as e:
        messages.error(request, str(e))
        return redirect('reservas:detalle', pk=pk)

    if detalle:
        messages.success(request, f'Comprobante adjuntado: {detalle}.')
    else:
        messages.error(request, 'No pude tomar esa imagen del chat. Subila como archivo.')
    return redirect('reservas:detalle', pk=pk)


@login_required
def comprobante(request, pk):
    reserva = get_object_or_404(
        Reserva.objects.select_related('contacto', 'circuito', 'turno').prefetch_related('extras'), pk=pk
    )
    from apps.configuracion.models import ConfiguracionNegocio
    return render(request, 'reservas/comprobante.html', {
        'reserva': reserva,
        'negocio': ConfiguracionNegocio.get_solo(),
    })


@login_required
@require_POST
def agregar_extra(request, pk):
    from apps.circuitos.models import Extra

    from .models import ReservaExtra
    reserva = get_object_or_404(Reserva, pk=pk)
    extra = Extra.objects.filter(pk=request.POST.get('extra_id'), activo=True).first()
    if extra:
        cantidad = max(int(request.POST.get('cantidad', 1) or 1), 1)
        ReservaExtra.objects.create(
            reserva=reserva, extra=extra, nombre=extra.nombre,
            precio_unitario=extra.precio, cantidad=cantidad,
        )
    return redirect('reservas:detalle', pk=pk)


@login_required
@require_POST
def quitar_extra(request, pk, extra_id):
    from .models import ReservaExtra
    ReservaExtra.objects.filter(pk=extra_id, reserva_id=pk).delete()
    return redirect('reservas:detalle', pk=pk)


@login_required
@require_POST
def reprogramar(request, pk):
    from datetime import date as _date

    reserva = get_object_or_404(Reserva, pk=pk)
    from django.contrib import messages
    try:
        services.reprogramar_reserva(
            reserva,
            nueva_fecha=_date.fromisoformat(request.POST['fecha']),
            nuevo_turno_id=request.POST['turno_id'],
        )
        messages.success(request, 'Reserva reprogramada. El cupo anterior quedó liberado.')
    except services.ReservaError as e:
        messages.error(request, f'No se pudo reprogramar: {e}')
    return redirect('reservas:detalle', pk=pk)


@login_required
@require_POST
def cancelar(request, pk):
    reserva = get_object_or_404(Reserva, pk=pk)
    services.cancelar_reserva(reserva, motivo=request.POST.get('motivo', ''))
    return redirect('reservas:detalle', pk=pk)


@login_required
@require_POST
def aprobar(request, pk):
    """Aprueba una reserva (transferencia verificada por el staff) → confirmada + avisa al bot.

    `pendiente_sena` entra acá desde el 19/12/2026. Ese estado nació con el bot creando la
    reserva al confirmar el resumen, pero la ficha no lo contemplaba: el botón de aprobar no
    aparecía y la vista lo habría rechazado igual, así que una reserva del bot no se podía
    confirmar desde el CRM. Lo único que ofrecía la pantalla era "Registrar cobro", que entra
    como SALDO: la reserva de Daniela Verdugo terminó con la seña cargada como saldo y, al
    confirmarla después, con el 100% pagado. `confirmar_reserva` ya registra la seña sola.
    """
    from django.contrib import messages
    reserva = get_object_or_404(Reserva, pk=pk)
    if reserva.estado in (Reserva.Estado.PENDIENTE_APROBACION, Reserva.Estado.PENDIENTE_PAGO,
                          Reserva.Estado.PENDIENTE_SENA):
        try:
            services.confirmar_reserva(reserva)
            messages.success(request, 'Reserva confirmada. Se le avisó al bot para notificar al cliente.')
        except services.ReservaError as e:
            messages.error(
                request,
                f'No se pudo confirmar: {e} Revisá con el cliente: hay que reprogramar o '
                f'devolverle la seña.'
            )
    else:
        messages.error(request, 'Esta reserva no está esperando confirmación.')
    return redirect('reservas:detalle', pk=pk)


def _redirect_next(request, pk):
    next_url = request.POST.get('next')
    return redirect(next_url) if next_url else redirect('reservas:detalle', pk=pk)


@login_required
def marcar_asistio(request, pk):
    """Cierra la reserva del día cobrando lo que falte.

    Con saldo pendiente pregunta primero cuánto pagó (precargado con lo que faltaba): antes
    marcaba asistió y nada más, así que una reserva atendida y cobrada en el mostrador
    quedaba figurando con la mitad sin pagar. Sin saldo, cierra directo.
    """
    from django.contrib import messages

    reserva = get_object_or_404(
        Reserva.objects.select_related('contacto', 'circuito', 'turno').prefetch_related('extras'),
        pk=pk,
    )
    next_url = request.POST.get('next') or request.GET.get('next') or ''

    def _pantalla(error=''):
        return render(request, 'reservas/asistio.html', {
            'reserva': reserva,
            'medios_pago': Reserva.MedioPago.choices,
            'next': next_url or reverse('reservas:detalle', args=[reserva.pk]),
            'error': error,
        })

    # El GET nunca cambia nada: solo muestra la pantalla de cobro. Cerrar una reserva que
    # ya está paga se hace con el POST del botón, que es lo que manda el día cuando no hay
    # saldo (así un link visitado de más, o un prefetch del navegador, no cierra nada).
    if request.method == 'GET':
        return _pantalla()

    monto = None
    if not request.POST.get('sin_cobrar'):
        crudo = (request.POST.get('monto') or '').strip()
        if crudo:
            try:
                monto = Decimal(crudo)
            except (InvalidOperation, ValueError):
                return _pantalla('El monto no es un número válido.')

    try:
        services.marcar_asistio(
            reserva, monto_cobrado=monto,
            medio_pago=request.POST.get('medio_pago', '').strip(), autor=request.user,
        )
    except services.ReservaError as e:
        return _pantalla(str(e))

    if monto:
        aviso = f'Cobrado ${monto:,.0f}'.replace(',', '.') + '. La reserva quedó completada.'
        if reserva.saldo > 0:
            aviso += f' Ojo: todavía queda un saldo de ${reserva.saldo:,.0f}.'.replace(',', '.')
        messages.success(request, aviso)
    else:
        messages.success(request, 'Reserva completada sin registrar ningún pago.')
    return _redirect_next(request, pk)


@login_required
@require_POST
def cobrar_saldo(request, pk):
    """Cobra el saldo desde la ficha, sin tocar el estado.

    Para las que ya se cerraron antes de que "Asistió" preguntara por la plata: hasta ahora
    el único lugar para cobrar un saldo era la ficha del CONTACTO, que nadie encuentra.
    """
    from django.contrib import messages

    reserva = get_object_or_404(Reserva, pk=pk)
    try:
        monto = Decimal((request.POST.get('monto') or '').strip())
    except (InvalidOperation, ValueError):
        messages.error(request, 'El monto no es un número válido.')
        return redirect('reservas:detalle', pk=pk)

    try:
        services.registrar_pago_saldo(
            reserva, monto, request.POST.get('medio_pago', '').strip(), autor=request.user)
    except services.ReservaError as e:
        messages.error(request, str(e))
        return redirect('reservas:detalle', pk=pk)

    aviso = f'Cobrado ${monto:,.0f}.'.replace(',', '.')
    if reserva.saldo > 0:
        aviso += f' Queda un saldo de ${reserva.saldo:,.0f}.'.replace(',', '.')
    messages.success(request, aviso)
    return redirect('reservas:detalle', pk=pk)


@login_required
@require_POST
def marcar_no_show(request, pk):
    services.marcar_no_show(get_object_or_404(Reserva, pk=pk))
    return _redirect_next(request, pk)


@login_required
def lista_espera(request):
    if request.method == 'POST':
        telefono = request.POST.get('telefono', '').strip()
        nombre = request.POST.get('nombre', '').strip()
        circuito_id = request.POST.get('circuito_id')
        fecha = request.POST.get('fecha_deseada')
        turno_id = request.POST.get('turno_id') or None
        if telefono and circuito_id and fecha:
            from datetime import date as _date

            from utils.phone import normalize_ar_phone
            contacto, _ = Contacto.objects.get_or_create(
                telefono=normalize_ar_phone(telefono), defaults={'nombre': nombre or telefono}
            )
            ListaEspera.objects.create(
                contacto=contacto, circuito_id=circuito_id,
                fecha_deseada=_date.fromisoformat(fecha), turno_id=turno_id,
            )
        return redirect('reservas:lista_espera')

    return render(request, 'reservas/lista_espera.html', {
        'esperas': ListaEspera.objects.select_related('contacto', 'circuito', 'turno').order_by('notificado', 'created_at'),
        'circuitos': Circuito.objects.filter(activo=True),
        'turnos': Turno.objects.filter(activo=True),
    })


@login_required
@require_POST
def quitar_espera(request, pk):
    get_object_or_404(ListaEspera, pk=pk).delete()
    return redirect('reservas:lista_espera')
