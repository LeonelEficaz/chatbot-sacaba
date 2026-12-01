# Importaciones necesarias
import base64
import os
from pathlib import Path
import re
import threading
import time
import webbrowser

from dotenv import load_dotenv
from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for

from chatbot.auth import (
    admin_required, alternar_activo, autenticar, buscar_por_id, cambiar_contrasena,
    crear_usuario, csrf_token, csrf_valido, listar_usuarios, panel_required,
)
from chatbot import tramites as tramites_data
from chatbot.tts import estado as tts_estado, sintetizar as tts_sintetizar
from chatbot import stt as stt_servidor
from chatbot import bitacora

# Importar funciones del motor del chatbot
from chatbot.engine import (
    LANGUAGES, detect_language, get_ai_resp, get_resp, ultima_capa,
    is_ai_available, ai_provider,
    detect_lang_command, interpret_quechua, lang_ack,
    translate_page, transcribe_audio, search_tramites, get_search_suggestions,
    get_office_location, search_offices, get_all_offices, get_directions,
    get_nearby_places, generate_map_embed, geocode_address, reverse_geocode,
    search_nearby_osm, NOMINATIM_URL,
    translate_word, search_quechua_dictionary, get_quechua_phrases, learn_quechua_word,
    QUECHUA_LOCAL_DB, glosario_aprendido, brecha_de_conocimiento,
    voz_responder, estado_voz, estado_proveedores,
    gemini_chat, gemini_translate, gemini_quechua_tutor, gemini_analyze_tramite,
    is_gemini_available, get_gemini_status, GEMINI_MODEL
)

# Configuración de la aplicación
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / '.env')

# Crear aplicación Flask
app = Flask(
    __name__,
    template_folder=str(BASE_DIR / 'templates'),
    static_folder=str(BASE_DIR / 'static'),
)
app.secret_key = os.environ.get('SECRET_KEY') or os.environ.get('FLASK_SECRET_KEY') \
    or 'chatbot-sacaba-2026'
app.jinja_env.globals['csrf_token'] = csrf_token

# Configuración del servidor. En local se conserva 127.0.0.1:5000; en un
# hosting el puerto y la interfaz los impone la plataforma por entorno.
DEFAULT_LANGUAGE = 'es'  # Idioma por defecto: español
HOST = os.environ.get('HOST') or '127.0.0.1'
PORT = int(os.environ.get('PORT') or 5000)

# Una frase castellana completa se responde en espanol aunque el boton de la
# pagina siga en quechua; una palabra suelta ("carnet", "multa") respeta el
# idioma elegido. Asi Sami responde segun lo que realmente se le pregunta.
_ES_FRASE = re.compile(
    r"\b(?:que|como|donde|cuando|cuanto|quien|cual|quiero|necesito|puedo|"
    r"debo|tengo|para|por|con|sin|mi|mis|tu|tus|el|la|los|las|un|una|"
    r"es|son|esta|este|hay)\b")


def _parece_frase_espanola(texto):
    return bool(_ES_FRASE.search(interpret_quechua(str(texto or '')).lower()))


def _open_browser() -> None:
    webbrowser.open(f'http://127.0.0.1:{PORT}')


def run_app(open_browser: bool = True) -> None:
    if open_browser:
        threading.Timer(1.0, _open_browser).start()

    app.run(debug=False, host=HOST, port=PORT, use_reloader=False,
         threaded=True)   # un solo hilo bloqueaba /chat tras una consulta lenta


@app.route('/')
def index():
    return render_template(
        'index.html',
        tramites=tramites_data.listado(),
        categorias=tramites_data.CATEGORIES,
    )


@app.route('/chat', methods=['POST'])
def chat():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo de la solicitud invalido: se esperaba JSON.'}), 400

    message = data.get('message')
    if message is None:
        return jsonify({'error': 'Falta el campo obligatorio "message".'}), 400
    if not isinstance(message, str):
        return jsonify({'error': 'El campo "message" debe ser texto.'}), 400

    inicio = time.monotonic()
    language = data.get('language', DEFAULT_LANGUAGE)
    # El idioma elegido en la interfaz es un modo persistente. La deteccion
    # automatica solo se usa cuando el cliente no envio un modo valido; nunca
    # debe cambiar una conversacion QU a ES porque una palabra quechua llego
    # escrita con fonetica castellana, ni al reves.
    pedido = language if isinstance(language, str) and language in LANGUAGES else None
    if pedido is None:
        language = DEFAULT_LANGUAGE

    message = interpret_quechua(message.strip()) if message.strip() else message
    comando_idioma = detect_lang_command(message)
    if comando_idioma:
        language = comando_idioma
        detected = comando_idioma
        response = lang_ack(comando_idioma)
        bitacora.registrar('consulta', via='texto', idioma=comando_idioma,
                           capa='comando', entendio=True,
                           latencia_ms=int((time.monotonic() - inicio) * 1000))
        return jsonify({
            'response': response,
            'options': [],
            'language': language,
            'detected': detected,
            'lang_command': True,
            'tramite': None,
        })

    detected = detect_language(message)
    # `detected` informa lo que parece haber escrito el ciudadano, pero no
    # gobierna el idioma de salida. El modo pedido (ES o QU) es la fuente de
    # verdad hasta que llegue otro comando explicito de idioma.
    if pedido is not None:
        language = pedido
    else:
        language = detected if detected in LANGUAGES else DEFAULT_LANGUAGE

    history = data.get('history')
    if not isinstance(history, list):
        history = None
    use_ai = data.get('useAI', True) is not False

    response = get_ai_resp(message.strip(), language, history=history, allow_ai=use_ai)
    # Solo se cuenta la consulta real: useAI=false es el repaint del historial
    # al cambiar de idioma, no una pregunta del ciudadano.
    if use_ai:
        capa = ultima_capa()
        bitacora.registrar(
            'consulta', via='texto', idioma=language, capa=capa,
            proveedor=ai_provider() if capa in ('openai', 'gemini', 'free') else None,
            entendio=bool(response),
            latencia_ms=int((time.monotonic() - inicio) * 1000),
            largo=len(message.strip()))

    return jsonify({
        'response': response,
        'options': [],
        'language': language,
        'detected': detected,
        'interpreted': message,
        'tramite': tramites_data.detect(message),
    })


@app.route('/api/tramites')
def api_tramites():
    """Listado de los 20 trámites con búsqueda y filtro por categoría."""
    query = (request.args.get('q') or '').strip().lower()
    categoria = (request.args.get('cat') or request.args.get('category') or '').strip()

    items = tramites_data.listado()
    if categoria and categoria not in tramites_data.CATEGORIES:
        return jsonify({'error': 'Categoría no válida.', 'categorias': tramites_data.CATEGORIES}), 400
    if categoria:
        items = [t for t in items if t['cat'] == categoria]
    if query:
        def coincide(t):
            texto = ' '.join([t['n'], t['resumen'], ' '.join(t['keywords'])]).lower()
            return query in texto
        items = [t for t in items if coincide(t)]

    return jsonify({
        'total': len(items),
        'categorias': tramites_data.CATEGORIES,
        'tramites': [tramites_data.resumen(t['id']) for t in items],
    })


@app.route('/api/tramites/<ident>')
def api_tramite(ident):
    ficha = tramites_data.get(ident)
    if not ficha:
        return jsonify({'error': 'Trámite no encontrado.'}), 404
    return jsonify(ficha)


@app.route('/api/tramites/<ident>/relacionados')
def api_tramite_relacionados(ident):
    ficha = tramites_data.get(ident)
    if not ficha:
        return jsonify({'error': 'Trámite no encontrado.'}), 404
    return jsonify({
        'tramites': [tramites_data.resumen(r) for r in ficha['relacionados']
                     if tramites_data.get(r)],
    })


@app.route('/tramite/<slug>')
def pagina_tramite(slug):
    ficha = tramites_data.get_by_slug(slug)
    if not ficha:
        return render_template('404.html'), 404
    relacionados = [tramites_data.get(r) for r in ficha['relacionados']]
    return render_template(
        'tramite.html', t=ficha,
        relacionados=[r for r in relacionados if r],
        categorias=tramites_data.CATEGORIES,
    )


@app.route('/api/tts/status')
def tts_status():
    return jsonify(tts_estado())


@app.route('/api/tts', methods=['POST'])
def tts():
    """Genera voz neuronal gratuita (Edge TTS). Devuelve la URL del MP3."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON inválido.'}), 400
    texto = data.get('text')
    if not isinstance(texto, str) or not texto.strip():
        return jsonify({'error': 'Se requiere el campo "text".'}), 400
    if len(texto) > 1500:
        return jsonify({'error': 'El texto supera el máximo de 1500 caracteres.'}), 400

    lang = data.get('language', 'es')
    if lang not in LANGUAGES:
        lang = 'es'
    voz = data.get('voice', '')

    inicio = time.monotonic()
    ruta = tts_sintetizar(texto, voz=voz, lang=lang)
    bitacora.registrar('sintesis', idioma=lang, entendio=bool(ruta), largo=len(texto),
                       latencia_ms=int((time.monotonic() - inicio) * 1000))
    if not ruta:
        return jsonify({'error': 'La voz neuronal no está disponible.', 'fallback': 'browser'}), 503

    url = url_for('static', filename='audio/tts/' + ruta.name)
    return jsonify({'audio_url': url, 'voice': voz or 'es-BO-SofiaNeural', 'language': lang})


@app.route('/api/stt/status')
def stt_status():
    return jsonify(stt_servidor.estado())


@app.route('/api/stt', methods=['POST'])
def stt():
    """Transcribe audio WAV grabado por el navegador (respaldo del dictado)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON invalido.'}), 400
    audio_b64 = data.get('audio')
    if not isinstance(audio_b64, str) or not audio_b64:
        return jsonify({'error': 'Falta el campo "audio".'}), 400

    language = data.get('language', 'es')
    if language not in LANGUAGES:
        language = 'es'

    try:
        audio_bytes = base64.b64decode(audio_b64)
    except Exception:
        return jsonify({'error': 'El audio no esta codificado en base64.'}), 400

    inicio = time.monotonic()
    try:
        texto = stt_servidor.transcribir(audio_bytes, language)
    except ValueError:
        return jsonify({'error': 'El audio no se pudo leer como WAV.'}), 400
    except Exception:
        return jsonify({'error': 'No se pudo transcribir el audio.'}), 503

    bitacora.registrar('dictado', idioma=language, entendio=bool(texto), largo=len(texto or ''),
                       latencia_ms=int((time.monotonic() - inicio) * 1000))
    if not texto:
        return jsonify({'text': '', 'error': 'No se entendio el audio.'}), 200
    return jsonify({'text': texto, 'language': language,
                    'detected': detect_language(texto)})


@app.route('/api/voice', methods=['POST'])
def voice():
    """Escucha el audio del microfono en el modelo de IA.

    El audio va directo al modelo, sin reconocedor intermedio: por eso
    entiende quechua, que no esta entre los idiomas de Whisper ni del dictado
    del navegador. Devuelve lo dicho, la respuesta y su traduccion obligatoria."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON invalido.'}), 400
    audio_b64 = data.get('audio')
    if not isinstance(audio_b64, str) or not audio_b64:
        return jsonify({'error': 'Falta el campo "audio".'}), 400

    inicio = time.monotonic()
    language = data.get('language', 'es')
    if language not in LANGUAGES:
        language = 'es'
    mime = data.get('mime') if isinstance(data.get('mime'), str) else 'audio/webm'

    try:
        audio_bytes = base64.b64decode(audio_b64)
    except Exception:
        return jsonify({'error': 'El audio no esta codificado en base64.'}), 400

    history = data.get('history') if isinstance(data.get('history'), list) else None

    try:
        resultado = voz_responder(audio_bytes, mime=mime, lang=language, history=history)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception as exc:
        return jsonify({'error': 'No se pudo procesar el audio.', 'detalle': str(exc)[:120]}), 503

    if not resultado or not (resultado.get('texto') or '').strip():
        bitacora.registrar('consulta', via='voz', idioma=language, capa='audio',
                           entendio=False,
                           latencia_ms=int((time.monotonic() - inicio) * 1000))
        return jsonify({'error': 'No se entendio el audio.', 'fallback': 'browser'}), 200

    texto = resultado['texto'].strip()
    dicho = (resultado.get('dicho') or '').strip()
    bitacora.registrar('consulta', via='voz', idioma=language, capa='audio',
                       proveedor=resultado.get('proveedor'), entendio=True,
                       latencia_ms=int((time.monotonic() - inicio) * 1000), largo=len(dicho))
    return jsonify({
        'text': texto,
        'dicho': dicho,
        'original': dicho,
        'espanol': resultado.get('espanol'),
        'language': language,
        'detected': detect_language(dicho) if dicho else None,
        'provider': resultado.get('proveedor'),
    })


@app.route('/api/voice/status')
def voice_status():
    """Si el modelo de voz esta vivo, para que el microfono sepa como trabajar."""
    estado = estado_voz()
    estado['dictado_respaldo'] = bool(stt_servidor.DISPONIBLE)
    estado['disponible'] = bool(estado.get('modelo_de_audio')) or estado['dictado_respaldo']
    # Sin modelo de audio el camino rapido es el dictado del navegador: el
    # texto pasa por la normalizacion fonetica del motor, que si entiende quechua.
    estado['via'] = 'audio' if estado.get('modelo_de_audio') else 'texto'
    return jsonify(estado)


@app.route('/audio-to-text', methods=['POST'])
def audio_to_text():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo invalido.'}), 400

    audio_b64 = data.get('audio')
    if not audio_b64:
        return jsonify({'error': 'Falta el campo "audio".'}), 400

    language = data.get('language', 'es')

    try:
        audio_bytes = base64.b64decode(audio_b64)
        text = transcribe_audio(audio_bytes, language)
        return jsonify({'text': text})
    except Exception as e:
        return jsonify({'error': f'Error al procesar audio: {str(e)}'}), 500


@app.route('/language', methods=['POST'])
def language():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or 'language' not in data:
        return jsonify({'error': 'Falta el campo obligatorio "language".'}), 400

    lang = data.get('language')
    if lang not in LANGUAGES:
        return jsonify({'error': 'Idioma no soportado. Idiomas disponibles: es, qu.'}), 400

    return jsonify({'language': lang})


@app.route('/api/ai-status')
def ai_status():
    return jsonify({'ai': is_ai_available(), 'provider': ai_provider(),
                    'proveedores': estado_proveedores()})


@app.route('/api/translate', methods=['POST'])
def translate():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('items'), list) or not data['items']:
        return jsonify({'error': 'Se esperaba {"items": [{"text": "..."}]}.'}), 400

    items = []
    for it in data['items']:
        if isinstance(it, dict) and isinstance(it.get('text'), str) and it['text'].strip():
            items.append((str(it.get('id', 'el-' + str(len(items)))), it['text']))

    if not items:
        return jsonify({'error': 'No se recibieron textos para traducir.'}), 400
    if len(items) > 500:
        return jsonify({'error': 'Demasiados textos para traducir (maximo 500).'}), 400

    translations = translate_page(items)
    if translations is None:
        return jsonify({'error': 'La API de IA no esta disponible en este momento.'}), 503

    return jsonify({'translations': translations})


@app.route('/api/search', methods=['GET', 'POST'])
def search():
    """Busqueda avanzada de tramites con filtros opcionales.

    GET params:
        q: texto libre
        min_price: precio minimo
        max_price: precio maximo
        max_days: tiempo maximo en dias
        department: departamento
        category: categoria
        lang: idioma (es/qu)

    POST JSON:
        {"q": "...", "min_price": 0, "max_price": 100, ...}
    """
    if request.method == 'POST':
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'Cuerpo JSON invalido.'}), 400
        query = data.get('q', data.get('query'))
        min_price = data.get('min_price')
        max_price = data.get('max_price')
        max_days = data.get('max_days')
        department = data.get('department')
        category = data.get('category')
        lang = data.get('language', data.get('lang', 'es'))
    else:
        query = request.args.get('q', request.args.get('query'))
        min_price = request.args.get('min_price', type=float)
        max_price = request.args.get('max_price', type=float)
        max_days = request.args.get('max_days', type=int)
        department = request.args.get('department')
        category = request.args.get('category')
        lang = request.args.get('language', request.args.get('lang', 'es'))

    if lang not in LANGUAGES:
        lang = 'es'

    if min_price is not None and min_price < 0:
        min_price = 0
    if max_price is not None and max_price < 0:
        max_price = None
    if max_days is not None and max_days < 0:
        max_days = None

    results = search_tramites(
        query=query,
        min_price=min_price,
        max_price=max_price,
        max_days=max_days,
        department=department,
        category=category,
        lang=lang
    )

    return jsonify(results)


@app.route('/api/search/suggestions')
def search_suggestions():
    """Retorna sugerencias de busqueda para el usuario."""
    return jsonify(get_search_suggestions())


# =====================================================================
# OPENSTREETMAP / NOMINATIM API (100% GRATUITA)
# =====================================================================

@app.route('/api/maps/info')
def maps_info():
    """Retorna información sobre la API de mapas utilizada."""
    return jsonify({
        'provider': 'OpenStreetMap + Nominatim',
        'status': '100% gratuito',
        'api_key_required': False,
        'tiles_url': 'https://tile.openstreetmap.org',
        'nominatim_url': NOMINATIM_URL,
        'usage_policy': 'https://operations.osmfoundation.org/policies/nominatim/',
    })


@app.route('/api/maps/offices')
def maps_offices():
    """Retorna todas las oficinas municipales con sus coordenadas."""
    offices = get_all_offices()
    result = []
    for key, office in offices.items():
        result.append({
            'key': key,
            'name': office['name'],
            'address': office['address'],
            'lat': office['lat'],
            'lng': office['lng'],
            'phone': office.get('phone', ''),
            'hours': office.get('hours', ''),
            'map_url': f"https://www.openstreetmap.org/?mlat={office['lat']}&mlon={office['lng']}&zoom=17",
            'description': office.get('description', ''),
        })
    return jsonify({'offices': result, 'total': len(result)})


@app.route('/api/maps/office/<office_key>')
def maps_office(office_key):
    """Retorna información de una oficina específica."""
    office = get_office_location(office_key)
    if not office:
        return jsonify({'error': f'Oficina "{office_key}" no encontrada.'}), 404
    return jsonify({
        'key': office_key,
        'name': office['name'],
        'address': office['address'],
        'lat': office['lat'],
        'lng': office['lng'],
        'phone': office.get('phone', ''),
        'hours': office.get('hours', ''),
        'map_url': f"https://www.openstreetmap.org/?mlat={office['lat']}&mlon={office['lng']}&zoom=17",
        'description': office.get('description', ''),
    })


@app.route('/api/maps/search')
def maps_search():
    """Busca oficinas por nombre o descripción."""
    query = request.args.get('q', request.args.get('query'))
    results = search_offices(query)
    return jsonify({
        'results': results,
        'total': len(results),
        'query': query,
    })


@app.route('/api/maps/directions/<office_key>')
def maps_directions(office_key):
    """Genera URL de direcciones hacia una oficina usando OpenStreetMap.

    Params opcionales:
        from_lat: latitud de origen
        from_lng: longitud de origen
    """
    from_lat = request.args.get('from_lat', type=float)
    from_lng = request.args.get('from_lng', type=float)

    if from_lat is None or from_lng is None:
        office = get_office_location(office_key)
        if not office:
            return jsonify({'error': f'Oficina "{office_key}" no encontrada.'}), 404
        return jsonify({
            'office': office['name'],
            'address': office['address'],
            'map_url': f"https://www.openstreetmap.org/?mlat={office['lat']}&mlon={office['lng']}&zoom=17",
            'lat': office['lat'],
            'lng': office['lng'],
            'message': 'Proporcione from_lat y from_lng para direcciones desde su ubicación.',
        })

    result = get_directions(from_lat, from_lng, office_key)
    if not result:
        return jsonify({'error': f'Oficina "{office_key}" no encontrada.'}), 404
    return jsonify(result)


@app.route('/api/maps/nearby')
def maps_nearby():
    """Busca oficinas cercanas a una ubicación."""
    lat = request.args.get('lat', type=float)
    lng = request.args.get('lng', type=float)
    radius = request.args.get('radius', 2000, type=float)

    if lat is None or lng is None:
        return jsonify({'error': 'Se requieren parámetros lat y lng.'}), 400

    results = get_nearby_places(lat, lng, radius)
    return jsonify({
        'results': results,
        'total': len(results),
        'search_center': {'lat': lat, 'lng': lng},
        'radius': radius,
    })


@app.route('/api/maps/embed/<office_key>')
def maps_embed(office_key):
    """Retorna código HTML para embeber un mapa de OpenStreetMap."""
    zoom = request.args.get('zoom', 17, type=int)
    result = generate_map_embed(office_key, zoom)
    if not result:
        return jsonify({'error': f'Oficina "{office_key}" no encontrada.'}), 404
    return jsonify(result)


@app.route('/api/maps/geocode')
def maps_geocode():
    """Convierte una dirección a coordenadas usando Nominatim."""
    address = request.args.get('q', request.args.get('address'))
    if not address:
        return jsonify({'error': 'Se requiere parámetro q (dirección).'}), 400

    result = geocode_address(address)
    if not result:
        return jsonify({'error': 'No se encontraron coordenadas para esa dirección.'}), 404
    return jsonify(result)


@app.route('/api/maps/reverse')
def maps_reverse():
    """Convierte coordenadas a dirección usando Nominatim."""
    lat = request.args.get('lat', type=float)
    lng = request.args.get('lng', type=float)

    if lat is None or lng is None:
        return jsonify({'error': 'Se requieren parámetros lat y lng.'}), 400

    result = reverse_geocode(lat, lng)
    if not result:
        return jsonify({'error': 'No se pudo obtener la dirección.'}), 404
    return jsonify(result)


@app.route('/api/maps/overpass')
def maps_overpass():
    """Busca lugares cercanos usando Overpass API de OpenStreetMap."""
    lat = request.args.get('lat', type=float)
    lng = request.args.get('lng', type=float)
    radius = request.args.get('radius', 1000, type=int)
    query = request.args.get('q', '')

    if lat is None or lng is None:
        return jsonify({'error': 'Se requieren parámetros lat y lng.'}), 400

    results = search_nearby_osm(lat, lng, query, radius)
    return jsonify({
        'results': results,
        'total': len(results),
        'search_center': {'lat': lat, 'lng': lng},
        'radius': radius,
    })


# =====================================================================
# GLOSBLE DICTIONARY API - DICCIONARIO GRATUITO ES <-> QU
# =====================================================================

@app.route('/api/dictionary/translate', methods=['GET', 'POST'])
def dictionary_translate():
    """Traduce una palabra usando Glosbe Dictionary API.

    GET params:
        q: palabra a traducir
        from: idioma fuente (es/qu)
        to: idioma destino (qu/es)

    POST JSON:
        {"word": "...", "from": "es", "to": "qu"}
    """
    if request.method == 'POST':
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'Cuerpo JSON inválido.'}), 400
        word = data.get('word', data.get('q'))
        from_lang = data.get('from', 'es')
        to_lang = data.get('to', 'qu')
    else:
        word = request.args.get('q', request.args.get('word'))
        from_lang = request.args.get('from', 'es')
        to_lang = request.args.get('to', 'qu')

    if not word:
        return jsonify({'error': 'Se requiere parámetro q (palabra).'}), 400

    if from_lang not in LANGUAGES or to_lang not in LANGUAGES:
        return jsonify({'error': 'Idiomas no soportados. Use es o qu.'}), 400

    result = translate_word(word, from_lang, to_lang)
    if not result:
        return jsonify({
            'word': word,
            'translation': None,
            'message': f'No se encontró traducción para "{word}" de {from_lang} a {to_lang}.',
        })

    return jsonify(result)


@app.route('/api/dictionary/search')
def dictionary_search():
    """Busca palabras en el diccionario local de quechua.

    GET params:
        q: término de búsqueda
    """
    query = request.args.get('q', request.args.get('query'))
    if not query:
        return jsonify({'error': 'Se requiere parámetro q (búsqueda).'}), 400

    results = search_quechua_dictionary(query)
    return jsonify({
        'query': query,
        'results': results,
        'total': len(results),
    })


@app.route('/api/dictionary/phrases')
def dictionary_phrases():
    """Retorna frases comunes en quechua por categoría.

    GET params:
        category: common, greetings, numbers, tramites, locations, time
    """
    category = request.args.get('category', 'common')
    phrases = get_quechua_phrases(category)

    return jsonify({
        'category': category,
        'phrases': phrases,
        'total': len(phrases),
    })


@app.route('/api/dictionary/categories')
def dictionary_categories():
    """Retorna las categorías disponibles del diccionario."""
    return jsonify({
        'categories': [
            {'id': 'common', 'name': 'Frases Comunes', 'icon': '💬'},
            {'id': 'greetings', 'name': 'Saludos', 'icon': '👋'},
            {'id': 'numbers', 'name': 'Números', 'icon': '🔢'},
            {'id': 'tramites', 'name': 'Trámites', 'icon': '📋'},
            {'id': 'locations', 'name': 'Ubicaciones', 'icon': '📍'},
            {'id': 'time', 'name': 'Tiempo', 'icon': '⏰'},
        ],
    })


@app.route('/api/dictionary/learn', methods=['POST'])
def dictionary_learn():
    """Añade una nueva palabra al diccionario local.

    POST JSON:
        {"spanish": "palabra", "quechua": "traducción", "example": "ejemplo"}
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON inválido.'}), 400

    es_word = data.get('spanish', data.get('es'))
    qu_word = data.get('quechua', data.get('qu'))
    example = data.get('example', '')

    if not es_word or not qu_word:
        return jsonify({'error': 'Se requieren campos "spanish" y "quechua".'}), 400

    result = learn_quechua_word(es_word, qu_word, example)
    bitacora.registrar('glosario', idioma='qu', entendio=True, largo=len(es_word))
    return jsonify({
        'status': 'success',
        'word': result,
        'aprendidas_total': len(glosario_aprendido()),
        'message': f'Palabra "{es_word}" aprendida como "{qu_word}".',
    })


@app.route('/api/dictionary/stats')
def dictionary_stats():
    """Retorna estadísticas del diccionario local."""
    return jsonify({
        'total_words': len(QUECHUA_LOCAL_DB),
        'aprendidas_por_el_publico': len(glosario_aprendido()),
        'languages': ['es', 'qu'],
        'source': 'Base de datos local + Glosbe API',
        'categories': {
            'greetings': len([k for k in QUECHUA_LOCAL_DB if k in ['hola', 'buenos días', 'buenas tardes', 'gracias', 'por favor', 'adiós']]),
            'numbers': len([k for k in QUECHUA_LOCAL_DB if k in ['uno', 'dos', 'tres', 'cuatro', 'cinco', 'seis', 'siete', 'ocho', 'nueve', 'diez']]),
            'family': len([k for k in QUECHUA_LOCAL_DB if k in ['madre', 'padre', 'hermano', 'hermana', 'hijo', 'hija', 'esposo', 'esposa']]),
            'tramites': len([k for k in QUECHUA_LOCAL_DB if k in ['carnet', 'trámite', 'documento', 'certificado', 'constancia', 'licencia', 'permiso', 'pago', 'costo', 'precio']]),
            'locations': len([k for k in QUECHUA_LOCAL_DB if k in ['municipalidad', 'oficina', 'dirección', 'ubicación']]),
            'time': len([k for k in QUECHUA_LOCAL_DB if k in ['hoy', 'mañana', 'ayer', 'tarde', 'temprano', 'siempre', 'nunca']]),
            'questions': len([k for k in QUECHUA_LOCAL_DB if k.startswith('¿')]),
            'actions': len([k for k in QUECHUA_LOCAL_DB if k in ['ir', 'venir', 'hacer', 'buscar', 'pagar', 'esperar', 'hablar', 'entender']]),
        },
    })


# =====================================================================
# GOOGLE GEMINI API - IA GRATUITA
# =====================================================================

@app.route('/api/gemini/status')
def gemini_status():
    """Retorna el estado de Google Gemini API."""
    return jsonify(get_gemini_status())


@app.route('/api/gemini/chat', methods=['POST'])
def gemini_chat_endpoint():
    """Envía un mensaje a ChatGPT (primario) o Gemini (fallback) y retorna la respuesta.

    POST JSON:
        {"message": "¿Qué trámites hay?", "language": "es"}
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON inválido.'}), 400

    message = data.get('message', data.get('q'))
    if not message:
        return jsonify({'error': 'Se requiere campo "message".'}), 400

    language = data.get('language', data.get('lang', 'es'))
    if language not in LANGUAGES:
        language = 'es'

    context = data.get('context')

    # 1) PRIMERO: Intentar con ChatGPT (asistente primordial)
    chatgpt_response = get_ai_resp(message, language)
    if chatgpt_response and chatgpt_response != get_resp(message, language):
        return jsonify({
            'success': True,
            'response': chatgpt_response,
            'source': 'chatgpt',
            'model': CHAT_MODEL,
            'language': language,
        })

    # 2) SEGUNDO: Si ChatGPT falla, usar Gemini (fallback gratuito)
    result = gemini_chat(message, language, context)

    if result.get('success'):
        return jsonify(result)
    elif result.get('fallback'):
        # 3) TERCERO: Si ambos fallan, usar chatbot local
        local_response = get_resp(message, language)
        return jsonify({
            'success': True,
            'response': local_response,
            'source': 'local_fallback',
            'language': language,
        })
    else:
        return jsonify({'error': result.get('error', 'Error desconocido.')}), 500


@app.route('/api/gemini/translate', methods=['POST'])
def gemini_translate_endpoint():
    """Traduce texto usando Google Gemini.

    POST JSON:
        {"text": "Hola", "from": "es", "to": "qu"}
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON inválido.'}), 400

    text = data.get('text', data.get('q'))
    if not text:
        return jsonify({'error': 'Se requiere campo "text".'}), 400

    source_lang = data.get('from', 'es')
    target_lang = data.get('to', 'qu')

    if source_lang not in LANGUAGES or target_lang not in LANGUAGES:
        return jsonify({'error': 'Idiomas no soportados. Use es o qu.'}), 400

    result = gemini_translate(text, source_lang, target_lang)

    if result.get('success'):
        return jsonify(result)
    else:
        return jsonify({'error': result.get('error', 'Error de traducción.')}), 500


@app.route('/api/gemini/tutor', methods=['POST'])
def gemini_tutor_endpoint():
    """Tutor de quechua usando Google Gemini.

    POST JSON:
        {"word": "hola", "language": "es"}
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON inválido.'}), 400

    word = data.get('word', data.get('q'))
    if not word:
        return jsonify({'error': 'Se requiere campo "word".'}), 400

    language = data.get('language', 'es')
    if language not in LANGUAGES:
        language = 'es'

    result = gemini_quechua_tutor(word, language)

    if result.get('success'):
        return jsonify(result)
    else:
        return jsonify({'error': result.get('error', 'Error del tutor.')}), 500


@app.route('/api/gemini/tramite', methods=['POST'])
def gemini_tramite_endpoint():
    """Analiza un trámite usando Google Gemini.

    POST JSON:
        {"tramite": "carnet de identidad"}
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON inválido.'}), 400

    tramite = data.get('tramite', data.get('q'))
    if not tramite:
        return jsonify({'error': 'Se requiere campo "tramite".'}), 400

    result = gemini_analyze_tramite(tramite)

    if result.get('success'):
        return jsonify(result)
    else:
        return jsonify({'error': result.get('error', 'Error al analizar trámite.')}), 500


@app.route('/api/gemini/quechua', methods=['POST'])
def gemini_quechua_endpoint():
    """Traduce y explica en quechua usando Gemini.

    POST JSON:
        {"text": "Buenos días, ¿cómo estás?", "to": "qu"}
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Cuerpo JSON inválido.'}), 400

    text = data.get('text', data.get('q'))
    if not text:
        return jsonify({'error': 'Se requiere campo "text".'}), 400

    target = data.get('to', 'qu')

    prompt = f"""Traduce y explica en quechua boliviano (runasimi de Sacaba, Bolivia):

Texto: "{text}"

Proporciona:
1. Traducción al quechua
2. Pronunciación fonética
3. Ejemplo de uso
4. Notas culturales si aplica

Responde de forma breve y didáctico."""

    result = gemini_chat(prompt, target)

    if result.get('success'):
        return jsonify({
            'success': True,
            'text': text,
            'quechua': result['response'],
            'source': 'gemini',
        })
    else:
        return jsonify({'error': result.get('error', 'Error en traducción.')}), 500


@app.route('/login', methods=['GET', 'POST'])
def login():
    if session.get('usuario_id'):
        return redirect(url_for('admin_panel'))

    error = None
    usuario = ''
    if request.method == 'POST':
        usuario = (request.form.get('usuario') or '').strip()
        contrasena = request.form.get('contrasena') or request.form.get('password') or ''
        if not usuario or not contrasena:
            error = 'Todos los campos son obligatorios'
        elif not csrf_valido():
            error = 'La sesión del formulario expiró. Vuelva a intentarlo.'
        else:
            registro = autenticar(usuario, contrasena)
            if registro is None:
                error = 'Usuario o contraseña incorrectos'
            else:
                session.clear()
                session['usuario_id'] = registro['id']
                session['usuario'] = registro['usuario']
                session['nombre'] = registro['nombre']
                session['rol'] = registro['rol']
                destino = request.args.get('siguiente', '')
                if not destino.startswith('/'):
                    destino = url_for('admin_panel')
                return redirect(destino)

    return render_template('login.html', error=error, usuario=usuario)


@app.route('/logout', methods=['POST'])
def logout():
    if not csrf_valido():
        return 'Solicitud no válida', 400
    session.clear()
    return redirect(url_for('login'))


@app.route('/admin/usuarios')
@admin_required
def admin_usuarios():
    return render_template(
        'admin_usuarios.html',
        usuarios=listar_usuarios(),
        valores={'usuario': '', 'nombre': '', 'rol': ''},
        error=None,
    )


@app.route('/admin/usuarios', methods=['POST'])
@admin_required
def crear_usuario_admin():
    valores = {
        'usuario': (request.form.get('usuario') or '').strip(),
        'nombre': (request.form.get('nombre') or '').strip(),
        'rol': (request.form.get('rol') or '').strip(),
    }
    error = None
    if not csrf_valido():
        error = 'La sesión del formulario expiró. Vuelva a intentarlo.'
    else:
        registro, error = crear_usuario(request.form)
        if registro is not None:
            flash(f"Usuario {registro['usuario']} registrado correctamente", 'success')
            return redirect(url_for('admin_usuarios'), code=303)

    return render_template(
        'admin_usuarios.html',
        usuarios=listar_usuarios(),
        valores=valores,
        error=error,
    )


@app.route('/admin')
@panel_required
def admin_panel():
    fichas = tramites_data.listado()
    usuarios = listar_usuarios()
    cambios = tramites_data.overrides()
    activos = [u for u in usuarios if u.get('activo', True)]
    por_rol = {}
    for usuario in usuarios:
        por_rol[usuario.get('rol', 'ciudadano')] = por_rol.get(usuario.get('rol', 'ciudadano'), 0) + 1
    return render_template(
        'admin_panel.html',
        total_tramites=len(fichas),
        total_usuarios=len(usuarios),
        usuarios_activos=len(activos),
        por_rol=por_rol,
        total_cambios=len(cambios),
        categorias=len(tramites_data.CATEGORIES),
        recientes=fichas[:5],
        es_admin=session.get('rol') == 'administrador',
    )


@app.route('/admin/tramites')
@panel_required
def admin_tramites():
    buscar = (request.args.get('buscar') or '').strip().lower()
    fichas = tramites_data.listado()
    if buscar:
        fichas = [
            f for f in fichas
            if buscar in f['n'].lower() or buscar in f['cat'].lower()
            or buscar in ' '.join(f.get('keywords') or []).lower()
        ]
    editar = request.args.get('editar') or ''
    ficha = tramites_data.get(editar) if editar else None
    return render_template(
        'admin_tramites.html',
        tramites=fichas,
        categorias=tramites_data.CATEGORIES,
        ficha=ficha,
        cambios=tramites_data.overrides().get(editar, {}) if ficha else {},
        buscar=buscar,
        campos=tramites_data.CAMPOS_EDITABLES,
    )


@app.route('/admin/tramites/<ident>', methods=['POST'])
@panel_required
def admin_tramite_guardar(ident):
    if not csrf_valido():
        flash('La sesión del formulario expiró. Vuelva a intentarlo.', 'error')
        return redirect(url_for('admin_tramites', editar=ident), code=303)
    if request.form.get('restablecer'):
        tramites_data.guardar_override(ident, {})
        flash('Se restauraron los datos oficiales.', 'success')
        return redirect(url_for('admin_tramites', editar=ident), code=303)
    if not tramites_data.guardar_override(ident, request.form):
        flash('No encontramos ese trámite.', 'error')
        return redirect(url_for('admin_tramites'), code=303)
    detalle = tramites_data.get(ident)
    flash('Datos actualizados: ' + (detalle['n'] if detalle else ident), 'success')
    return redirect(url_for('admin_tramites', editar=ident), code=303)


@app.route('/admin/usuarios/<usuario_id>/estado', methods=['POST'])
@admin_required
def admin_usuario_estado(usuario_id):
    if not csrf_valido():
        flash('La sesión del formulario expiró. Vuelva a intentarlo.', 'error')
        return redirect(url_for('admin_usuarios'), code=303)
    if usuario_id == session.get('usuario_id'):
        flash('No puede desactivar su propia cuenta.', 'error')
        return redirect(url_for('admin_usuarios'), code=303)
    registro = buscar_por_id(usuario_id)
    if registro is None:
        flash('No encontramos ese usuario.', 'error')
        return redirect(url_for('admin_usuarios'), code=303)
    nuevo = not registro.get('activo', True)
    alternar_activo(usuario_id, nuevo)
    flash(('Usuario activado: ' if nuevo else 'Usuario desactivado: ') + registro['usuario'], 'success')
    return redirect(url_for('admin_usuarios'), code=303)


@app.route('/admin/cuenta', methods=['GET', 'POST'])
@panel_required
def admin_cuenta():
    error = None
    if request.method == 'POST':
        if not csrf_valido():
            error = 'La sesión del formulario expiró. Vuelva a intentarlo.'
        else:
            _, error = cambiar_contrasena(
                session.get('usuario_id'),
                request.form.get('actual') or '',
                request.form.get('nueva') or '',
                request.form.get('confirmar') or '',
            )
            if error is None:
                flash('Contraseña actualizada. Úsela la próxima vez que ingrese.', 'success')
                return redirect(url_for('admin_cuenta'), code=303)
    return render_template('admin_cuenta.html', error=error)


# =====================================================================
# MONITOREO
# =====================================================================

@app.route('/health')
def health():
    """Estado para el monitoreo externo. Responde 503 solo cuando el motor
    local ya no puede garantizar la atención: si cae un proveedor de IA el
    ciudadano sigue siendo atendido, y eso no es una caída del servicio."""
    estado = estado_proveedores()
    vivo = sum(1 for dato in estado.values()
               if isinstance(dato, dict) and dato.get('vivo'))
    return jsonify({
        'estado': 'ok',
        'minutos_activo': round(bitacora.minutos_activo(), 1),
        'proveedor_activo': ai_provider(),
        'proveedores_vivos': vivo,
        'atencion_garantizada': bool(estado.get('local', {}).get('vivo')),
        'consultas_24h': bitacora.resumen(1)['consultas'],
        'brecha_de_conocimiento': len(brecha_de_conocimiento()),
    }), 200


@app.route('/api/metricas')
def metricas():
    """Agregados de la bitácora: los números que alimentan los reportes de
    seguimiento. Devuelve conteos nomás, nunca textos ni identidades."""
    dias = request.args.get('dias', '7')
    try:
        dias = max(0, min(int(dias), 365))
    except ValueError:
        dias = 7
    datos = bitacora.resumen(dias)
    datos['proveedores'] = estado_proveedores()
    datos['glosario_aprendido'] = len(glosario_aprendido())
    return jsonify(datos), 200, {'Cache-Control': 'no-store'}


if __name__ == '__main__':
    run_app(open_browser=True)
