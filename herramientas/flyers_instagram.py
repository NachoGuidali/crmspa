# -*- coding: utf-8 -*-
"""Piezas para los anuncios de Instagram, con la identidad del spa.

    python herramientas/flyers_instagram.py            # las tres
    python herramientas/flyers_instagram.py pareja     # una sola

Salen en ../flyers (o donde diga SALIDA_FLYERS): 1080x1080 para el feed y 1080x1920 para
historias. Los textos y los precios se editan abajo, en PIEZAS.

Misma paleta y tipografías que el sitio y el voucher (static/fonts, static/voucher). Dos
medidas: 1080x1080 para el feed y 1080x1920 para historias. Los precios se pasan a mano
desde el catálogo del CRM para no atar las piezas a que la API responda.
"""
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

RAIZ = Path(__file__).resolve().parent.parent
FUENTES = RAIZ / 'static' / 'fonts'
FOTOS = RAIZ / 'web' / 'fotos'
LOGO = RAIZ / 'static' / 'voucher' / 'logo-blanco.png'
SALIDA = Path(os.environ.get('SALIDA_FLYERS', RAIZ.parent / 'flyers'))

CREMA = '#fdf5ed'
DURAZNO = '#fee8ca'
NARANJA = '#eb5f11'
VERDE_NOCHE = '#252c1a'


def fuente(archivo, tam, peso=None):
    f = ImageFont.truetype(str(FUENTES / archivo), tam)
    if peso:
        try:
            f.set_variation_by_name(peso)
        except (OSError, ValueError):
            pass
    return f


titulo = lambda t, p='Medium': fuente('BodoniModa-VF.ttf', t, p)
cuerpo = lambda t, p='Regular': fuente('Montserrat-VF.ttf', t, p)


def ancho(d, txt, f, esp=0):
    if not esp:
        return d.textlength(txt, font=f)
    return sum(d.textlength(c, font=f) for c in txt) + esp * max(len(txt) - 1, 0)


def centrado(d, y, txt, f, color, esp=0, cx=None, W=1080):
    cx = W // 2 if cx is None else cx
    x = cx - ancho(d, txt, f, esp) / 2
    if esp:
        for c in txt:
            d.text((x, y), c, font=f, fill=color)
            x += d.textlength(c, font=f) + esp
    else:
        d.text((x, y), txt, font=f, fill=color)


def partir(d, txt, f, max_ancho):
    lineas, actual = [], ''
    for p in txt.split():
        prueba = f'{actual} {p}'.strip()
        if d.textlength(prueba, font=f) <= max_ancho or not actual:
            actual = prueba
        else:
            lineas.append(actual)
            actual = p
    if actual:
        lineas.append(actual)
    return lineas


def cubrir(img, W, H):
    e = max(W / img.width, H / img.height)
    img = img.resize((max(round(img.width * e), W), max(round(img.height * e), H)), Image.LANCZOS)
    i, a = (img.width - W) // 2, (img.height - H) // 2
    return img.crop((i, a, i + W, a + H))


def velo(W, H, desde=0.30, fuerza=240):
    """Degradado oscuro de abajo hacia arriba, para que el texto se lea sobre la foto."""
    g = Image.new('L', (1, H))
    for y in range(H):
        p = y / max(H - 1, 1)
        g.putpixel((0, y), int(fuerza * max(0.0, (p - desde) / (1 - desde)) ** 1.3))
    return g.resize((W, H))


def pieza(datos, W=1080, H=1080):
    historia = H > W
    foto = Image.open(FOTOS / (datos.get('foto_feed') if not historia and datos.get('foto_feed') else datos['foto'])).convert('RGB')
    img = cubrir(foto, W, H)
    oscuro = Image.new('RGB', (W, H), VERDE_NOCHE)
    # El velo arranca más arriba y llega más oscuro: todo el texto vive en la mitad de abajo.
    img = Image.composite(oscuro, img, velo(W, H, 0.12, 252))
    # Y una sombra suave arriba: sin esto el logo blanco se pierde sobre una foto clara.
    arriba = Image.new('L', (1, H))
    for y in range(H):
        arriba.putpixel((0, y), int(150 * max(0.0, 1 - y / (H * 0.22)) ** 1.5))
    img = Image.composite(oscuro, img, arriba.resize((W, H)))
    d = ImageDraw.Draw(img)

    logo = Image.open(LOGO).convert('RGBA')
    e = min(320 / logo.width, 105 / logo.height)
    logo = logo.resize((round(logo.width * e), round(logo.height * e)), Image.LANCZOS)
    img.paste(logo, ((W - logo.width) // 2, 80 if historia else 56), logo)

    # El bloque se arma de abajo hacia arriba para que nada se pise.
    fvol, fcta, fpie = cuerpo(26, 'SemiBold'), cuerpo(28, 'SemiBold'), cuerpo(22)
    ftit = titulo(92 if historia else 78, 'Medium')
    fbul, fpre, facl = cuerpo(31), cuerpo(42, 'SemiBold'), cuerpo(24)
    lineas_tit = partir(d, datos['titulo'], ftit, W - 150)[:2]

    y = H - (120 if historia else 92)
    centrado(d, y, 'Virrey del Pino · a 1 h de CABA · el spa se cierra para ustedes', fpie, DURAZNO, W=W)

    y -= 106
    texto_cta = 'RESERVÁ POR WHATSAPP'
    aw = ancho(d, texto_cta, fcta, 5)
    d.rounded_rectangle([((W - aw) / 2 - 46, y), ((W + aw) / 2 + 46, y + 76)], radius=38, fill=NARANJA)
    centrado(d, y + 23, texto_cta, fcta, CREMA, esp=5, W=W)

    y -= 52
    centrado(d, y, datos['aclaracion'], facl, DURAZNO, W=W)
    y -= 64
    centrado(d, y, datos['precio'], fpre, CREMA, W=W)

    y -= 34
    for item in reversed(datos['bullets']):
        y -= 46
        centrado(d, y, item, fbul, DURAZNO, W=W)

    y -= 30
    for linea in reversed(lineas_tit):
        y -= int(ftit.size * 1.1)
        centrado(d, y, linea, ftit, CREMA, W=W)

    y -= 54
    centrado(d, y, datos['volanta'].upper(), fvol, DURAZNO, esp=9, W=W)
    return img


PIEZAS = {
    'pareja': {
        'foto': 'parejas-5.jpg', 'foto_feed': 'parejas-6.jpg',
        'volanta': 'Spa de campo · solo para dos',
        'titulo': 'Un día entero para ustedes dos',
        'bullets': ['Jacuzzi privado, sauna y tina finlandesa',
                    'Masajes, brunch de campo y brindis',
                    '4 a 5 horas · nadie más en el predio'],
        'precio': 'Desde $160.000 por persona',
        'aclaracion': 'Lunes a jueves · se reserva con el 50%',
    },
    'grupal': {
        'foto': 'grupal-6.jpg', 'foto_feed': 'grupal-3.jpg',
        'volanta': 'Spa de campo · de 3 a 8 amigas',
        'titulo': 'El cumple que no se festeja en un bar',
        'bullets': ['Jacuzzi, sauna y masajes para todas',
                    'Brunch de campo y tragos',
                    '5 horas · el spa cerrado para su grupo'],
        'precio': 'Desde $128.500 por persona',
        'aclaracion': 'Lunes a jueves · se reserva con el 50%',
    },
    'despedida': {
        'foto': 'soltera-1.jpg',
        'volanta': 'Despedida de soltera · 4 a 12',
        'titulo': 'La despedida que ella se merece',
        'bullets': ['Jacuzzi, masajes y cotillón',
                    'Brunch, tragos y brindis con champagne',
                    '5 horas · el predio es todo de ustedes'],
        'precio': 'Desde $120.000 por persona',
        'aclaracion': 'Lunes a jueves · se reserva con el 50%',
    },
}

if __name__ == '__main__':
    SALIDA.mkdir(exist_ok=True)
    cuales = sys.argv[1:] or list(PIEZAS)
    for nombre in cuales:
        datos = PIEZAS[nombre]
        pieza(datos, 1080, 1080).save(SALIDA / f'{nombre}-feed.jpg', quality=92, optimize=True)
        pieza(datos, 1080, 1920).save(SALIDA / f'{nombre}-historia.jpg', quality=92, optimize=True)
        print(f'{nombre}: feed + historia')
