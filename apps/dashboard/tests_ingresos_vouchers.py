"""La plata de los vouchers de regalo entra en los informes el día que se vende.

Hasta el 30/12/2026 no entraba en ninguno: los ingresos y la caja suman `Pago`, y un voucher
nunca genera uno —cuando se vende todavía no hay reserva, y al canjearse la reserva nace con
`monto_pagado` puesto pero sin pago registrado—. Resultado: la reserva 69 ($356.000 cobrados)
figuraba con `pagos: []` y esos $356.000 no aparecían en el dashboard ni en el cierre de caja.

El criterio es la fecha de la VENTA (cuando el spa verificó la transferencia), no la del
canje, que puede ser meses después o no ocurrir nunca.
"""
from datetime import time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.circuitos.models import Circuito
from apps.contactos.models import Contacto
from apps.dashboard import services as dashboard
from apps.reservas.models import Pago, Reserva
from apps.turnero.models import Turno
from apps.vouchers import services as vouchers
from apps.vouchers.models import Voucher


class IngresosDeVouchersTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='fiore', password='x', rol='dueno')
        self.circuito = Circuito.objects.create(
            nombre='Spa de Parejas Premium', capacidad_minima=2, capacidad_maxima=2,
            sena_valor=50, precio_semana=Decimal('320000'), precio_finde=Decimal('356000'),
            duracion_minutos=300)
        self.turno = Turno.objects.create(nombre='Turno tarde', hora_inicio=time(16, 30),
                                          hora_fin=time(21, 30), dias_aplicables=[])

    def _vendido(self):
        """Un voucher pagado y verificado hoy."""
        v = vouchers.crear(circuito=self.circuito, personas=2,
                           comprador_nombre='Julieta Pintos', comprador_telefono='1166391284',
                           estado=Voucher.Estado.PENDIENTE_APROBACION)
        return vouchers.aprobar(v, usuario=self.user)

    def test_la_venta_entra_en_la_caja_del_dia(self):
        voucher = self._vendido()
        caja = dashboard.caja_del_dia(timezone.localdate())
        self.assertEqual(caja['total'], voucher.monto)
        self.assertEqual([c['cliente'] for c in caja['pagos']], ['Julieta Pintos'])
        self.assertIn(voucher.codigo, caja['pagos'][0]['tipo'])

    def test_la_venta_entra_en_los_ingresos_del_periodo(self):
        voucher = self._vendido()
        hoy = timezone.localdate()
        datos = dashboard.resumen(hoy - timedelta(days=1), hoy)
        self.assertEqual(datos['ingresos_totales'], voucher.monto)
        fila = [r for r in datos['ingresos_por_circuito']
                if r['reserva__circuito__nombre'] == self.circuito.nombre]
        self.assertEqual(fila[0]['total'], voucher.monto)

    def test_el_canje_no_la_cuenta_dos_veces(self):
        """Al canjear, la reserva queda paga pero sin `Pago`: el ingreso ya se contó."""
        voucher = self._vendido()
        sabado = timezone.localdate() + timedelta(days=(5 - timezone.localdate().weekday()) % 7 or 7)
        reserva, _ = vouchers.canjear(voucher.codigo, telefono='1166391284',
                                      nombre_contacto='Martina', turno_id=self.turno.pk,
                                      fecha=sabado)
        self.assertEqual(reserva.monto_pagado, voucher.monto)
        self.assertFalse(Pago.objects.filter(reserva=reserva).exists())
        caja = dashboard.caja_del_dia(timezone.localdate())
        self.assertEqual(caja['total'], voucher.monto)

    def test_un_voucher_cancelado_no_cuenta(self):
        voucher = self._vendido()
        voucher.estado = Voucher.Estado.CANCELADO
        voucher.save(update_fields=['estado'])
        self.assertEqual(dashboard.caja_del_dia(timezone.localdate())['total'], 0)

    def test_convive_con_los_pagos_de_reservas(self):
        voucher = self._vendido()
        reserva = Reserva.objects.create(
            contacto=Contacto.objects.create(nombre='Ana', telefono='+5491155551234'),
            circuito=self.circuito, turno=self.turno,
            fecha=timezone.localdate() + timedelta(days=10), cantidad_personas=2,
            precio_total=Decimal('356000'), monto_sena=Decimal('178000'),
            estado=Reserva.Estado.CONFIRMADO)
        Pago.objects.create(reserva=reserva, monto=Decimal('178000'),
                            medio_pago=Reserva.MedioPago.EFECTIVO, tipo=Pago.Tipo.SENA)
        caja = dashboard.caja_del_dia(timezone.localdate())
        self.assertEqual(caja['total'], voucher.monto + Decimal('178000'))
        self.assertEqual(caja['por_medio']['Efectivo'], Decimal('178000'))
        self.assertEqual(len(caja['pagos']), 2)
