"""Streaming Codex subprocess controller; no Qt or FreeCAD calls in workers."""
import json
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
import uuid


class WindowsJob:
    """Own the Codex child tree without depending on taskkill privileges."""
    def __init__(self, process):
        import ctypes
        from ctypes import wintypes
        self.api = ctypes.WinDLL('kernel32', use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.api.AssignProcessToJobObject.restype = wintypes.BOOL
        self.api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.api.TerminateJobObject.restype = wintypes.BOOL
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.api.SetInformationJobObject.restype = wintypes.BOOL
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION; DWORD LimitFlags is at offset 16
        # on both supported Windows ABIs. Kill descendants if FreeCAD itself exits.
        limits = ctypes.create_string_buffer(144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112)
        ctypes.c_uint32.from_buffer(limits, 16).value = 0x2000
        if not self.api.SetInformationJobObject(self.handle, 9, limits, ctypes.sizeof(limits)):
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())
        if not self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())

    def terminate(self):
        if not self.api.TerminateJobObject(self.handle, 1):
            import ctypes
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


def command_for(codex, session_id=None):
    args = [codex, 'exec', '--sandbox', 'workspace-write']
    if session_id:
        args += ['resume', '--skip-git-repo-check', '--json', str(uuid.UUID(session_id)), '-']
    else:
        args += ['--skip-git-repo-check', '--json', '-']
    # Avoid cmd.exe and its orphaned npm/node children when using the npm shim.
    if os.name == 'nt' and codex.lower().endswith(('.cmd', '.bat')):
        script = os.path.join(os.path.dirname(codex), 'node_modules', '@openai', 'codex', 'bin', 'codex.js')
        node = shutil.which('node')
        if not node or not os.path.isfile(script):
            raise RuntimeError('Shim npm non reconnu : node et @openai/codex/bin/codex.js requis.')
        args = [node, script] + args[1:]
    return args


class CodexRunner:
    def __init__(self, command, prompt, cwd, storage, session_id=None, timeout=0):
        self.command, self.prompt, self.cwd = command, prompt, cwd
        self.storage, self.session_id, self.timeout = storage, session_id, timeout
        # Text is only a live UI view; the complete protocol is journaled to
        # stdout/stderr JSONL before it reaches this queue. Keep it bounded so
        # a slow Qt event loop cannot block pipe readers and stall Codex.
        self.events = queue.Queue(maxsize=2048)
        self.control_events = queue.SimpleQueue()
        self._event_lock = threading.Lock()
        self._dropped_ui_events = 0
        self.cancel = threading.Event()
        self.thread = None
        self.started = None
        self.state = 'En attente'
        self.run_id = uuid.uuid4().hex
        self.run_dir = os.path.join(storage, self.run_id)
        self.failed = False
        self.completed = False
        self.job = None

    def emit(self, kind, value):
        if kind != 'text':
            self.control_events.put((kind, value))
            return
        try:
            self.events.put_nowait((kind, value))
        except queue.Full:
            with self._event_lock:
                self._dropped_ui_events += 1

    def get_event(self, timeout=0):
        try:
            return self.control_events.get_nowait()
        except queue.Empty:
            pass
        try:
            return self.events.get(timeout=max(0, timeout))
        except queue.Empty:
            return self.control_events.get_nowait()

    def has_pending_events(self):
        return not self.control_events.empty() or not self.events.empty()

    def take_dropped_ui_events(self):
        with self._event_lock:
            count = self._dropped_ui_events
            self._dropped_ui_events = 0
        return count

    def start(self):
        if self.thread is not None:
            raise RuntimeError('Exécution déjà démarrée')
        self.started = time.monotonic()
        self.state = 'En cours'
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def is_alive(self):
        return self.thread is not None and self.thread.is_alive()

    def stop(self):
        self.cancel.set()

    def persist(self):
        data = {'run_id': self.run_id, 'session_id': self.session_id,
                'state': self.state, 'cwd': self.cwd,
                'elapsed_s': round(time.monotonic() - self.started, 3)}
        for path in (os.path.join(self.run_dir, 'state.json'), os.path.join(self.storage, 'latest.json')):
            temp = path + '.' + self.run_id + '.tmp'
            with open(temp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(temp, path)

    def consume(self, line):
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            self.emit('text', line.rstrip())
            return
        kind = event.get('type', '')
        if kind == 'thread.started':
            self.session_id = str(uuid.UUID(event['thread_id']))
            self.persist()
            self.emit('session', self.session_id)
        elif kind == 'turn.completed':
            self.completed = True
        elif kind in ('error', 'turn.failed'):
            self.failed = True
            self.emit('text', 'Erreur Codex : ' + json.dumps(event, ensure_ascii=False))
        elif kind.startswith('item.'):
            item = event.get('item') or {}
            item_type = item.get('type', '')
            if item_type in ('agent_message', 'reasoning'):
                if item.get('text'):
                    self.emit('text', item['text'])
            elif item_type == 'mcp_tool_call':
                prefix = '[Erreur MCP] ' if item.get('status') == 'failed' or item.get('error') else '[MCP] '
                self.emit('text', prefix + json.dumps(item, ensure_ascii=False))
            elif item_type == 'plan':
                self.emit('text', '[Étapes] ' + json.dumps(item, ensure_ascii=False))
            elif kind == 'item.completed':
                self.emit('text', '[' + item_type + '] ' + json.dumps(item, ensure_ascii=False))

    def _terminate(self, process):
        if process.poll() is not None:
            return
        if os.name == 'nt':
            if self.job is not None:
                self.job.terminate()
                process.wait(timeout=15)
                return
            raise RuntimeError('Groupe de processus Codex absent ; arrêt non confirmé.')
        else:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=15)

    def _run(self):
        process = None
        readers = []
        try:
            os.makedirs(self.run_dir, exist_ok=False)
            # Carry forward verified checkpoints only for the explicitly resumed thread.
            if self.session_id:
                try:
                    with open(os.path.join(self.storage, 'latest.json'), encoding='utf-8') as f:
                        previous = json.load(f)
                    if previous.get('session_id') == self.session_id:
                        source = os.path.join(self.storage, previous['run_id'], 'checkpoints.json')
                        if os.path.isfile(source):
                            shutil.copyfile(source, os.path.join(self.run_dir, 'checkpoints.json'))
                except FileNotFoundError:
                    pass
            with open(os.path.join(self.run_dir, 'prompt.txt'), 'w', encoding='utf-8') as f:
                f.write(self.prompt)
            self.persist()
            kwargs = dict(cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', bufsize=1)
            if os.name == 'nt':
                kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs['start_new_session'] = True
            process = subprocess.Popen(self.command, **kwargs)
            if os.name == 'nt':
                try:
                    self.job = WindowsJob(process)
                except Exception:
                    # Fail closed if this host cannot provide child-tree ownership.
                    process.kill()
                    process.wait(timeout=15)
                    raise RuntimeError('Impossible de créer le groupe de processus Windows pour Codex.')

            def read(pipe, channel):
                try:
                    with open(os.path.join(self.run_dir, channel + '.jsonl'), 'w', encoding='utf-8') as log:
                        for line in pipe:
                            log.write(line)
                            log.flush()
                            if channel == 'stdout':
                                self.consume(line)
                            else:
                                self.emit('text', '[stderr] ' + line.rstrip())
                except Exception as error:
                    self.failed = True
                    self.emit('text', 'Erreur lecture/journal : ' + str(error))
                finally:
                    pipe.close()

            for pipe, channel in ((process.stdout, 'stdout'), (process.stderr, 'stderr')):
                reader = threading.Thread(target=read, args=(pipe, channel), daemon=True)
                reader.start()
                readers.append(reader)
            # Writing a large prompt may block; it must also remain off the Qt thread.
            def write():
                try:
                    process.stdin.write(self.prompt)
                    process.stdin.close()
                except (OSError, ValueError):
                    pass
            writer = threading.Thread(target=write, daemon=True)
            writer.start()
            stopped = False
            while process.poll() is None:
                expired = self.timeout > 0 and time.monotonic() - self.started >= self.timeout
                if self.cancel.is_set() or expired:
                    self.cancel.set()
                    stopped = True
                    self.emit('text', 'Délai configuré atteint.' if expired else 'Arrêt demandé.')
                    self._terminate(process)
                    break
                self.cancel.wait(0.1)
            writer.join(timeout=2)
            # A finished CLI may leave an MCP child holding the inherited pipes.
            # Reap descendants before waiting for the reader threads to see EOF.
            if self.job is not None:
                self.job.terminate()
            elif os.name != 'nt':
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            writer.join(timeout=5)
            if writer.is_alive():
                self.failed = True
                self.emit('text', 'Erreur : le thread d’écriture du prompt ne s’est pas arrêté.')
            for reader in readers:
                reader.join(timeout=10)
            stuck_readers = [reader.name for reader in readers if reader.is_alive()]
            if stuck_readers:
                self.failed = True
                self.emit('text', 'Erreur : lecteurs de flux toujours actifs après nettoyage : ' + ', '.join(stuck_readers))
            if stopped:
                self.state = 'Interrompu'
            elif process.returncode or self.failed or not self.completed:
                self.state = 'Erreur'
                self.emit('text', 'Fin Codex : code %s ; tour terminé=%s.' % (process.returncode, self.completed))
            else:
                self.state = 'Terminé'
        except Exception as error:
            self.state = 'Erreur'
            self.emit('text', 'Erreur Codex : ' + str(error))
            if process is not None and process.poll() is None:
                try:
                    self._terminate(process)
                except Exception as stop_error:
                    self.emit('text', str(stop_error))
                    if process.poll() is None:
                        try:
                            process.kill()
                            process.wait(timeout=15)
                        except Exception as reap_error:
                            self.emit('text', 'Arrêt du processus Codex non confirmé : ' + str(reap_error))
        finally:
            if self.job is not None:
                # Reap MCP servers or other descendants left behind by the CLI.
                try:
                    self.job.terminate()
                except Exception as error:
                    self.state = 'Erreur'
                    self.emit('text', 'Échec nettoyage du groupe Codex : ' + str(error))
                finally:
                    self.job.close()
            try:
                self.persist()
            except Exception as error:
                self.state = 'Erreur'
                self.emit('text', 'Échec sauvegarde de session : ' + str(error))
            self.emit('done', self.state)
