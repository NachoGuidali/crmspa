"""El horario que se le promete al cliente es el de la EXPERIENCIA, no el del turno.

El turno tarde es la franja que abre el spa: 16:30 a 21:30. Pero el Spa de Parejas Clásico
dura 4 horas, así que esa reserva va de 16:30 a 20:30. Hasta el 23/12/2026 todo lo que salía
hacia afuera —lo que el bot ofrecía, el resumen, la confirmación, los recordatorios, el
comprobante— copiaba `turno.hora_fin` y le prometía una hora de más a cada pareja que
reservaba el Clásico.
"""
from datetime import date, time, timedelta
from decimal import Decimal

from django.test import TestCase

from apps.circuitos.models import Circuito
from apps.contactos.models import Contacto
from apps.reservas.models import Reserva
from apps.turnero.models import Turno


class FinEnTests(TestCase):
    def setUp(self):
        self.tarde = Turno.objects.create(nombre='Turno tarde', hora_inicio=time(16, 30),
                                          hora_fin=time(21, 30), activo=True)
        self.manana = Turno.objects.create(nombre='Turno mañana', hora_inicio=time(11, 0),
                                           hora_fin=time(16, 0), activo=True)

    def _circuito(self, minutos, nombre='Spa de Parejas Clásico'):
        return Circuito.objects.create(
            nombre=nombre, precio_semana=Decimal('350000'), precio_finde=Decimal('350000'),
            capacidad_minima=2, capacidad_maxima=2, duracion_minutos=minutos,
            sena_valor=Decimal('50'), activo=True,
        )

    def test_cuatro_horas_termina_antes_que_el_turno(self):
        clasico = self._circuito(240)
        self.assertEqual(clasico.fin_en(self.tarde), time(20, 30))
        self.assertEqual(clasico.horario_en(self.tarde), '16:30 a 20:30')

    def test_cuatro_horas_en_el_turno_manana(self):
        clasico = self._circuito(240)
        self.assertEqual(clasico.horario_en(self.manana), '11:00 a 15:00')

    def test_cinco_horas_llena_el_turno(self):
        premium = self._circuito(300, nombre='Spa de Parejas Premium')
        self.assertEqual(premium.fin_en(self.tarde), time(21, 30))
        self.assertEqual(premium.horario_en(self.tarde), '16:30 a 21:30')

    def test_una_duracion_mas_larga_que_la_franja_no_promete_de_mas(self):
        """Si alguien carga mal la duración, nunca se promete más de lo que el spa abre."""
        largo = self._circuito(600, nombre='Mal cargado')
        self.assertEqual(largo.fin_en(self.tarde), time(21, 30))

    def test_sin_turno_no_rompe(self):
        self.assertIsNone(self._circuito(240).fin_en(None))
        self.assertEqual(self._circuito(240).horario_en(None), '')


class ReservaHorarioTests(TestCase):
    def setUp(self):
        self.turno = Turno.objects.create(nombre='Turno tarde', hora_inicio=time(16, 30),
                                         hora_fin=time(21, 30), activo=True)
        self.clasico = Circuito.objects.create(
            nombre='Spa de Parejas Clásico', precio_semana=Decimal('350000'),
            precio_finde=Decimal('350000'), capacidad_minima=2, capacidad_maxima=2,
            duracion_minutos=240, sena_valor=Decimal('50'), activo=True,
        )
        self.contacto = Contacto.objects.create(nombre='Juan José Córdoba',
                                               telefono='+5491134834040')

    def test_horario_de_la_reserva(self):
        reserva = Reserva.objects.create(
            contacto=self.contacto, circuito=self.clasico, turno=self.turno,
            fecha=date.today() + timedelta(days=17), cantidad_personas=2,
            precio_total=Decimal('350000'), monto_sena=Decimal('175000'),
        )
        self.assertEqual(reserva.horario, '16:30 a 20:30')

    def test_el_aviso_interno_lleva_el_horario_real(self):
        from apps.configuracion import avisos

        reserva = Reserva.objects.create(
            contacto=self.contacto, circuito=self.clasico, turno=self.turno,
            fecha=date.today() + timedelta(days=17), cantidad_personas=2,
            precio_total=Decimal('350000'), monto_sena=Decimal('175000'),
        )
        self.assertEqual(avisos.contexto_reserva(reserva)['horario'], '16:30 a 20:30')


class DisponibilidadHorarioTests(TestCase):
    """Lo que el bot lee para ofrecer días: de acá sale el horario que repite en el chat."""

    def setUp(self):
        self.turno = Turno.objects.create(nombre='Turno tarde', hora_inicio=time(16, 30),
                                         hora_fin=time(21, 30), activo=True)
        self.clasico = Circuito.objects.create(
            nombre='Spa de Parejas Clásico', precio_semana=Decimal('350000'),
            precio_finde=Decimal('350000'), capacidad_minima=2, capacidad_maxima=2,
            duracion_minutos=240, sena_valor=Decimal('50'), activo=True,
        )

    def test_la_disponibilidad_devuelve_el_fin_de_la_experiencia(self):
        from apps.turnero.services import disponibilidad_circuito

        data = disponibilidad_circuito(self.clasico, date.today() + timedelta(days=17))
        tarde = [t for t in data['turnos'] if t['turno_id'] == self.turno.id][0]
        self.assertEqual(tarde['hora_inicio'], '16:30')
        self.assertEqual(tarde['hora_fin'], '20:30')
