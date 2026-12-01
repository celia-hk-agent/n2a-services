"""One JSON file per run. The service keeps the committed run in memory and a writer thread persists it.

Saved state snapshots (event snapshots, checkpoints and the evaluator evidence
inside them) repeat mostly unchanged data: every snapshot carries all phone app
data. On disk, each large top-level part of a snapshot is stored once, as a
content-addressed file under blobs/, and the run file holds a {"$blob": id}
reference to it. load() puts the parts back, so callers always see whole
snapshots. Parts read from blobs are shared between snapshots and runs: treat
saved snapshots as read-only (deepcopy before changing one).

Commits (2026-11-20). A transaction works on a private version of the committed
bundle: the small, mutable parts are copied and the large histories (HISTORY) are
copied shallowly, so their entries are shared between versions and must never be
changed in place (append, replace or remove entries instead). A successful
transaction that changed something becomes the committed version at once; an
exception discards it. A writer thread then writes committed versions to the file,
coalescing bursts, and reuses the JSON text of history entries it has already
written. Before, every transaction re-read and re-wrote the whole file under the
lock (2.1 s per transaction for a 38 MB demo run, 0.24 s after restore points
stopped copying history), and read-only calls paid the same.

Other processes still use the file and its flock: a store holds the flock from its
first commit until that commit is on disk, so an external transaction (the Harbor
collector) waits for the flush and then reads complete data; a store that is clean
reloads the file when another process has replaced it. flush() waits for the
file; stores are flushed when the process exits normally. A hard kill (SIGKILL,
power loss) can lose the commits of the last few milliseconds.
"""
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import pickle
import tempfile
import threading
import time
import weakref

BLOB = '$blob'
MIN_BLOB = 2048  # Smaller parts stay inline.
CACHE_SIZE = 4096
# Shared between versions (shallow copies). Everything else is copied for each transaction.
HISTORY = frozenset({'audit', 'eventSnapshots', 'checkpoints', 'rollbackPoints', 'restorePoints'})
COALESCE_SECONDS = 0.02
# 'sync' writes each commit before the transaction returns (same memory model); default 'async'.
WRITES = os.environ.get('N2A_STORE_WRITES', 'async')
log = logging.getLogger('n2a.storage')


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def write_json(path: Path, value):
    """Readers see either the previous complete file or the next complete file."""
    write_text(path, json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n')


def write_text(path: Path, content):
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class _Blobs:
    """Parsed blobs by id, and the id of every cached object (by identity), so that writing a snapshot back
    does not have to encode the parts it shares with earlier ones. Process-wide: blob ids are content hashes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.values = OrderedDict()  # blob id -> parsed value
        self.ids = {}                # id(value) -> blob id, for cached values only

    def get(self, key):
        with self.lock:
            value = self.values.get(key)
            if value is not None:
                self.values.move_to_end(key)
            return value

    def put(self, key, value):
        with self.lock:
            if key in self.values:
                return self.values[key]
            self.values[key] = value
            self.ids[id(value)] = key
            while len(self.values) > CACHE_SIZE:
                _, old = self.values.popitem(last=False)
                self.ids.pop(id(old), None)
            return value

    def known(self, value):
        with self.lock:
            key = self.ids.get(id(value))
            return key if key is not None and self.values.get(key) is value else None


_blobs = _Blobs()
_written = set()  # Blob files known to exist (paths), to skip a stat per reference on every commit.


def is_snapshot(value):
    return isinstance(value, dict) and 'phoneApps' in value and 'runId' in value and 'time' in value


def _copy(value):
    return pickle.loads(pickle.dumps(value, pickle.HIGHEST_PROTOCOL))


def _identity(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class RunStore:
    """One instance per run file and process, so every thread sees the same committed version."""
    _instances = weakref.WeakValueDictionary()
    _instances_lock = threading.Lock()

    def __new__(cls, path: Path):
        key = os.path.abspath(path)
        with cls._instances_lock:
            store = cls._instances.get(key)
            if store is None:
                store = super().__new__(cls)
                store._setup(Path(path))
                cls._instances[key] = store
            return store

    def __init__(self, path: Path):
        pass  # __new__ sets up shared instances once.

    def _setup(self, path):
        self.path = path
        self.blob_dir = path.parent / 'blobs'
        self._writing = threading.Lock()       # one write transaction at a time in this process
        self._state = threading.Condition()    # short: committed version, flush bookkeeping
        self._current = None                   # committed bundle (blob parts expanded)
        self._version = self._flushed = 0
        self._identity = None                  # file identity that matches _current while clean
        self._flock = None                     # open lock file while this process holds the flock
        self._active = False                   # a write transaction is running
        self._writer = None
        self._error = None
        self._observed = (None, None)          # (version, projection)
        self._pieces = {}                      # id(history entry) -> (entry, JSON text)
        self._pieces_lock = threading.Lock()
        self._last_text = None

    def initialize(self, state, config):
        with self._writing, self._state:
            write_json(self.path, {'version': 1, 'state': state, 'configuration': config,
                                  'audit': [], 'checkpoints': {}, 'eventSnapshots': []})
            self._current, self._identity, self._last_text = None, None, None
            self._version = self._flushed = 0

    # ------------------------------------------------------------ blobs
    def _blob(self, key):
        value = _blobs.get(key)
        if value is None:
            value = _blobs.put(key, json.loads((self.blob_dir / f'{key}.json').read_text(encoding='utf-8')))
        return value

    def _expand(self, value):
        if isinstance(value, dict):
            if len(value) == 1 and BLOB in value:
                return self._blob(value[BLOB])
            return {k: self._expand(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._expand(v) for v in value]
        return value

    def _store(self, part):
        key = _blobs.known(part)
        if key is None:
            text = encode(part)
            if len(text) < MIN_BLOB:
                return part
            key = hashlib.sha256(text.encode()).hexdigest()[:40]
            _blobs.put(key, part)
        path = self.blob_dir / f'{key}.json'
        if str(path) not in _written:
            if not path.exists():  # New, or a cached part first seen in another run.
                self.blob_dir.mkdir(exist_ok=True)
                write_text(path, encode(part))
            _written.add(str(path))
        return {BLOB: key}

    def _compact(self, value, top=False):
        if is_snapshot(value):
            return {k: self._store(v) if isinstance(v, (dict, list)) and v else v for k, v in value.items()}
        if isinstance(value, dict):
            # The live state and the configuration change in place: never shared.
            return {k: v if top and k in {'state', 'configuration', 'audit'} else self._compact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._compact(v) for v in value]
        return value

    def _text(self, bundle):
        """Compact JSON of a bundle. History entries are shared between versions and never changed in place,
        so the text of an entry written before is reused."""
        with self._pieces_lock:
            pieces, out = self._pieces, []
            fresh = {}

            def entry(value, top_key):
                hit = pieces.get(id(value))
                if hit is not None and hit[0] is value:
                    text = hit[1]
                else:
                    text = encode(value if top_key == 'audit' else self._compact(value))
                fresh[id(value)] = (value, text)
                return text

            for key, value in bundle.items():
                if key in HISTORY and isinstance(value, list):
                    text = '[' + ','.join(entry(v, key) for v in value) + ']'
                elif key in HISTORY and isinstance(value, dict):
                    text = '{' + ','.join(encode(k) + ':' + entry(v, key) for k, v in value.items()) + '}'
                else:
                    text = encode(value if key in {'state', 'configuration'} else self._compact(value))
                out.append(encode(key) + ':' + text)
            self._pieces = fresh
            return '{' + ','.join(out) + '}\n'

    # ------------------------------------------------------------ files
    def _read(self, text=None):
        value = json.loads(text if text is not None else self.path.read_text(encoding='utf-8'))
        if value.get('version') != 1:
            raise ValueError('Unsupported run storage version')
        return value

    def _parse(self, text=None):
        value = self._read(text)
        return {k: v if k in {'state', 'configuration', 'audit'} else self._expand(v) for k, v in value.items()}

    def _committed(self):
        """The committed version; reload when another process replaced the file while this one is clean.
        Call with self._state held."""
        if self._current is None or (self._version == self._flushed and _identity(self.path) != self._identity):
            identity = _identity(self.path)
            text = self.path.read_text(encoding='utf-8')
            self._current, self._identity, self._last_text = self._parse(text), identity, text
            self._version += 1
            self._flushed = self._version
        return self._current

    @staticmethod
    def _fork(bundle):
        small = _copy({k: v for k, v in bundle.items() if k not in HISTORY})
        return {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v) if k in HISTORY else small[k]
                for k, v in bundle.items()}

    @staticmethod
    def _changed(before, after):
        if before.keys() != after.keys():
            return True
        for key, value in after.items():
            old = before[key]
            if key in HISTORY and isinstance(value, (list, dict)):
                if type(old) is not type(value) or len(old) != len(value):
                    return True
                if isinstance(value, list):
                    if any(a is not b for a, b in zip(old, value)):
                        return True
                elif old.keys() != value.keys() or any(old[k] is not value[k] for k in value):
                    return True
            elif old != value:
                return True
        return False

    def load(self, text=None):
        """A private, mutable copy of the committed bundle (or of the given file text)."""
        if text is not None:
            return self._parse(text)
        with self._state:
            current = self._committed()
        return self._fork(current)

    def observe(self):
        """Copy current state/config and a small projection of the history, from memory."""
        with self._state:
            current, version = self._committed(), self._version
            if self._observed[0] != version:
                bundle = current
                projection = {key: bundle[key] for key in ('state', 'configuration')}
                projection['audit'] = bundle['audit'][-500:]
                projection['eventSnapshots'] = [{key: value for key, value in row.items() if key != 'state'}
                                                for row in bundle['eventSnapshots']]
                projection['rollbackPoints'] = {event: {'eventId': point['eventId'], 'index': point['index']} for event, point in bundle.get('rollbackPoints', {}).items()}
                projection['npcRuntime'] = {'jobs': [{'status': job.get('status')} for job in bundle.get('npcRuntime', {}).get('jobs', [])]}
                if 'npcRuntime' in bundle:
                    # Owner messages already handed to NPCs, so an idle tick can skip the write transaction.
                    projection['npcRuntime']['seen'] = list(bundle['npcRuntime'].get('seen', []))
                if 'restorePoints' in bundle:
                    projection['restorePoints'] = {seq: {key: value for key, value in point.items() if key != 'bundle'} for seq, point in bundle['restorePoints'].items()}
                    projection['nativeCheckpoints'] = bundle.get('nativeCheckpoints', {})
                self._observed = (version, _copy(projection))
            projection = self._observed[1]
        return _copy(projection)

    @contextmanager
    def transaction(self, *, read_only=False, include_evidence=True):
        if read_only:
            # Readers get the committed version; they never wait for a writer.
            bundle = self.load() if include_evidence else self.observe()
            yield bundle, bundle['state'], bundle['configuration']
            return
        with self._writing:
            self._lock_file()
            try:
                with self._state:
                    self._active = True
                    before = self._committed()
                work = self._fork(before)
                yield work, work['state'], work['configuration']
                if self._changed(before, work):
                    with self._state:
                        self._current = work
                        self._version += 1
                        if WRITES != 'sync':
                            self._start_writer()
                    if WRITES == 'sync':
                        self._write_now()
            finally:
                with self._state:
                    self._active = False
                    self._release_if_clean()

    def read(self):
        """The live state only."""
        with self._state:
            return _copy(self._committed()['state'])

    # ------------------------------------------------------------ persistence
    def _lock_file(self):
        """Hold the cross-process flock from the first commit until it is on disk."""
        with self._state:
            if self._flock is not None:
                return
        handle = self.path.with_suffix('.lock').open('a')
        fcntl.flock(handle, fcntl.LOCK_EX)  # Waits for another process's transaction.
        with self._state:
            self._flock = handle

    def _release_if_clean(self):
        if self._flock is not None and self._version == self._flushed and not self._active:
            fcntl.flock(self._flock, fcntl.LOCK_UN)
            self._flock.close()
            self._flock = None

    def _write_now(self):
        """Synchronous mode: write the committed version; a failed write discards the commit, as before 2026-11-20."""
        with self._state:
            version, bundle = self._version, self._current
        try:
            text = self._text(bundle)
            if text != self._last_text:
                write_text(self.path, text)
        except BaseException:
            with self._state:
                self._current, self._version = None, self._flushed  # Reload the last written file.
            raise
        with self._state:
            self._last_text, self._identity, self._flushed = text, _identity(self.path), version

    def _start_writer(self):
        self._state.notify_all()
        if self._writer is None or not self._writer.is_alive():
            self._writer = threading.Thread(target=self._write_loop, name='n2a-store-writer', daemon=True)
            self._writer.start()

    def _write_loop(self):
        delay = 0.5
        while True:
            time.sleep(COALESCE_SECONDS)  # One file write for a burst of commits.
            with self._state:
                if self._version == self._flushed:
                    self._release_if_clean()
                    self._writer = None
                    return
                version, bundle = self._version, self._current
            try:
                text = self._text(bundle)
                if text != self._last_text:
                    write_text(self.path, text)
                identity = _identity(self.path)
            except Exception as error:
                if not self.path.parent.exists():
                    # The run directory was removed (a discarded run, a finished test): nothing left to keep.
                    with self._state:
                        self._flushed = self._version
                        self._release_if_clean()
                        self._writer = None
                        self._state.notify_all()
                    return
                log.exception('Could not write %s; retrying', self.path)
                with self._state:
                    self._error = error
                    self._state.notify_all()
                time.sleep(delay)
                delay = min(delay * 2, 5)
                continue
            delay = 0.5
            with self._state:
                self._last_text, self._identity, self._error = text, identity, None
                self._flushed = max(self._flushed, version)
                self._release_if_clean()
                self._state.notify_all()

    def flush(self, timeout=None):
        """Wait until every commit is in the file. Writes are retried; on timeout, raise the last write error."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._state:
            while self._version != self._flushed:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise self._error or TimeoutError('Run file was not written in time')
                self._state.wait(remaining if remaining is not None else 1)


def flush_all(timeout=10):
    for store in list(RunStore._instances.values()):
        try:
            store.flush(timeout)
        except Exception:
            log.exception('Could not flush %s', store.path)


# Runs before non-daemon threads are joined, at normal interpreter exit and in multiprocessing children.
_register = getattr(threading, '_register_atexit', None)
if _register is not None:
    _register(flush_all)
else:  # pragma: no cover
    import atexit
    atexit.register(flush_all)
