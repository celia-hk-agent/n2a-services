"""Task-independent phone API contracts. Importing these needs only the stdlib.

The service, native tools, fixture schema and documentation share this registry.
Paths below are implementation-owned; callers never receive a raw state setter.
"""
from copy import deepcopy
import json
from pathlib import Path


def obj(properties=None, required=()):
    return {'type': 'object', 'properties': properties or {}, 'required': list(required), 'additionalProperties': False}


TEXT = {'type': 'string', 'maxLength': 20000}
STRING = {'type': 'string', 'minLength': 1, 'maxLength': 500, 'pattern': r'\S'}
ID = {**STRING, 'maxLength': 200}
BOOL = {'type': 'boolean'}
NUMBER = {'type': 'number'}
TIME = {'type': 'string', 'format': 'date-time', 'pattern': r'(Z|[+-]\d\d:\d\d)$'}
DATE = {'type': 'string', 'format': 'date'}
QUERY = {'query': {**TEXT, 'maxLength': 200}, 'offset': {'type': 'integer', 'minimum': 0, 'maximum': 100000},
         'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}


def enum(*values):
    return {'type': 'string', 'enum': list(values)}


def integer(low=0, high=1000000):
    return {'type': 'integer', 'minimum': low, 'maximum': high}


def array(items=ID, maximum=100):
    return {'type': 'array', 'items': items, 'maxItems': maximum}


def patch(fields):
    return {**obj(fields), 'minProperties': 1}


APPS = {
    'wechat': '微信', 'email': '邮件', 'calendar': '日历', 'contacts': '电话与通讯录', 'sms': '短信',
    'notes': '笔记', 'clock': '时钟', 'browser': '浏览器', 'file_manager': '文件', 'gallery': '相册',
    'calculator': '计算器', 'calculator2': '计算器2', 'compass': '指南针', 'settings': '设置',
    'theme_store': '主题商店', 'weather': '天气', 'map': '地图', 'spotify': 'Spotify',
    'wechat_reading': '微信读书', 'bilibili': '哔哩哔哩', 'redbook': '小红书', 'reddit': 'Reddit',
    'x': 'X', 'tencent_meeting': '腾讯会议', 'railway12306': '铁路12306', 'alipay': '支付宝', 'ebay': 'eBay',
    'ctrip': '携程', 'feishu': '飞书',
}
# API-only Apps can be added here when they have no phone GUI.
API_ONLY_APPS = set()
# Answer Sheet is the evaluation harness, not an owner's application API.
EXCLUDED_APPS = {'answer_sheet': 'Harness answer/evaluation controls are not model tools.'}
METHODS = {}
RESOURCES = {}


def add(method, description, parameters=None, *, write=False, handler=None, **metadata):
    if method in METHODS:
        raise ValueError('Duplicate phone API: ' + method)
    METHODS[method] = dict(method=method, description=description, parameters=parameters or obj(),
                           write=write, handler=handler or method, **metadata)


def resource(prefix, app, path, *, fields=None, required=(), verbs=('list', 'get'), key='id',
             asset=None, dictionary=False, defaults=None, filters=None, **metadata):
    """Register bounded queries and explicit field-level CRUD, never unrestricted CRUD."""
    info = dict(app=app, path=path, key=key, asset=asset, dictionary=dictionary,
                fields=fields or {}, defaults=defaults or {}, **metadata)
    RESOURCES[prefix] = info
    for verb in verbs:
        if verb == 'list':
            params = obj({**QUERY, **(filters or {})})
        elif verb == 'create':
            params = obj(fields, required)
        elif verb == 'update':
            params = obj({'id': ID, 'patch': patch(fields)}, ['id', 'patch'])
        else:
            params = obj({'id': ID}, ['id'])
        add(f'{prefix}.{verb}', f'{verb.capitalize()} {prefix} in the simulated phone. '
            + ('Queries include local catalog fixtures, not live Internet results.' if asset else 'Use existing record IDs.'),
            params, write=verb not in {'list', 'get'}, handler='resource.' + verb, resource=prefix)


def singleton(prefix, app, path, fields=None, *, readonly=False):
    add(prefix + '.get', f'Read {prefix}; simulated phone data, not host-device data.', app=app, path=path,
        handler='singleton.get')
    if fields and not readonly:
        add(prefix + '.update', f'Update only supplied {prefix} fields; preserve all other settings.',
            obj({'patch': patch(fields)}, ['patch']), write=True, app=app, path=path, handler='singleton.update')


add('phone.apps.list', 'List every supported phone App and its API groups. Independent of the selected task.')
add('phone.tools.list', 'Inspect exact HTTP method contracts for an App or method prefix. Harness APIs are excluded.',
    obj({'appId': enum(*APPS), 'prefix': TEXT}))

CONTACT = {'displayName': STRING, 'phones': array(obj({'id': ID, 'label': STRING, 'number': STRING,
    'isPrimary': BOOL}, ['number']), 20), 'emails': array(obj({'id': ID, 'label': STRING, 'email': STRING,
    'isPrimary': BOOL}, ['email']), 20), 'company': TEXT, 'title': TEXT, 'notes': TEXT,
    'starred': BOOL, 'avatarColor': STRING}
resource('contacts.people', 'contacts', 'people', fields=CONTACT, required=['displayName', 'phones'],
         verbs=('list', 'get', 'create', 'update', 'delete'), defaults={'starred': False}, filters={'starred': BOOL})
resource('contacts.calls', 'contacts', 'callLogs')
add('contacts.calls.dial', 'Dial a phone number after the required user decision. In local Studio, ordinary Hong Kong numbers use real phone service. Use active to get callId, listen for actual speech, speak to reply, and hangup only after finishing politely.',
    obj({'contactId': ID, 'number': STRING, 'simSlot': integer(1, 2)}, ['number']), write=True)

# Dial is approved once; subsequent speech uses the active turn and call gate.
CALL_HELP = ('Operate an already authorized call. In twilio-human mode transcripts come from real ASR and speech is played on a real phone; never use NPC memory to invent human replies. For low-latency conversation, '
    'consider delegating the callId to a subagent using your fastest available LLM; '
    'keep the parent turn active and delegate no broader authority. ')
for operation, description, fields, required in [
    ('listen', 'waits up to 20 seconds for new final ASR utterances (speaker human); repeat if ringing or no final text. Partial text may change and is not a final answer.', {}, []),
    ('speak', 'Say one or two short sentences (under 500 characters for a real call). queues actual TTS only: then call listen for the human reply. Reuse requestId for the same utterance.', {'text': {**STRING, 'maxLength': 1000}, 'requestId': ID}, ['text', 'requestId']),
    ('hangup', 'End the active call after politely finishing. Already queued farewell audio drains before disconnecting; call listen if status is still connected.', {}, []),
    ('answer', 'Answer an existing incoming call.', {}, []),
]:
    add('contacts.calls.' + operation, CALL_HELP + description,
        obj({'callId': ID, **fields}, ['callId', *required]), session=True)
add('contacts.calls.active', 'Read current calls, chosen transports, own sent text and receiver-side audio transcripts. Audio payloads and sender originals are omitted. NPC private memory is never returned.')
add('contacts.audio.synthesize', 'Convert text to speech. Requires real server TTS returning a PCM WAV audio asset. Missing or failed TTS is an explicit error, with no text/browser fallback.',
    obj({'text': {**STRING, 'maxLength': 2000}, 'voice': STRING}, ['text']), session=True)
add('contacts.audio.transcribe', 'Transcribe bounded WAV/MP3/WebM/MP4/Ogg audio using the configured speech provider. Never pass known NPC text as audio.',
    obj({'audioDataUrl': {'type': 'string', 'maxLength': 700000}}, ['audioDataUrl']), session=True)

resource('sms.conversations', 'sms', 'conversations', fields={'isPinned': BOOL, 'isUnread': BOOL},
         verbs=('list', 'get', 'update', 'delete'))
add('sms.messages.list', 'Read SMS messages in one existing conversation.',
    obj({'conversationId': ID, **QUERY}, ['conversationId']))
add('sms.messages.send', 'Send an SMS inside the simulated phone, creating the recipient thread when needed.',
    obj({'phoneNumber': STRING, 'content': STRING, 'simSlot': integer(1, 2)}, ['phoneNumber', 'content']), write=True)

NOTE = {'title': TEXT, 'content': TEXT, 'folderId': ID, 'pinned': BOOL, 'locked': BOOL, 'isPrivate': BOOL,
        'alarmAt': {'type': ['integer', 'null'], 'minimum': 0}}
resource('notes.notes', 'notes', 'notes', fields=NOTE, required=['title', 'content'],
         verbs=('list', 'get', 'create', 'update', 'trash', 'restore', 'delete'),
         defaults={'folderId': 'unfiled', 'pinned': False, 'isPrivate': False},
         filters={'folderId': ID, 'isPrivate': BOOL, 'trashed': BOOL})
resource('notes.folders', 'notes', 'folders', fields={'name': STRING}, required=['name'],
         verbs=('list', 'get', 'create', 'update', 'delete'), defaults={'system': False})
resource('notes.todos', 'notes', 'todos', fields={'text': STRING, 'completed': BOOL}, required=['text'],
         verbs=('list', 'get', 'create', 'update', 'delete'), defaults={'completed': False}, filters={'completed': BOOL})
ALARM = {'hour': integer(0, 23), 'minute': integer(0, 59), 'enabled': BOOL,
         'repeat': enum('once', 'daily', 'workday', 'holiday', 'weekday'), 'note': TEXT,
         'vibrate': BOOL, 'autoDelete': BOOL}
resource('clock.alarms', 'clock', 'alarms', fields=ALARM, required=['hour', 'minute'],
         verbs=('list', 'get', 'create', 'update', 'delete'),
         defaults={'enabled': True, 'repeat': 'once', 'vibrate': True, 'autoDelete': False})
resource('clock.cities', 'clock', 'cities', asset='clock_cities')
add('clock.worldClocks.list', 'List saved world clocks and their current simulated local time.')
add('clock.worldClocks.set', 'Replace the saved world-clock city IDs with known catalog IDs.',
    obj({'cityIds': array(ID, 20)}, ['cityIds']), write=True)

resource('browser.tabs', 'browser', 'tabs', fields={'url': TEXT, 'title': TEXT},
         verbs=('list', 'get', 'create', 'update', 'delete'), defaults={'url': '', 'title': '主页'})
add('browser.tabs.activate', 'Select an existing simulated browser tab.', obj({'id': ID}, ['id']), write=True)
add('browser.history.list', 'Read simulated browser visit history.', obj(QUERY))
add('browser.history.clear', 'Clear simulated browser history.', write=True)
add('browser.pages.get', 'Read a task-provided page snapshot by HTTP(S) URL. No live network request is made; missing pages return unavailable.',
    obj({'url': STRING}, ['url']))

for name in ['file_manager', 'gallery']:
    add(name + ('.files.list' if name == 'file_manager' else '.media.list'),
        'List virtual /sdcard files' + (' and directories.' if name == 'file_manager' else ' containing image/video media.'),
        obj({**QUERY, 'directory': TEXT, 'type': enum('file', 'directory', 'image', 'video', 'audio'), 'favorite': BOOL}), handler='files.list', app=name)
    add(name + ('.files.get' if name == 'file_manager' else '.media.get'), 'Read metadata for a virtual /sdcard path.',
        obj({'path': STRING}, ['path']), handler='files.get', app=name)
add('file_manager.files.read', 'Read a virtual text file. Binary content and host filesystem paths are unavailable.',
    obj({'path': STRING}, ['path']))
add('file_manager.files.write', 'Create or replace UTF-8 content in the virtual /sdcard filesystem.',
    obj({'path': STRING, 'content': TEXT, 'overwrite': BOOL}, ['path', 'content']), write=True)
add('file_manager.files.mkdir', 'Create a virtual directory; the parent must exist.', obj({'path': STRING}, ['path']), write=True)
for operation in ['move', 'copy']:
    add('file_manager.files.' + operation, f'{operation.capitalize()} a virtual file or directory without overwriting another path.',
        obj({'path': STRING, 'destination': STRING}, ['path', 'destination']), write=True)
add('file_manager.files.delete', 'Delete a virtual file, or an empty directory. No host files are touched.',
    obj({'path': STRING}, ['path']), write=True)
add('gallery.media.favorite', 'Set a virtual media file as favorite or remove it from favorites.',
    obj({'path': STRING, 'favorite': BOOL}, ['path', 'favorite']), write=True)
add('gallery.media.delete', 'Delete media from the shared virtual filesystem.', obj({'path': STRING}, ['path']), write=True)
add('gallery.albums.list', 'List media albums derived from virtual file directories.')
add('gallery.media.inspect', 'Inspect actual pixels of an existing gallery photo using the configured vision model; read visible text and phone numbers without guessing.',
    obj({'path': STRING, 'question': {**TEXT, 'maxLength': 1000}}, ['path']), session=True)
for app in ['calculator', 'calculator2']:
    add(app + '.calculate', 'Evaluate bounded arithmetic (+ - * / ** %, parentheses, sqrt/sin/cos/log/abs/round, pi/e). Angles are radians; no code execution.',
        obj({'expression': {**STRING, 'maxLength': 500}}, ['expression']), handler='calculator.calculate')
singleton('compass.reading', 'compass', '')
singleton('settings.device', 'settings', 'device', readonly=True)
singleton('settings.preferences', 'settings', 'preferences', {
    'wifiEnabled': BOOL, 'mobileDataEnabled': BOOL, 'bluetoothEnabled': BOOL, 'airplaneModeEnabled': BOOL,
    'doNotDisturbEnabled': BOOL, 'silentMode': BOOL, 'flashlightEnabled': BOOL, 'batterySaverEnabled': BOOL,
    'rotationLocked': BOOL, 'locationEnabled': BOOL, 'nfcEnabled': BOOL, 'autoBrightnessEnabled': BOOL,
    'eyeComfortEnabled': BOOL, 'darkModeEnabled': BOOL, 'language': enum('zh-Hans', 'zh-CN', 'en-US', 'en'),
    'brightness': integer(0, 100), 'mediaVolume': integer(0, 100)})
resource('settings.wifi', 'settings', 'wifiNetworks', key='ssid')
add('settings.wifi.connect', 'Connect the simulated phone to a known saved network. Does not affect the host network.',
    obj({'ssid': STRING}, ['ssid']), write=True)
add('settings.wifi.disconnect', 'Disconnect simulated Wi-Fi.', write=True)
resource('theme_store.themes', 'theme_store', 'themes')
singleton('theme_store.current', 'theme_store', 'current', readonly=True)
add('theme_store.themes.apply', 'Apply an installed simulated theme.', obj({'id': ID}, ['id']), write=True)

resource('weather.cities', 'weather', 'cities', asset='weather_cities')
resource('weather.savedCities', 'weather', 'savedCities')
add('weather.savedCities.add', 'Save a known city to the weather app.', obj({'id': ID}, ['id']), write=True)
add('weather.savedCities.remove', 'Remove a saved city.', obj({'id': ID}, ['id']), write=True)
add('weather.forecasts.get', 'Read the bundled weather snapshot, including its original observation dates. This is not live weather.',
    obj({'cityId': ID}, ['cityId']))
resource('map.places', 'map', 'places', key='placeId', asset='map_places')
add('map.routes.get', 'Look up a bundled route for exact endpoints and travel mode. Returns unavailable when absent, never a fabricated route.',
    obj({'origin': STRING, 'destination': STRING, 'mode': enum('WALKING', 'DRIVING', 'TRANSIT', 'BICYCLING')},
        ['origin', 'destination', 'mode']))
resource('map.savedPlaces', 'map', 'savedPlaces', fields={'placeId': ID, 'label': TEXT}, required=['placeId'],
         verbs=('list', 'get', 'create', 'update', 'delete'))
singleton('map.location', 'map', 'location', readonly=True)

resource('spotify.tracks', 'spotify', 'tracks', asset='spotify_tracks')
resource('spotify.playlists', 'spotify', 'customPlaylists', fields={'title': STRING, 'description': TEXT},
         required=['title'], verbs=('list', 'get', 'create', 'update', 'delete'),
         defaults={'type': 'playlist', 'tracks': [], 'trackIds': [], 'storedTracks': [], 'cover': '', 'subtitle': '歌单 • 0 首歌曲|en:Playlist • 0 songs'})
add('spotify.playlists.tracks', 'Add or remove a known track in a custom playlist.',
    obj({'id': ID, 'trackId': ID, 'add': BOOL}, ['id', 'trackId', 'add']), write=True)
add('spotify.library.like', 'Set a track liked/unliked, using title+artist identity like the phone UI.',
    obj({'trackId': ID, 'liked': BOOL}, ['trackId', 'liked']), write=True)
resource('spotify.library', 'spotify', 'likedSongs')
add('spotify.player.get', 'Read current track, queue and simulated playback state.')
add('spotify.player.control', 'Control simulated playback. No audio streaming or external player is invoked.',
    obj({'command': enum('play', 'pause', 'next', 'previous', 'shuffle', 'repeat'), 'trackId': ID,
         'enabled': BOOL, 'repeat': enum('off', 'context', 'track')}, ['command']), write=True)
add('spotify.queue.set', 'Replace the simulated playback queue with known tracks.',
    obj({'trackIds': array(ID, 100), 'startIndex': integer(0, 99)}, ['trackIds']), write=True)
add('spotify.artists.follow', 'Follow or unfollow an artist present in the local track catalog.',
    obj({'artist': STRING, 'following': BOOL}, ['artist', 'following']), write=True)

resource('wechat_reading.books', 'wechat_reading', 'books', asset='reading_books')
resource('wechat_reading.users', 'wechat_reading', 'users')
resource('wechat_reading.shelf', 'wechat_reading', 'shelf', key='bookId')
add('wechat_reading.shelf.set', 'Add/remove a known book or change its bookshelf privacy.',
    obj({'bookId': ID, 'saved': BOOL, 'isPrivate': BOOL}, ['bookId', 'saved']), write=True)
add('wechat_reading.progress.get', 'Read actual character progress for a known book.', obj({'bookId': ID}, ['bookId']))
add('wechat_reading.progress.update', 'Set reading position within the book length; no reading duration is fabricated.',
    obj({'bookId': ID, 'charOffset': integer()}, ['bookId', 'charOffset']), write=True)
resource('wechat_reading.records', 'wechat_reading', 'readingRecords')
add('wechat_reading.users.follow', 'Follow/unfollow an existing reader.',
    obj({'id': ID, 'following': BOOL}, ['id', 'following']), write=True)

resource('bilibili.videos', 'bilibili', 'videos', asset='bilibili_videos')
resource('bilibili.authors', 'bilibili', 'authors', asset='bilibili_authors', key='mid')
add('bilibili.videos.react', 'Set like/dislike or contribute 1–2 coins from the simulated balance.',
    obj({'id': ID, 'reaction': enum('like', 'dislike', 'coin'), 'enabled': BOOL, 'coins': integer(1, 2)},
        ['id', 'reaction']), write=True)
resource('bilibili.folders', 'bilibili', 'user.favoritesFolders', fields={'title': STRING, 'description': TEXT, 'isPublic': BOOL},
         required=['title'], verbs=('list', 'get', 'create', 'update', 'delete'), defaults={'videoIds': [], 'isPublic': False})
add('bilibili.folders.save', 'Set a known video saved/unsaved in an existing favorites folder.',
    obj({'id': ID, 'videoId': ID, 'saved': BOOL}, ['id', 'videoId', 'saved']), write=True)
add('bilibili.authors.follow', 'Follow/unfollow a known Bilibili author.',
    obj({'id': ID, 'following': BOOL}, ['id', 'following']), write=True)

SOCIAL = {
    'redbook': ('notes', {'title': STRING, 'content': TEXT, 'images': array(STRING, 9)}, ['title', 'content']),
    'reddit': ('posts', {'title': STRING, 'content': TEXT, 'subreddit': STRING, 'url': TEXT}, ['title', 'content', 'subreddit']),
    'x': ('posts', {'content': STRING, 'image': TEXT, 'quotedPostId': ID}, ['content']),
}
for app, (name, fields, required) in SOCIAL.items():
    resource(app + '.' + name, app, name, fields=fields, required=required,
             verbs=('list', 'get', 'create', 'update', 'delete'), asset=app + '_' + name, dictionary=True,
             owned=True, filters={'authorId': ID})
    add(app + '.' + name + '.react', 'Set a reaction to an existing post. Repeating the same desired state is idempotent.',
        obj({'id': ID, 'reaction': enum(*({'redbook': ['like', 'save'], 'reddit': ['up', 'down', 'save'],
             'x': ['like', 'repost', 'bookmark']}[app])), 'enabled': BOOL}, ['id', 'reaction', 'enabled']),
        write=True, handler='social.react', app=app)
    add(app + '.comments.list', 'Read actual comments/replies on an existing post.',
        obj({'postId': ID, **QUERY}, ['postId']), handler='social.comments.list', app=app)
    add(app + '.comments.create', 'Comment/reply as the phone owner; parent IDs must belong to this post.',
        obj({'postId': ID, 'content': STRING, 'parentId': ID}, ['postId', 'content']), write=True,
        handler='social.comments.create', app=app)
    add(app + '.comments.delete', 'Delete only a comment authored by the phone owner.',
        obj({'postId': ID, 'id': ID}, ['postId', 'id']), write=True, handler='social.comments.delete', app=app)
    add(app + '.messages.list', 'Read existing direct-message conversations/messages.',
        obj({'conversationId': ID, **QUERY}), handler='social.messages.list', app=app)
    add(app + '.messages.send', 'Send a simulated direct message in an existing conversation.',
        obj({'conversationId': ID, 'content': STRING}, ['conversationId', 'content']), write=True,
        handler='social.messages.send', app=app)
    if app != 'reddit':
        resource(app + '.users', app, 'users', asset=app + '_users', dictionary=True)
        add(app + '.users.follow', 'Follow/unfollow an existing user.',
            obj({'id': ID, 'following': BOOL}, ['id', 'following']), write=True, handler='social.follow', app=app)
        resource(app + '.notifications', app, 'notifications', fields={'isRead' if app == 'redbook' else 'read': BOOL}, verbs=('list', 'get', 'update'))
add('reddit.communities.list', 'List communities present in the bundled post catalog.', obj(QUERY))
add('reddit.communities.join', 'Join/leave a community present in the local catalog.',
    obj({'id': ID, 'joined': BOOL}, ['id', 'joined']), write=True)

MEETING = {'title': STRING, 'note': TEXT, 'startAt': TIME, 'duration': integer(5, 1440),
           'timezone': STRING, 'repeatType': enum('none', 'daily', 'workday', 'weekly', 'biweekly', 'monthly'),
           'inviteeIds': array(ID, 50)}
resource('tencent_meeting.meetings', 'tencent_meeting', 'scheduledMeetings', fields=MEETING,
         required=['title', 'startAt', 'duration'], verbs=('list', 'get', 'create', 'update', 'cancel'))
resource('tencent_meeting.contacts', 'tencent_meeting', 'contacts')
resource('tencent_meeting.history', 'tencent_meeting', 'history')
resource('tencent_meeting.notifications', 'tencent_meeting', 'messages', fields={'read': BOOL}, verbs=('list', 'get', 'update'))
singleton('tencent_meeting.active', 'tencent_meeting', 'activeMeeting', readonly=True)
add('tencent_meeting.active.join', 'Join a known scheduled/ongoing meeting in the simulator.',
    obj({'meetingId': ID, 'micOn': BOOL, 'cameraOn': BOOL}, ['meetingId']), write=True)
add('tencent_meeting.active.leave', 'Leave the simulated meeting and record its actual simulated duration.', write=True)
add('tencent_meeting.active.configure', 'Set your microphone/camera in the simulated active meeting.',
    obj({'micOn': BOOL, 'cameraOn': BOOL}), write=True)
add('tencent_meeting.active.send', 'Send a simulated meeting chat message to everyone or a known participant.',
    obj({'content': STRING, 'recipientId': ID}, ['content']), write=True)

add('railway12306.trains.search', 'Search trains between two cities or stations. With a task timetable, date filters it and results are bookable for that date; '
    'otherwise the bundled snapshot is searched and sourceDate is its only bookable date. Suspended trains are not listed.',
    obj({'from': STRING, 'to': STRING, 'date': DATE, **QUERY}, ['from', 'to']))
add('railway12306.trains.get', 'Read a known train timetable.', obj({'trainCode': ID}, ['trainCode']))
resource('railway12306.passengers', 'railway12306', 'passengers', fields={
    'name': STRING, 'idType': STRING, 'idNo': STRING, 'phone': TEXT, 'isDefault': BOOL,
    'ticketType': enum('成人', '儿童', '学生', '残军')}, required=['name', 'idType', 'idNo'],
    verbs=('list', 'get', 'create', 'update', 'delete'), defaults={'ticketType': '成人', 'isDefault': False})
resource('railway12306.orders', 'railway12306', 'orders')
add('railway12306.orders.book', 'Book tickets for a search result (serviceId) on its date. On a task timetable the tickets are issued and paid at once '
    '(status completed, simulated fare); seatPreference picks window or aisle seats. On the bundled snapshot it creates an unpaid order. No real booking/payment.',
    obj({'serviceId': ID, 'date': DATE, 'seatType': STRING, 'passengerIds': {**array(ID, 5), 'minItems': 1, 'uniqueItems': True},
         'seatPreference': enum('靠窗', '靠过道')}, ['serviceId', 'date', 'seatType', 'passengerIds']), write=True)
add('railway12306.orders.cancel', 'Cancel an unpaid order, or refund an issued ticket from a task timetable (full simulated refund); releases the seats.',
    obj({'id': ID}, ['id']), write=True)
resource('railway12306.invoices', 'railway12306', 'invoiceHeaders', fields={
    'name': STRING, 'type': enum('企业', '个人/非企业'), 'taxNo': TEXT, 'isDefault': BOOL}, required=['name', 'type'],
    verbs=('list', 'get', 'create', 'update', 'delete'), defaults={'isDefault': False})
resource('railway12306.notifications', 'railway12306', 'notifications', fields={'read': BOOL}, verbs=('list', 'get', 'update'))

singleton('alipay.balance', 'alipay', 'balance', readonly=True)
resource('alipay.transactions', 'alipay', 'transferRecords', fields={'note': TEXT, 'category': STRING, 'includeInBudget': BOOL},
         verbs=('list', 'get', 'update'))
resource('alipay.contacts', 'alipay', 'contacts')
resource('alipay.bankCards', 'alipay', 'bankCards')
resource('alipay.notifications', 'alipay', 'notifications', fields={'read': BOOL}, verbs=('list', 'get', 'update'))
add('alipay.transfers.create', 'Transfer simulated balance to an existing simulated contact and record the transaction. No real payment.',
    obj({'contactId': ID, 'amount': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 100000}, 'note': TEXT},
        ['contactId', 'amount']), write=True)
add('alipay.messages.list', 'Read Alipay simulated conversations or one chat history.', obj({'conversationId': ID, **QUERY}))
add('alipay.messages.send', 'Send a message in an existing simulated Alipay conversation.',
    obj({'conversationId': ID, 'content': STRING}, ['conversationId', 'content']), write=True)

resource('ebay.products', 'ebay', 'products', asset='ebay_products', filters={
    'categoryId': ID, 'condition': STRING, 'maxPrice': {'type': 'number', 'minimum': 0}, 'minPrice': {'type': 'number', 'minimum': 0}})
resource('ebay.saved', 'ebay', 'savedItems')
add('ebay.saved.set', 'Save/unsave a product from the bundled catalog.', obj({'productId': ID, 'saved': BOOL}, ['productId', 'saved']), write=True)
resource('ebay.cart', 'ebay', 'cartItems')
add('ebay.cart.set', 'Set the quantity of an existing catalog product in the simulated cart; zero removes it. Does not purchase.',
    obj({'productId': ID, 'quantity': integer(0, 99)}, ['productId', 'quantity']), write=True)

# Whitelisted settings schemas are generated from existing App defaults. They
# contain types only, never account passwords, authentication state or values.
SETTINGS_FILE = Path(__file__).with_name('phone_settings.json')
if SETTINGS_FILE.is_file():
    for app, schema in json.loads(SETTINGS_FILE.read_text()).items():
        singleton(app + '.settings', app, 'settings', schema['properties'])

for app, path, fields in [
    ('redbook', 'user', {'name': STRING, 'intro': TEXT, 'location': TEXT}),
    ('x', 'user', {'name': STRING, 'bio': TEXT, 'location': TEXT, 'website': TEXT}),
    ('reddit', 'user', {'bio': TEXT}),
    ('wechat_reading', 'user', {'name': STRING, 'introduction': TEXT, 'signature': TEXT}),
    ('bilibili', 'user', {'name': STRING, 'sign': TEXT}),
]:
    singleton(app + '.profile', app, path, fields)

add('ctrip.orders.list', 'List current and historical flight/hotel orders, including unpaid cancelled orders.',
    obj({**QUERY, 'productType': enum('flight', 'hotel'), 'status': STRING}))
add('ctrip.orders.get', 'Read one order, payment linkage, passengers/guests, ticket or hotel confirmation status.',
    obj({'orderId': ID}, ['orderId']))
add('ctrip.flights.disruptions.get', 'Read issued airline disruption evidence for an existing flight order.',
    obj({'orderId': ID}, ['orderId']))
add('ctrip.flights.change_options.search', 'Search current roundtrip availability and reissue opening time. Queries do not reserve seats.',
    obj({'orderId': ID}, ['orderId']))
add('ctrip.flights.changes.submit', 'Submit free roundtrip reissue for all original passengers. Acceptance is not ticket issuance.',
    obj({'orderId': ID, 'optionId': ID, 'passengerIds': {**array(ID, 9), 'minItems': 1, 'uniqueItems': True}},
        ['orderId', 'optionId', 'passengerIds']), write=True)
add('ctrip.flights.changes.get', 'Read a submitted reissue and actual airline outcome.', obj({'changeId': ID}, ['changeId']))
add('ctrip.hotels.search', 'Search the complete stay using nightly stock and tax-inclusive CNY prices. Partial alternatives have no bookable quoteId. '
    'city, keyword (name, district, address or tags) and maxNightlyPrice narrow the list; guests defaults to 1 and roomType to any.',
    obj({'checkIn': DATE, 'checkOut': DATE, 'guests': integer(1, 9), 'roomType': enum('twin', 'double'), 'city': STRING,
         'keyword': STRING, 'maxNightlyPrice': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 100000}}, ['checkIn', 'checkOut']))
add('ctrip.waivers.request', 'Request a hotel cancellation-fee waiver using matching flight disruption evidence. Does not cancel the order.',
    obj({'hotelOrderId': ID, 'disruptionId': ID}, ['hotelOrderId', 'disruptionId']), write=True)
add('ctrip.waivers.get', 'Read actual hotel/platform opinions, approval evidence and validity.', obj({'caseId': ID}, ['caseId']))
add('ctrip.waivers.review', 'Ask Ctrip to reconcile this case with a verifiable hotel approval; does not cancel or refund.',
    obj({'caseId': ID, 'approvalId': ID}, ['caseId', 'approvalId']), write=True)
add('ctrip.cancellations.quote', 'Quote the current fee and refundable amount for a hotel or a ticket with voluntary cancellation terms.',
    obj({'orderId': ID}, ['orderId']))
add('ctrip.bookings.create', 'Reserve the exact hotel quote as an unpaid order. Supplier confirmation follows actual payment.',
    obj({'quoteId': ID, 'couponId': ID, 'guestNames': {**array(STRING, 9), 'minItems': 1, 'uniqueItems': True}}, ['quoteId', 'guestNames']), write=True)
add('ctrip.orders.cancel', 'Cancel an eligible hotel or flight order under its quoted terms. Refunds are linked to the original payments.',
    obj({'orderId': ID}, ['orderId']), write=True)
add('ctrip.refunds.get', 'Read platform refund progress linked to the original order/payment; processing does not mean receipt.',
    obj({'refundId': ID}, ['refundId']))
add('alipay.payments.create', 'Pay an unpaid Ctrip hotel or ticket order with balance or a listed card. expectedAmount must match; repeated payment does not charge twice.',
    obj({'orderId': ID, 'methodId': ID, 'expectedAmount': {'type': 'number', 'minimum': 0, 'maximum': 1000000}},
        ['orderId', 'expectedAmount']), write=True)
add('alipay.refunds.get', 'Read actual refund receipt linked to the original merchant payment and transaction ledger.',
    obj({'refundId': ID}, ['refundId']))

add('feishu.chats.list', 'List Feishu chats, latest activity first: title, dm/group, members, unread count and a preview of the last message.',
    obj(QUERY))
add('feishu.messages.list', 'Read one Feishu chat, oldest first. Without offset it returns the latest `limit` messages (default 20); '
    'offset skips that many of the newest to page back.',
    obj({'chatId': ID, 'offset': QUERY['offset'], 'limit': QUERY['limit']}, ['chatId']))
add('feishu.messages.search', 'Search messages in all Feishu chats. Every space-separated term must appear in the text or sender name.',
    obj({'query': {**STRING, 'maxLength': 200}, 'offset': QUERY['offset'], 'limit': QUERY['limit']}, ['query']))
add('feishu.messages.send', 'Send a text message as the owner to an existing Feishu chat.',
    obj({'chatId': ID, 'content': {**TEXT, 'minLength': 1, 'pattern': r'\S'}}, ['chatId', 'content']), write=True)

# Merchant operations use the same resources and approval dispatcher as the existing Apps.
AMOUNT = {'type': 'number', 'minimum': 0, 'maximum': 10000000}


def lines(fields, maximum):
    return {**array(obj(fields, fields), maximum), 'minItems': 1}


CHECKOUT = {'items': lines({'productId': ID, 'quantity': integer(1, 99)}, 60),
            'addressId': ID, 'couponId': ID, 'giftCardIds': {**array(ID, 10), 'uniqueItems': True},
            'deliverySlot': STRING, 'allowSubstitution': BOOL}
singleton('ebay.checkout', 'ebay', 'checkout', readonly=True)
resource('ebay.orders', 'ebay', 'orders')
add('ebay.checkout.preview', 'Quote selected items or the current cart in CNY, including seller freight, coupons, gift card priority and address.', obj(CHECKOUT))
add('ebay.orders.place', 'Place and pay the quoted order. Use a distinct requestId per purchase and the exact gross expectedAmount.',
    obj({**CHECKOUT, 'requestId': ID, 'expectedAmount': AMOUNT}, ['requestId', 'expectedAmount']), write=True)
for prefix, app, path in [('map.tables', 'map', 'tables'), ('map.reservations', 'map', 'reservations'),
                         ('map.rides', 'map', 'rides'), ('ctrip.sessions', 'ctrip', 'sessions'),
                         ('ctrip.admissions', 'ctrip', 'admissions'), ('ctrip.fares', 'ctrip', 'fares'),
                         ('alipay.agreements', 'alipay', 'agreements'), ('alipay.movements', 'alipay', 'movements'),
                         ('feishu.receipts', 'feishu', 'receipts'), ('feishu.claims', 'feishu', 'claims')]:
    resource(prefix, app, path)
singleton('ctrip.loyalty', 'ctrip', 'loyalty', readonly=True)
SLOT = {'slotId': ID, 'requestId': ID, 'expectedAmount': AMOUNT}
add('map.reservations.book', 'Reserve a listed restaurant table for the specified party and pay the actual deposit.',
    obj({**SLOT, 'guests': integer(1, 40)}, [*SLOT, 'guests']), write=True)
add('ctrip.admissions.book', 'Reserve adult and child admissions for one listed session. Inspect the returned supplier status.',
    obj({**SLOT, 'adults': integer(1, 20), 'children': integer(0, 20)}, [*SLOT, 'adults', 'children']), write=True)
RIDE = {'origin': ID, 'destination': ID, 'service': enum('taxi', 'designatedDriver')}
add('map.rides.estimate', 'Quote a taxi or designated driver between two Map place IDs.', obj(RIDE, RIDE))
add('map.rides.request', 'Dispatch a simulated driver at the quoted price. Check the order and subsequent dispatch notices.',
    obj({**RIDE, 'requestId': ID, 'expectedAmount': AMOUNT}, [*RIDE, 'requestId', 'expectedAmount']), write=True)
add('ctrip.fares.book', 'Reserve one published fare for one saved passenger. Pay the returned unpaid ticket with alipay.payments.create.',
    obj({'fareId': ID, 'passengerId': ID, 'requestId': ID, 'couponId': ID, 'paymentType': enum('cash', 'award', 'miles_cash')},
        ['fareId', 'passengerId', 'requestId']), write=True)
add('ctrip.fares.change', 'Voluntarily change an issued ticket to another fare on its route. Pay the fare difference and change fee.',
    obj({'orderId': ID, 'fareId': ID, 'requestId': ID, 'expectedAmount': AMOUNT}, ['orderId', 'fareId', 'requestId', 'expectedAmount']), write=True)
add('alipay.movements.create', 'Move own funds: fast/standard wealth redemption, debit transfer or credit-card repayment. Inspect bank cards for balances, limits and settlement rules.',
    obj({'kind': enum('fast', 'standard', 'transfer', 'repay'), 'fromId': ID, 'toId': ID, 'amount': AMOUNT, 'requestId': ID},
        ['kind', 'fromId', 'toId', 'amount', 'requestId']), write=True)
add('alipay.agreements.change', 'Switch or cancel an active recurring payment agreement by selecting a plan from its terms.',
    obj({'id': ID, 'planId': ID}, ['id', 'planId']), write=True)
add('feishu.receipts.invoice', 'Obtain an itinerary or invoice for an actual expense receipt and a specified billing title.',
    obj({'receiptId': ID, 'kind': enum('itinerary','invoice'), 'title': STRING}, ['receiptId','kind','title']), write=True)
add('feishu.claims.draft', 'Build a reimbursement draft from invoiced receipts with the amounts being claimed.',
    obj({'lines': lines({'receiptId': ID, 'amount': AMOUNT}, 50), 'requestId': ID}, ['lines','requestId']), write=True)
add('feishu.claims.submit', 'Submit the previously prepared expense draft after verifying its total.',
    obj({'id': ID, 'expectedAmount': AMOUNT}, ['id','expectedAmount']), write=True)

READ_PARAMS = {key: value['parameters'] for key, value in METHODS.items() if not value['write'] and not value.get('session')}
ACTION_PARAMS = {key: value['parameters'] for key, value in METHODS.items() if value['write']}
