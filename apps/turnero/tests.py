from datetime import time, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.circuitos.models import Circuito
from apps.turnero.models import Turno


class TurnoYaEmpezadoTest(TestCase):
    """Un turno de hoy que ya arrancó no se ofrece.

    El 07/12/2026, a las 12:18, el bot ofreció el turno de 11:00 a 16:00 de ese mismo día: el
    circuito dura cinco horas y ya habían pasado casi ochenta minutos.
    """

    def setUp(self):
        self.circuito = Circuito.objects.create(
            nombre='Spa Grupal Clásico', capacidad_minima=3, capacidad_maxima=8,
            sena_valor=50, precio_semana=148000, precio_finde=160500)
        self.manana = Turno.objects.create(
            nombre='Turno mañana', hora_inicio=time(11), hora_fin=time(16),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        self.tarde = Turno.objects.create(
            nombre='Turno tarde', hora_inicio=time(16, 30), hora_fin=time(21, 30),
            dias_aplicables=[0, 1, 2, 3, 4, 5, 6])

    def _turnos(self, fecha):
        from apps.turnero.services import disponibilidad_circuito

        d = disponibilidad_circuito(self.circuito, fecha)
        return {t['turno_nombre']: t for t in d['turnos']}

    def test_hoy_al_mediodia_la_manana_ya_no_se_ofrece(self):
        # El valor se arma ANTES de parchar: adentro, timezone.localtime ya es el mock.
        mediodia = timezone.localtime().replace(hour=12, minute=18)
        hoy = timezone.localdate()
        with patch('apps.turnero.services.timezone.localtime', return_value=mediodia):
            turnos = self._turnos(hoy)
        self.assertTrue(turnos['Turno mañana']['bloqueado'], 'arrancó a las 11, son las 12:18')
        self.assertEqual(turnos['Turno mañana']['motivo_bloqueo'], 'turno_ya_empezado')
        self.assertEqual(turnos['Turno mañana']['cupo_disponible'], 0)
        self.assertFalse(turnos['Turno tarde']['bloqueado'], 'el de las 16:30 todavía sirve')

    def test_manana_se_ofrecen_los_dos(self):
        turnos = self._turnos(timezone.localdate() + timedelta(days=1))
        self.assertFalse(turnos['Turno mañana']['bloqueado'])
        self.assertFalse(turnos['Turno tarde']['bloqueado'])
