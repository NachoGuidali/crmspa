import logging
import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.contactos.models import Contacto

from . import sender, webhook
from .models import Conversacion, Mensaje

logger = logging.getLogger('apps.whatsapp')


def procesar_webhook_entrante(payload: dict, origen: str = 'evolution') -> list:
    """
    Parsea el payload entrante (Evolution o Meta), guarda los mensajes/conversaciones,
    y devuelve la lista de mensajes entrantes procesados (para reenviar a n8n).
    """
    if origen == 'meta':
        from . import webhook_meta
        mensajes = webhook_meta.parse_incoming_webhook(payload)
    else:
        mensajes = webhook.parse_incoming_webhook(payload)
    procesados = []
    for m in mensajes:
        resultado = _guardar_mensaje_entrante(m)
        if resultado is not None:  # None = mensaje duplicado, ya procesado
            procesados.append(resultado)
    return procesados


def _guardar_mensaje_entrante(m: dict):
    """
    Guarda el mensaje entrante y devuelve el dict para reenviar a n8n.
    Devuelve None si el mensaje ya fue procesado antes (webhook reintentado):
    así no se duplica en el inbox ni se reenvía dos veces a n8n.
    """
    message_id = m.get('message_id', '')
    if message_id and Mensaje.objects.filter(whatsapp_message_id=message_id).exists():
        logger.info('Webhook duplicado ignorado (message_id=%s)', message_id)
        return None

    telefono = m['from_phone']
    contact_name = m.get('contact_name', '')

    # Alta automática del contacto al primer mensaje de un número desconocido.
    contacto, _ = Contacto.objects.get_or_create(
        telefono=telefono, defaults={'nombre': contact_name or telefono},
    )
    if contact_name and (not contacto.nombre or contacto.nombre == contacto.telefono):
        contacto.nombre = contact_name
        contacto.save(update_fields=['nombre'])

    conversacion, creada = Conversacion.objects.get_or_create(
        telefono=telefono,
        defaults={'nombre_contacto': contact_name, 'contacto': contacto},
    )
    campos = []
    if not conversacion.contacto_id:
        conversacion.contacto = contacto
        campos.append('contacto')
    if contact_name and not conversacion.nombre_contacto:
        conversacion.nombre_contacto = contact_name
        campos.append('nombre_contacto')
    # Si escribió de nuevo, la charla vuelve a estar abierta. El bot la marca como cerrada
    # cuando alguien se despide; sin esto, esa marca quedaría puesta para siempre y la
    # conversación no recibiría nunca más un seguimiento, aunque la persona vuelva.
    estado = conversacion.estado_bot or {}
    if estado.get('charla_cerrada') or estado.get('recontactos'):
        conversacion.estado_bot = {**estado, 'charla_cerrada': False, 'recontactos': []}
        campos.append('estado_bot')
    if campos:
        conversacion.save(update_fields=campos)

    # Media entrante: descargar y guardar local (la URL cruda de Evolution viene encriptada
    # y Meta solo manda un media_id).
    tipo = m.get('type', Mensaje.Tipo.TEXTO)
    media_url = m.get('media_url', '')
    media_local = ''
    if tipo in ('image', 'audio', 'video', 'document') and (message_id or m.get('media_id')):
        try:
            from . import sender
            local = sender.download_and_save_media(m, conversacion.pk)
            if local:
                media_url = media_local = local
        except Exception:
            logger.exception('No se pudo descargar media entrante (message_id=%s)', message_id)

    # Nota de voz: la pasamos a texto ANTES de crear el mensaje. Sincrónico a propósito: si
    # fuera a Celery, el Mensaje existiría unos segundos con "[Audio]" adentro, y si la
    # persona manda un audio y enseguida un texto, la corrida del texto lee el historial y
    # encuentra "[Audio]" en vez de lo que dijo. Nunca levanta excepción: si falla, queda
    # "[Audio]" y el bot pide que lo escriban, igual que antes de todo esto.
    transcripcion = ''
    # Solo si la descarga funcionó: si no, `media_url` sigue siendo la URL encriptada de
    # Evolution, que no es un archivo en disco.
    if tipo == Mensaje.Tipo.AUDIO and media_local:
        try:
            from . import transcripcion as stt
            transcripcion = stt.transcribir_archivo_local(
                media_local, mime=m.get('media_mime', 'audio/ogg'),
                filename=m.get('media_filename', ''), segundos=m.get('media_duracion', 0),
            )
        except Exception:
            logger.exception('No se pudo transcribir el audio (message_id=%s)', message_id)

    try:
        with transaction.atomic():
            mensaje = Mensaje.objects.create(
                conversacion=conversacion,
                contacto=contacto,
                whatsapp_message_id=message_id,
                direccion=Mensaje.Direccion.ENTRANTE,
                tipo=tipo,
                contenido=m.get('content', ''),
                media_url=media_url,
                media_id=m.get('media_id', ''),
                media_mime=m.get('media_mime', ''),
                media_filename=m.get('media_filename', ''),
                transcripcion=transcripcion,
                status=Mensaje.Status.LEIDO,
                timestamp=m['timestamp'],
            )
    except IntegrityError:
        # Otra entrega del mismo webhook llegó en paralelo y ya lo guardó.
        logger.info('Webhook duplicado (carrera) ignorado (message_id=%s)', message_id)
        return None

    # Guardar el archivo en la ficha del contacto.
    if media_url and tipo != Mensaje.Tipo.TEXTO:
        contacto.registrar_archivo(
            url=media_url, tipo=tipo, mime=m.get('media_mime', ''),
            filename=m.get('media_filename', ''), direccion='in',
        )

    conversacion.ultimo_mensaje_at = m['timestamp']
    conversacion.mensajes_no_leidos += 1
    # Un mensaje entrante del cliente (re)abre la ventana de 24hs para responder por Meta.
    conversacion.ventana_expira_at = m['timestamp'] + timedelta(hours=24)
    conversacion.save()

    from apps.configuracion.models import ConfiguracionNegocio
    fuera_de_horario = not ConfiguracionNegocio.get_solo().esta_en_horario_atencion()

    return {
        'phone': telefono,
        # El texto del audio va donde el bot ya mira. Si no se pudo transcribir viaja
        # "[Audio]" y el prompt de María pide que lo escriban, como siempre.
        'message': transcripcion or m['content'],
        'es_audio': tipo == Mensaje.Tipo.AUDIO,
        'transcripto': bool(transcripcion),
        # Id del mensaje: el bot junta en una sola respuesta lo que el cliente escribió en
        # varias tandas, y lo usa para saber cuál de las ejecuciones en curso es la última.
        'mensaje_id': mensaje.id,
        'contact_name': conversacion.nombre_contacto,
        'bot_n8n_activo': conversacion.bot_activo and conversacion.estado != Conversacion.Estado.REQUIERE_ATENCION_HUMANA,
        'conversacion_id': conversacion.id,
        'fuera_de_horario': fuera_de_horario,
    }


def enviar_mensaje(*, telefono, mensaje='', media_url='', media_type='', usuario=None):
    """
    Único punto de envío de WhatsApp saliente — nunca llamar a Evolution API directamente
    por afuera de esto, o el mensaje no queda registrado en el historial del inbox.
    """
    from utils.phone import normalize_ar_phone

    from .models import ConfiguracionWhatsApp

    telefono = normalize_ar_phone(telefono)
    conversacion, _ = Conversacion.objects.get_or_create(telefono=telefono)
    contacto = conversacion.contacto or Contacto.objects.filter(telefono=telefono).first()
    tipo = (media_type or Mensaje.Tipo.DOCUMENTO) if media_url else Mensaje.Tipo.TEXTO

    # Meta: fuera de la ventana de 24hs no se puede mandar texto/media libre; hay que usar
    # una plantilla aprobada. Evolution no tiene esta restricción.
    if ConfiguracionWhatsApp.get_proveedor() == ConfiguracionWhatsApp.Proveedor.META and not conversacion.ventana_abierta:
        raise FueraDeVentanaError(
            'Pasaron más de 24hs desde el último mensaje del cliente. Por Meta solo se puede '
            'iniciar la conversación con una plantilla aprobada.'
        )

    try:
        if media_url:
            resultado = sender.send_media_message(telefono, media_url, media_type or 'document', caption=mensaje)
        else:
            resultado = sender.send_text_message(telefono, mensaje)
    except Exception as exc:
        Mensaje.objects.create(
            conversacion=conversacion, contacto=contacto, direccion=Mensaje.Direccion.SALIENTE,
            tipo=tipo, contenido=mensaje, media_url=media_url, status=Mensaje.Status.FALLIDO,
            enviado_por=usuario, timestamp=timezone.now(), error_detalle=str(exc),
        )
        raise EnvioError(str(exc)) from exc

    msg = Mensaje.objects.create(
        conversacion=conversacion,
        contacto=contacto,
        whatsapp_message_id=resultado.get('id', ''),
        direccion=Mensaje.Direccion.SALIENTE,
        tipo=tipo,
        contenido=mensaje,
        media_url=media_url,
        status=Mensaje.Status.ENVIADO if resultado.get('id') else Mensaje.Status.FALLIDO,
        enviado_por=usuario,
        timestamp=timezone.now(),
    )
    conversacion.ultimo_mensaje_at = msg.timestamp
    conversacion.save()

    return {
        'ok': True,
        'message_id': resultado.get('id', ''),
        'mensaje_id': msg.id,
        'conversacion_id': conversacion.id,
        'contacto_id': contacto.id if contacto else None,
    }


def enviar_archivo(*, telefono, contenido, mime, filename='', caption='', usuario=None):
    """Manda un archivo (bytes) por WhatsApp y lo deja registrado en el inbox.

    Es el equivalente de `enviar_mensaje` para algo que el CRM generó y todavía no está
    publicado en ninguna URL —hoy, el voucher de regalo—, así que se mandan los bytes al
    proveedor en vez de un link. El archivo se guarda en `media/uploads/conv_<id>/` para que
    después se pueda ver en el historial del inbox como cualquier otro adjunto.
    """
    import os
    import re

    from django.conf import settings as dj_settings

    from utils.phone import normalize_ar_phone

    from .media_utils import get_mediatype
    from .models import ConfiguracionWhatsApp

    telefono = normalize_ar_phone(telefono)
    conversacion, _ = Conversacion.objects.get_or_create(telefono=telefono)
    contacto = conversacion.contacto or Contacto.objects.filter(telefono=telefono).first()

    if ConfiguracionWhatsApp.get_proveedor() == ConfiguracionWhatsApp.Proveedor.META and not conversacion.ventana_abierta:
        raise FueraDeVentanaError(
            'Pasaron más de 24hs desde el último mensaje del cliente. Por Meta solo se puede '
            'iniciar la conversación con una plantilla aprobada.'
        )

    nombre = re.sub(r'[^\w.\-]', '_', filename or 'archivo')
    carpeta = os.path.join(dj_settings.MEDIA_ROOT, 'uploads', f'conv_{conversacion.pk}')
    os.makedirs(carpeta, exist_ok=True)
    with open(os.path.join(carpeta, nombre), 'wb') as f:
        f.write(contenido)
    url_local = f'{dj_settings.MEDIA_URL}uploads/conv_{conversacion.pk}/{nombre}'

    tipos = {'image': Mensaje.Tipo.IMAGEN, 'video': Mensaje.Tipo.VIDEO,
             'audio': Mensaje.Tipo.AUDIO, 'document': Mensaje.Tipo.DOCUMENTO}
    tipo = tipos.get(get_mediatype(mime), Mensaje.Tipo.DOCUMENTO)

    try:
        resultado = sender.send_uploaded_media(telefono, contenido, mime, filename=nombre, caption=caption)
    except Exception as exc:
        Mensaje.objects.create(
            conversacion=conversacion, contacto=contacto, direccion=Mensaje.Direccion.SALIENTE,
            tipo=tipo, contenido=caption, media_url=url_local, media_mime=mime,
            media_filename=nombre, status=Mensaje.Status.FALLIDO, enviado_por=usuario,
            timestamp=timezone.now(), error_detalle=str(exc),
        )
        raise EnvioError(str(exc)) from exc

    msg = Mensaje.objects.create(
        conversacion=conversacion, contacto=contacto,
        whatsapp_message_id=resultado.get('id', ''),
        direccion=Mensaje.Direccion.SALIENTE, tipo=tipo, contenido=caption,
        media_url=url_local, media_mime=mime, media_filename=nombre,
        status=Mensaje.Status.ENVIADO if resultado.get('id') else Mensaje.Status.FALLIDO,
        enviado_por=usuario, timestamp=timezone.now(),
    )
    if contacto:
        contacto.registrar_archivo(url=url_local, tipo=tipo, mime=mime, filename=nombre, direccion='out')
    conversacion.ultimo_mensaje_at = msg.timestamp
    conversacion.save(update_fields=['ultimo_mensaje_at'])

    return {'ok': True, 'message_id': resultado.get('id', ''), 'mensaje_id': msg.id,
            'conversacion_id': conversacion.id, 'media_url': url_local}


def borrar_mensaje(*, mensaje, usuario=None):
    """Le pide a WhatsApp borrar "para todos" un mensaje que mandamos nosotros.

    No borra la fila: marca el mensaje como eliminado y conserva el texto, para que en el
    historial interno se siga sabiendo qué se había mandado y quién lo bajó.
    """
    if mensaje.eliminado:
        return {'ok': True, 'ya_estaba': True}
    if mensaje.direccion != Mensaje.Direccion.SALIENTE:
        raise EnvioError('Solo se pueden borrar mensajes que mandamos nosotros.')
    if not mensaje.whatsapp_message_id:
        raise EnvioError(
            'Ese mensaje no tiene id de WhatsApp (no se llegó a enviar o falló), '
            'así que no hay nada que borrar del lado de la otra persona.'
        )

    try:
        sender.delete_message(mensaje.conversacion.telefono, mensaje.whatsapp_message_id)
    except NotImplementedError as exc:
        raise EnvioError(str(exc)) from exc
    except Exception as exc:
        raise EnvioError(
            f'WhatsApp rechazó el borrado ({exc}). Suele pasar cuando pasó demasiado tiempo '
            f'desde que se envió.'
        ) from exc

    mensaje.eliminado = True
    mensaje.eliminado_at = timezone.now()
    mensaje.eliminado_por = usuario
    mensaje.save(update_fields=['eliminado', 'eliminado_at', 'eliminado_por'])
    return {'ok': True}


class EnvioError(Exception):
    """El mensaje no pudo enviarse (proveedor no configurado, caído, etc.)."""


class FueraDeVentanaError(EnvioError):
    """Meta: pasó la ventana de 24hs; hay que mandar una plantilla aprobada en vez de texto libre."""


def enviar_plantilla(*, telefono, plantilla, valores=None, usuario=None):
    """Envía una plantilla. En Meta es una HSM aprobada (válida fuera de la ventana de 24hs);
    en Evolution se manda como texto libre. Registra el mensaje en el inbox."""
    from utils.phone import normalize_ar_phone

    telefono = normalize_ar_phone(telefono)
    conversacion, _ = Conversacion.objects.get_or_create(telefono=telefono)
    contacto = conversacion.contacto or Contacto.objects.filter(telefono=telefono).first()
    contenido = plantilla.render_valores(valores)

    # `render_valores` solo completa los posicionales ({{1}}, {{2}}), que son los de Meta. Las
    # plantillas que usan las automatizaciones tienen variables con nombre ({{pendiente}},
    # {{nombre}}) que las completa cada automatización con su contexto, no el inbox. El
    # 05/12/2026 alguien mandó desde el inbox la plantilla del seguimiento y al cliente le
    # llegó, tal cual, "Hola! 🌿 {{pendiente}}". Antes que mandar eso, no se manda.
    sin_completar = re.findall(r'\{\{\s*([^}]+?)\s*\}\}', contenido)
    if sin_completar:
        faltan = ', '.join(dict.fromkeys(sin_completar))
        raise EnvioError(
            f'La plantilla "{plantilla.nombre}" tiene variables sin completar: {faltan}. '
            'Si son {{1}}, {{2}}... cargalos en "valores" separados por |. '
            'Si tienen nombre, esa plantilla la completa una automatización y no se puede '
            'mandar a mano desde acá: escribí el mensaje en el cuadro de texto.')

    try:
        resultado = sender.send_template_message(telefono, plantilla, valores)
    except Exception as exc:
        Mensaje.objects.create(
            conversacion=conversacion, contacto=contacto, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.PLANTILLA, contenido=contenido, status=Mensaje.Status.FALLIDO,
            enviado_por=usuario, timestamp=timezone.now(), error_detalle=str(exc),
        )
        raise EnvioError(str(exc)) from exc

    msg = Mensaje.objects.create(
        conversacion=conversacion, contacto=contacto,
        whatsapp_message_id=resultado.get('id', ''),
        direccion=Mensaje.Direccion.SALIENTE, tipo=Mensaje.Tipo.PLANTILLA,
        contenido=contenido,
        status=Mensaje.Status.ENVIADO if resultado.get('id') else Mensaje.Status.FALLIDO,
        enviado_por=usuario, timestamp=timezone.now(),
    )
    conversacion.ultimo_mensaje_at = msg.timestamp
    conversacion.save(update_fields=['ultimo_mensaje_at'])

    return {
        'ok': True, 'message_id': resultado.get('id', ''),
        'mensaje_id': msg.id, 'conversacion_id': conversacion.id,
        'plantilla': plantilla.get_meta_nombre(),
    }


def enviar_automatico(*, telefono, plantilla, contexto=None):
    """Envío de automatizaciones (recordatorios, cumpleaños, reactivación, etc.) respetando el
    proveedor y la ventana de 24hs:

    - **Evolution**: siempre texto libre (renderiza la plantilla con variables nombradas).
    - **Meta**: si la conversación está DENTRO de la ventana de 24hs → texto libre; si está
      FUERA (lo normal en un mensaje que iniciamos nosotros, ej. un recordatorio) → manda la
      **plantilla aprobada (HSM)** con los valores posicionales tomados de `plantilla.variables`
      en orden. Sin esto, los recordatorios fallarían en Meta por la ventana de 24hs.
    """
    from utils.phone import normalize_ar_phone

    from .models import ConfiguracionWhatsApp

    contexto = contexto or {}
    tel = normalize_ar_phone(telefono)

    if ConfiguracionWhatsApp.get_proveedor() == ConfiguracionWhatsApp.Proveedor.META:
        conv = Conversacion.objects.filter(telefono=tel).first()
        if not (conv and conv.ventana_abierta):
            valores = [str(contexto.get(v, '')) for v in (plantilla.variables or [])]
            return enviar_plantilla(telefono=tel, plantilla=plantilla, valores=valores)

    return enviar_mensaje(telefono=tel, mensaje=plantilla.render(contexto))


class HandoffError(Exception):
    pass


def handoff(*, telefono, agente_id=None, motivo=''):
    """Deriva la conversación a un agente humano y desactiva el bot de n8n."""
    from utils.phone import normalize_ar_phone

    telefono = normalize_ar_phone(telefono)
    conversacion = Conversacion.objects.filter(telefono=telefono).first()
    if not conversacion:
        raise HandoffError('conversation_not_found')

    User = get_user_model()
    if agente_id:
        agente = User.objects.filter(pk=agente_id).first()
    else:
        agente = _agente_con_menor_carga(User)

    conversacion.bot_activo = False
    conversacion.estado = Conversacion.Estado.REQUIERE_ATENCION_HUMANA
    conversacion.agente = agente
    conversacion.save()

    from apps.configuracion import avisos
    from apps.configuracion.models import AvisoInterno

    avisos.disparar(AvisoInterno.Evento.ATENCION_HUMANA, {
        'cliente': conversacion.get_display_name(),
        'telefono': conversacion.telefono,
        'motivo': motivo or 'Pidió hablar con una persona',
        'link': avisos.url_inbox(conversacion.pk),
    })

    return {
        'ok': True,
        'conversacion_id': conversacion.id,
        'estado': conversacion.estado,
        'agente_id': agente.id if agente else None,
    }


def _agente_con_menor_carga(User):
    return (
        User.objects.filter(is_active=True, is_staff=True)
        .annotate(
            carga=Count(
                'conversaciones',
                filter=Q(conversaciones__estado=Conversacion.Estado.REQUIERE_ATENCION_HUMANA, conversaciones__archivada=False),
            )
        )
        .order_by('carga')
        .first()
    )
