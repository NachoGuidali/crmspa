from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import models


class Circuito(models.Model):
    class Tipo(models.TextChoices):
        INDIVIDUAL = 'individual', 'Individual'
        PAREJA = 'pareja', 'Pareja'
        GRUPAL = 'grupal', 'Grupal'
        PREMIUM = 'premium', 'Premium'

    class SenaTipo(models.TextChoices):
        MONTO = 'monto', 'Monto fijo'
        PORCENTAJE = 'porcentaje', 'Porcentaje del precio'

    nombre = models.CharField(max_length=150)
    descripcion = models.TextField(blank=True)
    tipo = models.CharField(max_length=20, choices=Tipo.choices, default=Tipo.INDIVIDUAL)
    duracion_minutos = models.PositiveIntegerField(default=60)
    capacidad_minima = models.PositiveIntegerField(
        default=1, help_text='Mínimo de personas para reservar este circuito (ej. Grupal: 3).'
    )
    capacidad_maxima = models.PositiveIntegerField(default=1)

    # Precio plano (circuitos de precio fijo, ej. Pareja). Para circuitos con tramos por
    # cantidad de personas (ej. Grupal), dejar vacío y cargar los tramos (TarifaCircuito).
    precio_semana = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    precio_finde = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Precio POR PERSONA para cada persona que supere el tramo más alto (solo circuitos con tramos).
    precio_persona_adicional_semana = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text='Precio por persona adicional (pasando el tramo más alto), en día de semana.',
    )
    precio_persona_adicional_finde = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text='Precio por persona adicional (pasando el tramo más alto), en fin de semana/feriado.',
    )

    sena_tipo = models.CharField(max_length=20, choices=SenaTipo.choices, default=SenaTipo.PORCENTAJE)
    sena_valor = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text='Si es porcentaje: número de 0 a 100. Si es monto fijo: importe en pesos.',
    )

    # Lo que la web muestra como "¿Qué incluye?" en la card del circuito. Un ítem por línea:
    # el spa lo cambia seguido y así no hay que tocar el HTML ni desplegar.
    incluye = models.TextField(
        blank=True,
        help_text='Un ítem por línea. Es la lista "¿Qué incluye?" que muestra la web.',
    )

    imagen = models.ImageField(upload_to='circuitos/', blank=True, null=True)
    activo = models.BooleanField(default=True, help_text='Si está inactivo, no se muestra en la web pública.')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = 'Circuito'
        verbose_name_plural = 'Circuitos'

    def __str__(self):
        return self.nombre

    def fin_en(self, turno):
        """A que hora termina ESTA experiencia dentro de la ventana del turno.

        El turno es la franja que abre el spa —el tarde va de 16:30 a 21:30— y NO la duracion
        de lo que se reserva. El Spa de Parejas Clasico dura 4 h: empieza 16:30 y termina
        20:30. Decirle 21:30 es prometerle una hora que no le corresponde, y el reclamo llega
        el dia del spa, con la persona ya adentro y el mensaje nuestro en la mano.

        Nunca devuelve mas que el cierre del turno: si alguien carga una duracion mas larga
        que la franja, manda la franja. No prometemos mas de lo que el spa tiene abierto.
        """
        if turno is None:
            return None
        inicio = datetime.combine(date(2000, 1, 1), turno.hora_inicio)
        fin = inicio + timedelta(minutes=self.duracion_minutos or 0)
        if fin.date() != inicio.date():
            # Se paso de la medianoche: la duracion cargada no tiene sentido para este turno.
            return turno.hora_fin
        return min(fin.time(), turno.hora_fin)

    def horario_en(self, turno):
        """El horario real de esta experiencia en ese turno, listo para mostrar."""
        if turno is None:
            return ''
        return f'{turno.hora_inicio:%H:%M} a {self.fin_en(turno):%H:%M}'

    def incluye_items(self):
        """La lista de `incluye` como ítems, sin líneas vacías ni viñetas escritas a mano."""
        items = []
        for linea in self.incluye.splitlines():
            linea = linea.strip().lstrip('-•–—*').strip()
            if linea:
                items.append(linea)
        return items

    @staticmethod
    def es_finde(fecha):
        """True si a esa fecha le toca la tarifa de fin de semana.

        Delega en la configuración (`dias_tarifa_finde`). Antes estaba fijo en sábado y
        domingo, que no es lo que cobra este spa (vie-sáb-dom) ni lo que usa el precio real:
        `precio_base_para` siempre fue por la config. No lo llamaba nadie, pero era una
        trampa esperando: el primero que lo usara para decidir un precio iba a cobrar mal.
        """
        from apps.turnero.services import es_dia_tarifa_finde

        return es_dia_tarifa_finde(fecha)

    def _tramos(self):
        return list(self.tarifas.order_by('min_personas'))

    def personas_referencia(self):
        """Cantidad de personas 'de muestra' para mostrar un precio cuando no hay una reserva
        concreta (ej. listado de circuitos): el mínimo del tramo más bajo, o 1."""
        tramos = self._tramos()
        return tramos[0].min_personas if tramos else 1

    def precio_base_para(self, fecha, personas=1):
        """Precio TOTAL de la tarifa que le toca a esa fecha, SIN el recargo por feriado."""
        from apps.turnero.services import es_dia_tarifa_finde

        return self.precio_por_tarifa(personas, finde=es_dia_tarifa_finde(fecha))

    def precio_por_tarifa(self, personas=1, *, finde=False):
        """Precio TOTAL para una tarifa dada, sin mirar ninguna fecha.

        Separado de `precio_base_para` para poder cotizar las DOS tarifas de un circuito
        (semana y finde) sin inventar una fecha de cada tipo. Lo usa la API que consume el
        bot para poder decir "entre semana sale X, el finde Y" en un solo mensaje.

        - Sin tramos: precio plano (precio_semana/finde).
        - Con tramos: tarifa POR PERSONA del tramo que corresponde × personas; si supera el
          tramo más alto, se cobra el tramo más alto por su tope + la tarifa por persona
          adicional por cada persona de más.
        """
        tramos = self._tramos()

        if not tramos:
            base = self.precio_finde if finde else self.precio_semana
            return base or Decimal('0')

        campo = 'precio_persona_finde' if finde else 'precio_persona_semana'
        personas = max(int(personas or 1), 1)

        for t in tramos:
            if t.min_personas <= personas <= t.max_personas:
                return getattr(t, campo) * personas

        top = tramos[-1]
        if personas > top.max_personas:
            adicional = (self.precio_persona_adicional_finde if finde
                         else self.precio_persona_adicional_semana) or Decimal('0')
            return getattr(top, campo) * top.max_personas + adicional * (personas - top.max_personas)

        # Menos personas que el tramo más bajo → se cobra a la tarifa del tramo más bajo.
        return getattr(tramos[0], campo) * personas

    def precio_para(self, fecha, personas=1):
        """Precio TOTAL que se le cobra al cliente para esa fecha: la tarifa del día más el
        recargo si es feriado.

        El feriado NO reemplaza la tarifa, la recarga. Feriado en sábado = precio de finde
        + %; feriado un miércoles = precio de semana + %. El porcentaje sale de Configuración
        del negocio, y un feriado puntual puede tener el suyo propio.
        """
        from apps.turnero.services import recargo_feriado

        base = self.precio_base_para(fecha, personas)
        recargo = recargo_feriado(fecha)
        if not recargo:
            return base
        # Redondeo al peso: los precios del spa son montos redondos, no centavos.
        return (base * (Decimal('100') + recargo) / Decimal('100')).quantize(Decimal('1'))

    def precio_para_fecha(self, fecha, personas=None):
        if personas is None:
            personas = self.personas_referencia()
        return self.precio_para(fecha, personas)

    def monto_sena_para(self, fecha, personas=None, monto_adicional=Decimal('0')):
        """Seña sobre el precio del circuito + `monto_adicional` (ej. extras/opcionales
        pedidos). Si la seña es un monto fijo, los extras no la modifican."""
        precio = self.precio_para_fecha(fecha, personas) + (monto_adicional or Decimal('0'))
        if self.sena_tipo == self.SenaTipo.MONTO:
            return self.sena_valor
        return (precio * self.sena_valor / Decimal('100')).quantize(Decimal('0.01'))


class Extra(models.Model):
    """Adicional opcional que se puede sumar a una reserva (upsell): tina finlandesa,
    tabla de picada, minutos extra de masaje, etc."""

    nombre = models.CharField(max_length=120)
    # Qué incluye el extra, con el detalle que haga falta. Es TextField y no CharField(250)
    # porque el menú vegetariano solo ya son 320 caracteres. El bot lo usa para contestar
    # "¿qué trae el menú vegetariano?" sin derivar a una persona: lo que esté acá es lo que
    # dice, y si está vacío consulta con el equipo.
    descripcion = models.TextField(
        blank=True,
        help_text='Qué incluye. El bot lo usa tal cual para contestar "¿qué trae?"; si lo '
                  'dejás vacío, esa pregunta se deriva a una persona.',
    )
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    por_persona = models.BooleanField(
        default=False, help_text='Si está activo, el precio se multiplica por la cantidad indicada.'
    )
    circuito = models.ForeignKey(
        'Circuito', null=True, blank=True, on_delete=models.CASCADE, related_name='extras',
        help_text='Dejar vacío para que el extra esté disponible en todos los circuitos.',
    )
    activo = models.BooleanField(default=True)
    orden = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['orden', 'nombre']
        verbose_name = 'Extra / opcional'
        verbose_name_plural = 'Extras / opcionales'

    def __str__(self):
        return f'{self.nombre} (${self.precio:.0f})'


class TarifaCircuito(models.Model):
    """Tramo de precio POR PERSONA según el tamaño del grupo (ej. Grupal: 3-4, 5-6, 7-8)."""

    circuito = models.ForeignKey(Circuito, on_delete=models.CASCADE, related_name='tarifas')
    min_personas = models.PositiveIntegerField()
    max_personas = models.PositiveIntegerField()
    precio_persona_semana = models.DecimalField(max_digits=10, decimal_places=2)
    precio_persona_finde = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ['circuito', 'min_personas']
        verbose_name = 'Tramo de precio'
        verbose_name_plural = 'Tramos de precio'
        constraints = [
            models.UniqueConstraint(
                fields=['circuito', 'min_personas', 'max_personas'], name='uniq_tramo_circuito'
            ),
        ]

    def __str__(self):
        return f'{self.circuito.nombre}: {self.min_personas}-{self.max_personas}p'

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.min_personas and self.max_personas and self.min_personas > self.max_personas:
            raise ValidationError('El mínimo de personas no puede ser mayor que el máximo.')
