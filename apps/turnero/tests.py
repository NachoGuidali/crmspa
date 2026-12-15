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


class AgendaAbiertaTest(TestCase):
    """El bot no compromete fechas lejanas; el equipo sí puede cargarlas a mano.

    El límite vive en la API que consume el bot, no en el servicio, justamente para que la
    pantalla del turnero siga mostrando el calendario entero.
    """

    def setUp(self):
        from apps.configuracion.models import ConfiguracionNegocio
        from apps.integraciones.models import ApiKey

        self.circuito = Circuito.objects.create(
            nombre='Spa Grupal Clásico', capacidad_minima=3, capacidad_maxima=8,
            sena_valor=50, precio_semana=148000, precio_finde=160500)
        Turno.objects.create(nombre='Turno mañana', hora_inicio=time(11), hora_fin=time(16),
                             dias_aplicables=[0, 1, 2, 3, 4, 5, 6])
        config = ConfiguracionNegocio.get_solo()
        config.agenda_abierta_meses = 2
        config.dias_laborables = [0, 1, 2, 3, 4, 5, 6]
        config.save()
        self.key = ApiKey.objects.create(nombre='bot', activa=True)
        self.cab = {'HTTP_X_API_KEY': str(self.key.key)}

    def _dia(self, dias):
        fecha = timezone.localdate() + timedelta(days=dias)
        r = self.client.get('/api/v1/disponibilidad/',
                            {'circuito_id': self.circuito.id, 'fecha': fecha.isoformat()}, **self.cab)
        return r.json()

    def test_dentro_de_la_agenda_se_ofrece(self):
        self.assertTrue(self._dia(30)['habilitado'])

    def test_mas_alla_del_tope_no_se_ofrece(self):
        d = self._dia(130)
        self.assertFalse(d['habilitado'])
        self.assertEqual(d['motivo_cierre'], 'fuera_de_agenda')
        self.assertEqual(d['turnos'], [])

    def _fin_de_mes(self, meses):
        import calendar

        hoy = timezone.localdate()
        total = hoy.month - 1 + meses
        anio, mes = hoy.year + total // 12, total % 12 + 1
        return hoy.replace(year=anio, month=mes, day=calendar.monthrange(anio, mes)[1])

    def test_llega_hasta_fin_del_segundo_mes(self):
        """Con 2, en diciembre se reserva hasta el 28 de febrero: el mes entero, no 60 días."""
        tope = self._fin_de_mes(2)
        r = self.client.get('/api/v1/disponibilidad/',
                            {'circuito_id': self.circuito.id, 'fecha': tope.isoformat()},
                            **self.cab).json()
        self.assertTrue(r['habilitado'], f'{tope} tiene que entrar')
        from datetime import timedelta as td
        r2 = self.client.get('/api/v1/disponibilidad/',
                             {'circuito_id': self.circuito.id,
                              'fecha': (tope + td(days=1)).isoformat()}, **self.cab).json()
        self.assertFalse(r2['habilitado'], 'el día siguiente ya es el mes que no está abierto')

    def test_el_rango_se_recorta_y_lo_dice(self):
        # Dentro del máximo de 62 días que admite el endpoint, pero cruzando el tope.
        desde = self._fin_de_mes(2) - timedelta(days=10)
        hasta = self._fin_de_mes(2) + timedelta(days=30)
        r = self.client.get('/api/v1/disponibilidad/rango/',
                            {'circuito_id': self.circuito.id, 'desde': desde.isoformat(),
                             'hasta': hasta.isoformat()}, **self.cab).json()
        self.assertTrue(r['recortado_por_agenda'])
        self.assertEqual(r['hasta'], self._fin_de_mes(2).isoformat())

    def test_el_turnero_del_crm_sigue_viendo_todo(self):
        from apps.turnero.services import disponibilidad_circuito

        lejos = timezone.localdate() + timedelta(days=120)
        self.assertTrue(disponibilidad_circuito(self.circuito, lejos)['habilitado'])

    def test_en_cero_no_hay_tope(self):
        from apps.configuracion.models import ConfiguracionNegocio

        config = ConfiguracionNegocio.get_solo()
        config.agenda_abierta_meses = 0
        config.save()
        self.assertTrue(self._dia(300)['habilitado'])
