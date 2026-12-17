"""Que la revisión diaria encuentre sola las fallas que encontrábamos leyendo charlas."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.contactos.models import Contacto
from apps.whatsapp.models import Conversacion, Mensaje


class RevisionDiariaTest(TestCase):
    def setUp(self):
        self.contacto = Contacto.objects.create(nombre='Romina', telefono='+5491166660001')
        self.conv = Conversacion.objects.create(
            telefono=self.contacto.telefono, contacto=self.contacto,
            ultimo_mensaje_at=timezone.now(), estado_bot={'estado_flujo': 'menu'})
        self.t = timezone.now() - timedelta(hours=2)

    def _msg(self, de, texto, tipo=Mensaje.Tipo.TEXTO, minutos=0):
        return Mensaje.objects.create(
            conversacion=self.conv,
            direccion=Mensaje.Direccion.ENTRANTE if de == 'cliente' else Mensaje.Direccion.SALIENTE,
            tipo=tipo, contenido=texto, timestamp=self.t + timedelta(minutes=minutos))

    def _titulos(self):
        from apps.automations.revision import revisar

        return [h[0] for h in revisar(24)]

    def test_encuentra_el_precio_que_no_se_mando(self):
        """Romina, 08/12: pidió precios, contestó 'aprox 5' y recibió otra descripción."""
        self._msg('cliente', 'Pásame los precios por favor')
        self._msg('nosotros', 'Para cuántas personas más o menos?', minutos=1)
        self._msg('cliente', 'Aprox 5', minutos=2)
        self._msg('nosotros', 'El Spa Grupal es un circuito privado de 5 horas...', minutos=3)
        self.assertIn('Pidió precio y no se lo mandamos', self._titulos())

    def test_no_se_queja_si_el_precio_salio(self):
        self._msg('cliente', 'pasame el precio')
        self._msg('nosotros', '💰 Spa Grupal · 4 personas\n$592.000 las 4 personas', minutos=1)
        self.assertNotIn('Pidió precio y no se lo mandamos', self._titulos())

    def test_encuentra_el_comprobante_huerfano(self):
        """Carla y Damián, 16/12: mandaron la seña y no se creó ninguna reserva."""
        self._msg('cliente', 'Listo, te mando el comprobante')
        self._msg('cliente', '', tipo=Mensaje.Tipo.IMAGEN, minutos=1)
        self._msg('nosotros', 'Vi la imagen, le paso el comprobante al equipo', minutos=2)
        self.assertIn('Mandó un comprobante y no quedó pegado a nada', self._titulos())

    def test_encuentra_la_pregunta_repetida(self):
        """Carla, 13/12: cuatro veces la misma pregunta, con cuatro redacciones."""
        self._msg('cliente', 'El.premiu.')
        self._msg('nosotros', '¿Confirmamos sábado 16, turno mañana, el Premium?', minutos=1)
        self._msg('cliente', 'Excelente!', minutos=2)
        self._msg('nosotros', '¿vamos con el Spa Grupal Premium para 4?', minutos=3)
        self._msg('cliente', 'Si', minutos=4)
        self._msg('nosotros', '¿Confirmamos que querés el Premium?', minutos=5)
        titulos = self._titulos()
        self.assertTrue(any('Preguntó 3 veces lo mismo' in t for t in titulos), titulos)

    def test_encuentra_la_charla_sin_ficha(self):
        for i in range(4):
            self._msg('cliente', f'mensaje {i}', minutos=i)
        self.assertIn('Habló 4+ veces y no quedó anotado qué quería', self._titulos())

    def test_la_charla_con_ficha_no_se_reporta(self):
        self.conv.estado_bot = {'estado_flujo': 'turno_fecha', 'tipo_propuesta': 'grupal'}
        self.conv.save(update_fields=['estado_bot'])
        for i in range(4):
            self._msg('cliente', f'mensaje {i}', minutos=i)
        self.assertNotIn('Habló 4+ veces y no quedó anotado qué quería', self._titulos())
