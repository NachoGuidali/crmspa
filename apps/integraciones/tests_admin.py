"""La lista de logs del admin no puede costar lo que la tabla entera.

El 19/12/2026 /admin/integraciones/webhooklog/ daba 502: la tabla crece con cada llamada del
bot y el admin hacía un agregado de fechas, un COUNT(*) completo y traía los dos cuerpos de
cada fila. Estos tests fijan lo que lo volvía caro.
"""
from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.integraciones.models import WebhookLog


class WebhookLogAdminTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(username='root', password='x',
                                                        email='root@example.com')
        self.client.force_login(self.admin_user)
        for i in range(60):
            WebhookLog.objects.create(
                endpoint='/api/v1/reservas/bot/', method='POST', response_status=201,
                request_body='x' * 4000, response_body='y' * 4000,
            )

    def test_la_lista_abre(self):
        r = self.client.get(reverse('admin:integraciones_webhooklog_changelist'))
        self.assertEqual(r.status_code, 200)

    def test_no_agrega_por_fechas_ni_cuenta_todo(self):
        opciones = site._registry[WebhookLog]
        self.assertIsNone(opciones.date_hierarchy)
        self.assertFalse(opciones.show_full_result_count)

    def test_la_lista_no_trae_los_cuerpos(self):
        opciones = site._registry[WebhookLog]
        qs = opciones.get_queryset(None)
        diferido = qs.query.deferred_loading[0]
        self.assertIn('request_body', diferido)
        self.assertIn('response_body', diferido)

    def test_la_ficha_sigue_mostrando_los_cuerpos(self):
        log = WebhookLog.objects.first()
        r = self.client.get(reverse('admin:integraciones_webhooklog_change', args=[log.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertIn('x' * 100, r.content.decode())
