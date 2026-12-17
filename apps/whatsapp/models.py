from django.conf import settings
from django.core.cache import cache
from django.db import models
from django.utils import timezone


class ConfiguracionWhatsApp(models.Model):
    """Singleton — proveedor de WhatsApp (Evolution API o Meta Cloud API) y sus credenciales.
    Editable desde Configuración → WhatsApp (o el admin)."""

    class Proveedor(models.TextChoices):
        EVOLUTION = 'evolution', 'Evolution API (no oficial, con QR)'
        META = 'meta', 'Meta Cloud API (oficial)'

    proveedor = models.CharField(
        max_length=20, choices=Proveedor.choices, default=Proveedor.EVOLUTION,
        verbose_name='Proveedor de WhatsApp',
        help_text='Qué canal usa el CRM para enviar/recibir. Evolution conecta escaneando un QR; '
                  'Meta es la API oficial (requiere número y app aprobados en Meta).',
    )

    # --- Evolution API ---
    # Último estado conocido de la conexión, lo escribe el vigía cada 15 minutos. Se guarda
    # para dos cosas: avisar SOLO cuando cambia (y no cada 15 minutos mientras dure la caída)
    # y poder mostrar el cartel en el CRM sin preguntarle a Evolution en cada página.
    estado_conexion = models.CharField(max_length=20, blank=True, editable=False)
    desconectado_desde = models.DateTimeField(null=True, blank=True, editable=False)

    evolution_api_url = models.CharField(max_length=200, blank=True, verbose_name='Evolution API URL')
    evolution_api_key = models.CharField(max_length=200, blank=True, verbose_name='API Key')
    evolution_instance_name = models.CharField(
        max_length=100, blank=True, default='crmspa', verbose_name='Nombre de instancia'
    )
    webhook_token = models.CharField(
        max_length=100, blank=True, verbose_name='Token de webhook',
        help_text='Token secreto que Evolution API envía en el header al hacer webhook.',
    )

    # --- Meta Cloud API ---
    meta_phone_number_id = models.CharField(
        max_length=50, blank=True, verbose_name='Phone Number ID',
        help_text='ID del número en Meta (WhatsApp → API Setup).',
    )
    meta_waba_id = models.CharField(
        max_length=50, blank=True, verbose_name='WhatsApp Business Account ID',
    )
    meta_access_token = models.CharField(
        max_length=500, blank=True, verbose_name='Access Token',
        help_text='Token permanente del System User con permiso whatsapp_business_messaging.',
    )
    meta_app_secret = models.CharField(
        max_length=100, blank=True, verbose_name='App Secret',
        help_text='Para validar la firma X-Hub-Signature-256 de los webhooks.',
    )
    meta_verify_token = models.CharField(
        max_length=100, blank=True, verbose_name='Verify Token',
        help_text='Token que vos elegís y cargás en Meta al configurar el webhook (verificación GET).',
    )
    # ── Transcripción de audios entrantes ───────────────────────────────────
    transcribir_audios = models.BooleanField(
        default=False, verbose_name='Transcribir los audios que manda el cliente',
        help_text='Pasa las notas de voz a texto: el equipo las lee en el inbox sin '
                  'escucharlas y el bot las entiende (hoy contesta "¿me lo escribís?"). '
                  'Necesita TRANSCRIPCION_API_KEY en el .env del servidor.',
    )
    transcripcion_max_segundos = models.PositiveIntegerField(
        default=300, verbose_name='Duración máxima a transcribir (segundos)',
        help_text='Los audios más largos no se transcriben (quedan como "[Audio]" y el bot '
                  'pide que lo escriban). 0 = sin tope.',
    )

    meta_api_version = models.CharField(
        max_length=10, blank=True, default='v21.0', verbose_name='Versión de la Graph API',
    )

    class Meta:
        verbose_name = 'Configuración WhatsApp'
        verbose_name_plural = 'Configuración WhatsApp'

    def __str__(self):
        return 'Configuración WhatsApp'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        cache.delete('whatsapp_config')

    _CAMPOS_CONFIG = [
        'proveedor',
        'evolution_api_url', 'evolution_api_key', 'evolution_instance_name', 'webhook_token',
        'meta_phone_number_id', 'meta_waba_id', 'meta_access_token', 'meta_app_secret',
        'meta_verify_token', 'meta_api_version',
    ]

    @classmethod
    def get_config(cls):
        config = cache.get('whatsapp_config')
        if config is None:
            try:
                obj = cls.objects.get(pk=1)
                config = {campo: getattr(obj, campo) for campo in cls._CAMPOS_CONFIG}
            except cls.DoesNotExist:
                config = {}
            cache.set('whatsapp_config', config, 300)
        return config

    @classmethod
    def get_setting(cls, key):
        config = cls.get_config()
        if key in config:
            db_val = config[key]
            # Estos campos valen aunque estén vacíos (no caen al fallback de settings).
            if key in ('webhook_token', 'proveedor') or db_val:
                return db_val
        settings_map = {
            'evolution_api_url': 'EVOLUTION_API_URL',
            'evolution_api_key': 'EVOLUTION_API_KEY',
            'evolution_instance_name': 'EVOLUTION_INSTANCE',
        }
        return getattr(settings, settings_map.get(key, ''), '')

    @classmethod
    def get_proveedor(cls):
        return cls.get_setting('proveedor') or cls.Proveedor.EVOLUTION


class Conversacion(models.Model):
    class Estado(models.TextChoices):
        NUEVA_CONSULTA = 'nueva_consulta', 'Nueva consulta'
        EN_GESTION = 'en_gestion', 'En gestión'
        RESERVA_CONFIRMADA = 'reserva_confirmada', 'Reserva confirmada'
        REQUIERE_ATENCION_HUMANA = 'requiere_atencion_humana', 'Requiere atención humana'

    telefono = models.CharField(max_length=20, unique=True, db_index=True)
    nombre_contacto = models.CharField(max_length=200, blank=True)
    contacto = models.OneToOneField(
        'contactos.Contacto', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='conversacion_whatsapp',
    )
    agente = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='conversaciones',
    )
    estado = models.CharField(
        max_length=30, choices=Estado.choices, default=Estado.NUEVA_CONSULTA, db_index=True
    )
    bot_activo = models.BooleanField(
        default=True, verbose_name='Bot n8n activo',
        help_text='Si está en False, n8n no debe responderle más a este contacto (handoff a un humano).',
    )
    ultimo_mensaje_at = models.DateTimeField(null=True, blank=True)
    mensajes_no_leidos = models.PositiveIntegerField(default=0)
    archivada = models.BooleanField(default=False, db_index=True)
    ventana_expira_at = models.DateTimeField(
        null=True, blank=True,
        help_text='Hasta cuándo se puede mandar texto libre por Meta (24hs desde el último '
                  'mensaje entrante del cliente). Fuera de esa ventana, Meta exige plantilla.',
    )
    # Estado del flujo conversacional que maneja el bot de n8n. Es una bolsa libre de datos
    # (estado_flujo, personas, tipo_propuesta, fecha_solicitada, intentos_fecha,
    # horario_confirmado, datos_contacto, override_regla, reserva_creada). El CRM es la única
    # fuente de verdad: el bot la lee y la va actualizando por la API de conversaciones.
    estado_bot = models.JSONField(default=dict, blank=True)

    # Campos que el bot maneja dentro de estado_bot pero que tienen efectos/consultas propias.
    ESTADO_FLUJO_DERIVADO = 'derivado'
    CAMPOS_FLUJO = [
        'estado_flujo', 'personas', 'tipo_propuesta', 'fecha_solicitada', 'intentos_fecha',
        'horario_confirmado', 'datos_contacto', 'override_regla', 'reserva_creada',
        # Campos del flujo del bot (nivel de conversación, menú especial, extras pedidos,
        # fallos consecutivos de NLU, si ya se mandó el catálogo, e historial resumido).
        # Todos nulleables salvo catalogo_enviado (default False).
        'nivel', 'menu_especial_cantidad', 'extras_pedidos', 'fallos_consecutivos',
        'catalogo_enviado', 'historial',
        # Datos que el bot va juntando durante la reserva. Estaban fuera de la lista, así que
        # el PATCH del bot los mandaba y el CRM los descartaba en silencio: el nombre, el
        # teléfono y el email solo "sobrevivían" mientras la IA los volviera a extraer de cada
        # mensaje, y se perdían apenas el cliente escribía otra cosa.
        'nombre_cliente', 'telefono_cliente', 'email_cliente', 'menu_especial', 'medio_pago',
        # Fechas que el bot le ofreció en el último mensaje. Sirve para que "el domingo" se
        # resuelva contra lo ofrecido y no contra el próximo domingo del calendario.
        'dias_ofrecidos',
        # El turno elegido, con su horario, para poder repetirlo en el resumen sin depender
        # de qué nodo del flujo corrió en esta pasada. `turno_id` es el del CRM, y se guarda
        # para poder crear la reserva en el momento en que la persona confirma, sin volver a
        # consultar la agenda.
        'turno_nombre', 'turno_horario', 'turno_id',
        # Qué circuitos ya se describieron en esta charla. Sin esto el bot repetía la
        # descripción completa cada vez que se mencionaba un circuito, aunque la acabara de
        # mandar: 25 líneas de información que la persona ya tenía.
        'catalogos_enviados',
        # El voucher de regalo que el bot está armando en esta charla. Se guarda para que el
        # código sobreviva entre mensajes: cuando la persona manda el comprobante, el bot
        # tiene que saber a qué voucher pegárselo.
        'voucher_codigo',
        # La charla terminó bien: se despidió, dijo que lo iba a pensar o que vuelve. Lo
        # marca el bot, que es el que entiende lo que pasó, y sirve para no escribirle
        # después "¿te quedó alguna duda?" a alguien que ya dijo que no por ahora. Se
        # desmarca solo cuando la persona vuelve a escribir (ver `_guardar_mensaje_entrante`).
        'charla_cerrada',
        # Cuántas veces le escribimos nosotros desde su último mensaje. Se reinicia solo
        # cuando la persona vuelve a escribir (ver `_guardar_mensaje_entrante`).
        'recontactos',
    ]

    class Meta:
        ordering = ['-ultimo_mensaje_at']
        verbose_name = 'Conversación'
        verbose_name_plural = 'Conversaciones'

    def __str__(self):
        return self.nombre_contacto or self.telefono

    def get_display_name(self):
        # El del contacto primero: si la persona dijo su nombre, ese le gana al `pushName` de
        # WhatsApp, que es el que quedó en `nombre_contacto`. Si el contacto se creó sin
        # nombre, ahí guarda el teléfono, y eso no sirve de nombre.
        propio = (self.contacto.nombre or '').strip() if self.contacto_id else ''
        if propio and propio != self.telefono:
            return propio
        return self.nombre_contacto or self.telefono

    @property
    def ventana_abierta(self):
        """True si estamos dentro de las 24hs desde el último mensaje del cliente.
        Solo importa para Meta: fuera de la ventana hay que mandar plantilla."""
        return bool(self.ventana_expira_at and self.ventana_expira_at > timezone.now())

    @property
    def reserva_creada(self):
        return bool(self.estado_bot.get('reserva_creada'))

    @property
    def estado_flujo(self):
        return self.estado_bot.get('estado_flujo')

    def _reservas_pasadas(self):
        """Reservas que la persona ya disfrutó: sirven para reconocerla cuando vuelve."""
        if not self.contacto_id:
            return None
        from apps.reservas.models import Reserva

        return Reserva.objects.filter(
            contacto_id=self.contacto_id,
            estado__in=[Reserva.Estado.COMPLETADO, Reserva.Estado.CONFIRMADO],
            fecha__lt=timezone.localdate(),
        )

    def ultima_visita(self):
        """La fecha de la última vez que vino, o None si es la primera vez."""
        qs = self._reservas_pasadas()
        if qs is None:
            return None
        ultima = qs.order_by('-fecha').values_list('fecha', flat=True).first()
        return ultima

    def visitas_totales(self):
        qs = self._reservas_pasadas()
        return qs.count() if qs is not None else 0

    # Datos de UNA reserva concreta. Al prender el bot sobre una reserva ya hecha hay que
    # limpiarlos; el nombre y el email no, que sirven igual para la próxima.
    CAMPOS_DE_LA_RESERVA = [
        'tipo_propuesta', 'nivel', 'personas', 'fecha_solicitada', 'turno_nombre',
        'horario_confirmado', 'menu_especial', 'menu_especial_cantidad', 'extras_pedidos',
        'medio_pago', 'dias_ofrecidos',
    ]

    def reactivar_bot(self):
        """Prende el bot de n8n y deja el estado en algo que el bot pueda retomar.

        No alcanza con poner el flag en True:

        1. Lo que se le manda a n8n es `bot_n8n_activo`, que es
           `bot_activo AND estado != requiere_atencion_humana`. Con la conversación derivada,
           el bot quedaba prendido en la UI pero mudo en la práctica.
        2. Si `reserva_creada` sigue en True, el PATCH de conversaciones vuelve a apagarlo en
           la siguiente llamada del bot.
        3. Y si esa reserva ya estaba hecha, bajar solo `reserva_creada` dejaba puestos la
           experiencia, la fecha, el turno y el nombre. El bot reconstruye la ficha de esos
           campos y las marcas de "confirmado" se derivan de `estado_flujo` (que queda en
           'menu'), así que leía una reserva a medio armar y le pedía confirmar la fecha y la
           seña a alguien que ya había pagado. Por eso se limpian acá.

        Si el bot se había apagado en medio de una reserva SIN terminar, no se toca nada: ahí
        tiene que retomar donde iba.
        """
        estado_bot = dict(self.estado_bot or {})
        if estado_bot.get('reserva_creada'):
            estado_bot['reserva_creada'] = False
            for campo in self.CAMPOS_DE_LA_RESERVA:
                estado_bot[campo] = [] if campo == 'extras_pedidos' else None
            estado_bot['estado_flujo'] = 'menu'
        if estado_bot.get('estado_flujo') == self.ESTADO_FLUJO_DERIVADO:
            estado_bot['estado_flujo'] = 'menu'
        self.estado_bot = estado_bot
        self.bot_activo = True
        if self.estado == self.Estado.REQUIERE_ATENCION_HUMANA:
            self.estado = self.Estado.EN_GESTION

    def estado_bot_publico(self):
        """El diccionario plano que consume el bot (mergea la bolsa con los campos derivados)."""
        data = {campo: self.estado_bot.get(campo) for campo in self.CAMPOS_FLUJO}
        data.setdefault('estado_flujo', 'nuevo')
        data['reserva_creada'] = self.reserva_creada
        data['override_regla'] = bool(self.estado_bot.get('override_regla'))
        data['catalogo_enviado'] = bool(self.estado_bot.get('catalogo_enviado'))
        # Si ya vino al spa, el bot la saluda distinto: tratar de desconocido a alguien que
        # estuvo el mes pasado es la clase de detalle que se nota.
        visita = self.ultima_visita()
        data.update({
            'cliente_recurrente': bool(visita),
            'ultima_visita': visita.isoformat() if visita else None,
            'visitas_totales': self.visitas_totales(),
            'telefono': self.telefono,
            'nombre': self.nombre_contacto,
            # bot_bloqueado es la cara pública de bot_activo: si el bot está apagado (handoff
            # o reserva ya hecha), está "bloqueado" y no debe responder.
            'bot_bloqueado': not self.bot_activo,
            'last_message_ts': self.ultimo_mensaje_at,
        })
        return data


class Mensaje(models.Model):
    class Tipo(models.TextChoices):
        TEXTO = 'text', 'Texto'
        IMAGEN = 'image', 'Imagen'
        DOCUMENTO = 'document', 'Documento'
        AUDIO = 'audio', 'Audio'
        VIDEO = 'video', 'Video'
        PLANTILLA = 'template', 'Plantilla'
        INTERACTIVO = 'interactive', 'Interactivo'

    class Direccion(models.TextChoices):
        ENTRANTE = 'in', 'Entrante'
        SALIENTE = 'out', 'Saliente'

    class Status(models.TextChoices):
        PENDIENTE = 'pending', 'Pendiente'
        ENVIADO = 'sent', 'Enviado'
        ENTREGADO = 'delivered', 'Entregado'
        LEIDO = 'read', 'Leído'
        FALLIDO = 'failed', 'Fallido'

    conversacion = models.ForeignKey(Conversacion, on_delete=models.CASCADE, related_name='mensajes')
    contacto = models.ForeignKey(
        'contactos.Contacto', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='mensajes_whatsapp',
    )
    whatsapp_message_id = models.CharField(max_length=100, blank=True, db_index=True)
    direccion = models.CharField(max_length=3, choices=Direccion.choices)
    tipo = models.CharField(max_length=20, choices=Tipo.choices, default=Tipo.TEXTO)
    contenido = models.TextField(blank=True)
    media_url = models.CharField(blank=True, max_length=2000)
    media_id = models.CharField(max_length=200, blank=True)
    media_mime = models.CharField(max_length=100, blank=True)
    media_filename = models.CharField(max_length=255, blank=True)
    transcripcion = models.TextField(
        blank=True, verbose_name='Transcripción del audio',
        help_text='Texto automático de una nota de voz. Va aparte de `contenido` a propósito: '
                  'no es lo que la persona escribió, es lo que una máquina entendió, y puede '
                  'equivocarse justo en una fecha o un monto.',
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDIENTE)
    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    timestamp = models.DateTimeField()
    error_detalle = models.TextField(blank=True)
    # Borrado "para todos" por WhatsApp. El texto se conserva acá a propósito: en el chat de
    # la otra persona queda "se eliminó este mensaje", pero internamente hay que poder saber
    # qué se había mandado y quién lo bajó.
    eliminado = models.BooleanField(default=False, verbose_name='Borrado para todos')
    eliminado_at = models.DateTimeField(null=True, blank=True)
    eliminado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='mensajes_whatsapp_eliminados',
    )

    class Meta:
        ordering = ['timestamp']
        verbose_name = 'Mensaje'
        verbose_name_plural = 'Mensajes'
        constraints = [
            # Evita mensajes entrantes duplicados si Evolution reenvía el mismo webhook.
            models.UniqueConstraint(
                fields=['whatsapp_message_id'],
                condition=models.Q(direccion='in') & ~models.Q(whatsapp_message_id=''),
                name='uniq_mensaje_entrante_wamid',
            ),
        ]

    @property
    def puede_borrarse(self):
        """Solo se puede pedir el borrado de un mensaje nuestro, que el proveedor haya
        aceptado (tiene id de WhatsApp) y que no esté ya borrado."""
        return bool(
            self.direccion == self.Direccion.SALIENTE
            and self.whatsapp_message_id
            and not self.eliminado
        )

    def __str__(self):
        return f'[{self.get_direccion_display()}] {self.conversacion} — {self.timestamp}'


class PlantillaMensaje(models.Model):
    class Tipo(models.TextChoices):
        BIENVENIDA = 'bienvenida', 'Bienvenida'
        CONFIRMACION_RESERVA = 'confirmacion_reserva', 'Confirmación de reserva'
        RECORDATORIO_24H = 'recordatorio_24h', 'Recordatorio 24h antes'
        RECORDATORIO_2H = 'recordatorio_2h', 'Recordatorio 2h antes'
        RECLAMO_SENA = 'reclamo_sena', 'Reclamo de seña'
        CANCELACION = 'cancelacion', 'Cancelación'
        ENCUESTA = 'encuesta', 'Encuesta de satisfacción'
        REACTIVACION = 'reactivacion', 'Reactivación de inactivos'
        CUMPLEANOS = 'cumpleanos', 'Cumpleaños'
        LISTA_ESPERA = 'lista_espera', 'Lista de espera'
        SEGUIMIENTO_CHARLA = 'seguimiento_charla', 'Seguimiento de conversación sin respuesta'
        OTRO = 'otro', 'Otro'

    class MetaCategoria(models.TextChoices):
        UTILITY = 'utility', 'Utilidad (recordatorios, confirmaciones)'
        MARKETING = 'marketing', 'Marketing (promociones)'
        AUTHENTICATION = 'authentication', 'Autenticación (códigos)'

    nombre = models.CharField(max_length=100, unique=True)
    tipo = models.CharField(max_length=30, choices=Tipo.choices, default=Tipo.OTRO)
    cuerpo = models.TextField(help_text='Usar {{variable}} para valores dinámicos, ej. {{nombre}}, {{circuito}}, {{fecha}}. '
                              'Para plantillas de Meta usar posicionales: {{1}}, {{2}}.')
    variables = models.JSONField(default=list, blank=True, help_text='Lista de nombres de variables disponibles.')
    activa = models.BooleanField(default=True)

    # --- Plantilla de Meta (HSM) para mandar fuera de la ventana de 24hs ---
    meta_nombre = models.CharField(
        max_length=100, blank=True,
        help_text='Nombre EXACTO de la plantilla aprobada en Meta (minúsculas y guiones bajos). '
                  'Si se deja vacío, se usa el "nombre" normalizado.',
    )
    meta_idioma = models.CharField(
        max_length=10, default='es_AR',
        help_text='Código de idioma de la plantilla en Meta (ej. es_AR, es, en_US).',
    )
    meta_categoria = models.CharField(
        max_length=20, choices=MetaCategoria.choices, default=MetaCategoria.UTILITY,
    )
    meta_estado = models.CharField(
        max_length=20, blank=True,
        help_text='Estado de aprobación en Meta (APPROVED / PENDING / REJECTED). Se sincroniza.',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = 'Plantilla de mensaje'
        verbose_name_plural = 'Plantillas de mensaje'

    def __str__(self):
        return self.nombre

    def get_meta_nombre(self) -> str:
        import re
        return self.meta_nombre or re.sub(r'[^a-z0-9_]', '_', self.nombre.lower())

    @property
    def aprobada_en_meta(self) -> bool:
        return self.meta_estado.upper() == 'APPROVED'

    def render(self, contexto: dict):
        import re

        def replace(match):
            key = match.group(1)
            val = contexto.get(key)
            return str(val) if val is not None else f'{{{{{key}}}}}'

        return re.sub(r'\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}', replace, self.cuerpo)

    def render_valores(self, valores) -> str:
        """Reemplaza los posicionales {{1}}, {{2}}, ... por los valores en orden. Se usa para el
        preview, para el texto que se guarda en el inbox, y para el fallback de Evolution."""
        import re

        vals = list(valores or [])

        def repl(match):
            idx = int(match.group(1)) - 1
            return str(vals[idx]) if 0 <= idx < len(vals) else match.group(0)

        return re.sub(r'\{\{\s*(\d+)\s*\}\}', repl, self.cuerpo)


class RespuestaRapida(models.Model):
    """Respuestas predefinidas que recepción inserta en el inbox."""

    titulo = models.CharField(max_length=100)
    atajo = models.CharField(max_length=30, unique=True, help_text='Palabra clave sin barra, ej. "precios".')
    texto = models.TextField()
    activa = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['titulo']
        verbose_name = 'Respuesta rápida'
        verbose_name_plural = 'Respuestas rápidas'

    def __str__(self):
        return f'/{self.atajo} — {self.titulo}'


class LogEnvioWhatsApp(models.Model):
    """Log de cada llamada saliente a Evolution API (envío de mensajes)."""

    endpoint = models.CharField(max_length=200)
    request_body = models.TextField(blank=True)
    response_status = models.IntegerField(null=True)
    response_body = models.TextField(blank=True)
    duracion_ms = models.IntegerField(null=True)
    exitoso = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Log de envío WhatsApp'
        verbose_name_plural = 'Logs de envío WhatsApp'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.endpoint} — {self.response_status}'

class PasoConversacion(models.Model):
    """Cada vez que una charla avanza (o retrocede) de paso en el flujo del bot.

    Sin esto no hay forma de saber dónde se caen las conversaciones: `estado_bot` guarda solo
    el paso ACTUAL, así que una charla que murió en "turno_pago" y otra que terminó en reserva
    se ven igual una semana después. Con una fila por cambio de paso se puede ver el embudo
    real: cuántas llegaron a cada paso y en cuál se quedaron.

    Es una tabla de solo-agregar y de filas chicas. Se escribe una vez por paso, no por
    mensaje: una charla completa son ~12 filas.
    """

    conversacion = models.ForeignKey(
        'whatsapp.Conversacion', on_delete=models.CASCADE, related_name='pasos',
    )
    paso = models.CharField(max_length=40, db_index=True)
    # El paso del que viene, para distinguir avances de vueltas atrás.
    paso_anterior = models.CharField(max_length=40, blank=True)
    creado_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'paso de conversación'
        verbose_name_plural = 'pasos de conversación'
        indexes = [models.Index(fields=['creado_at', 'paso'])]

    def __str__(self):
        return f'{self.conversacion_id}: {self.paso_anterior or "—"} → {self.paso}'
