"""asistente/medios.py - Fotos y audios que llegan por Telegram: qué se acepta, con qué tamaño y qué son de verdad.

El tipo lo dicen los primeros bytes del archivo, no Telegram ni la extensión: un archivo que dice ser foto y es otra cosa se rechaza.
Nada se guarda: el bot descarga los bytes, el modelo los lee en ese turno y se descartan.
"""

MAX_BYTES = 5 * 1024 * 1024   # por foto: tope de memoria y de costo del modelo
MAX_BYTES_AUDIO = 3 * 1024 * 1024   # un audio de 90 s cabe de sobra (WAV mono de 16 kHz: ~3 MB); más es un audio más largo de lo permitido
MAX_AUDIO_SEG = 90            # duración máxima de una nota de voz o un audio

NO_ENTIENDE = "Por ahora solo entiendo texto, fotos y notas de voz."


class Rechazo(Exception):
    """El archivo no se acepta. El mensaje es para la persona: sin datos del archivo ni del error."""


def _entero(valor):
    return valor if isinstance(valor, int) and not isinstance(valor, bool) and valor >= 0 else None


def elegir(mensaje):
    """Qué archivo trae el mensaje de Telegram: {"tipo": "foto"|"audio", "file_id": str} o None si no trae. Lanza `Rechazo`."""
    if mensaje.get("photo"):
        fotos = [f for f in mensaje["photo"] if isinstance(f, dict) and isinstance(f.get("file_id"), str)]
        # Telegram da la misma foto en varios tamaños, de menor a mayor: se usa la más grande que cabe
        cabe = [f for f in fotos if (_entero(f.get("file_size")) or 0) <= MAX_BYTES]
        if not cabe:
            raise Rechazo("Esa foto es demasiado grande. Mándala más pequeña (máximo 5 MB).")
        return {"tipo": "foto", "file_id": cabe[-1]["file_id"]}
    for clave in ("voice", "audio"):
        audio = mensaje.get(clave)
        if isinstance(audio, dict):
            if not isinstance(audio.get("file_id"), str):
                raise Rechazo(NO_ENTIENDE)
            if (_entero(audio.get("duration")) or 0) > MAX_AUDIO_SEG:
                raise Rechazo(f"Ese audio es muy largo. Mándalo de máximo {MAX_AUDIO_SEG} segundos.")
            if (_entero(audio.get("file_size")) or 0) > MAX_BYTES_AUDIO:
                raise Rechazo("Ese audio pesa demasiado (máximo 3 MB).")
            return {"tipo": "audio", "file_id": audio["file_id"]}
    documento = mensaje.get("document")
    if isinstance(documento, dict):
        if str(documento.get("mime_type") or "").lower() not in ("image/jpeg", "image/png", "image/webp") or not isinstance(documento.get("file_id"), str):
            raise Rechazo("Solo puedo leer fotos (JPG, PNG o WEBP) y audios. Ese archivo no.")
        if (_entero(documento.get("file_size")) or 0) > MAX_BYTES:
            raise Rechazo("Esa imagen es demasiado grande. Mándala más pequeña (máximo 5 MB).")
        return {"tipo": "foto", "file_id": documento["file_id"]}
    if any(mensaje.get(k) for k in ("video", "video_note", "animation", "sticker", "contact", "location", "poll")):
        raise Rechazo(NO_ENTIENDE)
    return None


FORMATO_NO_RECONOCIDO = "No reconozco ese formato. Acepto fotos (JPG, PNG, WEBP) y audios (OGG, MP3, WAV, FLAC)."


def clasificar(datos):
    """`("foto"|"audio", mime)` de unos bytes ya descargados, comprobando formato y tamaño. Lanza `Rechazo` con un texto para la persona."""
    real = tipo_real(datos) if isinstance(datos, (bytes, bytearray)) else None
    if real is None:
        raise Rechazo(FORMATO_NO_RECONOCIDO)
    if real[0] == "audio" and len(datos) > MAX_BYTES_AUDIO:
        raise Rechazo("Ese audio pesa demasiado (máximo 3 MB).")
    if real[1] == "audio/wav":
        _revisar_wav(datos)
    elif real[1] == "audio/ogg":
        _revisar_ogg(datos)
    elif real[1] == "audio/flac":
        _revisar_flac(datos)
    elif real[1] == "audio/mp3":
        _revisar_mp3(datos)
    if real[0] == "foto" and len(datos) > MAX_BYTES:
        raise Rechazo("Esa foto es demasiado grande. Mándala más pequeña (máximo 5 MB).")
    return real


def _revisar_wav(datos):
    """Un WAV de 90 s o menos, sin comprimir (PCM). Los otros formatos se acotan por peso; aquí la cabecera dice cuánto dura de verdad,
    así que no se acepta una que mienta (ni tasas o profundidades que metan horas de audio en 3 MB)."""
    import struct
    pos, tasa, canales, bits, formato = 12, 0, 0, 0, 0
    while pos + 8 <= len(datos):
        trozo, largo = datos[pos:pos + 4], struct.unpack("<I", datos[pos + 4:pos + 8])[0]
        if trozo == b"fmt " and largo >= 16 and pos + 24 <= len(datos):
            formato, canales, tasa, _, _, bits = struct.unpack("<HHIIHH", datos[pos + 8:pos + 24])
        elif trozo == b"data":
            if formato != 1 or not canales or not tasa or bits not in (8, 16, 24, 32):
                break
            muestras = min(largo, len(datos) - pos - 8) // (canales * bits // 8)
            if muestras / tasa > MAX_AUDIO_SEG + 1:
                raise Rechazo(f"Ese audio es muy largo. Mándalo de máximo {MAX_AUDIO_SEG} segundos.")
            return
        pos += 8 + largo + (largo & 1)
    raise Rechazo(FORMATO_NO_RECONOCIDO)


def _demasiado_largo():
    return Rechazo(f"Ese audio es muy largo. Mándalo de máximo {MAX_AUDIO_SEG} segundos.")


def _revisar_ogg(datos):
    """OGG (Opus o Vorbis): la duración la dice el «granule position» de la última página dividido entre la tasa de muestreo. Si no se puede medir, se rechaza:
    en 3 MB caben más de una hora de Opus a baja tasa, y cada segundo de audio cuesta tokens al modelo."""
    import struct
    primera = datos[:300]
    if b"OpusHead" in primera:
        tasa, previo = 48000, 0
        i = primera.index(b"OpusHead")
        if len(primera) >= i + 12:
            previo = struct.unpack("<H", primera[i + 10:i + 12])[0]
    elif b"\x01vorbis" in primera:
        i = primera.index(b"\x01vorbis")
        if len(primera) < i + 16:
            raise Rechazo(FORMATO_NO_RECONOCIDO)
        tasa, previo = struct.unpack("<I", primera[i + 12:i + 16])[0], 0
    else:
        raise Rechazo(FORMATO_NO_RECONOCIDO)
    # El mayor «granule position» de TODAS las páginas: una página falsa añadida al final (con granule en 0) no esconde la duración real
    granule, pos, paginas = -1, datos.find(b"OggS"), 0
    while pos >= 0 and pos + 14 <= len(datos) and paginas < 200_000:
        granule = max(granule, struct.unpack("<q", datos[pos + 6:pos + 14])[0])
        pos, paginas = datos.find(b"OggS", pos + 4), paginas + 1
    if not tasa or granule <= previo:   # ninguna página trae la posición final: no se puede medir
        raise Rechazo(FORMATO_NO_RECONOCIDO)
    if (granule - previo) / tasa > MAX_AUDIO_SEG + 1:
        raise _demasiado_largo()


def _revisar_flac(datos):
    """FLAC: el bloque STREAMINFO trae la tasa de muestreo y el total de muestras. Sin total (0 = desconocido) no se puede saber cuánto dura: se rechaza."""
    if len(datos) < 42 or datos[4] & 0x7F != 0:
        raise Rechazo(FORMATO_NO_RECONOCIDO)
    bloque = int.from_bytes(datos[18:26], "big")   # tasa (20 bits) | canales-1 (3) | bits-1 (5) | total de muestras (36)
    tasa, total = (bloque >> 44) & 0xFFFFF, bloque & 0xFFFFFFFFF
    if not tasa or not total:
        raise Rechazo(FORMATO_NO_RECONOCIDO)
    if total / tasa > MAX_AUDIO_SEG + 1:
        raise _demasiado_largo()


_TASAS_MP3 = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}   # versión MPEG (bits 3-4 de la cabecera) -> tasas
_BITRATES_MP3_V1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_BITRATES_MP3_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)


def _revisar_mp3(datos):
    """MP3 (capa III): se recorren las tramas sumando su duración. Una trama que no se entiende corta el recorrido y se rechaza si ya sumó de más o no reconoció nada."""
    pos = 0
    if datos[:3] == b"ID3" and len(datos) >= 10:
        pos = 10 + ((datos[6] & 0x7F) << 21 | (datos[7] & 0x7F) << 14 | (datos[8] & 0x7F) << 7 | (datos[9] & 0x7F))
    segundos, tramas = 0.0, 0
    while pos + 4 <= len(datos):
        h = datos[pos:pos + 4]
        if h[0] != 0xFF or h[1] & 0xE0 != 0xE0:
            if tramas == 0 and pos < 100_000:
                pos += 1   # antes de la primera trama se busca la sincronía
                continue
            break          # después, lo que no es una trama corta el recorrido (y si queda mucho sin medir, se rechaza abajo)
        version, capa = (h[1] >> 3) & 3, (h[1] >> 1) & 3
        tasa_i, bitrate_i, relleno = (h[2] >> 2) & 3, (h[2] >> 4) & 15, (h[2] >> 1) & 1
        if version == 1 or capa != 1 or tasa_i == 3 or bitrate_i in (0, 15):
            break   # una trama que no se entiende corta el recorrido; abajo se rechaza si quedó mucho archivo sin medir
        tasa = _TASAS_MP3[version][tasa_i]
        kbps = (_BITRATES_MP3_V1 if version == 3 else _BITRATES_MP3_V2)[bitrate_i]
        muestras = 1152 if version == 3 else 576
        largo = (144 if version == 3 else 72) * kbps * 1000 // tasa + relleno
        if largo < 4:
            break
        segundos += muestras / tasa
        tramas += 1
        pos += largo
        if segundos > MAX_AUDIO_SEG + 1:
            raise _demasiado_largo()
    # Una trama de basura entre el audio no puede esconder el resto: solo se admite una cola corta sin medir (etiquetas ID3v1 de 128 bytes, APE)
    if tramas == 0 or (pos < len(datos) and len(datos) - pos > 4096):
        raise Rechazo(FORMATO_NO_RECONOCIDO)


def tipo_real(datos):
    """(`"foto"` o `"audio"`, mime) según los primeros bytes, o None si no es un formato que se acepte."""
    if datos[:3] == b"\xff\xd8\xff":
        return "foto", "image/jpeg"
    if datos[:8] == b"\x89PNG\r\n\x1a\n":
        return "foto", "image/png"
    if datos[:4] == b"RIFF" and datos[8:12] == b"WEBP":
        return "foto", "image/webp"
    if datos[:4] == b"RIFF" and datos[8:12] == b"WAVE":
        return "audio", "audio/wav"
    if datos[:4] == b"OggS":
        return "audio", "audio/ogg"
    if datos[:4] == b"fLaC":
        return "audio", "audio/flac"
    if datos[:3] == b"ID3" or (len(datos) > 1 and datos[0] == 0xFF and datos[1] & 0xE0 == 0xE0):
        return "audio", "audio/mp3"
    return None
