"""Provider HTTP, vision and optional STT/TTS. No PSTN dialing."""
import base64
import json
import os
import urllib.error
import urllib.request
import uuid
import hashlib
import io
import math
import wave


def request(path, payload=None, *, audio=False, raw=None, content_type='application/json', headers=None):
    prefix = 'N2A_SPEECH' if audio else 'N2A_NPC'
    base = os.environ.get(prefix + '_BASE_URL', '').rstrip('/')
    key = os.environ.get(prefix + '_API_KEY', '')
    if not base or not key:
        raise ValueError(prefix + '_BASE_URL and ' + prefix + '_API_KEY are required')
    body = raw if raw is not None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(base + '/' + path, data=body,
        headers={'Authorization': 'Bearer ' + key, 'Content-Type': content_type, 'User-Agent': 'n2a-service/1.0', **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            data = response.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                raise ValueError('Provider response exceeds 4 MiB')
            return data
    except urllib.error.HTTPError as exc:
        # Provider bodies may contain credentials or prompt content.
        raise ValueError(f'{prefix} provider returned HTTP {exc.code}') from None
    except (urllib.error.URLError, TimeoutError):
        raise ValueError(f'{prefix} provider connection failed or timed out') from None


def response_text(data):
    value = json.loads(data)
    text = value.get('output_text') or ''.join(part.get('text', '')
        for item in value.get('output', []) for part in item.get('content', []) if part.get('type') == 'output_text')
    if not text.strip():
        raise ValueError('Provider returned no final text')
    return text.strip()


def inspect_image(uri, question):
    if not uri.startswith(('data:image/jpeg;base64,', 'data:image/png;base64,')) or len(uri) > 1500000:
        raise ValueError('Photo must contain bounded embedded JPEG/PNG pixels')
    return response_text(request('responses', {
        'model': (os.environ.get('N2A_VISION_MODEL') or 'gpt-5.6-sol'),
        'input': [{'role': 'user', 'content': [
            {'type': 'input_text', 'text': '根据图片本身回答，准确抄录可见号码，不猜测不可读数字。' + question},
            {'type': 'input_image', 'image_url': uri}]}], 'max_output_tokens': 1200, 'reasoning': {'effort': 'low'}}))


def transcribe(data_url):
    if not isinstance(data_url, str) or not data_url.startswith('data:audio/') or ';base64,' not in data_url:
        raise ValueError('Provide an audio data URL, never an arbitrary remote URL')
    header, encoded = data_url.split(',', 1)
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError('Invalid audio encoding') from None
    if not data or len(data) > 4 * 1024 * 1024:
        raise ValueError('Audio must be 1–4194304 bytes')
    mime = header[5:].split(';')[0]
    extension = {'audio/wav': 'wav', 'audio/mpeg': 'mp3', 'audio/webm': 'webm', 'audio/mp4': 'm4a', 'audio/ogg': 'ogg'}.get(mime)
    if not extension:
        raise ValueError('Unsupported audio format')
    boundary = 'n2a-' + uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n'
        + (os.environ.get('N2A_STT_MODEL') or 'gpt-4o-mini-transcribe') + '\r\n'
        + f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="speech.{extension}"\r\n'
        + f'Content-Type: {mime}\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    value = json.loads(request('audio/transcriptions', audio=True, raw=body,
        content_type='multipart/form-data; boundary=' + boundary))
    return {'text': value.get('text', ''), 'source': 'audio-transcription', 'provider': 'openai-compatible'}


def synthesize_audio(text, speaker='agent', voice_name=None):
    """Phone transport requires real, duration-checked PCM WAV. Never browser/text fallback."""
    data = request('audio/speech', {'model': os.environ.get('N2A_TTS_MODEL') or 'gpt-4o-mini-tts',
        'voice': voice_name or ('alloy' if speaker == 'agent' else 'nova'), 'input': text, 'response_format': 'wav'}, audio=True)
    try:
        with wave.open(io.BytesIO(data), 'rb') as clip:
            seconds = clip.getnframes() / clip.getframerate()
            if clip.getcomptype() != 'NONE' or not 0 < seconds <= 45:
                raise ValueError('Phone WAV must contain 0–45 seconds of PCM audio')
    except (wave.Error, EOFError, ZeroDivisionError):
        raise ValueError('TTS did not return a valid PCM WAV file') from None
    return {'provider': 'openai-compatible', 'mimeType': 'audio/wav', 'aiGenerated': True,
            'dataUrl': 'data:audio/wav;base64,' + base64.b64encode(data).decode(),
            'durationMs': math.ceil(seconds * 1000), 'sha256': hashlib.sha256(data).hexdigest()}
