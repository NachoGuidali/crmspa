"""La reserva que crea el bot al confirmar el resumen nace en `pendiente_sena`.

Ese estado se agregó el 17/12/2026 y la ficha de la reserva no lo contemplaba: el botón de
aprobar sólo salía para `pendiente_aprobacion` y `pendiente_pago`, y la vista rechazaba
cualquier otro estado. Resultado el 19/12/2026 con Daniela Verdugo: Fiorella no pudo
confirmar la reserva desde el CRM, usó "Registrar cobro" —el único botón de plata que
quedaba a la vista— y la seña entró como SALDO. Al confirmarla después, se registró la seña
encima y la reserva quedó figurando paga al 100%.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.circuitos.models import Circuito
from apps.contactos.models import Contacto
from apps.reservas.models import Pago, Reserva
from apps.turnero.models import Turno


class AprobarPendienteSenaTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username='fiore', password='x')
        self.client.force_login(self.user)
        self.circuito = Circuito.objects.create(
            nombre='Spa Grupal Premium', precio_semana=Decimal('528000'),
            precio_finde=Decimal('528000'), capacidad_minima=3, capacidad_maxima=8,
            duracion_minutos=300, sena_valor=Decimal('50'), activo=True,
        )
        self.turno = Turno.objects.create(nombre='Turno tarde', hora_inicio='16:30',
                                          hora_fin='21:30', activo=True)
        self.contacto = Contacto.objects.create(nombre='Daniela', telefono='+5491154623932')

    def _reserva(self, estado=Reserva.Estado.PENDIENTE_SENA):
        return Reserva.objects.create(
            contacto=self.contacto, circuito=self.circuito, turno=self.turno,
            fecha=date.today() + timedelta(days=14), cantidad_personas=3,
            estado=estado, precio_total=Decimal('528000'), monto_sena=Decimal('264000'),
            medio_pago=Reserva.MedioPago.TRANSFERENCIA,
        )

    def test_el_boton_de_confirmar_aparece_con_la_sena_pendiente(self):
        reserva = self._reserva()
        html = self.client.get(reverse('reservas:detalle', args=[reserva.pk])).content.decode()
        self.assertIn('Registrar seña y confirmar', html)

    def test_no_ofrece_registrar_cobro_antes_de_la_sena(self):
        """El formulario que confundió a Fiorella: carga el total entero como SALDO.

        Se mira la acción del form y no el texto del botón, porque el cartel de ayuda del
        botón nuevo nombra "Registrar cobro" justamente para avisar que no es ese.
        """
        reserva = self._reserva()
        html = self.client.get(reverse('reservas:detalle', args=[reserva.pk])).content.decode()
        self.assertNotIn(reverse('reservas:cobrar_saldo', args=[reserva.pk]), html)

    def test_aprobar_registra_la_sena_y_deja_el_saldo(self):
        reserva = self._reserva()
        self.client.post(reverse('reservas:aprobar', args=[reserva.pk]))
        reserva.refresh_from_db()

        self.assertEqual(reserva.estado, Reserva.Estado.CONFIRMADO)
        self.assertEqual(reserva.monto_pagado, Decimal('264000'))
        self.assertEqual(reserva.saldo, Decimal('264000'))
        pagos = list(reserva.pagos.all())
        self.assertEqual(len(pagos), 1)
        self.assertEqual(pagos[0].tipo, Pago.Tipo.SENA)
        self.assertEqual(pagos[0].monto, Decimal('264000'))

    def test_el_cobro_de_saldo_sigue_disponible_una_vez_confirmada(self):
        reserva = self._reserva()
        self.client.post(reverse('reservas:aprobar', args=[reserva.pk]))
        html = self.client.get(reverse('reservas:detalle', args=[reserva.pk])).content.decode()
        self.assertIn(reverse('reservas:cobrar_saldo', args=[reserva.pk]), html)
