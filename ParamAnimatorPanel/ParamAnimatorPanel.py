"""Parameter Animator Panel - a Fusion add-in.

UTILITIES > ADD-INS > "Parameter Animator" opens a palette docked on the right. It lists
the design's User Parameters; starring one adds it to Fusion's own Favorites
(the same star as in Change Parameters). Every favorite gets a keyframe track
(time in seconds, value, easing). From the palette you can scrub a preview,
play the animation in the viewport, or render it to PNG frames (plus an MP4
when ffmpeg is available).

Model changes never happen inside the palette's HTML event: they are queued
and run from a custom event, so the palette call returns at once.
"""

import csv
import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import traceback

import adsk.core
import adsk.fusion

APP_NAME = 'Parameter Animator'
CMD_ID = 'ParamAnimatorPanel_Show'
PALETTE_ID = 'ParamAnimatorPanel_Palette'
JOB_EVENT_ID = 'ParamAnimatorPanel_Job'
WORKSPACE_ID = 'FusionSolidEnvironment'
PANEL_ID = 'SolidScriptsAddinsPanel'

ADDIN_DIR = os.path.dirname(os.path.abspath(__file__))
RESOURCES = os.path.join(ADDIN_DIR, 'resources', 'animate')
HTML_PATH = os.path.join(ADDIN_DIR, 'palette.html').replace('\\', '/')

EASES = ('linear', 'smoothstep', 'smootherstep', 'ease_in_out_cubic', 'hold')
ORBIT_EASES = ('linear', 'smoothstep', 'smootherstep', 'ease_in_out_cubic')
AXES = {
    'x': (1.0, 0.0, 0.0), 'y': (0.0, 1.0, 0.0), 'z': (0.0, 0.0, 1.0),
    '-x': (-1.0, 0.0, 0.0), '-y': (0.0, -1.0, 0.0), '-z': (0.0, 0.0, -1.0),
}

DEFAULT_SETTINGS = {
    'duration': 6.0,
    'fps': 30,
    'width': 1920,
    'height': 1080,
    'antiAlias': True,
    'camera': 'keep',          # 'keep' current view, or 'fit' once at start
    'padding': 1.15,
    'orbitTurns': 0.0,
    'orbitAxis': 'z',
    'orbitEasing': 'smootherstep',
    'orbitCenter': 'model',    # 'model' centre or current 'view' target
    'outputParent': '',
    'name': 'animation',
    'restoreAfter': True,
    'makeVideo': True,
    'makeGif': True,
    'gifFps': 12,              # GIF is usually lighter than the MP4
    'gifWidth': 640,           # height follows the aspect ratio
    'gifColors': 128,          # 2-256, fewer = smaller file
    'ffmpegPath': '',
    'stopOnError': True,
    'bgMode': 'viewport',      # 'viewport' as Fusion shows it, or a solid 'color'
    'bgColor': '#000000',
    'modelMode': 'original',   # 'original' appearance, or 'override' while rendering
    'modelColor': '#e6e6e6',
    'modelFinish': 'matte',    # key of MODEL_FINISHES
    'showLabels': True,        # burn "name = value" labels into the MP4/GIF
    'labelPos': 'tl',          # one of LABEL_POSITIONS
    'labelSize': 100,          # % of the default size (3.4% of the video height)
}

# vertical (t/m/b) + horizontal (l/c/r) anchor of the label block
LABEL_POSITIONS = ('tl', 'tc', 'tr', 'ml', 'mc', 'mr', 'bl', 'bc', 'br')
LABEL_FONT = 'label_font.ttf'      # copied next to the frames (no path escaping)
LABEL_CMDS = 'labels_sendcmd.txt'

# Library appearance used as the base for the temporary model look, and the
# colour property that gets tinted.
MODEL_FINISHES = {
    'matte': ('Plastic - Matte (White)', 'opaque_albedo'),
    'glossy': ('Paint - Enamel Glossy (White)', 'opaque_albedo'),
    'metal': ('Aluminum - Satin', 'metal_f0'),
}

_app = None
_ui = None
_handlers = []
_job_event = None
_job = None            # the queued model job: {'op': ..., 'setup': ..., 'time': ...}
_busy = False
_originals = {}        # parameter name -> expression before we touched it
_originals_doc = None  # document key the originals belong to


class AnimationError(Exception):
    pass


# ----------------------------------------------------------------------------
# Pure helpers (no Fusion calls) - kept separate so they can be unit tested
# ----------------------------------------------------------------------------

def ease(mode, t):
    t = max(0.0, min(1.0, t))
    if mode == 'linear':
        return t
    if mode == 'smoothstep':
        return t * t * (3.0 - 2.0 * t)
    if mode == 'smootherstep':
        return t * t * t * (t * (t * 6.0 - 15.0) + 10.0)
    if mode == 'ease_in_out_cubic':
        return 4.0 * t ** 3 if t < 0.5 else 1.0 - (-2.0 * t + 2.0) ** 3 / 2.0
    if mode == 'hold':
        return 0.0 if t < 1.0 else 1.0
    raise AnimationError('Unknown easing: {}'.format(mode))


def value_at(keyframes, frame):
    """Interpolate sorted keyframes ({'frame', 'internal', 'ease'}) at a
    (possibly fractional) frame. The ease of a keyframe shapes the segment
    that starts at it."""
    if frame <= keyframes[0]['frame']:
        return keyframes[0]['internal']
    if frame >= keyframes[-1]['frame']:
        return keyframes[-1]['internal']
    for left, right in zip(keyframes, keyframes[1:]):
        if left['frame'] <= frame <= right['frame']:
            span = float(right['frame'] - left['frame'])
            amount = ease(left['ease'], (frame - left['frame']) / span)
            return left['internal'] + (right['internal'] - left['internal']) * amount
    return keyframes[-1]['internal']


def frame_count_for(duration, fps):
    return max(2, int(round(duration * fps)))


def time_to_frame(t, duration, frame_count):
    if duration <= 0:
        return 0
    return int(round(max(0.0, min(duration, t)) / duration * (frame_count - 1)))


def _num(value, default, minimum=None, maximum=None, cast=float):
    try:
        result = cast(value)
        if isinstance(result, float) and (math.isnan(result) or math.isinf(result)):
            raise ValueError
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def normalize_settings(raw):
    raw = raw or {}
    s = dict(DEFAULT_SETTINGS)
    s.update({k: v for k, v in raw.items() if k in DEFAULT_SETTINGS})
    s['duration'] = _num(s['duration'], 6.0, 0.1, 3600.0)
    s['fps'] = _num(s['fps'], 30, 1, 120, int)
    s['width'] = _num(s['width'], 1920, 16, 8192, int)
    s['height'] = _num(s['height'], 1080, 16, 8192, int)
    s['gifFps'] = _num(s['gifFps'], 12, 1, 50, int)
    s['gifWidth'] = _num(s['gifWidth'], 640, 16, 8192, int)
    s['gifColors'] = _num(s['gifColors'], 128, 2, 256, int)
    s['padding'] = _num(s['padding'], 1.15, 1.0, 5.0)
    s['orbitTurns'] = _num(s['orbitTurns'], 0.0, -20.0, 20.0)
    if s['orbitAxis'] not in AXES:
        s['orbitAxis'] = 'z'
    if s['orbitEasing'] not in ORBIT_EASES:
        s['orbitEasing'] = 'smootherstep'
    if s['camera'] not in ('keep', 'fit'):
        s['camera'] = 'keep'
    if s['orbitCenter'] not in ('model', 'view'):
        s['orbitCenter'] = 'model'
    for key in ('antiAlias', 'restoreAfter', 'makeVideo', 'makeGif', 'stopOnError', 'showLabels'):
        s[key] = bool(s[key])
    s['name'] = str(s['name'] or 'animation').strip() or 'animation'
    s['outputParent'] = str(s['outputParent'] or '').strip()
    s['ffmpegPath'] = str(s['ffmpegPath'] or '').strip()
    if s['bgMode'] not in ('viewport', 'color'):
        s['bgMode'] = 'viewport'
    if s['modelMode'] not in ('original', 'override'):
        s['modelMode'] = 'original'
    s['labelSize'] = _num(s['labelSize'], 100, 25, 400, int)
    if s['labelPos'] not in LABEL_POSITIONS:
        s['labelPos'] = 'tl'
    if s['modelFinish'] not in MODEL_FINISHES:
        s['modelFinish'] = 'matte'
    s['bgColor'] = hex_color(s['bgColor'], '#000000')
    s['modelColor'] = hex_color(s['modelColor'], '#e6e6e6')
    return s


def hex_color(value, default):
    value = str(value or '').strip().lower()
    if not value.startswith('#'):
        value = '#' + value
    return value if re.fullmatch(r'#[0-9a-f]{6}', value) else default


def rgb(value):
    value = hex_color(value, '#000000')
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


def _bg_source(settings):
    """Extra lavfi input + overlay prefix when frames are flattened onto a colour."""
    if settings['bgMode'] != 'color':
        return [], ''
    source = 'color=c=0x{}:s={}x{}:r={}'.format(settings['bgColor'][1:], settings['width'],
                                               settings['height'], settings['fps'])
    return ['-f', 'lavfi', '-i', source], '[1][0]overlay=shortest=1,'


def label_text(name, value):
    """sendcmd/drawtext-safe 'name = value' (only plain characters survive)."""
    clean = lambda v: re.sub(r"[^\w .\-+()/°*]", '', str(v)).strip()
    return '{} \\= {}'.format(clean(name), clean(value))


def label_commands(settings, rows):
    """rows: per frame, a list of 'name = value' strings -> sendcmd file text."""
    lines, last = [], {}
    for frame, texts in enumerate(rows):
        t = frame / float(settings['fps'])
        for i, text in enumerate(texts):
            if last.get(i) != text:
                lines.append("{:.4f} drawtext@lbl{} reinit 'text={}';".format(t, i, text))
                last[i] = text
    return '\n'.join(lines) + '\n'


def label_filters(settings, count):
    """drawtext chain (ends with ',') for `count` stacked label lines, or ''."""
    if not settings['showLabels'] or count <= 0:
        return ''
    h = settings['height']
    size = max(8, int(round(h * 0.034 * settings['labelSize'] / 100.0)))
    margin = max(10, int(round(h * 0.03)))
    line = int(round(size * 1.6))
    vert, horiz = settings['labelPos'][0], settings['labelPos'][1]
    x = {'l': str(margin), 'c': '(w-text_w)/2', 'r': 'w-text_w-{}'.format(margin)}[horiz]
    top = {'t': str(margin), 'm': '(h-{})/2'.format(count * line),
           'b': 'h-{}'.format(margin + count * line)}[vert]
    parts = ['sendcmd=f={}'.format(LABEL_CMDS)]
    for i in range(count):
        parts.append(('drawtext@lbl{i}=text=_:fontfile={font}:fontsize={size}:fontcolor=white:'
                      'box=1:boxcolor=black@0.45:boxborderw={pad}:x={x}:y={top}+{off}').format(
                          i=i, font=LABEL_FONT, size=size, pad=max(4, size // 4), x=x, top=top,
                          off=i * line))
    return ','.join(parts) + ','


def mp4_ffmpeg_args(settings, pattern, out, labels=0):
    extra, prefix = _bg_source(settings)
    prefix += label_filters(settings, labels)
    pad_color = settings['bgColor'].replace('#', '0x') if extra else 'black'
    graph = prefix + 'pad=ceil(iw/2)*2:ceil(ih/2)*2:color={},format=yuv420p'.format(pad_color)
    return (['-y', '-framerate', str(settings['fps']), '-i', pattern] + extra +
            ['-filter_complex', graph, '-c:v', 'libx264', '-crf', '18',
             '-movflags', '+faststart', out])


def safe_name(value):
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', '_', str(value)).strip('._')
    return cleaned or 'animation'


def gif_ffmpeg_args(settings, pattern, out, labels=0):
    """ffmpeg arguments for a palette-optimised GIF at its own fps/size/colours."""
    fps = min(settings['gifFps'], settings['fps'])
    width = min(settings['gifWidth'], settings['width'])
    extra, prefix = _bg_source(settings)
    prefix += label_filters(settings, labels)
    graph = prefix + ('fps={fps},scale={w}:-2:flags=lanczos,split[a][b];'
             '[a]palettegen=max_colors={c}:stats_mode=diff[p];'
             '[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle').format(
                 fps=fps, w=width, c=settings['gifColors'])
    return (['-y', '-framerate', str(settings['fps']), '-i', pattern] + extra +
            ['-filter_complex', graph, '-loop', '0', out])


def plan_tracks(setup, evaluate):
    """Turn the palette's setup into frame-based keyframes.

    evaluate(name, expression) -> internal value, raising AnimationError when
    the parameter or expression is not usable. Returns (settings, frame_count,
    tracks) where every track is {'name', 'keyframes'} with keyframes sorted.
    """
    settings = normalize_settings(setup.get('settings'))
    duration = settings['duration']
    frame_count = frame_count_for(duration, settings['fps'])
    tracks = []
    for raw in setup.get('tracks') or []:
        if not raw.get('enabled', True):
            continue
        name = raw.get('name') or ''
        keyframes = []
        seen = {}
        for index, kf in enumerate(raw.get('keyframes') or []):
            try:
                t = float(kf.get('t'))
            except (TypeError, ValueError):
                raise AnimationError('"{}" keyframe {}: time is not a number.'.format(name, index + 1))
            if t < 0 or t > duration + 1e-9:
                raise AnimationError('"{}" keyframe {}: time {}s is outside 0–{}s.'.format(
                    name, index + 1, t, duration))
            frame = time_to_frame(t, duration, frame_count)
            if frame in seen:
                raise AnimationError('"{}" keyframes {} and {} land on the same frame; space them apart.'.format(
                    name, seen[frame] + 1, index + 1))
            seen[frame] = index
            expression = str(kf.get('value', '')).strip()
            if not expression:
                raise AnimationError('"{}" keyframe {} has no value.'.format(name, index + 1))
            mode = kf.get('ease') or 'smoothstep'
            if mode not in EASES:
                mode = 'smoothstep'
            keyframes.append({
                'frame': frame, 't': t, 'value': expression, 'ease': mode,
                'internal': evaluate(name, expression),
            })
        if not keyframes:
            raise AnimationError('"{}" needs at least one keyframe.'.format(name))
        if len({' '.join(k['value'].split()) for k in keyframes}) == 1:
            # Nothing changes: leave the parameter alone so an expression
            # such as "2 * Distance_mid" keeps following its driver.
            continue
        keyframes.sort(key=lambda k: k['frame'])
        tracks.append({'name': name, 'keyframes': keyframes})
    if not tracks:
        raise AnimationError('Nothing to animate: favorite and enable a parameter, then give its keyframes different values.')
    return settings, frame_count, tracks


# ----------------------------------------------------------------------------
# Storage (per document, outside the design so starring nothing dirties it)
# ----------------------------------------------------------------------------

def _store_path():
    base = os.environ.get('APPDATA') or os.path.expanduser('~')
    return os.path.join(base, 'ParamAnimatorPanel', 'setups.json')


def _load_store():
    try:
        with open(_store_path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
            if isinstance(data, dict):
                data.setdefault('docs', {})
                return data
    except (OSError, ValueError):
        pass
    return {'docs': {}, 'lastSettings': {}}


def _save_store(data):
    path = _store_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _default_output_parent():
    for candidate in (os.path.join(os.path.expanduser('~'), 'Desktop'),
                      os.path.expanduser('~')):
        if os.path.isdir(candidate):
            return candidate
    return os.path.expanduser('~')


# ----------------------------------------------------------------------------
# Fusion helpers
# ----------------------------------------------------------------------------

def _design():
    return adsk.fusion.Design.cast(_app.activeProduct) if _app else None


def _doc_key():
    doc = _app.activeDocument if _app else None
    if not doc:
        return None
    try:
        data_file = doc.dataFile
        if data_file:
            return data_file.id
    except Exception:
        pass
    return 'unsaved:' + doc.name


def _is_text(param):
    try:
        return param.valueType == adsk.fusion.ParameterValueTypes.TextParameterValueType
    except AttributeError:
        return False


def _param_list(design):
    result = []
    params = design.userParameters
    for i in range(params.count):
        p = params.item(i)
        is_text = _is_text(p)
        result.append({
            'name': p.name,
            'expression': p.expression,
            'unit': p.unit or '',
            'comment': p.comment or '',
            'isFavorite': bool(p.isFavorite),
            'isText': is_text,
            'value': None if is_text else p.value,
            'touched': p.name in _originals and _originals_doc == _doc_key(),
        })
    return result


def _evaluator(design):
    units = design.unitsManager

    def evaluate(name, expression):
        param = design.userParameters.itemByName(name)
        if not param:
            raise AnimationError('User parameter "{}" not found (names are case-sensitive).'.format(name))
        if _is_text(param):
            raise AnimationError('"{}" is a text parameter and cannot be animated.'.format(name))
        unit = param.unit or ''
        if not units.isValidExpression(expression, unit):
            raise AnimationError('"{}": invalid value "{}" (unit: {}).'.format(
                name, expression, unit or 'unitless'))
        return units.evaluateExpression(expression, unit)
    return evaluate


def _remember(design, tracks):
    global _originals_doc
    key = _doc_key()
    if _originals_doc != key:
        _originals.clear()
        _originals_doc = key
    for track in tracks:
        if track['name'] not in _originals:
            _originals[track['name']] = design.userParameters.itemByName(track['name']).expression


def _restore_originals(design):
    global _originals_doc
    if not _originals or _originals_doc != _doc_key():
        _originals.clear()
        return 0
    count = 0
    for name, expression in list(_originals.items()):
        param = design.userParameters.itemByName(name)
        if param and param.expression != expression:
            param.expression = expression
            count += 1
    _originals.clear()
    _originals_doc = None
    design.computeAll()
    return count


def _apply(design, tracks, frame):
    for track in tracks:
        param = design.userParameters.itemByName(track['name'])
        param.value = value_at(track['keyframes'], frame)


def _timeline_errors(design):
    errors = []
    timeline = design.timeline
    for i in range(timeline.count):
        try:
            item = timeline.item(i)
            if item.healthState == adsk.fusion.FeatureHealthStates.ErrorFeatureHealthState:
                errors.append('Timeline item {}: {}'.format(i + 1, item.errorOrWarningMessage or 'unknown error'))
        except Exception:
            continue
    return errors


def _compute(design, frame, settings):
    design.computeAll()
    if settings['stopOnError']:
        errors = _timeline_errors(design)
        if errors:
            raise AnimationError('Model failed at frame {} (a value may be outside what the model can handle):\n{}'.format(
                frame, '\n'.join(errors[:5])))


def _model_center(design):
    box = design.rootComponent.boundingBox
    if not box:
        raise AnimationError('The model has no bounding box, so there is no orbit center.')
    return adsk.core.Point3D.create((box.minPoint.x + box.maxPoint.x) / 2,
                                    (box.minPoint.y + box.maxPoint.y) / 2,
                                    (box.minPoint.z + box.maxPoint.z) / 2)


def _label_font_source():
    windir = os.environ.get('WINDIR', r'C:\Windows')
    for name in ('segoeui.ttf', 'arial.ttf', 'calibri.ttf'):
        path = os.path.join(windir, 'Fonts', name)
        if os.path.isfile(path):
            return path
    for path in ('/System/Library/Fonts/Supplemental/Arial.ttf', '/Library/Fonts/Arial.ttf',
                 '/System/Library/Fonts/Helvetica.ttc'):
        if os.path.isfile(path):
            return path
    raise AnimationError('No font found for labels.')


def _find_ffmpeg(settings):
    custom = settings.get('ffmpegPath')
    if custom and os.path.isfile(custom):
        return custom
    found = shutil.which('ffmpeg')
    if found:
        return found
    if sys.platform == 'win32':
        # winget installs ffmpeg here without always updating Fusion's PATH.
        root = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Microsoft', 'WinGet', 'Packages')
        if os.path.isdir(root):
            for dirpath, _dirs, files in os.walk(root):
                if 'ffmpeg.exe' in files:
                    return os.path.join(dirpath, 'ffmpeg.exe')
    return None


# ----------------------------------------------------------------------------
# Palette messaging
# ----------------------------------------------------------------------------

def _palette():
    return _ui.palettes.itemById(PALETTE_ID) if _ui else None


def _set_palette_visible(visible):
    """Hidden while the model recomputes: clicking a palette mid-compute crashed Fusion."""
    palette = _palette()
    if palette and palette.isVisible != visible:
        try:
            palette.isVisible = visible
            adsk.doEvents()
        except Exception:
            pass


def _send(action, payload):
    palette = _palette()
    if palette:
        try:
            palette.sendInfoToHTML(action, json.dumps(payload, ensure_ascii=False))
        except Exception:
            pass


def _status(text, kind='info', **extra):
    payload = {'text': text, 'kind': kind}
    payload.update(extra)
    _send('status', payload)


def _state():
    design = _design()
    if not design:
        return {'ok': False, 'error': 'Open a design in the DESIGN workspace.'}
    key = _doc_key()
    store = _load_store()
    setup = store['docs'].get(key) or {}
    settings = dict(store.get('lastSettings') or {})
    settings.update(setup.get('settings') or {})
    settings = normalize_settings(settings)
    if not settings['outputParent']:
        settings['outputParent'] = _default_output_parent()
    return {
        'ok': True,
        'doc': _app.activeDocument.name,
        'docKey': key,
        'params': _param_list(design),
        'setup': {'settings': settings, 'tracks': setup.get('tracks') or {}},
        'busy': _busy,
        'ffmpeg': bool(_find_ffmpeg(settings)),
        'touched': bool(_originals) and _originals_doc == key,
    }


def _handle_html(action, data):
    if action == 'getState':
        return _state()

    if action == 'setFavorite':
        design = _design()
        param = design.userParameters.itemByName(data.get('name', '')) if design else None
        if not param:
            return {'ok': False, 'error': 'Parameter not found.'}
        param.isFavorite = bool(data.get('fav'))
        return {'ok': True}

    if action == 'saveSetup':
        key = _doc_key()
        if not key:
            return {'ok': False}
        store = _load_store()
        setup = data.get('setup') or {}
        store['docs'][key] = setup
        store['lastSettings'] = setup.get('settings') or {}
        _save_store(store)
        return {'ok': True}

    if action == 'browseFolder':
        dialog = _ui.createFolderDialog()
        dialog.title = 'Choose output folder'
        if data.get('current') and os.path.isdir(data['current']):
            dialog.initialDirectory = data['current']
        if dialog.showDialog() == adsk.core.DialogResults.DialogOK:
            return {'ok': True, 'path': dialog.folder}
        return {'ok': False}

    if action == 'openPath':
        path = data.get('path', '')
        if path and os.path.exists(path):
            if sys.platform == 'win32':
                os.startfile(path)
            else:
                subprocess.Popen(['open', path])
            return {'ok': True}
        return {'ok': False, 'error': 'Path does not exist.'}

    if action in ('preview', 'play', 'generate', 'restore'):
        if _busy and action != 'preview':
            return {'ok': False, 'error': 'Still working on the previous task.'}
        _queue_job(action, data)
        return {'ok': True}

    return {'ok': False, 'error': 'Unknown action: {}'.format(action)}


def _queue_job(op, data):
    global _job
    already_pending = _job is not None
    _job = {'op': op, 'setup': data.get('setup') or {}, 'time': data.get('time', 0.0)}
    if not already_pending:
        _app.fireCustomEvent(JOB_EVENT_ID, op)


# ----------------------------------------------------------------------------
# Jobs (run from the custom event, on Fusion's main thread)
# ----------------------------------------------------------------------------

def _run_job():
    global _job, _busy
    job, _job = _job, None
    if not job or _busy:
        return
    design = _design()
    if not design:
        _status('Open a design first.', 'error')
        return
    op = job['op']
    try:
        if op == 'restore':
            count = _restore_originals(design)
            _status('Restored {} parameter(s) to their original expressions.'.format(count) if count else 'The model is already in its original state.',
                    'ok', touched=False)
            return
        settings, frame_count, tracks = plan_tracks(job['setup'], _evaluator(design))
        if op == 'preview':
            duration = settings['duration']
            t = max(0.0, min(duration, float(job.get('time') or 0.0)))
            _remember(design, tracks)
            _apply(design, tracks, t / duration * (frame_count - 1))
            design.computeAll()
            _app.activeViewport.refresh()
            _status('Preview {:.2f}s'.format(t), 'info', touched=True)
            return
        _busy = True
        _send('busy', {'busy': True})
        _set_palette_visible(False)
        if op == 'play':
            _play(design, settings, frame_count, tracks)
        else:
            _capture(design, settings, frame_count, tracks)
    except AnimationError as e:
        _status(str(e), 'error', touched=bool(_originals))
    except Exception:
        _status('Error:\n' + traceback.format_exc(), 'error', touched=bool(_originals))
    finally:
        if _busy:
            _busy = False
            _set_palette_visible(True)
            _send('busy', {'busy': False})


class _Camera:
    """Orbit helper: sets the camera for a frame, and puts the view back."""

    def __init__(self, design, settings, frame_count):
        self.viewport = _app.activeViewport
        self.original = self.viewport.camera
        self.settings = settings
        self.frame_count = frame_count
        self.orbit = abs(settings['orbitTurns']) > 1e-9
        self.changed = False
        self.design = design

    def setup(self):
        s = self.settings
        if s['camera'] == 'fit':
            self.viewport.fit()
            self.changed = True
            self.viewport.refresh()
            adsk.doEvents()
        camera = self.viewport.camera
        if self.orbit:
            if s['orbitCenter'] == 'model':
                target = _model_center(self.design)
                offset = camera.target.vectorTo(camera.eye)
                eye = target.copy()
                eye.translateBy(offset)
                camera.target = target
                camera.eye = eye
            self.target = camera.target.copy()
        if s['camera'] == 'fit' and s['padding'] > 1.0:
            offset = camera.target.vectorTo(camera.eye)
            offset.scaleBy(s['padding'])
            eye = camera.target.copy()
            eye.translateBy(offset)
            camera.eye = eye
        camera.isFitView = False
        camera.isSmoothTransition = False
        self.viewport.camera = camera
        self.changed = True
        self.camera = camera
        self.base_eye = camera.eye.copy()
        self.base_up = camera.upVector.copy()
        axis = AXES[s['orbitAxis']]
        self.axis = adsk.core.Vector3D.create(*axis)

    def angle(self, frame):
        if not self.orbit:
            return 0.0
        progress = ease(self.settings['orbitEasing'], frame / float(self.frame_count - 1))
        return 2.0 * math.pi * self.settings['orbitTurns'] * progress

    def apply(self, frame):
        if not self.orbit:
            return 0.0
        angle = self.angle(frame)
        rotation = adsk.core.Matrix3D.create()
        rotation.setToRotation(angle, self.axis, self.target)
        eye = self.base_eye.copy()
        eye.transformBy(rotation)
        up = self.base_up.copy()
        up.transformBy(rotation)
        self.camera.target = self.target
        self.camera.eye = eye
        self.camera.upVector = up
        self.viewport.camera = self.camera
        return angle

    def restore(self):
        if self.changed:
            self.viewport.camera = self.original


class _Look:
    """Temporarily overrides every body's appearance; restore() undoes it."""
    NAME = 'Parameter Animator look'

    def __init__(self, design, settings):
        self.design = design
        self.settings = settings
        self.saved = []        # (entity, appearance or None)
        self.appearance = None

    def apply(self):
        if self.settings['modelMode'] != 'override':
            return
        base_name, prop_id = MODEL_FINISHES[self.settings['modelFinish']]
        old = self.design.appearances.itemByName(self.NAME)
        if old and not old.isUsed:
            old.deleteMe()
        lib = _app.materialLibraries.itemByName('Fusion Appearance Library')
        base = lib.appearances.itemByName(base_name) if lib else None
        if not base:
            raise AnimationError('Appearance "{}" not found in the Fusion Appearance Library.'.format(base_name))
        look = self.design.appearances.itemByName(self.NAME) or \
            self.design.appearances.addByCopy(base, self.NAME)
        self.appearance = look
        prop = look.appearanceProperties.itemById(prop_id)
        if prop:
            r, g, b = rgb(self.settings['modelColor'])
            adsk.core.ColorProperty.cast(prop).value = adsk.core.Color.create(r, g, b, 255)
        override = adsk.core.AppearanceSourceTypes.OverrideAppearanceSource
        body_src = adsk.core.AppearanceSourceTypes.BodyAppearanceSource
        for comp in self.design.allComponents:
            for body in comp.bRepBodies:
                keep = body.appearance if body.appearanceSourceType in (override, body_src) else None
                self.saved.append((body, keep))
                body.appearance = look
        for occ in self.design.rootComponent.allOccurrences:
            if occ.appearanceSourceType == override:
                self.saved.append((occ, occ.appearance))
                occ.appearance = look

    def restore(self):
        for entity, appearance in reversed(self.saved):
            try:
                entity.appearance = appearance
            except Exception:
                pass
        self.saved = []
        if self.appearance:
            try:
                if not self.appearance.isUsed:
                    self.appearance.deleteMe()
            except Exception:
                pass
            self.appearance = None


def _finish(design, settings, completed):
    """Put parameters back when asked (or when the run did not complete)."""
    if settings['restoreAfter'] or not completed:
        _restore_originals(design)
    _app.activeViewport.refresh()
    adsk.doEvents()


def _play(design, settings, frame_count, tracks):
    _remember(design, tracks)
    camera = _Camera(design, settings, frame_count)
    look = _Look(design, settings)
    progress = _ui.createProgressDialog()
    progress.cancelButtonText = 'Stop'
    progress.isCancelButtonShown = True
    progress.show(APP_NAME, 'Playing preview: frame %v / %m', 0, frame_count - 1, 0)
    completed = False
    try:
        look.apply()
        _apply(design, tracks, 0)
        _compute(design, 0, settings)
        camera.setup()
        frame_time = 1.0 / settings['fps']
        for frame in range(frame_count):
            if progress.wasCancelled:
                break
            started = time.time()
            _apply(design, tracks, frame)
            _compute(design, frame, settings)
            camera.apply(frame)
            _app.activeViewport.refresh()
            progress.progressValue = frame
            adsk.doEvents()
            remaining = frame_time - (time.time() - started)
            if remaining > 0:
                time.sleep(remaining)
        else:
            completed = True
    finally:
        progress.hide()
        camera.restore()
        look.restore()
        _finish(design, settings, completed)
    _status('Preview finished.' if completed else 'Preview stopped.', 'ok', touched=bool(_originals))


def _capture(design, settings, frame_count, tracks):
    parent = settings['outputParent'] or _default_output_parent()
    if not os.path.isdir(parent):
        raise AnimationError('Output folder does not exist: {}'.format(parent))
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    folder = os.path.join(parent, '{}_{}'.format(safe_name(settings['name']), stamp))
    os.makedirs(folder)

    with open(os.path.join(folder, 'animation_settings.json'), 'w', encoding='utf-8') as f:
        json.dump({
            'document': _app.activeDocument.name,
            'created': datetime.datetime.now().isoformat(timespec='seconds'),
            'frameCount': frame_count,
            'settings': settings,
            'tracks': [{'name': t['name'],
                        'keyframes': [{k: kf[k] for k in ('t', 'frame', 'value', 'ease')}
                                      for kf in t['keyframes']]} for t in tracks],
        }, f, ensure_ascii=False, indent=2)

    _remember(design, tracks)
    camera = _Camera(design, settings, frame_count)
    look = _Look(design, settings)
    digits = max(4, len(str(frame_count - 1)))
    progress = _ui.createProgressDialog()
    progress.cancelButtonText = 'Stop (keep rendered frames)'
    progress.isCancelButtonShown = True
    progress.show(APP_NAME, 'Rendering frame %v / %m (%p%)', 0, frame_count, 0)
    captured = 0
    completed = False
    label_rows = []
    units = design.unitsManager
    try:
        look.apply()
        _apply(design, tracks, 0)
        _compute(design, 0, settings)
        camera.setup()
        with open(os.path.join(folder, 'frames.csv'), 'w', newline='', encoding='utf-8') as csv_file:
            writer = csv.writer(csv_file)
            writer.writerow(['frame', 'time_s', 'orbit_deg'] +
                            [t['name'] + ' (internal)' for t in tracks])
            for frame in range(frame_count):
                if progress.wasCancelled:
                    break
                _apply(design, tracks, frame)
                _compute(design, frame, settings)
                angle = camera.apply(frame)
                _app.activeViewport.refresh()
                adsk.doEvents()
                filename = os.path.join(folder, 'frame_{:0{w}d}.png'.format(frame, w=digits))
                options = adsk.core.SaveImageFileOptions.create(filename)
                options.width = settings['width']
                options.height = settings['height']
                options.isAntiAliased = settings['antiAlias']
                options.isBackgroundTransparent = settings['bgMode'] == 'color'
                if not _app.activeViewport.saveAsImageFileWithOptions(options):
                    raise AnimationError('Fusion failed to save frame {}.'.format(frame))
                writer.writerow([frame, round(frame / float(settings['fps']), 4),
                                 round(math.degrees(angle), 3)] +
                                [design.userParameters.itemByName(t['name']).value for t in tracks])
                texts = []
                for t in tracks:
                    param = design.userParameters.itemByName(t['name'])
                    try:
                        shown = units.formatInternalValue(param.value, param.unit, True) \
                            if param.unit else '{:g}'.format(round(param.value, 4))
                    except Exception:
                        shown = '{:g}'.format(round(param.value, 4))
                    texts.append(label_text(t['name'], shown))
                label_rows.append(texts)
                captured += 1
                progress.progressValue = captured
                adsk.doEvents()
        completed = captured == frame_count
    finally:
        progress.hide()
        camera.restore()
        look.restore()
        _finish(design, settings, completed)
        _set_palette_visible(True)

    labels = len(tracks) if settings['showLabels'] and label_rows else 0
    if labels:
        try:
            with open(os.path.join(folder, LABEL_CMDS), 'w', encoding='utf-8') as f:
                f.write(label_commands(settings, label_rows))
            shutil.copyfile(_label_font_source(), os.path.join(folder, LABEL_FONT))
        except Exception:
            labels = 0
    pattern = os.path.join(folder, 'frame_%0{}d.png'.format(digits))
    video = os.path.join(folder, safe_name(settings['name']) + '.mp4')
    ffmpeg_args = mp4_ffmpeg_args(settings, pattern, video, labels)
    gif = os.path.join(folder, safe_name(settings['name']) + '.gif')
    gif_args = gif_ffmpeg_args(settings, pattern, gif, labels)

    def bat_line(args):
        line = 'ffmpeg ' + ' '.join('"{}"'.format(a) if any(c in a for c in ' %;[,')
                                    else a for a in args)
        return (line.replace(pattern, os.path.basename(pattern))
                    .replace(video, os.path.basename(video))
                    .replace(gif, os.path.basename(gif))
                    .replace('%', '%%'))
    if sys.platform == 'win32':
        with open(os.path.join(folder, 'make_video.bat'), 'w', encoding='utf-8') as f:
            f.write('@echo off\r\ncd /d "%~dp0"\r\n' + bat_line(ffmpeg_args) + '\r\n' +
                    bat_line(gif_args) + '\r\npause\r\n')

    if not completed:
        _status('Stopped after {} / {} frames.'.format(captured, frame_count), 'warn',
                folder=folder, touched=bool(_originals))
        return

    video_note = ''
    made_video = None
    made_gif = None
    want = settings['makeVideo'] or settings['makeGif']
    ffmpeg = _find_ffmpeg(settings) if want else None
    if want and not ffmpeg:
        video_note = '\nffmpeg not found, so only PNG frames were saved. Install ffmpeg, then run make_video.bat in the folder to build the MP4 and GIF.'
    elif ffmpeg:
        flags = 0x08000000 if sys.platform == 'win32' else 0  # CREATE_NO_WINDOW
        jobs = []
        if settings['makeVideo']:
            jobs.append(('MP4', ffmpeg_args, video))
        if settings['makeGif']:
            jobs.append(('GIF', gif_args, gif))
        for label, args, out in jobs:
            _status('Encoding {} with ffmpeg…'.format(label), 'info')
            adsk.doEvents()
            result = subprocess.run([ffmpeg] + args, capture_output=True, text=True, cwd=folder,
                                    creationflags=flags)
            if result.returncode == 0 and os.path.isfile(out):
                if label == 'MP4':
                    made_video = out
                else:
                    made_gif = out
            else:
                video_note += '\n{} encoding failed: '.format(label) + (result.stderr or '')[-400:]
    if made_gif:
        video_note = ('\nGIF: {} fps, {} px wide, {} colors, {:.1f} MB.'.format(
            min(settings['gifFps'], settings['fps']), settings['gifWidth'],
            settings['gifColors'], os.path.getsize(made_gif) / 1048576.0) + video_note)
    failed = 'ffmpeg' in video_note or 'failed' in video_note
    _status('Done! Rendered {} frames ({:.1f} s @ {} fps).{}'.format(
        captured, frame_count / float(settings['fps']), settings['fps'], video_note),
        'warn' if failed else 'ok', folder=folder, video=made_video, gif=made_gif,
        touched=bool(_originals))


# ----------------------------------------------------------------------------
# Event handlers
# ----------------------------------------------------------------------------

class _HTMLHandler(adsk.core.HTMLEventHandler):
    def notify(self, args):
        html_args = adsk.core.HTMLEventArgs.cast(args)
        if html_args.action == 'response':
            return
        try:
            data = json.loads(html_args.data) if html_args.data else {}
            result = _handle_html(html_args.action, data)
        except Exception as e:
            result = {'ok': False, 'error': str(e), 'trace': traceback.format_exc()}
        html_args.returnData = json.dumps(result, ensure_ascii=False)


class _JobHandler(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            _run_job()
        except Exception:
            _status('Error:\n' + traceback.format_exc(), 'error')


class _DocActivatedHandler(adsk.core.DocumentEventHandler):
    def notify(self, args):
        palette = _palette()
        if palette and palette.isVisible:
            _send('refresh', {})


class _ShowExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            _show_palette()
        except Exception:
            _ui.messageBox('Could not open Parameter Animator:\n' + traceback.format_exc())


class _ShowCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        handler = _ShowExecuteHandler()
        args.command.execute.add(handler)
        _handlers.append(handler)


def _show_palette():
    palette = _palette()
    if not palette:
        palette = _ui.palettes.add(PALETTE_ID, APP_NAME, HTML_PATH, True, True, True, 430, 820, True)
        palette.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateRight
        handler = _HTMLHandler()
        palette.incomingFromHTML.add(handler)
        _handlers.append(handler)
    else:
        palette.isVisible = True
        _send('refresh', {})


# ----------------------------------------------------------------------------
# Add-in entry points
# ----------------------------------------------------------------------------

def run(context):
    global _app, _ui, _job_event
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface

        cmd_def = _ui.commandDefinitions.itemById(CMD_ID)
        if cmd_def:
            cmd_def.deleteMe()
        cmd_def = _ui.commandDefinitions.addButtonDefinition(
            CMD_ID, APP_NAME, 'Open the Parameter Animator panel: favorite parameters, set keyframes, preview and generate animations.', RESOURCES)
        created = _ShowCreatedHandler()
        cmd_def.commandCreated.add(created)
        _handlers.append(created)

        panel = _ui.workspaces.itemById(WORKSPACE_ID).toolbarPanels.itemById(PANEL_ID)
        control = panel.controls.itemById(CMD_ID)
        if control:
            control.deleteMe()
        panel.controls.addCommand(cmd_def).isPromoted = True

        _job_event = _app.registerCustomEvent(JOB_EVENT_ID)
        job_handler = _JobHandler()
        _job_event.add(job_handler)
        _handlers.append(job_handler)

        doc_handler = _DocActivatedHandler()
        _app.documentActivated.add(doc_handler)
        _handlers.append(doc_handler)

        is_startup = isinstance(context, dict) and context.get('IsApplicationStartup')
        if not is_startup and _design():
            _show_palette()
    except Exception:
        if _ui:
            _ui.messageBox('Parameter Animator failed to start:\n' + traceback.format_exc())


def stop(context):
    global _job_event
    try:
        design = _design()
        if design and _originals:
            _restore_originals(design)
        palette = _palette()
        if palette:
            palette.deleteMe()
        panel = _ui.workspaces.itemById(WORKSPACE_ID).toolbarPanels.itemById(PANEL_ID)
        control = panel.controls.itemById(CMD_ID) if panel else None
        if control:
            control.deleteMe()
        cmd_def = _ui.commandDefinitions.itemById(CMD_ID)
        if cmd_def:
            cmd_def.deleteMe()
        if _job_event:
            _app.unregisterCustomEvent(JOB_EVENT_ID)
            _job_event = None
        _handlers.clear()
    except Exception:
        if _ui:
            _ui.messageBox('Parameter Animator failed to stop:\n' + traceback.format_exc())
