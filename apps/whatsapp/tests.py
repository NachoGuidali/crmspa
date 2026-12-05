"""Transcripción de las notas de voz entrantes.

El punto de todo esto: antes un audio llegaba al inbox como "[Audio]" y el bot contestaba
"¿me lo escribís?". Ahora el texto queda en el mensaje, lo lee el equipo y lo entiende el
bot — y si la transcripción falla, vuelve a quedar exactamente como antes.
"""
import os
import shutil
import tempfile
from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.whatsapp import services, transcripcion, webhook
from apps.reservas.models import Reserva
from apps.whatsapp.models import ConfiguracionWhatsApp, Conversacion, Mensaje

TMP = tempfile.mkdtemp()
OGG = b'OggS' + b'\x00' * 4000          # pesa lo suficiente para no caer en el filtro de ruido


def payload_audio(message_id='AUDIO1', segundos=12, telefono='5493815551234'):
    return {
        'event': 'messages.upsert',
        'data': {
            'key': {'id': message_id, 'remoteJid': f'{telefono}@s.whatsapp.net', 'fromMe': False},
            'messageType': 'audioMessage',
            'message': {'audioMessage': {
                'url': 'https://mmg.whatsapp.net/v/encriptado.enc',
                'mimetype': 'audio/ogg; codecs=opus', 'seconds': segundos, 'ptt': True,
            }},
            'messageTimestamp': int(timezone.now().timestamp()),
            'pushName': 'Ana',
        },
    }


@override_settings(MEDIA_ROOT=TMP, MEDIA_URL='/media/',
                   TRANSCRIPCION_API_KEY='sk-test', TRANSCRIPCION_PROVEEDOR='openai',
                   TRANSCRIPCION_MODELO='gpt-transcribe', N8N_WEBHOOK_URL='')
class TranscripcionTest(TestCase):
    def setUp(self):
        ConfiguracionWhatsApp.objects.create(pk=1, transcribir_audios=True,
                                             transcripcion_max_segundos=300)

    def _guardar_audio_en_disco(self, conv_pk, nombre='AUDIO1.ogg'):
        d = os.path.join(TMP, 'uploads', f'conv_{conv_pk}')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, nombre), 'wb') as f:
            f.write(OGG)
        return f'/media/uploads/conv_{conv_pk}/{nombre}'

    # ── 1. el webhook ahora lee la duración del audio ───────────────────────
    def test_el_webhook_extrae_la_duracion(self):
        [m] = webhook.parse_incoming_webhook(payload_audio(segundos=42))
        self.assertEqual(m['type'], 'audio')
        self.assertEqual(m['media_duracion'], 42)
        self.assertEqual(m['content'], '[Audio]')

    def test_duracion_ausente_no_rompe(self):
        p = payload_audio()
        del p['data']['message']['audioMessage']['seconds']
        [m] = webhook.parse_incoming_webhook(p)
        self.assertEqual(m['media_duracion'], 0)

    # ── 2. el camino completo: audio entra, texto queda ─────────────────────
    def _procesar(self, texto_transcripto, **kw):
        [m] = webhook.parse_incoming_webhook(payload_audio(**kw))
        url = self._guardar_audio_en_disco(1)
        with patch('apps.whatsapp.sender.download_and_save_media', return_value=url), \
             patch('apps.whatsapp.transcripcion.transcribir',
                   return_value=texto_transcripto) as stt:
            resultado = services._guardar_mensaje_entrante(m)
        return resultado, stt

    def test_transcribe_y_lo_guarda_en_el_mensaje(self):
        resultado, stt = self._procesar('Hola, somos 4 amigas para el sábado')
        self.assertTrue(stt.called)
        msg = Mensaje.objects.get(whatsapp_message_id='AUDIO1')
        self.assertEqual(msg.tipo, Mensaje.Tipo.AUDIO)
        self.assertEqual(msg.contenido, '[Audio]')          # lo que WhatsApp mandó, intacto
        self.assertEqual(msg.transcripcion, 'Hola, somos 4 amigas para el sábado')
        # Lo que viaja al bot es el texto, no el marcador.
        self.assertEqual(resultado['message'], 'Hola, somos 4 amigas para el sábado')
        self.assertTrue(resultado['es_audio'])
        self.assertTrue(resultado['transcripto'])

    def test_si_falla_queda_como_antes(self):
        resultado, _ = self._procesar('')
        msg = Mensaje.objects.get(whatsapp_message_id='AUDIO1')
        self.assertEqual(msg.transcripcion, '')
        self.assertEqual(resultado['message'], '[Audio]')
        self.assertTrue(resultado['es_audio'])
        self.assertFalse(resultado['transcripto'])

    def test_una_excepcion_no_rompe_el_webhook(self):
        [m] = webhook.parse_incoming_webhook(payload_audio())
        url = self._guardar_audio_en_disco(1)
        with patch('apps.whatsapp.sender.download_and_save_media', return_value=url), \
             patch('apps.whatsapp.transcripcion.transcribir', side_effect=RuntimeError('boom')):
            resultado = services._guardar_mensaje_entrante(m)
        self.assertEqual(resultado['message'], '[Audio]')
        self.assertTrue(Mensaje.objects.filter(whatsapp_message_id='AUDIO1').exists())

    # ── 3. el historial que lee el bot ──────────────────────────────────────
    def test_el_historial_manda_la_transcripcion(self):
        conv = Conversacion.objects.create(telefono='+5493815551234')
        Mensaje.objects.create(
            conversacion=conv, direccion=Mensaje.Direccion.ENTRANTE, tipo=Mensaje.Tipo.AUDIO,
            contenido='[Audio]', transcripcion='quiero reservar para el 15',
            media_url='/media/uploads/conv_1/a.ogg', timestamp=timezone.now())
        from apps.integraciones.models import ApiKey
        clave = ApiKey.objects.create(nombre='test')
        r = self.client.get(
            reverse('conversacion_mensajes', args=['5493815551234']),
            HTTP_X_API_KEY=str(clave.key))
        self.assertEqual(r.status_code, 200)
        fila = r.json()[0]
        self.assertEqual(fila['texto'], 'quiero reservar para el 15')
        self.assertEqual(fila['tipo'], 'audio')

    # ── 4. los filtros ──────────────────────────────────────────────────────
    def test_apagado_no_llama_a_la_api(self):
        ConfiguracionWhatsApp.objects.filter(pk=1).update(transcribir_audios=False)
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            self.assertEqual(transcripcion.transcribir(OGG), '')
            self.assertFalse(post.called)

    @override_settings(TRANSCRIPCION_API_KEY='')
    def test_sin_clave_no_llama_a_la_api(self):
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            self.assertEqual(transcripcion.transcribir(OGG), '')
            self.assertFalse(post.called)

    def test_audio_demasiado_corto(self):
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            self.assertEqual(transcripcion.transcribir(b'OggS'), '')
            self.assertFalse(post.called)

    def test_audio_mas_largo_que_el_tope(self):
        ConfiguracionWhatsApp.objects.filter(pk=1).update(transcripcion_max_segundos=60)
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            self.assertEqual(transcripcion.transcribir(OGG, segundos=120), '')
            self.assertFalse(post.called)

    def test_tope_en_cero_es_sin_tope(self):
        ConfiguracionWhatsApp.objects.filter(pk=1).update(transcripcion_max_segundos=0)
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {'text': 'un audio larguísimo'}
            self.assertEqual(transcripcion.transcribir(OGG, segundos=9999), 'un audio larguísimo')

    # ── 5. las alucinaciones de Whisper con el silencio ─────────────────────
    def test_descarta_las_alucinaciones(self):
        for basura in ('Subtítulos realizados por la comunidad de Amara.org',
                       'Gracias por ver el video', '¡Suscríbete al canal!', '.', 'www.algo.com'):
            with patch('apps.whatsapp.transcripcion.requests.post') as post:
                post.return_value.ok = True
                post.return_value.json.return_value = {'text': basura}
                self.assertEqual(transcripcion.transcribir(OGG), '', basura)

    def test_no_descarta_texto_real(self):
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {'text': '  Hola,   quería   consultar \n '}
            self.assertEqual(transcripcion.transcribir(OGG), 'Hola, quería consultar')

    # ── 6. lo que se le manda a la API ──────────────────────────────────────
    def test_parametros_de_la_llamada(self):
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {'text': 'ok'}
            transcripcion.transcribir(OGG, mime='audio/ogg; codecs=opus')
            url = post.call_args[0][0]
            datos = post.call_args[1]['data']
            self.assertIn('api.openai.com', url)
            self.assertEqual(datos['model'], 'gpt-transcribe')
            self.assertEqual(datos['language'], 'es')
            self.assertIn('seña', datos['prompt'])          # vocabulario del spa
            self.assertIn('tina finlandesa', datos['prompt'])
            self.assertEqual(post.call_args[1]['headers']['Authorization'], 'Bearer sk-test')

    @override_settings(TRANSCRIPCION_PROVEEDOR='groq', TRANSCRIPCION_MODELO='')
    def test_groq_usa_su_endpoint_y_su_modelo_por_defecto(self):
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {'text': 'ok'}
            transcripcion.transcribir(OGG)
            self.assertIn('api.groq.com', post.call_args[0][0])
            self.assertEqual(post.call_args[1]['data']['model'], 'whisper-large-v3-turbo')

    def test_error_de_la_api_devuelve_vacio(self):
        with patch('apps.whatsapp.transcripcion.requests.post') as post:
            post.return_value.ok = False
            post.return_value.status_code = 429
            post.return_value.text = 'rate limit'
            self.assertEqual(transcripcion.transcribir(OGG), '')

    # ── 7. una imagen no se manda a transcribir ─────────────────────────────
    def test_una_imagen_no_pasa_por_el_transcriptor(self):
        p = payload_audio(message_id='IMG1')
        p['data']['messageType'] = 'imageMessage'
        p['data']['message'] = {'imageMessage': {'url': 'x', 'mimetype': 'image/jpeg',
                                                 'caption': 'mirá'}}
        [m] = webhook.parse_incoming_webhook(p)
        with patch('apps.whatsapp.sender.download_and_save_media', return_value='/media/x.jpg'), \
             patch('apps.whatsapp.transcripcion.transcribir') as stt:
            resultado = services._guardar_mensaje_entrante(m)
        self.assertFalse(stt.called)
        self.assertEqual(resultado['message'], 'mirá')
        self.assertFalse(resultado['es_audio'])

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)



class EventosQueNoSonMensajesTest(TestCase):
    """Una reacción con un emoji no es un mensaje.

    Caía en el default del mapa de tipos, se guardaba como `[reactionMessage]` y el bot la
    leía como un archivo: le contestaba "no puedo ver archivos por acá" a alguien que solo
    había puesto un pulgar arriba.
    """

    def payload(self, tipo, cuerpo=None):
        return {
            'event': 'messages.upsert',
            'data': {
                'key': {'id': f'ID-{tipo}', 'remoteJid': '5493815551234@s.whatsapp.net',
                        'fromMe': False},
                'messageType': tipo,
                'message': cuerpo or {tipo: {'text': '👍'}},
                'messageTimestamp': int(timezone.now().timestamp()),
                'pushName': 'Ana',
            },
        }

    def test_la_reaccion_no_genera_mensaje(self):
        self.assertEqual(webhook.parse_incoming_webhook(self.payload('reactionMessage')), [])

    def test_otros_eventos_de_protocolo_tampoco(self):
        for tipo in ('pollUpdateMessage', 'protocolMessage', 'senderKeyDistributionMessage'):
            with self.subTest(tipo=tipo):
                self.assertEqual(webhook.parse_incoming_webhook(self.payload(tipo)), [])

    def test_un_texto_normal_sigue_pasando(self):
        payload = self.payload('conversation', {'conversation': 'Hola, quiero reservar'})
        mensajes = webhook.parse_incoming_webhook(payload)
        self.assertEqual(len(mensajes), 1)
        self.assertEqual(mensajes[0]['content'], 'Hola, quiero reservar')
        self.assertEqual(mensajes[0]['type'], 'text')

    def test_un_tipo_desconocido_sigue_llegando_como_marcador(self):
        """No se silencia todo lo que no se entiende: si es un mensaje de verdad y no lo
        sabemos leer, tiene que llegar al inbox para que el equipo lo vea."""
        mensajes = webhook.parse_incoming_webhook(self.payload('loQueVengaMessage'))
        self.assertEqual(len(mensajes), 1)
        self.assertEqual(mensajes[0]['content'], '[loQueVengaMessage]')


class LinkDelAvisoInternoTest(TestCase):
    """El link que llega en los avisos internos tiene que abrir el inbox de verdad.

    Estaba escrito a mano como `/whatsapp/inbox/?conv=N`, que no existe: `/whatsapp/` es el
    prefijo de los webhooks y de la API del proveedor, y el inbox vive en `/inbox/`. El equipo
    recibía el aviso y al tocar el link le daba 404.
    """

    def test_apunta_al_inbox_con_la_conversacion_abierta(self):
        from apps.configuracion import avisos

        self.assertEqual(reverse('whatsapp:inbox'), '/inbox/')
        link = avisos.url_inbox(359)
        self.assertTrue(link.endswith('/inbox/?conv=359'), link)
        self.assertNotIn('/whatsapp/inbox', link)

    def test_el_handoff_manda_ese_link(self):
        conv = Conversacion.objects.create(telefono='+5491166390000', nombre_contacto='Juli')
        with patch('apps.configuracion.avisos.disparar') as disparar:
            services.handoff(telefono=conv.telefono, motivo='Pidió hablar con una persona')
        self.assertTrue(disparar.called)
        link = disparar.call_args[0][1]['link']
        self.assertTrue(link.endswith(f'/inbox/?conv={conv.pk}'), link)


class NombreDelContactoTest(TestCase):
    """El nombre que la persona dice le gana al `pushName` de WhatsApp.

    El contacto se crea con lo que manda WhatsApp, que suele ser un apodo o un usuario
    ("username.gabriela"), y con eso salían los avisos al equipo y la confirmación al cliente.
    Lo que NO se pisa es un nombre cargado a mano en el CRM.
    """

    def setUp(self):
        from apps.contactos.models import Contacto

        self.contacto = Contacto.objects.create(nombre='username.gabriela', telefono='+5491166390001')
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, nombre_contacto='username.gabriela',
            contacto=self.contacto)

    def test_el_nombre_de_whatsapp_se_pisa(self):
        self.assertTrue(self.contacto.actualizar_nombre('Gabriela Ponce'))
        self.contacto.refresh_from_db()
        self.assertEqual(self.contacto.nombre, 'Gabriela Ponce')

    def test_un_nombre_cargado_a_mano_no_se_pisa(self):
        self.contacto.nombre = 'Gabriela (cumple de Sofi)'
        self.contacto.save()
        self.assertFalse(self.contacto.actualizar_nombre('Gabriela'))
        self.contacto.refresh_from_db()
        self.assertEqual(self.contacto.nombre, 'Gabriela (cumple de Sofi)')

    def test_el_telefono_como_nombre_tambien_se_pisa(self):
        self.contacto.nombre = self.contacto.telefono
        self.contacto.save()
        self.assertTrue(self.contacto.actualizar_nombre('Gabriela Ponce'))

    def test_el_patch_del_bot_lo_actualiza(self):
        from apps.integraciones.models import ApiKey

        key = ApiKey.objects.create(nombre='n8n')
        r = self.client.patch(
            f'/api/v1/conversaciones/{self.contacto.telefono}/',
            {'nombre_cliente': 'Gabriela Ponce'},
            content_type='application/json', HTTP_X_API_KEY=str(key.key))
        self.assertEqual(r.status_code, 200, r.content)
        self.contacto.refresh_from_db()
        self.assertEqual(self.contacto.nombre, 'Gabriela Ponce')

    def test_el_inbox_muestra_el_nombre_bueno(self):
        self.contacto.actualizar_nombre('Gabriela Ponce')
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.get_display_name(), 'Gabriela Ponce')

    def test_sin_nombre_propio_sigue_mostrando_el_de_whatsapp(self):
        self.contacto.nombre = self.contacto.telefono
        self.contacto.save()
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.get_display_name(), 'username.gabriela')


@override_settings(MEDIA_ROOT=TMP, MEDIA_URL='/media/')
class HistorialSinFallidosTest(TestCase):
    """Un mensaje que no se entregó no es parte de la charla.

    El 19/11/2026 el seguimiento automático falló cinco veces seguidas contra el mismo
    número. Los cinco quedaron guardados (hay que poder verlos en el inbox) y el endpoint
    que lee el bot los devolvía como mensajes nuestros: María creía haberle escrito cinco
    veces algo que la clienta nunca recibió.
    """

    def setUp(self):
        from apps.integraciones.models import ApiKey

        self.key = ApiKey.objects.create(nombre='n8n')
        self.conv = Conversacion.objects.create(telefono='+5491163585824', nombre_contacto='Marce')

    def _mensaje(self, texto, direccion, status):
        return Mensaje.objects.create(
            conversacion=self.conv, direccion=direccion, tipo=Mensaje.Tipo.TEXTO,
            contenido=texto, status=status, timestamp=timezone.now())

    def _historial(self):
        r = self.client.get(f'/api/v1/conversaciones/{self.conv.telefono}/mensajes/',
                            HTTP_X_API_KEY=str(self.key.key))
        self.assertEqual(r.status_code, 200, r.content)
        return [m['texto'] for m in r.json()]

    def test_el_fallido_no_llega_al_bot(self):
        self._mensaje('Hola, tengo una reserva', Mensaje.Direccion.ENTRANTE, Mensaje.Status.ENTREGADO)
        self._mensaje('Te paso la info', Mensaje.Direccion.SALIENTE, Mensaje.Status.ENVIADO)
        self._mensaje('¿Te quedó alguna duda?', Mensaje.Direccion.SALIENTE, Mensaje.Status.FALLIDO)
        self.assertEqual(self._historial(), ['Hola, tengo una reserva', 'Te paso la info'])

    def test_un_entrante_con_status_raro_no_se_pierde(self):
        """El filtro es solo para lo que mandamos nosotros: nada entrante se descarta."""
        self._mensaje('Hola!', Mensaje.Direccion.ENTRANTE, Mensaje.Status.FALLIDO)
        self.assertEqual(self._historial(), ['Hola!'])


class VigiaDeConexionTest(TestCase):
    """Avisar cuando el WhatsApp se cae, y cuando vuelve.

    El 19/11/2026 la instancia estuvo desconectada toda una tarde: no entraban ni salían
    mensajes y nadie se enteró hasta el día siguiente. El aviso va por mail porque el de
    WhatsApp sale por la misma instancia caída.
    """

    def setUp(self):
        from apps.whatsapp.models import ConfiguracionWhatsApp

        self.config = ConfiguracionWhatsApp.objects.create(pk=1)

    def _correr(self, estado):
        from apps.whatsapp import tasks

        with patch('apps.whatsapp.sender.get_connection_state', return_value=estado), \
                patch('apps.configuracion.avisos.disparar') as disparar:
            tasks.vigilar_conexion()
        self.config.refresh_from_db()
        return disparar

    def test_la_primera_pasada_solo_toma_nota(self):
        """Sin estado anterior no hay cambio que avisar: si no, avisaría en cada deploy."""
        self.assertFalse(self._correr('open').called)
        self.assertEqual(self.config.estado_conexion, 'open')

    def test_avisa_cuando_se_cae(self):
        self._correr('open')
        disparar = self._correr('close')
        self.assertTrue(disparar.called)
        evento, contexto = disparar.call_args[0]
        self.assertEqual(evento, 'whatsapp_caido')
        self.assertIn('desconectado', contexto['motivo'])
        self.assertIsNotNone(self.config.desconectado_desde)

    def test_no_repite_el_aviso_en_cada_pasada(self):
        self._correr('open')
        self._correr('close')
        self.assertFalse(self._correr('close').called)

    def test_avisa_cuando_vuelve(self):
        self._correr('open')
        self._correr('close')
        disparar = self._correr('open')
        self.assertTrue(disparar.called)
        self.assertIn('volvió a conectarse', disparar.call_args[0][1]['motivo'])
        self.assertIsNone(self.config.desconectado_desde)

    def test_el_cartel_aparece_en_el_crm(self):
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(username='fiore', password='x', rol='dueno')
        self.client.force_login(user)
        self._correr('open')
        self._correr('close')
        html = self.client.get(reverse('whatsapp:inbox')).content.decode()
        self.assertIn('El WhatsApp del spa está desconectado', html)


class ReenviarSinResponderTest(TestCase):
    """El comando que le vuelve a pasar al bot lo que quedó sin contestar."""

    def setUp(self):
        from apps.contactos.models import Contacto

        self.contacto = Contacto.objects.create(nombre='Cami', telefono='+5491166390010')
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, contacto=self.contacto, nombre_contacto='Cami',
            bot_activo=True, ultimo_mensaje_at=timezone.now() - timedelta(hours=5))

    def _entrante(self, texto='Hola! Quiero consultar', hace_horas=5):
        return Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.ENTRANTE,
            tipo=Mensaje.Tipo.TEXTO, contenido=texto,
            timestamp=timezone.now() - timedelta(hours=hace_horas))

    def _saliente(self, hace_horas=1):
        return Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='Te cuento...',
            timestamp=timezone.now() - timedelta(hours=hace_horas))

    def _correr(self, *args):
        from django.core.management import call_command

        with patch('apps.whatsapp.tasks.forward_to_n8n.delay') as envio:
            call_command('reenviar_sin_responder', *args)
        return envio

    def test_en_seco_no_manda_nada(self):
        self._entrante()
        self.assertFalse(self._correr().called)

    def test_con_aplicar_reenvia_el_ultimo_mensaje(self):
        msg = self._entrante('Quiero el Premium para el sábado')
        envio = self._correr('--aplicar')
        self.assertTrue(envio.called)
        payload = envio.call_args[0][0]
        self.assertEqual(payload['phone'], self.conv.telefono)
        self.assertEqual(payload['message'], 'Quiero el Premium para el sábado')
        self.assertEqual(payload['mensaje_id'], msg.id)
        self.assertTrue(payload['bot_n8n_activo'])

    def test_si_ya_le_contestamos_no_se_reenvia(self):
        self._entrante()
        self._saliente()
        self.assertFalse(self._correr('--aplicar').called)

    def test_la_charla_cerrada_no_se_reabre(self):
        self._entrante()
        self.conv.estado_bot = {'charla_cerrada': True}
        self.conv.save(update_fields=['estado_bot'])
        self.assertFalse(self._correr('--aplicar').called)

    def test_la_charla_derivada_queda_para_una_persona(self):
        self._entrante()
        self.conv.estado = Conversacion.Estado.REQUIERE_ATENCION_HUMANA
        self.conv.save(update_fields=['estado'])
        self.assertFalse(self._correr('--aplicar').called)

    def test_un_adjunto_sin_texto_no_se_reenvia(self):
        """El payload crudo no se guarda, así que la imagen no se puede volver a mandar."""
        self._entrante(texto='')
        self.assertFalse(self._correr('--aplicar').called)


class InformeConsultasTest(TestCase):
    """El informe de consultas por período: es la medida para saber si un cambio sirvió."""

    def setUp(self):
        from apps.circuitos.models import Circuito
        from apps.contactos.models import Contacto
        from apps.turnero.models import Turno
        from apps.whatsapp.models import PasoConversacion

        self.circuito = Circuito.objects.create(
            nombre='Spa Pareja', capacidad_minima=2, capacidad_maxima=2, sena_valor=50,
            precio_semana=320000, precio_finde=350000)
        self.turno = Turno.objects.create(
            nombre='Mañana', hora_inicio=__import__('datetime').time(11),
            hora_fin=__import__('datetime').time(16), dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        # Dos consultas: una que solo preguntó y otra que avanzó hasta elegir fecha.
        for i, avanzo in enumerate([False, True]):
            conv = Conversacion.objects.create(telefono=f'+549116600001{i}')
            Mensaje.objects.create(
                conversacion=conv, direccion=Mensaje.Direccion.ENTRANTE,
                tipo=Mensaje.Tipo.TEXTO, contenido='Hola!',
                timestamp=timezone.now() - timedelta(days=2))
            if avanzo:
                PasoConversacion.objects.create(conversacion=conv, paso='turno_fecha')

    def _salida(self, *args):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command('informe_consultas', *args, stdout=out)
        return out.getvalue()

    def test_cuenta_las_consultas_y_las_que_avanzaron(self):
        salida = self._salida('--por', 'mes')
        self.assertIn('TOTAL', salida)
        # 2 consultas, 1 avanzó, 0 reservas
        linea = [l for l in salida.splitlines() if l.startswith('TOTAL')][0]
        self.assertEqual(linea.split()[1:4], ['2', '1', '0'])

    def test_cuenta_las_reservas_del_periodo(self):
        from apps.contactos.models import Contacto

        contacto = Contacto.objects.create(nombre='Ana', telefono='+5491166000099')
        Reserva.objects.create(
            contacto=contacto, circuito=self.circuito, turno=self.turno,
            fecha=date.today() + timedelta(days=5), cantidad_personas=2,
            estado=Reserva.Estado.CONFIRMADO, precio_total=320000, monto_sena=160000,
            origen=Reserva.Origen.WHATSAPP_BOT)
        salida = self._salida('--por', 'mes')
        linea = [l for l in salida.splitlines() if l.startswith('TOTAL')][0]
        self.assertEqual(linea.split()[3], '1')
        self.assertIn('(1/0)', salida)


class ExportarConversacionesTest(TestCase):
    """El export para analizar las charlas: sin datos personales salvo que se pidan."""

    def setUp(self):
        from apps.contactos.models import Contacto

        self.contacto = Contacto.objects.create(nombre='Marcela Cotichini',
                                                telefono='+5491166390030')
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, contacto=self.contacto,
            nombre_contacto='Marce', estado_bot={'estado_flujo': 'menu'},
            ultimo_mensaje_at=timezone.now())
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.ENTRANTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='Hola! Cuánto sale el de parejas?',
            timestamp=timezone.now() - timedelta(minutes=5))
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='x' * 900,
            timestamp=timezone.now() - timedelta(minutes=4))
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='ESTO NO LLEGÓ', status=Mensaje.Status.FALLIDO,
            timestamp=timezone.now() - timedelta(minutes=3))

    def _salida(self, *args):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command('exportar_conversaciones', *args, stdout=out)
        return out.getvalue()

    def test_por_defecto_no_salen_datos_personales(self):
        salida = self._salida()
        self.assertNotIn('Marce', salida)
        self.assertNotIn('66390030', salida)
        self.assertIn('charla 1', salida)
        self.assertIn('Cuánto sale el de parejas?', salida)

    def test_con_datos_salen_los_nombres(self):
        self.assertIn('Marce', self._salida('--con-datos'))

    def test_recorta_los_mensajes_larguisimos(self):
        salida = self._salida()
        self.assertIn('recortado, 900 caracteres', salida)

    def test_no_exporta_lo_que_nunca_llego(self):
        self.assertNotIn('ESTO NO LLEGÓ', self._salida())

    def test_marca_el_desenlace(self):
        self.assertIn('no reservó', self._salida())


class PlantillaSinCompletarTest(TestCase):
    """Una plantilla con variables sin completar no sale del inbox.

    El 05/12/2026 alguien mandó desde el inbox la plantilla del seguimiento, que usa
    {{pendiente}}, y al cliente le llegó tal cual "Hola! 🌿 {{pendiente}}". El inbox solo
    completa los posicionales de Meta ({{1}}, {{2}}); las de nombre las pone la automatización.
    """

    def setUp(self):
        from apps.whatsapp.models import ConfiguracionWhatsApp, PlantillaMensaje

        ConfiguracionWhatsApp.objects.create(pk=1)
        self.con_nombre = PlantillaMensaje.objects.create(
            nombre='seguimiento', cuerpo='Hola! 🌿 {{pendiente}}')
        self.posicional = PlantillaMensaje.objects.create(
            nombre='aviso', cuerpo='Hola {{1}}, te esperamos el {{2}}.')

    def test_no_manda_variables_con_nombre(self):
        from apps.whatsapp import services

        with patch('apps.whatsapp.sender.send_template_message') as enviar:
            with self.assertRaises(services.EnvioError) as caso:
                services.enviar_plantilla(telefono='+5491155550000', plantilla=self.con_nombre)
            enviar.assert_not_called()
        self.assertIn('pendiente', str(caso.exception))

    def test_no_manda_posicionales_sin_valor(self):
        from apps.whatsapp import services

        with patch('apps.whatsapp.sender.send_template_message') as enviar:
            with self.assertRaises(services.EnvioError):
                services.enviar_plantilla(telefono='+5491155550000',
                                          plantilla=self.posicional, valores=['Ana'])
            enviar.assert_not_called()

    def test_con_todos_los_valores_si_manda(self):
        from apps.whatsapp import services

        with patch('apps.whatsapp.sender.send_template_message',
                   return_value={'id': 'XYZ'}) as enviar:
            services.enviar_plantilla(telefono='+5491155550000', plantilla=self.posicional,
                                      valores=['Ana', 'sábado'])
            enviar.assert_called_once()
