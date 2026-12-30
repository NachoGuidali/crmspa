"""El recordatorio de 24 h: que el texto nunca salga mal armado.

La plantilla la escribe el dueño y el motor de plantillas no tiene condicionales, así que
cualquier cosa que dependa de un "si" se resuelve acá, en el contexto. Dos casos que mandan
un mensaje ridículo si se dejan en manos del texto:

  - "1 personas".
  - "Queda un saldo de $0" a alguien que ya pagó todo, o que vino con un voucher de regalo
    que cubría la experiencia entera (ver `canjear_voucher`: deja `monto_pagado` en el total).
"""
from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from apps.automations.models import Automatizacion, AutomatizacionLog
from apps.circuitos.models import Circuito
from apps.contactos.models import Contacto
from apps.reservas.models import Reserva
from apps.turnero.models import Turno
from apps.whatsapp.models import ConfiguracionWhatsApp, PlantillaMensaje

# El texto recomendado, tal cual se carga en Configuración → Plantillas.
CUERPO = (
    '¡Hola {{nombre}}! 🌿 Mañana los esperamos en Cuatro Raíces.\n\n'
    '*{{circuito}}* · {{personas_texto}}\n'
    '📅 {{fecha_larga}}\n'
    '🕒 {{horario}}{{bloque_saldo}}\n\n'
    '📍 {{direccion}}\n{{mapa}}\n\n'
    '¿Me confirmás que vienen? Si necesitás cambiar algo, escribime por acá. 💚'
)


class ContextoRecordatorioTests(TestCase):
    def setUp(self):
        ConfiguracionWhatsApp.objects.create(pk=1)
        self.turno = Turno.objects.create(nombre='Turno tarde', hora_inicio=time(16, 30),
                                          hora_fin=time(21, 30), activo=True)
        self.circuito = Circuito.objects.create(
            nombre='Spa de Parejas Clásico', precio_semana=Decimal('350000'),
            precio_finde=Decimal('350000'), capacidad_minima=2, capacidad_maxima=2,
            duracion_minutos=240, sena_valor=Decimal('50'), activo=True,
        )
        self.contacto = Contacto.objects.create(nombre='Juan José', telefono='+5491134834040')
        self.plantilla = PlantillaMensaje.objects.create(
            nombre='Recordatorio 24h', tipo=PlantillaMensaje.Tipo.RECORDATORIO_24H, cuerpo=CUERPO)
        self.auto, _ = Automatizacion.objects.update_or_create(
            tipo=Automatizacion.Tipo.RECORDATORIO_24H,
            defaults={'activa': True, 'parametros': {'horas_antes': 24},
                      'plantilla': self.plantilla})

    def _reserva(self, personas=2, pagado=Decimal('175000')):
        return Reserva.objects.create(
            contacto=self.contacto, circuito=self.circuito, turno=self.turno,
            fecha=date.today() + timedelta(days=1), cantidad_personas=personas,
            precio_total=Decimal('350000'), monto_sena=Decimal('175000'),
            monto_pagado=pagado, estado=Reserva.Estado.CONFIRMADO,
        )

    def _contexto(self, reserva):
        from apps.automations import tasks

        with patch('apps.automations.tasks.enviar_automatico') as enviar:
            tasks._enviar_a_reserva(self.auto, reserva)
        return enviar.call_args.kwargs['contexto']

    def test_el_texto_recomendado_no_deja_variables_sin_completar(self):
        texto = self.plantilla.render(self._contexto(self._reserva()))
        self.assertNotIn('{{', texto)
        self.assertIn('16:30 a 20:30', texto)        # el horario real del Clásico, no 21:30
        self.assertIn('2 personas', texto)
        self.assertIn('$175.000', texto)

    def test_con_todo_pagado_no_se_le_pide_plata(self):
        """Un voucher de regalo que cubrió la experiencia entera: saldo cero."""
        texto = self.plantilla.render(self._contexto(self._reserva(pagado=Decimal('350000'))))
        self.assertNotIn('saldo', texto.lower())
        self.assertNotIn('$0', texto)
        self.assertNotIn('{{', texto)

    def test_una_sola_persona_no_dice_1_personas(self):
        contexto = self._contexto(self._reserva(personas=1))
        self.assertEqual(contexto['personas_texto'], '1 persona')

    def test_sin_plantilla_queda_registrado_por_que_no_salio(self):
        """Lo que estaba pasando: sin plantilla el recordatorio se omite en silencio."""
        self.auto.plantilla = None
        self.auto.save(update_fields=['plantilla'])
        reserva = self._reserva()
        from apps.automations import tasks

        with patch('apps.automations.tasks.enviar_automatico') as enviar:
            tasks._enviar_a_reserva(self.auto, reserva)
        enviar.assert_not_called()
        log = AutomatizacionLog.objects.filter(automatizacion=self.auto, reserva=reserva).first()
        self.assertEqual(log.resultado, AutomatizacionLog.Resultado.OMITIDO)
        self.assertIn('Sin plantilla', log.detalle)
