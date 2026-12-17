"""Que la pantalla de Configuración del negocio no tire 500 al guardar.

El 17/12/2026 guardar el plazo de la seña devolvió Server Error aunque el cambio se había
guardado: `form_valid` usa `messages` y el módulo nunca lo importó. El guardado pasa antes,
así que el dato quedaba bien y la pantalla explotaba después. Lo mismo rompía el botón de
"Mandar mail de prueba", que usa `messages` tres veces.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.configuracion.models import ConfiguracionNegocio


class GuardarNegocioTest(TestCase):
    def test_guardar_el_plazo_de_sena_no_rompe(self):
        u = get_user_model().objects.create_user(username='d', password='x', rol='dueno')
        self.client.force_login(u)
        c = ConfiguracionNegocio.get_solo()
        c.dias_tarifa_finde = [4, 5, 6]
        c.dias_laborables = [0, 1, 2, 3, 4, 5, 6]
        c.save()
        datos = {
            'nombre_negocio': c.nombre_negocio or 'Spa', 'dias_laborables': ['0','1','2','3','4','5','6'],
            'dias_tarifa_finde': ['4','5','6'],
            'horario_atencion_desde': '00:00', 'horario_atencion_hasta': '23:59',
            'mensajes_automaticos_desde': '09:00', 'mensajes_automaticos_hasta': '21:00',
            'plazo_pago_sena_horas': '24', 'horas_reembolso_desde_pago': '24',
            'recargo_feriado_porcentaje': '10', 'agenda_abierta_meses': '2',
            'voucher_validez_dias': '60', 'politica_cancelacion': '', 'direccion': 'x',
            'mapa_url': '', 'como_llegar': '', 'url_politicas': '', 'telefono_whatsapp': '',
            'smtp_host': '', 'smtp_puerto': '587', 'smtp_usuario': '', 'smtp_password': '',
            'smtp_remitente': '', 'email_notificaciones': '',
        }
        r = self.client.post(reverse('configuracion:negocio'), datos)
        if r.status_code not in (302, 200):
            print(r.status_code)
        self.assertIn(r.status_code, (302, 200), f'status {r.status_code}')
        c.refresh_from_db()
        self.assertEqual(c.plazo_pago_sena_horas, 24)

    def test_el_boton_de_probar_el_mail_tampoco_rompe(self):
        u = get_user_model().objects.create_user(username='d2', password='x', rol='dueno')
        self.client.force_login(u)
        c = ConfiguracionNegocio.get_solo()
        c.email_notificaciones = 'spa@ejemplo.com'
        c.save(update_fields=['email_notificaciones'])
        with patch('django.core.mail.send_mail'):
            r = self.client.post(reverse('configuracion:probar_email'))
        self.assertIn(r.status_code, (302, 200), f'status {r.status_code}')
