"""Le vuelve a pasar al bot los mensajes que quedaron sin respuesta.

Para cuando el bot estuvo caído un rato (WhatsApp desconectado, n8n con un error, el flujo
sin importar) y hay gente esperando. En vez de contestarles a mano una por una, se le reenvía
a n8n el último mensaje de cada charla colgada y María contesta como si acabara de llegar.

Arranca en seco: sin `--aplicar` solo muestra a quién le escribiría.

    python manage.py reenviar_sin_responder                 # ver la lista
    python manage.py reenviar_sin_responder --aplicar       # mandarlas
    python manage.py reenviar_sin_responder --dias 7 --aplicar
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.whatsapp.models import Conversacion, Mensaje


class Command(BaseCommand):
    help = 'Reenvía al bot los mensajes de clientes que quedaron sin respuesta.'

    def add_arguments(self, parser):
        parser.add_argument('--dias', type=int, default=3,
                            help='Hasta cuántos días atrás mirar (default 3). Más que eso, '
                                 'contestar una consulta vieja queda raro.')
        parser.add_argument('--aplicar', action='store_true',
                            help='Mandarlas de verdad. Sin esto solo se listan.')
        parser.add_argument('--limite', type=int, default=25,
                            help='Tope de charlas a reenviar de una vez (default 25).')

    def handle(self, *args, **opciones):
        from apps.configuracion.models import ConfiguracionNegocio
        from apps.whatsapp.tasks import forward_to_n8n

        desde = timezone.now() - timedelta(days=opciones['dias'])
        fuera_de_horario = not ConfiguracionNegocio.get_solo().esta_en_horario_atencion()

        candidatas = (
            Conversacion.objects.filter(
                bot_activo=True, archivada=False, ultimo_mensaje_at__gte=desde,
            )
            .exclude(estado=Conversacion.Estado.REQUIERE_ATENCION_HUMANA)
            .select_related('contacto')
            .order_by('ultimo_mensaje_at')
        )

        pendientes = []
        for conv in candidatas:
            # La charla que el bot dio por cerrada (se despidió, lo va a pensar) no se reabre.
            if (conv.estado_bot or {}).get('charla_cerrada'):
                continue
            ultimo = conv.mensajes.filter(eliminado=False).order_by('-timestamp').first()
            # Solo las que esperan respuesta NUESTRA: si el último mensaje es nuestro, ya se
            # contestó (o lo contestó alguien del equipo a mano).
            if ultimo is None or ultimo.direccion != Mensaje.Direccion.ENTRANTE:
                continue
            texto = (ultimo.transcripcion or ultimo.contenido or '').strip()
            if not texto:
                continue        # un adjunto sin texto: eso lo mira una persona
            pendientes.append((conv, ultimo, texto))

        pendientes = pendientes[:opciones['limite']]
        if not pendientes:
            self.stdout.write(self.style.SUCCESS('No hay charlas esperando respuesta.'))
            return

        self.stdout.write(f'{len(pendientes)} charla(s) esperando respuesta:\n')
        for conv, ultimo, texto in pendientes:
            cuando = timezone.localtime(ultimo.timestamp).strftime('%d/%m %H:%M')
            quien = conv.get_display_name()
            self.stdout.write(f'  {cuando}  {quien[:22]:<22} {texto[:52]}')

        if not opciones['aplicar']:
            self.stdout.write(self.style.WARNING(
                '\nEn seco: no se mandó nada. Agregá --aplicar para que el bot les conteste.'))
            return

        enviadas = 0
        for conv, ultimo, texto in pendientes:
            payload = {
                'phone': conv.telefono,
                'message': texto,
                'es_audio': ultimo.tipo == Mensaje.Tipo.AUDIO,
                'transcripto': bool(ultimo.transcripcion),
                'mensaje_id': ultimo.id,
                'contact_name': conv.nombre_contacto,
                'bot_n8n_activo': True,
                'conversacion_id': conv.id,
                'fuera_de_horario': fuera_de_horario,
                # El payload crudo de Evolution no se guarda, así que un adjunto no se puede
                # reenviar: por eso más arriba se saltean los mensajes sin texto.
                'data': {},
            }
            forward_to_n8n.delay(payload)
            enviadas += 1

        self.stdout.write(self.style.SUCCESS(
            f'\n{enviadas} mensaje(s) reenviados al bot. Las respuestas salen en un minuto.'))
