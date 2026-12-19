from django.contrib import admin

from .models import ApiKey, WebhookLog


@admin.register(ApiKey)
class ApiKeyAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'key_display', 'activa', 'ultimo_uso_at', 'total_usos', 'created_at')
    list_filter = ('activa',)
    readonly_fields = ('key', 'ultimo_uso_at', 'total_usos', 'created_at')


@admin.register(WebhookLog)
class WebhookLogAdmin(admin.ModelAdmin):
    """El log de la API: una fila por llamada del bot, y el bot hace varias por mensaje.

    El 19/12/2026 esta pantalla daba 502. No era el servidor: era esta tabla, que crece sin
    tope y nunca se limpia. El admin por defecto le pedia tres cosas caras encima:
      - `date_hierarchy` agrega sobre TODAS las filas para armar el arbolito de fechas,
      - el contador de resultados hace un COUNT(*) completo,
      - y la lista traia `request_body` y `response_body` enteros (hasta 5 KB cada uno) de
        cada fila, para mostrar seis columnas que no los usan.
    Con la tabla grande el worker tardaba mas que el timeout de nginx, y eso es el 502. Ahora
    la pantalla cuesta lo que una pagina, no lo que la tabla.

    `search_fields` tambien pierde `request_body`: buscar ahi era un LIKE sin indice sobre
    todos los cuerpos. Para encontrar una llamada puntual estan los filtros y la fecha.
    """

    list_display = ('created_at', 'endpoint', 'method', 'status', 'response_status', 'api_key')
    list_filter = ('status', 'method', 'api_key')
    search_fields = ('endpoint',)
    list_select_related = ('api_key',)
    show_full_result_count = False
    list_per_page = 50

    def get_queryset(self, request):
        # Sin los dos cuerpos: en la ficha de cada log siguen estando enteros.
        return super().get_queryset(request).defer('request_body', 'response_body')
