from rest_framework.response import Response
from rest_framework.views import APIView

from apps.circuitos.models import Circuito
from apps.integraciones.mixins import ApiKeyLoggedView

from .serializers import DisponibilidadQuerySerializer, RangoDisponibilidadQuerySerializer
from .services import disponibilidad_circuito, disponibilidad_rango, turnero_crudo


def _ultimo_dia_reservable():
    """Hasta dónde llega la agenda que ve el BOT. `None` si no hay tope.

    Se cuenta por MESES COMPLETOS y no por días corridos: "dos meses" en diciembre es hasta el
    28 de febrero inclusive, no hasta el 13. Con días, febrero quedaba cortado por la mitad y
    la agenda se iba corriendo sola todos los días, que no es como lo piensa el spa.

    El límite vive acá, en la API, y no en el servicio: la pantalla del turnero y la carga a
    mano tienen que seguir viendo todo el calendario, porque el equipo sí puede tomar una
    reserva lejana si quiere. Lo que no queremos es que la tome el bot solo.
    """
    import calendar

    from django.utils import timezone

    from apps.configuracion.models import ConfiguracionNegocio

    meses = int(ConfiguracionNegocio.get_solo().agenda_abierta_meses or 0)
    if not meses:
        return None
    hoy = timezone.localdate()
    total = hoy.month - 1 + meses
    anio, mes = hoy.year + total // 12, total % 12 + 1
    return hoy.replace(year=anio, month=mes, day=calendar.monthrange(anio, mes)[1])


class DisponibilidadView(ApiKeyLoggedView, APIView):
    """GET /api/v1/disponibilidad/?circuito_id=&fecha=YYYY-MM-DD — la usa n8n para ofrecer horarios."""

    def get(self, request):
        serializer = DisponibilidadQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            circuito = Circuito.objects.get(pk=data['circuito_id'], activo=True)
        except Circuito.DoesNotExist:
            return Response({'error': 'circuito_not_found'}, status=404)

        tope = _ultimo_dia_reservable()
        if tope and data['fecha'] > tope:
            # Mismo formato que un día cerrado, para que el bot lo pueda explicar en vez de
            # decir un "no hay turnos" seco.
            return Response({
                'fecha': data['fecha'].isoformat(),
                'habilitado': False,
                'motivo_cierre': 'fuera_de_agenda',
                'motivo_detalle': f'La agenda está abierta hasta el {tope.strftime("%d/%m/%Y")}.',
                'turnos': [],
                'circuito_id': circuito.id,
                'circuito_nombre': circuito.nombre,
            })

        resultado = disponibilidad_circuito(circuito, data['fecha'])
        resultado['circuito_id'] = circuito.id
        resultado['circuito_nombre'] = circuito.nombre
        return Response(resultado)


class TurneroCrudoView(ApiKeyLoggedView, APIView):
    """GET /api/v1/turnero/?desde=YYYY-MM-DD&dias=N — ocupación cruda por (fecha, turno)
    para todo el spa, sin reglas de negocio ni circuito. El bot la usa como vista simple del
    turnero; toda la lógica de cupo/precio vive en el CRM."""

    MAX_DIAS = 62

    def get(self, request):
        from datetime import date

        from django.utils import timezone

        desde_raw = request.query_params.get('desde')
        try:
            desde = date.fromisoformat(desde_raw) if desde_raw else timezone.localdate()
        except ValueError:
            return Response({'error': 'desde_invalido', 'detalle': 'formato YYYY-MM-DD'}, status=400)

        try:
            dias = int(request.query_params.get('dias', 14))
        except (TypeError, ValueError):
            return Response({'error': 'dias_invalido'}, status=400)
        if dias < 1:
            return Response({'error': 'dias_invalido', 'detalle': 'dias >= 1'}, status=400)
        dias = min(dias, self.MAX_DIAS)

        return Response({
            'desde': desde.isoformat(),
            'dias': dias,
            'turnero': turnero_crudo(desde, dias),
        })


class DisponibilidadRangoView(ApiKeyLoggedView, APIView):
    """GET /api/v1/disponibilidad/rango/?circuito_id=&desde=&hasta=&personas=
    Disponibilidad de varios días de una: para 'qué hay este mes' o sugerir alternativas."""

    MAX_DIAS = 62

    def get(self, request):
        serializer = RangoDisponibilidadQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        desde, hasta = data['desde'], data['hasta']

        if hasta < desde:
            return Response({'error': 'rango_invalido', 'detalle': 'hasta < desde'}, status=400)
        if (hasta - desde).days > self.MAX_DIAS:
            return Response({'error': 'rango_demasiado_grande', 'max_dias': self.MAX_DIAS}, status=400)

        try:
            circuito = Circuito.objects.get(pk=data['circuito_id'], activo=True)
        except Circuito.DoesNotExist:
            return Response({'error': 'circuito_not_found'}, status=404)

        # El rango se recorta al tope en vez de rechazarse: si pidió del 1 al 30 de marzo y la
        # agenda llega hasta el 15 de febrero, contesta vacío y dice hasta cuándo hay.
        tope = _ultimo_dia_reservable()
        recortado = bool(tope and hasta > tope)
        if recortado:
            hasta = tope
        dias = disponibilidad_rango(circuito, desde, hasta, data.get('personas')) if desde <= hasta else []
        return Response({
            'circuito_id': circuito.id,
            'circuito_nombre': circuito.nombre,
            'desde': desde.isoformat(),
            'hasta': hasta.isoformat(),
            'agenda_hasta': tope.isoformat() if tope else None,
            'recortado_por_agenda': recortado,
            'dias': dias,
        })


class FeriadosView(ApiKeyLoggedView, APIView):
    """GET /api/v1/feriados/?dias=120 — los feriados que vienen, para el bot.

    El bot necesita saber cuáles son para entender "el finde largo": sin esta lista, el modelo
    lo interpretaba como "el fin de semana que viene" y ofrecía días equivocados. También le
    sirve para avisar del recargo antes de que el cliente se entere al final.
    """

    def get(self, request):
        from datetime import timedelta

        from django.utils import timezone

        from .models import Feriado

        try:
            dias = max(1, min(400, int(request.query_params.get('dias', 120))))
        except (TypeError, ValueError):
            dias = 120

        hoy = timezone.localdate()
        hasta = hoy + timedelta(days=dias)

        salida = []
        for f in Feriado.objects.all().order_by('fecha'):
            # Los recurrentes están guardados con el año en que se cargaron: se proyectan al
            # año que corresponda para que no desaparezcan del calendario.
            fechas = [f.fecha]
            if f.recurrente_anual:
                fechas = []
                for anio in (hoy.year, hoy.year + 1):
                    try:
                        fechas.append(f.fecha.replace(year=anio))
                    except ValueError:
                        pass            # 29 de febrero en un año no bisiesto
            for fecha in fechas:
                if hoy <= fecha <= hasta:
                    salida.append({
                        'fecha': fecha.isoformat(),
                        'descripcion': f.descripcion,
                        'modo': f.modo,
                        'cerrado': f.modo == Feriado.Modo.CERRADO,
                    })
        salida.sort(key=lambda x: x['fecha'])
        return Response({'feriados': salida})
