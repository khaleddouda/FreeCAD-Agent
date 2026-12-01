
# -*- coding: utf-8 -*-
"""AI Mechanical Engineer V2: FreeCAD UI + localhost bridge + Codex CLI/MCP."""
import os, json, uuid, queue, threading, shutil, subprocess, traceback, io, contextlib, time, math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from codex_runner import CodexRunner, command_for
import FreeCAD as App
import FreeCADGui as Gui

try:
    from PySide import QtCore, QtWidgets
except Exception:
    from PySide6 import QtCore, QtWidgets

APP_DIR = os.path.join(os.environ.get('APPDATA', os.path.expanduser('~')), 'FreeCAD', 'AI_Mechanical_Engineer')
CONNECTION_FILE = os.path.join(APP_DIR, 'connection.json')
WORKBENCH_DIR = os.path.dirname(os.path.abspath(__file__))
PROMPT_FILE = os.path.join(WORKBENCH_DIR, 'freecad_agent_prompt.md')


class Request:
    def __init__(self, op, args):
        self.op, self.args, self.event, self.result = op, args, threading.Event(), None


class FreeCADBridge:
    def __init__(self, panel, start_http=True):
        self.panel, self.pending = panel, queue.Queue()
        self.execution_history = []
        self.cancel_requested = False
        self.verifications = {}
        self.stopping = False
        self.request_lock = threading.Lock()
        self.token = uuid.uuid4().hex + uuid.uuid4().hex
        self.httpd = None
        self.timer = QtCore.QTimer()
        self.timer.setInterval(25)
        self.timer.timeout.connect(self.process)
        self.timer.start()
        if start_http:
            self.start()

    def start(self):
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path != '/call' or self.headers.get('X-FreeCAD-Token') != bridge.token:
                    self.send_error(403)
                    return
                try:
                    n = int(self.headers.get('Content-Length', '0'))
                    if n < 1 or n > 1048576:
                        self.send_error(400)
                        return
                    p = json.loads(self.rfile.read(n).decode('utf-8'))
                    r = Request(p.get('operation', ''), p.get('arguments', {}))
                    with bridge.request_lock:
                        if bridge.stopping:
                            r.result = {'ok': False, 'error': 'Pont FreeCAD arrêté ; appel non exécuté.'}
                            r.event.set()
                        else:
                            bridge.pending.put(r)
                    # Wait for the actual transaction outcome instead of timing out
                    # while a queued operation may still execute later.
                    r.event.wait()
                    result = r.result or {'ok': False, 'error': 'Réponse vide.'}
                    data = json.dumps(result, ensure_ascii=False).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json; charset=utf-8')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except Exception as e:
                    data = json.dumps({'ok': False, 'error': str(e)}).encode()
                    self.send_response(500)
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

        os.makedirs(APP_DIR, exist_ok=True)
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        with open(CONNECTION_FILE, 'w', encoding='utf-8') as f:
            json.dump({
                'host': '127.0.0.1',
                'port': self.httpd.server_address[1],
                'token': self.token
            }, f)

    def stop(self):
        self.timer.stop()
        with self.request_lock:
            self.stopping = True
            while True:
                try:
                    request = self.pending.get_nowait()
                except queue.Empty:
                    break
                request.result = {'ok': False, 'error': 'Pont FreeCAD arrêté ; appel non exécuté.'}
                request.event.set()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        try:
            with open(CONNECTION_FILE, encoding='utf-8') as f:
                d = json.load(f)
            if d.get('token') == self.token:
                os.remove(CONNECTION_FILE)
        except Exception:
            pass

    def process(self):
        for _ in range(1):
            try:
                r = self.pending.get_nowait()
            except queue.Empty:
                break
            try:
                worker = getattr(self.panel, 'worker', None)
                cancelled = self.cancel_requested or (worker is not None and worker.cancel.is_set())
                safe_reads = {'get_document_info', 'inspect_document', 'list_objects', 'inspect_object',
                              'get_freecad_capabilities', 'get_workbenches', 'get_gui_commands',
                              'get_execution_history', 'get_task_checkpoints'}
                r.result = ({'ok': False, 'error': 'Tâche interrompue ; appel FreeCAD non exécuté.'}
                            if cancelled and r.op not in safe_reads else self.dispatch(r.op, r.args))
                if r.result.get('ok') and r.op in ('inspect_document', 'inspect_object', 'execute_python'):
                    verification_id = uuid.uuid4().hex
                    self.verifications[verification_id] = {'operation': r.op, 'result': r.result.copy(),
                        'document': App.ActiveDocument.Name if App.ActiveDocument else None,
                        'checked_at': time.strftime('%Y-%m-%d %H:%M:%S')}
                    while len(self.verifications) > 32:
                        del self.verifications[next(iter(self.verifications))]
                    r.result['verification_id'] = verification_id
                if worker is not None and os.path.isdir(worker.run_dir) and r.op not in safe_reads:
                    try:
                        with open(os.path.join(worker.run_dir, 'freecad_operations.jsonl'), 'a', encoding='utf-8') as f:
                            f.write(json.dumps({'operation': r.op, 'arguments': r.args, 'result': r.result,
                                                'at': time.strftime('%Y-%m-%d %H:%M:%S')}, ensure_ascii=False) + '\n')
                    except Exception as log_error:
                        # A journal error must never misreport a committed CAD change as rolled back.
                        r.result['journal_warning'] = str(log_error)
            except Exception as e:
                r.result = {
                    'ok': False,
                    'error': str(e),
                    'traceback': traceback.format_exc(limit=3)
                }
            finally:
                r.event.set()

    def dispatch(self, op, a):
        read = {
            'get_document_info', 'list_objects', 'inspect_object',
            'inspect_document', 'get_freecad_capabilities', 'get_workbenches',
            'get_gui_commands', 'get_execution_history', 'get_task_checkpoints', 'update_task_checkpoint'
        }
        mutate = {
            'create_box', 'create_cylinder', 'create_sphere', 'create_cone',
            'boolean_fuse', 'boolean_cut', 'translate_object', 'delete_object',
            'recompute', 'save_document', 'export_step', 'export_stl',
            'execute_python', 'undo_last_operation', 'redo_last_operation'
        }

        if op not in read | mutate:
            return {'ok': False, 'error': 'Outil inconnu: ' + op}

        if op in mutate and not self.panel.allow_changes.isChecked():
            return {
                'ok': False,
                'error': 'Modification bloquée. Activez la case Autoriser les modifications dans FreeCAD.'
            }

        if op in ('get_task_checkpoints', 'update_task_checkpoint'):
            worker = getattr(self.panel, 'worker', None)
            if worker is None or not os.path.isdir(worker.run_dir):
                return {'ok': False, 'error': 'Aucune tâche Codex active.'}
            path = os.path.join(worker.run_dir, 'checkpoints.json')
            try:
                with open(path, encoding='utf-8') as f:
                    checkpoints = json.load(f)
            except FileNotFoundError:
                checkpoints = {}
            if op == 'get_task_checkpoints':
                return {'ok': True, 'checkpoints': checkpoints}
            name = str(a.get('step', '')).strip()
            status = a.get('status')
            evidence_ids = a.get('verification_ids', [])
            if not name or status not in ('pending', 'running', 'verified', 'blocked'):
                return {'ok': False, 'error': 'Étape ou état invalide.'}
            if status == 'verified' and (not evidence_ids or any(v not in self.verifications for v in evidence_ids)):
                return {'ok': False, 'error': 'Une étape vérifiée exige des verification_id issus des contrôles MCP réussis.'}
            evidence = [self.verifications[v] for v in evidence_ids if v in self.verifications]
            checkpoints[name] = {'status': status, 'summary': str(a.get('summary', '')),
                                 'evidence': evidence, 'updated_at': time.strftime('%Y-%m-%d %H:%M:%S')}
            temp = path + '.tmp'
            with open(temp, 'w', encoding='utf-8') as f:
                json.dump(checkpoints, f, ensure_ascii=False, indent=2)
            os.replace(temp, path)
            self.panel.log('[Étape] ' + name + ' : ' + status)
            return {'ok': True, 'checkpoint_file': path, 'step': name, 'status': status}

        # Read-only discovery endpoints. They report what this FreeCAD build exposes.
        if op == 'get_freecad_capabilities':
            modules = ['Part', 'Sketcher', 'Draft', 'Mesh', 'MeshPart', 'TechDraw',
                       'Fem', 'PartDesign', 'Import', 'ImportGui', 'Points', 'Path']
            available = {}
            import importlib.util
            for module_name in modules:
                try:
                    available[module_name] = importlib.util.find_spec(module_name) is not None
                except Exception:
                    available[module_name] = False
            return {'ok': True, 'freecad_version': list(getattr(App, 'Version', lambda: [])()),
                    'python_version': __import__('sys').version.split()[0],
                    'modules': available, 'gui_available': Gui is not None}

        if op == 'get_workbenches':
            try:
                names = Gui.listWorkbenches()
                return {'ok': True, 'workbenches': sorted(list(names))}
            except Exception as e:
                return {'ok': False, 'error': 'Impossible de lister les ateliers: ' + str(e)}

        if op == 'get_gui_commands':
            try:
                commands = Gui.listCommands()
                return {'ok': True, 'commands': sorted(list(commands))}
            except Exception as e:
                return {'ok': False, 'error': 'Impossible de lister les commandes GUI: ' + str(e)}

        if op == 'get_execution_history':
            return {'ok': True, 'history': self.execution_history[-30:]}

        doc = App.ActiveDocument or App.newDocument('Document')

        if op == 'inspect_document':
            objects = []
            for obj in doc.Objects:
                item = {'name': obj.Name, 'label': obj.Label, 'type': obj.TypeId}
                if hasattr(obj, 'Shape') and not obj.Shape.isNull():
                    shape = obj.Shape
                    bb = shape.BoundBox
                    item.update({'valid': bool(shape.isValid()), 'volume_mm3': float(shape.Volume),
                                 'faces': len(shape.Faces), 'edges': len(shape.Edges),
                                 'bbox_mm': [bb.XMin, bb.XMax, bb.YMin, bb.YMax, bb.ZMin, bb.ZMax]})
                objects.append(item)
            return {'ok': True, 'document': doc.Name, 'label': doc.Label,
                    'object_count': len(objects), 'objects': objects}

        if op == 'get_document_info':
            return {
                'ok': True,
                'document': doc.Name,
                'label': doc.Label,
                'objects': len(doc.Objects),
                'file_path': getattr(doc, 'FileName', '') or ''
            }

        if op == 'list_objects':
            return {
                'ok': True,
                'objects': [
                    {'name': o.Name, 'label': o.Label, 'type': o.TypeId}
                    for o in doc.Objects
                ]
            }

        if op == 'inspect_object':
            o = doc.getObject(str(a.get('name', '')))
            if o is None:
                return {'ok': False, 'error': 'Objet introuvable.'}
            d = {'name': o.Name, 'label': o.Label, 'type': o.TypeId}
            if hasattr(o, 'Shape') and not o.Shape.isNull():
                b = o.Shape.BoundBox
                d.update({
                    'valid': bool(o.Shape.isValid()),
                    'volume_mm3': float(o.Shape.Volume),
                    'area_mm2': float(o.Shape.Area),
                    'faces': len(o.Shape.Faces),
                    'edges': len(o.Shape.Edges),
                    'bbox_mm': [b.XMin, b.XMax, b.YMin, b.YMax, b.ZMin, b.ZMax],
                    'size_mm': [b.XLength, b.YLength, b.ZLength]
                })
            return {'ok': True, 'object': d}

        if op == 'execute_python':
            code = a.get('code')
            if not isinstance(code, str) or not code.strip():
                return {'ok': False, 'error': 'Le paramètre code doit contenir un script Python non vide.'}
            if len(code.encode('utf-8')) > 900000:
                return {'ok': False, 'error': 'Script trop volumineux (maximum 900 ko).'}
            label = str(a.get('transaction_label') or 'Opération IA FreeCAD')[:120]
            output = io.StringIO()
            started = time.time()
            history_item = {'id': uuid.uuid4().hex, 'label': label,
                            'started_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                            'status': 'running', 'script': code[:12000]}
            # Snapshot names only. A full isValid() pass over every object can
            # freeze the GUI for many seconds in large assemblies. Validate
            # shapes created by this script and objects still marked Touched.
            # The explicit recompute operation remains the full-document audit.
            baseline_names = {existing.Name for existing in doc.Objects}
            doc.openTransaction(label)
            try:
                namespace = {
                    '__name__': '__freecad_agent__', '__builtins__': __builtins__,
                    'App': App, 'Gui': Gui, 'doc': doc,
                }
                # Import commonly used modules when available; scripts may import others themselves.
                for module_name in ('Part', 'Sketcher', 'Draft', 'Mesh', 'MeshPart', 'TechDraw'):
                    try:
                        namespace[module_name] = __import__(module_name)
                    except Exception:
                        pass
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    exec(compile(code, '<Codex-FreeCAD>', 'exec'), namespace, namespace)
                    doc.recompute()
                invalid = []
                for obj in doc.Objects:
                    if obj.Name in baseline_names and 'Touched' not in getattr(obj, 'State', ()):
                        continue
                    if hasattr(obj, 'Shape'):
                        try:
                            if not obj.Shape.isNull() and not obj.Shape.isValid():
                                invalid.append(obj.Name)
                        except Exception:
                            pass
                if invalid:
                    raise RuntimeError('Formes invalides parmi les objets créés ou modifiés : ' + ', '.join(invalid))
                doc.commitTransaction()
                value = namespace.get('result', None)
                try:
                    json.dumps(value, ensure_ascii=False)
                    safe_value = value
                except Exception:
                    safe_value = repr(value)[:4000]
                history_item.update({'status': 'committed', 'duration_s': round(time.time()-started, 3),
                                     'result': repr(safe_value)[:2000]})
                self.execution_history.append(history_item)
                self.execution_history = self.execution_history[-100:]
                return {'ok': True, 'transaction': history_item['id'], 'duration_s': history_item['duration_s'],
                        'stdout': output.getvalue()[-12000:], 'result': safe_value,
                        'object_count': len(doc.Objects), 'invalid_shapes': invalid}
            except Exception as e:
                try:
                    doc.abortTransaction()
                    doc.recompute()
                except Exception:
                    pass
                history_item.update({'status': 'aborted', 'duration_s': round(time.time()-started, 3),
                                     'error': str(e), 'traceback': traceback.format_exc(limit=8)})
                self.execution_history.append(history_item)
                self.execution_history = self.execution_history[-100:]
                return {'ok': False, 'transaction': history_item['id'], 'duration_s': history_item['duration_s'],
                        'error': str(e), 'traceback': traceback.format_exc(limit=8),
                        'stdout': output.getvalue()[-12000:]}

        if op == 'undo_last_operation':
            doc.undo()
            doc.recompute()
            return {'ok': True, 'action': 'undo', 'document': doc.Name}

        if op == 'redo_last_operation':
            doc.redo()
            doc.recompute()
            return {'ok': True, 'action': 'redo', 'document': doc.Name}

        def val(k, positive=False, default=None):
            x = a.get(k, default)
            if x is None:
                raise ValueError('Paramètre manquant: ' + k)
            x = float(x)
            if positive and x <= 0:
                raise ValueError(k + ' doit être positif.')
            return x

        import Part

        if op in ('create_box', 'create_cylinder', 'create_sphere', 'create_cone'):
            if op == 'create_box':
                s = Part.makeBox(val('length', True), val('width', True), val('height', True))
            elif op == 'create_cylinder':
                s = Part.makeCylinder(val('radius', True), val('height', True))
            elif op == 'create_sphere':
                s = Part.makeSphere(val('radius', True))
            else:
                s = Part.makeCone(val('r1'), val('r2'), val('height', True))

            o = doc.addObject('Part::Feature', 'AIMechanicalPart')
            o.Label = str(a.get('label', op.replace('create_', '').title()))[:80]
            o.Shape = s
            doc.recompute()
            Gui.activeDocument().activeView().viewAxonometric()
            Gui.activeDocument().activeView().fitAll()
            return {
                'ok': True,
                'created': o.Name,
                'label': o.Label,
                'valid': bool(s.isValid()),
                'volume_mm3': float(s.Volume)
            }

        if op in ('boolean_fuse', 'boolean_cut'):
            x = doc.getObject(str(a.get('first', '')))
            y = doc.getObject(str(a.get('second', '')))
            if x is None or y is None or not hasattr(x, 'Shape') or not hasattr(y, 'Shape'):
                return {'ok': False, 'error': 'Deux objets Part existants sont requis.'}
            s = x.Shape.fuse(y.Shape) if op == 'boolean_fuse' else x.Shape.cut(y.Shape)
            o = doc.addObject('Part::Feature', 'AIMechanicalBoolean')
            o.Label = str(a.get('label', 'Résultat booléen'))[:80]
            o.Shape = s
            x.Visibility = False
            y.Visibility = False
            doc.recompute()
            return {
                'ok': True,
                'created': o.Name,
                'valid': bool(s.isValid()),
                'volume_mm3': float(s.Volume)
            }

        if op == 'translate_object':
            o = doc.getObject(str(a.get('name', '')))
            if o is None:
                return {'ok': False, 'error': 'Objet introuvable.'}
            dx = float(a.get('dx', 0))
            dy = float(a.get('dy', 0))
            dz = float(a.get('dz', 0))
            o.Placement.Base = o.Placement.Base.add(App.Vector(dx, dy, dz))
            doc.recompute()
            return {'ok': True, 'translated': o.Name, 'delta_mm': [dx, dy, dz]}

        if op == 'delete_object':
            n = str(a.get('name', ''))
            if doc.getObject(n) is None:
                return {'ok': False, 'error': 'Objet introuvable: ' + n}
            doc.removeObject(n)
            doc.recompute()
            return {'ok': True, 'deleted': n}

        if op == 'recompute':
            doc.recompute()
            bad = [
                o.Name for o in doc.Objects
                if hasattr(o, 'Shape') and not o.Shape.isNull() and not o.Shape.isValid()
            ]
            return {'ok': True, 'invalid_shapes': bad}

        if op == 'save_document':
            p = os.path.abspath(str(a.get('path', '')))
            if not p:
                return {'ok': False, 'error': 'Chemin manquant.'}
            if not p.lower().endswith('.fcstd'):
                p += '.FCStd'
            doc.saveAs(p)
            return {'ok': True, 'saved_to': p}

        if op in ('export_step', 'export_stl'):
            ns = a.get('names', [])
            ns = [ns] if isinstance(ns, str) else ns
            objs = [doc.getObject(str(n)) for n in ns]
            objs = [o for o in objs if o is not None]
            if not objs:
                return {'ok': False, 'error': 'Aucun objet valide à exporter.'}
            p = os.path.abspath(str(a.get('path', '')))
            if not p:
                return {'ok': False, 'error': 'Chemin manquant.'}
            if op == 'export_step':
                if not p.lower().endswith(('.step', '.stp')):
                    p += '.step'
                Part.export(objs, p)
            else:
                import Mesh
                if not p.lower().endswith('.stl'):
                    p += '.stl'
                Mesh.export(objs, p)
            return {'ok': True, 'exported': p, 'objects': [o.Name for o in objs]}

        return {'ok': False, 'error': 'Opération non gérée.'}


class AIMechanicalEngineerPanel(QtWidgets.QWidget):
    def __init__(self, start_bridge=True, check_connection=True):
        super().__init__()
        self.setWindowTitle('AI Mechanical Engineer')
        self.bridge = FreeCADBridge(self, start_http=start_bridge)
        self.worker = None
        self.session_id = None
        self.auth_worker = None
        self.auth_events = queue.Queue()
        self.storage = os.path.join(APP_DIR, 'codex_runs')
        try:
            with open(os.path.join(self.storage, 'latest.json'), encoding='utf-8') as f:
                self.session_id = json.load(f).get('session_id')
        except (OSError, ValueError):
            pass

        lay = QtWidgets.QVBoxLayout(self)
        intro = QtWidgets.QLabel(
            'Décrivez votre pièce. Codex utilisera les outils MCP pour inspecter et construire la géométrie dans le document actif.'
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)

        row = QtWidgets.QHBoxLayout()
        self.auth = QtWidgets.QLabel('État Codex non vérifié')
        self.login = QtWidgets.QPushButton('Authentifier Codex')
        self.login.clicked.connect(self.start_login)
        row.addWidget(self.auth, 1)
        row.addWidget(self.login)
        lay.addLayout(row)

        self.prompt = QtWidgets.QPlainTextEdit()
        self.prompt.setPlaceholderText('Ex. : crée un bloc 80 × 40 × 8 mm, puis inspecte ses dimensions.')
        self.prompt.setMinimumHeight(100)
        lay.addWidget(self.prompt)

        self.allow_changes = QtWidgets.QCheckBox(
            'Autoriser les modifications du document (création, déplacement, suppression, sauvegarde, export)'
        )
        self.allow_changes.setChecked(False)
        lay.addWidget(self.allow_changes)

        row = QtWidgets.QHBoxLayout()
        self.send = QtWidgets.QPushButton('Envoyer à Codex')
        self.send.clicked.connect(self.send_prompt)
        self.check = QtWidgets.QPushButton('Vérifier la connexion')
        self.check.clicked.connect(self.check_codex)
        row.addWidget(self.send)
        row.addWidget(self.check)
        lay.addLayout(row)

        row = QtWidgets.QHBoxLayout()
        self.status = QtWidgets.QLabel('En attente — 00:00:00')
        self.activity = QtWidgets.QProgressBar()
        self.activity.setRange(0, 1)
        self.activity.setValue(0)
        self.stop_button = QtWidgets.QPushButton('Arrêter')
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_task)
        self.resume_button = QtWidgets.QPushButton('Poursuivre la session')
        self.resume_button.setEnabled(bool(self.session_id))
        self.resume_button.clicked.connect(self.resume_prompt)
        self.new_button = QtWidgets.QPushButton('Nouvelle session')
        self.new_button.clicked.connect(self.new_session)
        row.addWidget(self.status)
        row.addWidget(self.activity)
        row.addWidget(self.stop_button)
        lay.addLayout(row)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.resume_button)
        row.addWidget(self.new_button)
        self.timeout_minutes = QtWidgets.QSpinBox()
        self.timeout_minutes.setRange(0, 525600)
        self.timeout_minutes.setSuffix(' min (0 = illimité)')
        self.settings = QtCore.QSettings('FreeCAD', 'AIMechanicalEngineer')
        self.timeout_minutes.setValue(int(self.settings.value('codex_timeout_minutes', 0)))
        row.addWidget(QtWidgets.QLabel('Durée maximale :'))
        row.addWidget(self.timeout_minutes)
        lay.addLayout(row)

        self.output = QtWidgets.QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumBlockCount(10000)
        lay.addWidget(self.output, 1)

        note = QtWidgets.QLabel(
            'Les modifications sont bloquées par défaut. Faites une sauvegarde avant toute opération importante.'
        )
        note.setWordWrap(True)
        note.setStyleSheet('color:#777')
        lay.addWidget(note)

        self.poll = QtCore.QTimer()
        self.poll.setInterval(100)
        self.poll.timeout.connect(self.poll_worker)
        self.poll.start()
        if check_connection:
            self.check_codex()

    def log(self, s):
        message = str(s)
        if len(message) > 16000:
            message = message[:16000] + '\n[Affichage abrégé ; consulter les journaux de tâche pour la sortie complète.]'
        self.output.appendPlainText(message)

    def codex_path(self):
        return shutil.which('codex') or shutil.which('codex.cmd')

    def check_codex(self):
        if self.auth_worker and self.auth_worker.is_alive():
            return
        c = self.codex_path()
        if not c:
            self.auth.setText('Codex CLI introuvable')
            return
        self.check.setEnabled(False)
        def check():
            try:
                prefix = command_for(c)
                prefix = prefix[:prefix.index('exec')]
                r = subprocess.run(prefix + ['login', 'status'], capture_output=True,
                                   text=True, encoding='utf-8', errors='replace', timeout=15,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                self.auth_events.put(('Codex authentifié' if r.returncode == 0
                                      else 'Codex installé — connexion à vérifier',
                                      (r.stdout + '\n' + r.stderr).strip()))
            except Exception as error:
                self.auth_events.put(('État Codex inconnu', str(error)))
        self.auth_worker = threading.Thread(target=check, daemon=True)
        self.auth_worker.start()

    def start_login(self):
        c = self.codex_path()
        if not c:
            QtWidgets.QMessageBox.warning(self, 'Codex absent', 'Lancez Install_Codex.ps1.')
            return
        subprocess.Popen(
            f'"{c}" login',
            shell=True,
            creationflags=getattr(subprocess, 'CREATE_NEW_CONSOLE', 0)
        )
        self.log('Connectez-vous dans la fenêtre ouverte avec votre compte ChatGPT.')

    def send_prompt(self):
        if self.worker and self.worker.is_alive():
            return

        q = self.prompt.toPlainText().strip()
        c = self.codex_path()

        if not q:
            QtWidgets.QMessageBox.information(self, 'Demande vide', 'Décrivez la pièce ou la modification.')
            return
        if not c:
            QtWidgets.QMessageBox.warning(self, 'Codex absent', 'Installez Codex CLI.')
            return
        if not os.path.exists(CONNECTION_FILE):
            QtWidgets.QMessageBox.warning(self, 'MCP indisponible', 'Réactivez l’atelier FreeCAD.')
            return

        try:
            with open(PROMPT_FILE, encoding='utf-8') as f:
                rules = f.read()
        except Exception:
            rules = 'Tu es un ingénieur mécanique expert FreeCAD. Utilise uniquement les outils MCP FreeCAD.'

        consent = (
            'L’utilisateur autorise les modifications pour cette session.'
            if self.allow_changes.isChecked()
            else 'L’utilisateur n’autorise aucune modification. Inspection en lecture seule.'
        )

        prompt = (
            rules + '\n\nCONTEXTE : ' + consent +
            '\n\nDEMANDE :\n' + q +
            '\n\nInspecte le document, utilise les outils MCP si nécessaire, '
            'vérifie les résultats et rends compte des dimensions et hypothèses.'
        )

        try:
            command = command_for(c, self.session_id)
        except Exception as error:
            self.log(str(error))
            return
        minutes = self.timeout_minutes.value()
        self.settings.setValue('codex_timeout_minutes', minutes)
        self.bridge.cancel_requested = False
        self.bridge.verifications.clear()
        self.worker = CodexRunner(command, prompt, WORKBENCH_DIR, self.storage,
                                  session_id=self.session_id, timeout=minutes * 60)
        self.send.setEnabled(False)
        self.resume_button.setEnabled(False)
        self.new_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.timeout_minutes.setEnabled(False)
        self.activity.setRange(0, 0)
        self.log('\n--- Demande ---\n' + q + '\nCodex travaille…')
        self.worker.start()
        self.prompt.clear()

    def resume_prompt(self):
        if not self.session_id:
            return
        if not self.prompt.toPlainText().strip():
            self.prompt.setPlainText('Poursuis la tâche interrompue à partir du dernier résultat vérifié. '
                                     'Inspecte l’état réel avant toute nouvelle modification.')
        self.send_prompt()

    def new_session(self):
        if self.worker and self.worker.is_alive():
            return
        self.session_id = None
        # Do not leave the previous thread selected after a workbench restart.
        os.makedirs(self.storage, exist_ok=True)
        with open(os.path.join(self.storage, 'latest.json'), 'w', encoding='utf-8') as f:
            json.dump({'session_id': None, 'state': 'En attente'}, f)
        self.resume_button.setEnabled(False)
        self.status.setText('En attente — 00:00:00')
        self.log('Nouvelle session sélectionnée ; les anciens journaux sont conservés.')

    def stop_task(self):
        if self.worker and self.worker.is_alive():
            # The slot runs on Qt's thread, after any current synchronous CAD operation.
            self.bridge.cancel_requested = True
            self.worker.stop()
            self.stop_button.setEnabled(False)
            self.log('Arrêt demandé ; les transactions déjà validées sont conservées.')

    def poll_worker(self):
        while not self.auth_events.empty():
            state, message = self.auth_events.get_nowait()
            self.auth.setText(state)
            self.log(message)
            self.check.setEnabled(True)
        if not self.worker:
            return
        seconds = int(time.monotonic() - self.worker.started)
        self.status.setText('%s — %02d:%02d:%02d' % (
            self.worker.state, seconds // 3600, seconds // 60 % 60, seconds % 60))
        # Bound each tick so a verbose child cannot starve the FreeCAD event loop.
        tick_started = time.monotonic()
        for _ in range(80):
            if time.monotonic() - tick_started > 0.02:
                break
            try:
                kind, value = self.worker.get_event()
            except queue.Empty:
                break
            if kind == 'session':
                self.session_id = value
                self.log('Session Codex : ' + value)
            elif kind == 'done':
                self.log(value + ' — journaux : ' + self.worker.run_dir)
            else:
                self.log(value)
        dropped = self.worker.take_dropped_ui_events()
        if dropped:
            self.log('%d lignes de sortie ont été omises de l’affichage; les journaux JSONL complets sont conservés.' % dropped)
        if not self.worker.is_alive() and not self.worker.has_pending_events():
            self.session_id = self.worker.session_id
            self.worker = None
            self.send.setEnabled(True)
            self.resume_button.setEnabled(bool(self.session_id))
            self.new_button.setEnabled(True)
            self.stop_button.setEnabled(False)
            self.timeout_minutes.setEnabled(True)
            self.activity.setRange(0, 1)
            self.activity.setValue(1)

    def closeEvent(self, e):
        if self.worker and self.worker.is_alive():
            self.stop_task()
            self.log('Attendez la fin de l’arrêt avant de fermer le panneau.')
            e.ignore()
            return
        self.bridge.stop()
        e.accept()


class AIMechanicalEngineerWorkbench(Gui.Workbench):
    MenuText = 'AI Mechanical Engineer'
    ToolTip = 'Assistant mécanique connecté à Codex via MCP'
    Icon = ''

    def Initialize(self):
        self.panel = None
        self.dock = None
        Gui.addCommand('ShowAIMechanicalEngineer', ShowAIMechanicalEngineerCommand())
        self.appendMenu('AI Mechanical Engineer', ['ShowAIMechanicalEngineer'])
        self.appendToolbar('AI Mechanical Engineer', ['ShowAIMechanicalEngineer'])

    def GetClassName(self):
        return 'Gui::PythonWorkbench'

    def Activated(self):
        if self.panel is None:
            self.panel = AIMechanicalEngineerPanel()
            self.dock = QtWidgets.QDockWidget('AI Mechanical Engineer', Gui.getMainWindow())
            self.dock.setObjectName('AIMechanicalEngineerDock')
            self.dock.setWidget(self.panel)
            Gui.getMainWindow().addDockWidget(QtCore.Qt.RightDockWidgetArea, self.dock)
        self.dock.show()

    def Deactivated(self):
        pass

    def ContextMenu(self, recipient):
        pass

    def GetMenuNames(self):
        return []

    def ShowAIMechanicalEngineer(self):
        self.Activated()


class ShowAIMechanicalEngineerCommand:
    def GetResources(self):
        return {
            'MenuText': 'Ouvrir le panneau IA',
            'ToolTip': 'Afficher AI Mechanical Engineer'
        }

    def Activated(self):
        for wb in Gui.listWorkbenches():
            if wb == 'AIMechanicalEngineerWorkbench':
                Gui.activateWorkbench(wb)
                break
