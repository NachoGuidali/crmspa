import json
import os
import shutil
import tempfile
from datetime import date, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.circuitos.models import Circuito
from apps.contactos.models import Contacto
from apps.reservas import services
from apps.reservas.models import NotaReserva, Pago, Reserva
from apps.turnero.models import Turno
from apps.whatsapp.models import Conversacion, Mensaje

TMP = tempfile.mkdtemp()

PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06'
       b'\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00'
       b'\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82')


@override_settings(MEDIA_ROOT=TMP, MEDIA_URL='/media/')
class ComprobanteTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='fiore', password='x', rol='dueno')
        self.client.force_login(self.user)
        self.contacto = Contacto.objects.create(nombre='Ana', telefono='+5493815551234')
        self.circuito = Circuito.objects.create(
            nombre='Spa Pareja', capacidad_maxima=2, sena_valor=50,
            precio_semana=40000, precio_finde=50000)
        self.turno = Turno.objects.create(
            nombre='Mañana', hora_inicio=time(10), hora_fin=time(12),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        self.reserva = Reserva.objects.create(
            contacto=self.contacto, circuito=self.circuito, turno=self.turno,
            fecha=date.today() + timedelta(days=3), cantidad_personas=2,
            medio_pago=Reserva.MedioPago.TRANSFERENCIA,
            estado=Reserva.Estado.PENDIENTE_APROBACION, monto_sena=20000)
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, contacto=self.contacto)

    def _mensaje_con_imagen(self, horas_atras=2, nombre='comp.png'):
        d = os.path.join(TMP, 'uploads', f'conv_{self.conv.pk}')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, nombre), 'wb') as f:
            f.write(PNG)
        return Mensaje.objects.create(
            conversacion=self.conv, contacto=self.contacto,
            direccion=Mensaje.Direccion.ENTRANTE, tipo=Mensaje.Tipo.IMAGEN,
            media_url=f'/media/uploads/conv_{self.conv.pk}/{nombre}',
            media_mime='image/png',
            timestamp=timezone.now() - timedelta(hours=horas_atras))

    # ── 1. la ficha ofrece las imágenes del chat ────────────────────────────
    def test_ficha_muestra_las_imagenes_del_chat(self):
        m = self._mensaje_con_imagen()
        r = self.client.get(reverse('reservas:detalle', args=[self.reserva.pk]))
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('Usar esta', html)
        self.assertIn(m.media_url, html)
        self.assertIn('No hay ninguno adjunto', html)

    # ── 2. adjuntar una imagen puntual del chat ─────────────────────────────
    def test_adjuntar_desde_el_chat(self):
        m = self._mensaje_con_imagen()
        r = self.client.post(reverse('reservas:adjuntar_comprobante', args=[self.reserva.pk]),
                             {'mensaje_id': m.pk}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.reserva.refresh_from_db()
        self.assertTrue(self.reserva.comprobante)
        self.assertEqual(self.reserva.comprobante.read(), PNG)
        self.assertTrue(NotaReserva.objects.filter(
            reserva=self.reserva, texto__startswith='Se adjuntó el comprobante').exists())

    # ── 3. subir un archivo a mano ──────────────────────────────────────────
    def test_subir_archivo(self):
        f = SimpleUploadedFile('transferencia.png', PNG, content_type='image/png')
        self.client.post(reverse('reservas:adjuntar_comprobante', args=[self.reserva.pk]),
                         {'archivo': f})
        self.reserva.refresh_from_db()
        self.assertTrue(self.reserva.comprobante)

    # ── 4. un PDF se rechaza con un mensaje claro ───────────────────────────
    def test_pdf_rechazado(self):
        f = SimpleUploadedFile('c.pdf', b'%PDF-1.4', content_type='application/pdf')
        r = self.client.post(reverse('reservas:adjuntar_comprobante', args=[self.reserva.pk]),
                             {'archivo': f}, follow=True)
        self.reserva.refresh_from_db()
        self.assertFalse(self.reserva.comprobante)
        self.assertIn('captura', r.content.decode())

    # ── 5. no se puede robar la imagen de otro cliente ──────────────────────
    def test_mensaje_de_otra_conversacion(self):
        otro = Contacto.objects.create(nombre='Beto', telefono='+5493815559999')
        conv2 = Conversacion.objects.create(telefono=otro.telefono, contacto=otro)
        d = os.path.join(TMP, 'uploads', f'conv_{conv2.pk}')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'x.png'), 'wb') as f:
            f.write(PNG)
        ajeno = Mensaje.objects.create(
            conversacion=conv2, contacto=otro, direccion=Mensaje.Direccion.ENTRANTE,
            tipo=Mensaje.Tipo.IMAGEN, media_url=f'/media/uploads/conv_{conv2.pk}/x.png',
            timestamp=timezone.now())
        self.client.post(reverse('reservas:adjuntar_comprobante', args=[self.reserva.pk]),
                         {'mensaje_id': ajeno.pk})
        self.reserva.refresh_from_db()
        self.assertFalse(self.reserva.comprobante)

    # ── 6. la ventana de 72 h ───────────────────────────────────────────────
    def test_imagen_vieja_no_se_engancha_sola_pero_se_puede_elegir(self):
        m = self._mensaje_con_imagen(horas_atras=100, nombre='vieja.png')
        # Automático: no la toma (podría ser cualquier cosa).
        self.assertEqual(services.imagenes_del_chat(self.contacto.telefono), [])
        self.assertEqual(services.adjuntar_comprobante(self.reserva), '')
        # A mano: la ficha la ofrece igual, con su fecha, y se puede elegir.
        self.assertEqual(services.imagenes_del_chat(self.contacto.telefono, horas=None), [m])
        r = self.client.get(reverse('reservas:detalle', args=[self.reserva.pk]))
        self.assertIn(m.media_url, r.content.decode())
        self.assertTrue(services.adjuntar_comprobante(self.reserva, mensaje_id=m.pk))

    # ── 7. el informe de comprobantes ahora la ve ───────────────────────────
    def test_entra_en_el_informe(self):
        from apps.dashboard.views import _comprobantes
        m = self._mensaje_con_imagen()
        services.adjuntar_comprobante(self.reserva, mensaje_id=m.pk, autor=self.user)
        hoy = date.today()
        self.assertIn(self.reserva, list(_comprobantes(hoy - timedelta(days=1), hoy)))

    # ── 8. el bot sigue andando igual (ventana corta) ───────────────────────
    def test_camino_del_bot_intacto(self):
        self._mensaje_con_imagen(horas_atras=2)
        self.assertIsNotNone(services._ultimo_comprobante_del_cliente(self.contacto.telefono))
        self._mensaje_con_imagen(horas_atras=20, nombre='v2.png')
        self.assertIsNone(
            services._ultimo_comprobante_del_cliente('+5493815550000'))

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)


@override_settings(MEDIA_ROOT=TMP, MEDIA_URL='/media/')
class AsistioCobraElSaldoTest(TestCase):
    """Marcar "asistió" tiene que cobrar lo que falta, no solo cambiar el estado.

    Antes solo pasaba la reserva a completado: una reserva atendida y cobrada en el mostrador
    seguía figurando con saldo pendiente y contando en "por cobrar" del dashboard.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='reca', password='x', rol='recepcion')
        self.client.force_login(self.user)
        self.contacto = Contacto.objects.create(nombre='Ana', telefono='+5493815551234')
        self.circuito = Circuito.objects.create(
            nombre='Spa Pareja', capacidad_maxima=2, sena_valor=50,
            precio_semana=40000, precio_finde=50000)
        self.turno = Turno.objects.create(
            nombre='Mañana', hora_inicio=time(10), hora_fin=time(12),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])

    def _reserva(self, total=40000, pagado=20000, estado=Reserva.Estado.CONFIRMADO):
        return Reserva.objects.create(
            contacto=self.contacto, circuito=self.circuito, turno=self.turno,
            fecha=date.today(), cantidad_personas=2, precio_total=total,
            monto_sena=total / 2, monto_pagado=pagado, estado=estado,
            medio_pago=Reserva.MedioPago.TRANSFERENCIA)

    # ── 1. con saldo, el botón del día lleva a la pantalla de cobro ──────────
    def test_get_muestra_la_pantalla_con_el_saldo_precargado(self):
        r = self._reserva()
        resp = self.client.get(reverse('reservas:asistio', args=[r.pk]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('¿Cuánto pagó ahora?', html)
        self.assertIn('value="20000"', html)       # lo que faltaba, precargado
        # El GET no cambia nada.
        r.refresh_from_db()
        self.assertEqual(r.estado, Reserva.Estado.CONFIRMADO)

    # ── 2. el camino normal: cobra y cierra ─────────────────────────────────
    def test_cobra_el_saldo_y_completa(self):
        r = self._reserva()
        resp = self.client.post(reverse('reservas:asistio', args=[r.pk]),
                                {'monto': '20000', 'medio_pago': 'efectivo'}, follow=True)
        self.assertEqual(resp.status_code, 200)
        r.refresh_from_db()
        self.assertEqual(r.estado, Reserva.Estado.COMPLETADO)
        self.assertEqual(r.saldo, 0)
        pago = Pago.objects.get(reserva=r)
        self.assertEqual(pago.monto, 20000)
        self.assertEqual(pago.tipo, Pago.Tipo.SALDO)
        self.assertEqual(pago.medio_pago, 'efectivo')
        self.assertTrue(NotaReserva.objects.filter(
            reserva=r, texto__contains='Se cobró').exists())

    # ── 3. el pago entra en la caja del día ─────────────────────────────────
    def test_entra_en_la_caja_del_dia(self):
        from apps.dashboard.services import caja_del_dia

        r = self._reserva()
        self.client.post(reverse('reservas:asistio', args=[r.pk]),
                         {'monto': '20000', 'medio_pago': 'efectivo'})
        caja = caja_del_dia(timezone.localdate())
        self.assertEqual(caja['total'], 20000)
        self.assertEqual(caja['por_medio'], {'Efectivo': 20000})

    # ── 4. pago parcial: se cierra igual y queda el resto ───────────────────
    def test_pago_parcial_deja_saldo(self):
        r = self._reserva()
        self.client.post(reverse('reservas:asistio', args=[r.pk]),
                         {'monto': '5000', 'medio_pago': 'efectivo'})
        r.refresh_from_db()
        self.assertEqual(r.estado, Reserva.Estado.COMPLETADO)
        self.assertEqual(r.saldo, 15000)

    # ── 5. cerrar sin cobrar sigue siendo posible, pero explícito ───────────
    def test_sin_cobrar(self):
        r = self._reserva()
        self.client.post(reverse('reservas:asistio', args=[r.pk]), {'sin_cobrar': '1'})
        r.refresh_from_db()
        self.assertEqual(r.estado, Reserva.Estado.COMPLETADO)
        self.assertEqual(r.saldo, 20000)
        self.assertFalse(Pago.objects.filter(reserva=r).exists())
        self.assertTrue(NotaReserva.objects.filter(
            reserva=r, texto__contains='sin cobrar').exists())

    # ── 6. sin medio de pago no se cobra a ciegas ───────────────────────────
    def test_monto_sin_medio_de_pago(self):
        r = self._reserva()
        resp = self.client.post(reverse('reservas:asistio', args=[r.pk]),
                                {'monto': '20000', 'medio_pago': ''})
        self.assertIn('Elegí con qué medio pagó', resp.content.decode())
        r.refresh_from_db()
        self.assertEqual(r.estado, Reserva.Estado.CONFIRMADO)
        self.assertFalse(Pago.objects.filter(reserva=r).exists())

    # ── 7. ya paga: el botón cierra directo, sin preguntar ──────────────────
    def test_sin_saldo_cierra_directo(self):
        r = self._reserva(pagado=40000)
        self.client.post(reverse('reservas:asistio', args=[r.pk]))
        r.refresh_from_db()
        self.assertEqual(r.estado, Reserva.Estado.COMPLETADO)
        self.assertFalse(Pago.objects.filter(reserva=r).exists())

    # ── 8. el kanban no completa a ciegas: manda a cobrar ───────────────────
    def test_kanban_con_saldo_redirige_a_cobrar(self):
        r = self._reserva()
        resp = self.client.post(
            reverse('reservas:mover', args=[r.pk]),
            data=json.dumps({'estado': Reserva.Estado.COMPLETADO}),
            content_type='application/json')
        datos = resp.json()
        self.assertFalse(datos['ok'])
        self.assertIn(reverse('reservas:asistio', args=[r.pk]), datos['redirigir'])
        r.refresh_from_db()
        self.assertEqual(r.estado, Reserva.Estado.CONFIRMADO)

    def test_kanban_sin_saldo_completa(self):
        r = self._reserva(pagado=40000)
        resp = self.client.post(
            reverse('reservas:mover', args=[r.pk]),
            data=json.dumps({'estado': Reserva.Estado.COMPLETADO}),
            content_type='application/json')
        self.assertTrue(resp.json()['ok'])
        r.refresh_from_db()
        self.assertEqual(r.estado, Reserva.Estado.COMPLETADO)

    # ── 9. cobrar el saldo desde la ficha (las ya cerradas) ─────────────────
    def test_cobrar_saldo_desde_la_ficha(self):
        r = self._reserva(estado=Reserva.Estado.COMPLETADO)
        resp = self.client.get(reverse('reservas:detalle', args=[r.pk]))
        self.assertIn('Registrar cobro', resp.content.decode())
        self.client.post(reverse('reservas:cobrar_saldo', args=[r.pk]),
                         {'monto': '20000', 'medio_pago': 'efectivo'})
        r.refresh_from_db()
        self.assertEqual(r.saldo, 0)
        self.assertEqual(r.estado, Reserva.Estado.COMPLETADO)   # no cambia el estado
        self.assertEqual(Pago.objects.get(reserva=r).tipo, Pago.Tipo.SALDO)

    def test_cobrar_saldo_monto_invalido(self):
        r = self._reserva()
        self.client.post(reverse('reservas:cobrar_saldo', args=[r.pk]),
                         {'monto': '0', 'medio_pago': 'efectivo'})
        r.refresh_from_db()
        self.assertEqual(r.saldo, 20000)
        self.assertFalse(Pago.objects.filter(reserva=r).exists())

    # ── 10. el día ofrece el link de cobro cuando falta plata ───────────────
    def test_el_dia_linkea_a_cobrar(self):
        r = self._reserva()
        resp = self.client.get(reverse('turnero:hoy'))
        html = resp.content.decode()
        self.assertIn(reverse('reservas:asistio', args=[r.pk]) + '?next=', html)

    # ── 11. deja de contar en "por cobrar" del dashboard ────────────────────
    def test_sale_de_los_saldos_por_cobrar(self):
        from apps.dashboard.services import saldos_por_cobrar

        r = self._reserva()
        self.assertEqual(saldos_por_cobrar()['total'], 20000)
        self.client.post(reverse('reservas:asistio', args=[r.pk]),
                         {'monto': '20000', 'medio_pago': 'efectivo'})
        self.assertEqual(saldos_por_cobrar()['total'], 0)


class PorTelefonoTest(TestCase):
    """La respuesta va envuelta en un objeto, no como lista pelada.

    n8n convierte cada elemento de un array en un item suelto, así que el nodo que lee la
    respuesta recibía UNA reserva en vez de la lista y contestaba "por este número no me
    figura ninguna reserva". Y no se puede arreglar del lado de n8n leyendo todos los items:
    ese nodo corre una vez por item.
    """

    def setUp(self):
        from apps.integraciones.models import ApiKey

        self.key = ApiKey.objects.create(nombre='n8n')
        self.contacto = Contacto.objects.create(nombre='Marcela', telefono='+5491163585824')
        circuito = Circuito.objects.create(
            nombre='Spa de Parejas Premium', capacidad_minima=2, capacidad_maxima=2,
            sena_valor=50, precio_semana=356000, precio_finde=390000)
        turno = Turno.objects.create(
            nombre='Mañana', hora_inicio=time(11), hora_fin=time(16),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        Reserva.objects.create(
            contacto=self.contacto, circuito=circuito, turno=turno,
            fecha=date.today() + timedelta(days=3), cantidad_personas=2,
            estado=Reserva.Estado.CONFIRMADO, precio_total=370000, monto_sena=185000)

    def test_devuelve_un_objeto_con_la_lista_adentro(self):
        r = self.client.get('/api/v1/reservas/por-telefono/?telefono=5491163585824',
                            HTTP_X_API_KEY=str(self.key.key))
        self.assertEqual(r.status_code, 200)
        datos = r.json()
        self.assertIsInstance(datos, dict, 'una lista pelada se rompe en items sueltos en n8n')
        self.assertEqual(len(datos['reservas']), 1)
        self.assertEqual(datos['reservas'][0]['estado'], 'confirmado')

    def test_sin_reservas_devuelve_la_lista_vacia(self):
        r = self.client.get('/api/v1/reservas/por-telefono/?telefono=5491100000000',
                            HTTP_X_API_KEY=str(self.key.key))
        self.assertEqual(r.json(), {'reservas': []})


class AvisoDeReservaTest(TestCase):
    """Lo que ve el equipo cuando entra una reserva: tiene que alcanzar para trabajar sin
    abrir el CRM (extras, nombre, teléfono, total, seña y el saldo a cobrar el día)."""

    def setUp(self):
        from apps.circuitos.models import Extra

        self.circuito = Circuito.objects.create(
            nombre='Spa Grupal Premium', capacidad_minima=3, capacidad_maxima=8, sena_valor=50,
            precio_semana=492000, precio_finde=528000, duracion_minutos=300)
        self.turno = Turno.objects.create(
            nombre='Mañana', hora_inicio=time(11), hora_fin=time(16),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        self.extra = Extra.objects.create(nombre='Menu vegetariano', precio=0, por_persona=True)

    def _lunes(self):
        dia = date.today() + timedelta(days=1)
        while dia.weekday() != 0:
            dia += timedelta(days=1)
        return dia

    def test_el_contexto_trae_saldo_horario_y_fecha_en_palabras(self):
        from apps.configuracion import avisos

        reserva = services.crear_reserva(
            telefono='1166390002', nombre_contacto='Gabriela Ponce',
            circuito_id=self.circuito.pk, turno_id=self.turno.pk, fecha=self._lunes(),
            cantidad_personas=3, extras=[{'extra_id': self.extra.pk, 'cantidad': 1}])
        datos = avisos.contexto_reserva(reserva)

        self.assertEqual(datos['horario'], '11:00 a 16:00')
        self.assertTrue(datos['fecha_larga'].startswith('lunes '), datos['fecha_larga'])
        self.assertEqual(datos['total'], '$492.000')
        self.assertEqual(datos['sena'], '$246.000')
        # Todavía no hay pago registrado, pero la seña se descuenta igual: el aviso sale
        # cuando la está transfiriendo.
        self.assertEqual(datos['saldo'], '$246.000')
        self.assertEqual(datos['bloque_extras'], '\n- Menu vegetariano')
        self.assertEqual(datos['cliente'], 'Gabriela Ponce')

    def test_sin_extras_no_queda_un_renglon_vacio(self):
        from apps.configuracion import avisos

        reserva = services.crear_reserva(
            telefono='1166390003', nombre_contacto='Ana',
            circuito_id=self.circuito.pk, turno_id=self.turno.pk, fecha=self._lunes(),
            cantidad_personas=3)
        self.assertEqual(avisos.contexto_reserva(reserva)['bloque_extras'], '')

    def test_la_reserva_queda_a_nombre_de_quien_lo_dijo_y_no_del_pushname(self):
        from apps.contactos.models import Contacto

        Contacto.objects.create(nombre='username.gabriela', telefono='+5491166390004')
        Conversacion.objects.create(telefono='+5491166390004', nombre_contacto='username.gabriela')
        reserva = services.crear_reserva(
            telefono='1166390004', nombre_contacto='Gabriela Ponce',
            circuito_id=self.circuito.pk, turno_id=self.turno.pk, fecha=self._lunes(),
            cantidad_personas=3)
        self.assertEqual(reserva.contacto.nombre, 'Gabriela Ponce')


class SeguimientoCharlaTest(TestCase):
    """A quién se le escribe cuando una charla queda sin respuesta, y cuántas veces."""

    def setUp(self):
        from apps.automations.models import Automatizacion
        from apps.configuracion.models import ConfiguracionNegocio
        from apps.whatsapp.models import ConfiguracionWhatsApp, PlantillaMensaje

        ConfiguracionWhatsApp.objects.create(pk=1)
        config = ConfiguracionNegocio.get_solo()
        config.horario_atencion_desde = time(0, 1)
        config.horario_atencion_hasta = time(23, 59)
        config.dias_laborables = [0, 1, 2, 3, 4, 5, 6]
        config.save()

        self.contacto = Contacto.objects.create(nombre='Marcela', telefono='+5491163585824')
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, contacto=self.contacto,
            nombre_contacto='Marce', bot_activo=True,
            estado_bot={'estado_flujo': 'menu'},
            ultimo_mensaje_at=timezone.now() - timedelta(hours=20))
        # Ella escribió y le contestamos: las horas se cuentan desde SU mensaje.
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.ENTRANTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='hola, consulta',
            timestamp=timezone.now() - timedelta(hours=21))
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='Te paso la info',
            timestamp=timezone.now() - timedelta(hours=20))
        plantilla = PlantillaMensaje.objects.create(
            nombre='seguimiento', cuerpo='Hola {{nombre}}! ¿Te quedó alguna duda?')
        # La fila ya la crea una migración: se actualiza, no se crea de nuevo.
        self.auto, _ = Automatizacion.objects.update_or_create(
            tipo=Automatizacion.Tipo.SEGUIMIENTO_CHARLA,
            defaults={'activa': True, 'plantilla': plantilla,
                      'parametros': {'horas_sin_respuesta': 4, 'ventana_horas': 48}})

    def _correr(self, lado_efecto=None):
        from apps.automations import tasks

        with patch('apps.automations.tasks.enviar_automatico', side_effect=lado_efecto) as envio:
            tasks.seguimiento_charla(self.auto)
        return envio

    def test_al_voucher_impago_se_le_recuerda(self):
        """Pidió un voucher de regalo y no transfirió: eso también se retoma.

        El reclamo de seña es para reservas, que ocupan cupo y vencen; un voucher impago no
        tiene nada de eso y quedaba en silencio para siempre. El 07/12/2026 alguien dejó los
        datos de un regalo de $390.000, no transfirió y nadie volvió a escribirle.
        """
        self.conv.estado_bot = {'estado_flujo': 'voucher_pago_comprobante'}
        self.conv.save(update_fields=['estado_bot'])
        envio = self._correr()
        self.assertTrue(envio.called, 'al voucher impago se le escribe')
        self.assertIn('comprobante', envio.call_args.kwargs['contexto']['pendiente'])

    def test_al_voucher_ya_pago_no_se_le_escribe(self):
        """Si ya transfirió, la venta está hecha: no se lo persigue (ver db31b38)."""
        from apps.vouchers.models import Voucher

        self.conv.estado_bot = {'estado_flujo': 'voucher_pago_comprobante'}
        self.conv.save(update_fields=['estado_bot'])
        circuito = Circuito.objects.create(
            nombre='Spa de Parejas Premium', capacidad_maxima=2, sena_valor=50,
            precio_semana=178000, precio_finde=195000)
        Voucher.objects.create(
            circuito=circuito, personas=2, comprador_nombre='Marce',
            comprador_telefono=self.contacto.telefono, monto=390000,
            estado=Voucher.Estado.PENDIENTE_APROBACION,
            fecha_vencimiento=timezone.localdate() + timedelta(days=60))
        self.assertFalse(self._correr().called)

    def test_de_madrugada_no_se_le_escribe_a_nadie(self):
        """Un WhatsApp del spa a las 2 de la mañana molesta y queda mal.

        El horario lo miraba SOLO el seguimiento de charlas: el cumpleaños, la encuesta, la
        reactivación y los recordatorios salían a cualquier hora.
        """
        from apps.automations import tasks
        from apps.configuracion.models import ConfiguracionNegocio

        config = ConfiguracionNegocio.get_solo()
        config.mensajes_automaticos_desde = time(9)
        config.mensajes_automaticos_hasta = time(21)
        config.save()
        madrugada = timezone.localtime().replace(hour=2, minute=30)
        self.assertFalse(tasks._puede_escribirle_al_cliente(madrugada))
        self.assertTrue(tasks._puede_escribirle_al_cliente(madrugada.replace(hour=15)))

    def test_sin_horario_cargado_igual_hay_franja(self):
        """Sin horario en Configuración antes era 24 horas: nadie quiere eso para algo que
        arrancamos nosotros."""
        from apps.automations import tasks
        from apps.configuracion.models import ConfiguracionNegocio

        config = ConfiguracionNegocio.get_solo()
        config.mensajes_automaticos_desde = None
        config.mensajes_automaticos_hasta = None
        config.save()
        ahora = timezone.localtime()
        self.assertFalse(tasks._puede_escribirle_al_cliente(ahora.replace(hour=3)))
        self.assertTrue(tasks._puede_escribirle_al_cliente(ahora.replace(hour=12)))

    def test_el_horario_del_bot_no_manda_sobre_las_automatizaciones(self):
        """Son dos cosas distintas: el bot atiende 24 hs y igual no escribimos de madrugada."""
        from apps.automations import tasks
        from apps.configuracion.models import ConfiguracionNegocio

        config = ConfiguracionNegocio.get_solo()
        config.horario_atencion_desde = None      # el bot atiende siempre
        config.horario_atencion_hasta = None
        config.mensajes_automaticos_desde = time(10)
        config.mensajes_automaticos_hasta = time(19)
        config.save()
        ahora = timezone.localtime()
        self.assertTrue(config.esta_en_horario_atencion(ahora.replace(hour=23)))
        self.assertFalse(tasks._puede_escribirle_al_cliente(ahora.replace(hour=23)))
        self.assertTrue(tasks._puede_escribirle_al_cliente(ahora.replace(hour=11)))

    def test_le_escribe_a_quien_dejo_la_charla(self):
        self.assertTrue(self._correr().called)

    def test_no_le_escribe_a_quien_ya_tiene_reserva(self):
        """La reserva cargada a mano no marca `reserva_creada` en la charla: antes a esa
        persona se la perseguía como si fuera un cliente perdido."""
        circuito = Circuito.objects.create(
            nombre='Spa Pareja', capacidad_minima=2, capacidad_maxima=2, sena_valor=50,
            precio_semana=320000, precio_finde=350000)
        turno = Turno.objects.create(
            nombre='Mañana', hora_inicio=time(11), hora_fin=time(16),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        Reserva.objects.create(
            contacto=self.contacto, circuito=circuito, turno=turno,
            fecha=date.today() + timedelta(days=2), cantidad_personas=2,
            estado=Reserva.Estado.CONFIRMADO, precio_total=320000, monto_sena=160000)
        self.assertFalse(self._correr().called)

    def test_tampoco_si_la_charla_no_tiene_contacto_vinculado(self):
        """La reserva se busca por teléfono: hay charlas sin contacto (API, importadas)."""
        circuito = Circuito.objects.create(
            nombre='Spa Pareja', capacidad_minima=2, capacidad_maxima=2, sena_valor=50,
            precio_semana=320000, precio_finde=350000)
        turno = Turno.objects.create(
            nombre='Mañana', hora_inicio=time(11), hora_fin=time(16),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        Reserva.objects.create(
            contacto=self.contacto, circuito=circuito, turno=turno,
            fecha=date.today() + timedelta(days=5), cantidad_personas=2,
            estado=Reserva.Estado.CONFIRMADO, precio_total=320000, monto_sena=160000)
        Conversacion.objects.filter(pk=self.conv.pk).update(contacto=None)
        self.assertFalse(self._correr().called)

    def test_si_la_reserva_ya_paso_si_le_escribe(self):
        """Vino el mes pasado y vuelve a preguntar: eso es una consulta nueva."""
        circuito = Circuito.objects.create(
            nombre='Spa Pareja', capacidad_minima=2, capacidad_maxima=2, sena_valor=50,
            precio_semana=320000, precio_finde=350000)
        turno = Turno.objects.create(
            nombre='Mañana', hora_inicio=time(11), hora_fin=time(16),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        Reserva.objects.create(
            contacto=self.contacto, circuito=circuito, turno=turno,
            fecha=date.today() - timedelta(days=30), cantidad_personas=2,
            estado=Reserva.Estado.COMPLETADO, precio_total=320000, monto_sena=160000)
        self.assertTrue(self._correr().called)

    def test_si_el_envio_falla_no_reintenta_para_siempre(self):
        from apps.automations.models import AutomatizacionLog
        from apps.whatsapp.services import EnvioError

        for _ in range(4):
            self._correr(lado_efecto=EnvioError('sin conexión'))
        errores = AutomatizacionLog.objects.filter(
            resultado=AutomatizacionLog.Resultado.ERROR).count()
        self.assertEqual(errores, 2, 'tiene que frenar a los 2 intentos')


class TarifaFindeTest(TestCase):
    """Qué días cobran tarifa de fin de semana.

    El 24/11/2026 quedó cargado solo el domingo: el viernes y el sábado pasaron a cobrarse
    como día de semana en el bot, en la web y en cada reserva nueva, y nadie lo notó hasta
    que un presupuesto salió diciendo "Lun-Sáb".
    """

    def setUp(self):
        self.circuito = Circuito.objects.create(
            nombre='Spa Grupal Premium', capacidad_minima=3, capacidad_maxima=8, sena_valor=50,
            precio_semana=750000, precio_finde=825000)

    def _config(self, dias):
        from apps.configuracion.models import ConfiguracionNegocio

        config = ConfiguracionNegocio.get_solo()
        config.dias_tarifa_finde = dias
        config.save()
        return config

    def _sabado(self):
        dia = date.today() + timedelta(days=1)
        while dia.weekday() != 5:
            dia += timedelta(days=1)
        return dia

    def test_con_viernes_sabado_y_domingo_el_sabado_es_finde(self):
        self._config([4, 5, 6])
        self.assertTrue(Circuito.es_finde(self._sabado()))

    def test_con_solo_domingo_el_sabado_se_cobra_como_dia_de_semana(self):
        """El bug: así estaba el 24/11 y por eso el sábado salía más barato."""
        self._config([6])
        self.assertFalse(Circuito.es_finde(self._sabado()))

    def test_la_pantalla_avisa_como_quedo_el_corte(self):
        from apps.configuracion.forms import ConfiguracionNegocioForm

        config = self._config([4, 5, 6])
        ayuda = ConfiguracionNegocioForm(instance=config).fields['dias_tarifa_finde'].help_text
        self.assertIn('Lun-Mar-Mié-Jue', ayuda)
        self.assertIn('Vie-Sáb-Dom', ayuda)


class CharlaCerradaTest(TestCase):
    """La persona ya dijo que no por ahora: no se la persigue.

    El 24/11/2026, dos veces el mismo día: a quien dijo "lo comparto con mis amigas y vuelvo"
    y a quien agradeció porque no había lugar para su fecha, les llegó igual "¿Te quedó
    alguna duda? Si querés te paso info de las experiencias".
    """

    def setUp(self):
        from apps.automations.models import Automatizacion
        from apps.whatsapp.models import ConfiguracionWhatsApp, PlantillaMensaje

        ConfiguracionWhatsApp.objects.create(pk=1)
        self.contacto = Contacto.objects.create(nombre='Agos', telefono='+5491166390007')
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, contacto=self.contacto, bot_activo=True,
            estado_bot={'estado_flujo': 'menu'},
            ultimo_mensaje_at=timezone.now() - timedelta(hours=20))
        # Ella escribió y le contestamos: las horas se cuentan desde SU mensaje.
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.ENTRANTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='lo hablo y te aviso',
            timestamp=timezone.now() - timedelta(hours=21))
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='Cuando quieran avanzamos',
            timestamp=timezone.now() - timedelta(hours=20))
        plantilla = PlantillaMensaje.objects.create(
            nombre='seguimiento', cuerpo='Hola {{nombre}}! ¿Te quedó alguna duda?')
        self.auto, _ = Automatizacion.objects.update_or_create(
            tipo=Automatizacion.Tipo.SEGUIMIENTO_CHARLA,
            defaults={'activa': True, 'plantilla': plantilla,
                      'parametros': {'horas_sin_respuesta': 4, 'ventana_horas': 48}})

    def _correr(self):
        from apps.automations import tasks

        with patch('apps.automations.tasks.enviar_automatico') as envio:
            tasks.seguimiento_charla(self.auto)
        return envio

    def _cerrar(self):
        self.conv.estado_bot = {**self.conv.estado_bot, 'charla_cerrada': True}
        self.conv.save(update_fields=['estado_bot'])

    def test_sin_marcar_se_le_escribe(self):
        self.assertTrue(self._correr().called)

    def test_con_la_charla_cerrada_no_se_le_escribe(self):
        self._cerrar()
        self.assertFalse(self._correr().called)

    def test_si_vuelve_a_escribir_la_charla_se_reabre(self):
        """Si no, la marca quedaría puesta para siempre."""
        from apps.whatsapp import services

        self._cerrar()
        services._guardar_mensaje_entrante({
            'from_phone': self.contacto.telefono, 'contact_name': 'Agos',
            'message_id': 'ABC123', 'content': 'Hola! volvimos', 'type': 'text',
            'timestamp': timezone.now(),
        })
        self.conv.refresh_from_db()
        self.assertFalse(self.conv.estado_bot.get('charla_cerrada'))

    def test_el_bot_puede_marcarla_por_la_api(self):
        from apps.integraciones.models import ApiKey

        key = ApiKey.objects.create(nombre='n8n')
        r = self.client.patch(f'/api/v1/conversaciones/{self.conv.telefono}/',
                              {'charla_cerrada': True}, content_type='application/json',
                              HTTP_X_API_KEY=str(key.key))
        self.assertEqual(r.status_code, 200, r.content)
        self.conv.refresh_from_db()
        self.assertTrue(self.conv.estado_bot.get('charla_cerrada'))


class RecontactoConObjetivoTest(TestCase):
    """El recontacto lo escribe el bot, no una plantilla fija.

    "¿Te quedó alguna duda? Si querés te paso info de las experiencias" le ofrece a la
    persona justo lo que ya tiene. En noviembre de 2026, 41 de 59 charlas murieron después
    de recibir la información.
    """

    def setUp(self):
        from apps.automations.models import Automatizacion
        from apps.whatsapp.models import ConfiguracionWhatsApp, PlantillaMensaje

        ConfiguracionWhatsApp.objects.create(pk=1)
        self.contacto = Contacto.objects.create(nombre='Vero', telefono='+5491166390020')
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, contacto=self.contacto, nombre_contacto='Vero',
            bot_activo=True, estado_bot={'estado_flujo': 'menu'},
            ultimo_mensaje_at=timezone.now() - timedelta(hours=20))
        # Ella preguntó y le contestamos: las horas se cuentan desde SU mensaje.
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.ENTRANTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='¿cuánto sale?',
            timestamp=timezone.now() - timedelta(hours=21))
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='Te paso el precio...',
            timestamp=timezone.now() - timedelta(hours=20))
        self.plantilla = PlantillaMensaje.objects.create(
            nombre='seguimiento', cuerpo='Hola {{nombre}}! ¿Te quedó alguna duda?')
        self.auto, _ = Automatizacion.objects.update_or_create(
            tipo=Automatizacion.Tipo.SEGUIMIENTO_CHARLA,
            defaults={'activa': True, 'plantilla': self.plantilla,
                      'parametros': {'horas_sin_respuesta': 4, 'ventana_horas': 48}})

    def _correr(self):
        from apps.automations import tasks

        with patch('apps.whatsapp.tasks.forward_to_n8n.delay') as al_bot, \
                patch('apps.automations.tasks.enviar_automatico') as plantilla:
            tasks.seguimiento_charla(self.auto)
        return al_bot, plantilla

    def test_sin_objetivo_sigue_usando_la_plantilla(self):
        al_bot, plantilla = self._correr()
        self.assertTrue(plantilla.called)
        self.assertFalse(al_bot.called)

    def test_con_objetivo_lo_escribe_el_bot(self):
        self.auto.parametros = {**self.auto.parametros,
                                'objetivo': 'Retomá como vendedora y ofrecele dos fechas.'}
        self.auto.save(update_fields=['parametros'])
        al_bot, plantilla = self._correr()
        self.assertTrue(al_bot.called)
        self.assertFalse(plantilla.called, 'no se manda la plantilla fija')
        payload = al_bot.call_args[0][0]
        self.assertEqual(payload['phone'], self.conv.telefono)
        self.assertEqual(payload['message'], '')
        self.assertIsNone(payload['mensaje_id'], 'sin mensaje_id el bot sabe que lo retoma él')
        self.assertIn('vendedora', payload['objetivo'])

    def test_queda_registrado_para_no_repetirlo(self):
        from apps.automations.models import AutomatizacionLog

        self.auto.parametros = {**self.auto.parametros, 'objetivo': 'Cerrá la venta.'}
        self.auto.save(update_fields=['parametros'])
        self._correr()
        log = AutomatizacionLog.objects.filter(
            resultado=AutomatizacionLog.Resultado.EXITOSO).first()
        self.assertIsNotNone(log)
        self.assertFalse(self._correr()[0].called, 'no se le escribe dos veces')


class TopeDeRecontactosTest(TestCase):
    """No más de dos mensajes nuestros entre dos mensajes de la persona.

    El 2 y 3 de diciembre de 2026 una clienta recibió CUATRO mensajes casi idénticos
    ofreciéndole las mismas dos fechas, sin haber contestado ninguno. El control de "ya le
    escribí" comparaba el log de la automatización contra `ultimo_mensaje_at`, y como el
    recontacto que escribe el bot es asincrónico, el mensaje sale DESPUÉS del log: el control
    no lo veía y volvía a disparar en cada pasada.
    """

    def setUp(self):
        from apps.automations.models import Automatizacion
        from apps.whatsapp.models import ConfiguracionWhatsApp, PlantillaMensaje

        ConfiguracionWhatsApp.objects.create(pk=1)
        self.contacto = Contacto.objects.create(nombre='Gi', telefono='+5491166390040')
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, contacto=self.contacto, bot_activo=True,
            estado_bot={'estado_flujo': 'menu'},
            ultimo_mensaje_at=timezone.now() - timedelta(hours=20))
        # Ella preguntó y le contestamos: las horas se cuentan desde SU mensaje.
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.ENTRANTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='¿cuánto sale?',
            timestamp=timezone.now() - timedelta(hours=21))
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='Te paso el precio...',
            timestamp=timezone.now() - timedelta(hours=20))
        plantilla = PlantillaMensaje.objects.create(nombre='s', cuerpo='Hola {{nombre}}!')
        self.auto, _ = Automatizacion.objects.update_or_create(
            tipo=Automatizacion.Tipo.SEGUIMIENTO_CHARLA,
            defaults={'activa': True, 'plantilla': plantilla,
                      'parametros': {'horas_sin_respuesta': 4, 'ventana_horas': 48,
                                     'objetivo': 'Retomá y cerrá la venta.'}})

    def _correr(self, auto=None):
        """Una pasada, simulando que el mensaje del bot sale DESPUÉS (asincrónico)."""
        from apps.automations import tasks

        with patch('apps.whatsapp.tasks.forward_to_n8n.delay') as al_bot:
            tasks.seguimiento_charla(auto or self.auto)
        if al_bot.called:
            # Lo que hace n8n medio minuto más tarde: contestar. El mensaje queda DESPUÉS del
            # log, que es justo lo que rompía el control. Se lo fecha 5 horas atrás para
            # simular la pasada siguiente, con la ventana de 4 horas ya cumplida.
            from apps.automations.models import AutomatizacionLog

            hace_rato = timezone.now() - timedelta(hours=5)
            Mensaje.objects.create(
                conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
                tipo=Mensaje.Tipo.TEXTO, contenido='Te dejo dos opciones...',
                timestamp=hace_rato)
            Conversacion.objects.filter(pk=self.conv.pk).update(ultimo_mensaje_at=hace_rato)
            # El log se escribe ANTES de que salga el mensaje (el bot tarda medio minuto en
            # contestar): ése es el desfasaje que rompía el control.
            AutomatizacionLog.objects.filter(ejecutado_at__gt=hace_rato).update(
                ejecutado_at=hace_rato - timedelta(minutes=1))
            self.conv.refresh_from_db()
        return al_bot.called

    def test_una_sola_vez_por_automatizacion(self):
        # Está activo un solo seguimiento, así que le escribe UNA vez y no insiste.
        enviados = sum(1 for _ in range(6) if self._correr())
        self.assertEqual(enviados, 1, 'un seguimiento activo, un solo mensaje')

    def test_con_los_dos_seguimientos_activos_escribe_dos_veces(self):
        from apps.automations.models import Automatizacion
        from apps.whatsapp.models import PlantillaMensaje

        segundo, _ = Automatizacion.objects.update_or_create(
            tipo=Automatizacion.Tipo.SEGUIMIENTO_CHARLA_2,
            defaults={'activa': True,
                      'plantilla': PlantillaMensaje.objects.create(nombre='s2', cuerpo='Hola!'),
                      'parametros': {'horas_sin_respuesta': 4, 'ventana_horas': 96,
                                     'objetivo': 'Último intento, ofrecele una fecha.'}})
        enviados = 0
        for _ in range(6):
            for auto in (self.auto, segundo):
                self.auto_actual = auto
                if self._correr(auto):
                    enviados += 1
        self.assertEqual(enviados, 2, 'dos seguimientos activos, dos mensajes y ni uno más')

    def test_a_quien_compro_un_voucher_no_se_le_escribe(self):
        """Un voucher pagado es una venta cerrada, aunque no haya ninguna reserva.

        El 06/12/2026 alguien pagó un voucher de $390.000 y al día siguiente le tocaba el
        "¿te quedó alguna duda? te ofrezco dos fechas": la guarda que ya había mira reservas,
        y un voucher no es una reserva hasta que lo canjean.
        """
        from apps.vouchers.models import Voucher

        circuito = Circuito.objects.create(
            nombre='Spa de Parejas Premium', capacidad_maxima=2, sena_valor=50,
            precio_semana=178000, precio_finde=195000)
        Voucher.objects.create(
            circuito=circuito, personas=2, comprador_nombre='Gi',
            comprador_telefono=self.contacto.telefono, monto=390000,
            estado=Voucher.Estado.ACTIVO,
            fecha_vencimiento=timezone.localdate() + timedelta(days=60))
        self.assertFalse(self._correr(), 'ya compró: no se le ofrece nada')

    def test_nuestro_propio_mensaje_no_reinicia_el_reloj(self):
        """La ventana se cuenta desde el mensaje de ELLA, no desde el último de la charla.

        Ella escribió hace 50 horas (fuera de la ventana de 48) y nosotros le escribimos hace
        20. Mirando `ultimo_mensaje_at` la charla vuelve a calificar, y así le salieron tres
        mensajes seguidos, uno cada 20 horas. No tiene que salir ninguno.
        """
        Mensaje.objects.filter(conversacion=self.conv).delete()
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.ENTRANTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='¿cuánto sale?',
            timestamp=timezone.now() - timedelta(hours=50))
        Mensaje.objects.create(
            conversacion=self.conv, direccion=Mensaje.Direccion.SALIENTE,
            tipo=Mensaje.Tipo.TEXTO, contenido='¿te quedó alguna duda?',
            timestamp=timezone.now() - timedelta(hours=20))
        Conversacion.objects.filter(pk=self.conv.pk).update(
            ultimo_mensaje_at=timezone.now() - timedelta(hours=20),
            estado_bot={'estado_flujo': 'menu'})       # sin marca previa, como las viejas
        self.conv.refresh_from_db()
        self.assertFalse(self._correr(), 'no se le escribe a quien habló hace más de 48 h')

    def test_si_contesta_el_contador_se_reinicia(self):
        from apps.whatsapp import services

        for _ in range(4):          # acotado: sin el arreglo, esto no termina nunca
            if not self._correr():
                break
        services._guardar_mensaje_entrante({
            'from_phone': self.contacto.telefono, 'contact_name': 'Gi',
            'message_id': 'VUELVE1', 'content': 'perdón, recién veo!', 'type': 'text',
            'timestamp': timezone.now(),
        })
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado_bot.get('recontactos'), [])


class RecordatorioConDatosUtilesTest(TestCase):
    """El recordatorio de 24 h tiene que poder decir horario, saldo y cómo llegar.

    Antes la plantilla solo recibía nombre, circuito, fecha, turno y monto_sena: el turno es
    "Turno mañana" a secas, así que el mensaje no podía decir a qué hora los esperan, que es
    justo lo que la persona necesita el día antes.
    """

    def setUp(self):
        from apps.automations.models import Automatizacion
        from apps.configuracion.models import ConfiguracionNegocio
        from apps.whatsapp.models import ConfiguracionWhatsApp, PlantillaMensaje

        ConfiguracionWhatsApp.objects.create(pk=1)
        config = ConfiguracionNegocio.get_solo()
        config.direccion = 'Ruta 3 km 42, Virrey del Pino'
        config.mapa_url = 'https://maps.app.goo.gl/ejemplo'
        config.save()

        self.contacto = Contacto.objects.create(nombre='Ana', telefono='+5491155551234')
        circuito = Circuito.objects.create(
            # La duración importa: el horario del mensaje es el de la experiencia y no el
            # de la franja del turno (ver Circuito.fin_en). El Premium son las 5 h enteras.
            nombre='Spa de Parejas Premium', capacidad_maxima=2, sena_valor=50,
            duracion_minutos=300, precio_semana=178000, precio_finde=195000)
        turno = Turno.objects.create(nombre='Turno mañana', hora_inicio=time(11, 0),
                                     hora_fin=time(16, 0))
        self.reserva = Reserva.objects.create(
            contacto=self.contacto, circuito=circuito, turno=turno,
            fecha=date(2026, 12, 12), cantidad_personas=2,
            precio_total=356000, monto_sena=178000, monto_pagado=178000,
            estado=Reserva.Estado.CONFIRMADO)
        self.auto, _ = Automatizacion.objects.update_or_create(
            tipo=Automatizacion.Tipo.RECORDATORIO_24H,
            defaults={'activa': True, 'parametros': {'horas_antes': 24},
                      'plantilla': PlantillaMensaje.objects.create(
                          nombre='recordatorio',
                          cuerpo='Hola {{nombre}}! {{fecha_larga}} · {{turno}} ({{horario}})\n'
                                 '{{circuito}} · {{personas}} personas\n'
                                 'Saldo: {{saldo}}\n{{direccion}}\n{{mapa}}')})

    def test_el_mensaje_sale_con_horario_saldo_y_direccion(self):
        from apps.automations import tasks

        with patch('apps.automations.tasks.enviar_automatico') as enviar:
            tasks._enviar_a_reserva(self.auto, self.reserva)
        texto = self.auto.plantilla.render(enviar.call_args.kwargs['contexto'])
        self.assertIn('sábado 12 de diciembre', texto)
        self.assertIn('11:00 a 16:00', texto)
        self.assertIn('$178.000', texto)                 # el saldo, no el total
        self.assertIn('Ruta 3 km 42', texto)
        self.assertIn('https://maps.app.goo.gl/ejemplo', texto)
        self.assertNotIn('{{', texto, 'no puede quedar ninguna variable sin completar')


class ReservaNaceAlConfirmarTest(TestCase):
    """La reserva existe desde que la persona confirma, no desde que manda la foto.

    Hasta el 17/12/2026 nacía con el comprobante: entre confirmar y pagar, en el CRM no había
    nada. Si algo se perdía en el medio la venta se caía entera —pasó con Valentina, Carla y
    Damián en diez días— y además el turno quedaba libre para que lo tomara otro.
    """

    def setUp(self):
        from apps.configuracion.models import ConfiguracionNegocio
        from apps.whatsapp.models import ConfiguracionWhatsApp

        ConfiguracionWhatsApp.objects.create(pk=1)
        config = ConfiguracionNegocio.get_solo()
        config.plazo_pago_sena_horas = 2
        config.dias_laborables = [0, 1, 2, 3, 4, 5, 6]
        config.save()
        self.circuito = Circuito.objects.create(
            nombre='Spa de Parejas Premium', capacidad_minima=2, capacidad_maxima=2,
            sena_valor=50, precio_semana=356000, precio_finde=390000)
        self.turno = Turno.objects.create(
            nombre='Turno tarde', hora_inicio=time(16, 30), hora_fin=time(21, 30),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        self.fecha = timezone.localdate() + timedelta(days=20)

    def _crear(self, telefono='+5491161854214', comprobante=None, key=None):
        from apps.reservas import services

        return services.crear_reserva_bot(
            telefono=telefono, nombre_contacto='Damián', circuito_id=self.circuito.id,
            turno_id=self.turno.id, fecha=self.fecha, cantidad_personas=2,
            medio_pago='transferencia', comprobante=comprobante, idempotency_key=key)

    def test_al_confirmar_queda_con_el_cupo_tomado_y_un_plazo(self):
        r = self._crear()
        self.assertEqual(r.estado, Reserva.Estado.PENDIENTE_SENA)
        self.assertIsNotNone(r.vencimiento_sena, 'sin vencimiento el hold no se libera solo')
        self.assertTrue(Reserva.objects.ocupando_cupo().filter(pk=r.pk).exists(),
                        'el turno tiene que quedar tomado mientras transfiere')

    def test_el_comprobante_se_pega_a_la_que_ya_existe(self):
        r = self._crear(key='abc')
        foto = SimpleUploadedFile('comprobante.jpg', b'x', content_type='image/jpeg')
        r2 = self._crear(comprobante=foto, key='abc')
        self.assertEqual(r.pk, r2.pk, 'no se crea una segunda reserva')
        self.assertEqual(r2.estado, Reserva.Estado.PENDIENTE_APROBACION)
        self.assertTrue(r2.comprobante)

    def test_si_viene_con_comprobante_de_una_sigue_igual(self):
        r = self._crear(comprobante=SimpleUploadedFile('c.jpg', b'x', content_type='image/jpeg'))
        self.assertEqual(r.estado, Reserva.Estado.PENDIENTE_APROBACION)

    def test_el_turno_no_se_lo_puede_llevar_otro(self):
        from apps.reservas import services

        self._crear()
        with self.assertRaises(Exception):
            services.crear_reserva_bot(
                telefono='+5491199998888', nombre_contacto='Otro',
                circuito_id=self.circuito.id, turno_id=self.turno.id, fecha=self.fecha,
                cantidad_personas=2, medio_pago='transferencia')


class CambiaAntesDeTransferirTest(TestCase):
    """Confirmó, todavía no transfirió, y cambia algo: se rearma y se suelta la vieja.

    La clave de idempotencia no incluye la cantidad de personas, así que quien confirmaba para
    4, decía "somos 5" y volvía a confirmar recibía la MISMA reserva con el precio de 4:
    pagaba de menos y el spa se enteraba el día del turno.
    """

    def setUp(self):
        from apps.configuracion.models import ConfiguracionNegocio
        from apps.whatsapp.models import ConfiguracionWhatsApp

        ConfiguracionWhatsApp.objects.create(pk=1)
        config = ConfiguracionNegocio.get_solo()
        config.plazo_pago_sena_horas = 2
        config.dias_laborables = [0, 1, 2, 3, 4, 5, 6]
        config.reserva_exclusiva_por_turno = False
        config.save()
        self.circuito = Circuito.objects.create(
            nombre='Spa Grupal Premium', capacidad_minima=3, capacidad_maxima=8,
            sena_valor=50, precio_semana=656000, precio_finde=704000)
        self.manana = Turno.objects.create(
            nombre='Turno mañana', hora_inicio=time(11), hora_fin=time(16),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        self.tarde = Turno.objects.create(
            nombre='Turno tarde', hora_inicio=time(16, 30), hora_fin=time(21, 30),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        self.fecha = timezone.localdate() + timedelta(days=20)

    def _crear(self, personas=4, turno=None, fecha=None):
        from apps.reservas import services

        turno = turno or self.manana
        fecha = fecha or self.fecha
        return services.crear_reserva_bot(
            telefono='+5491157345420', nombre_contacto='Carla', circuito_id=self.circuito.id,
            turno_id=turno.id, fecha=fecha, cantidad_personas=personas,
            medio_pago='transferencia',
            idempotency_key=f'res-5491157345420-{fecha}-{self.circuito.id}-{turno.id}')

    def test_cambiar_la_cantidad_rearma_la_reserva(self):
        vieja = self._crear(personas=4)
        nueva = self._crear(personas=5)
        vieja.refresh_from_db()
        self.assertNotEqual(vieja.pk, nueva.pk, 'tiene que ser una reserva nueva')
        self.assertEqual(nueva.cantidad_personas, 5)
        self.assertEqual(vieja.estado, Reserva.Estado.CANCELADO, 'la vieja se suelta')

    def test_confirmar_lo_mismo_dos_veces_no_duplica(self):
        una = self._crear(personas=4)
        otra = self._crear(personas=4)
        self.assertEqual(una.pk, otra.pk)

    def test_cambiar_de_turno_libera_el_anterior(self):
        vieja = self._crear(turno=self.manana)
        nueva = self._crear(turno=self.tarde)
        vieja.refresh_from_db()
        self.assertNotEqual(vieja.pk, nueva.pk)
        self.assertEqual(vieja.estado, Reserva.Estado.CANCELADO)
        self.assertFalse(Reserva.objects.ocupando_cupo().filter(pk=vieja.pk).exists())

    def test_una_reserva_ya_pagada_no_se_toca(self):
        pagada = self._crear(personas=4)
        pagada.estado = Reserva.Estado.CONFIRMADO
        pagada.save(update_fields=['estado'])
        self._crear(personas=5, turno=self.tarde)
        pagada.refresh_from_db()
        self.assertEqual(pagada.estado, Reserva.Estado.CONFIRMADO, 'jamás se cancela una pagada')
