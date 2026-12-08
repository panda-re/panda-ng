"""Offline tests of the real Python observer wrappers, without loading an engine.

Run: python3 tests/static/replay_policy.py
AST extraction avoids importing pandare2 (which requires built native bindings).
Native/replay integration is covered separately by tests/replay_guard.py.
"""
import ast
import importlib.util
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest

PANDA_TEST = dict(area="rr", tier="static", nix_check="replay-policy")


ROOT = Path(__file__).resolve().parents[2]
tree = ast.parse((ROOT / 'python/core/pandare2/panda.py').read_text())
methods = {'_check_guest_mutation', '_check_unlogged_mutation', '_check_rr_observers', '_catching',
           '_replay_mode_cell', 'record', 'run_replay'}
panda = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Panda')
selected = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_wrapper_maker']
selected += [ast.ClassDef(name='Policy', bases=[], keywords=[], decorator_list=[],
                          body=[n for n in panda.body if isinstance(n, ast.FunctionDef) and n.name in methods])]
spec = importlib.util.spec_from_file_location('guest', ROOT / 'python/core/pandare2/guest.py')
guest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guest)
def _no_ffi():
    # No engine here (and no cffi): _replay_mode_cell falls back to asking the engine per call
    raise OSError("no engine")


ns = {'_WRAPPER_MAKERS': {}, '_OBSERVER_CODES': set(), '_getframe': sys._getframe, 'FFI': _no_ffi,
      'GuestWriteRefused': guest.GuestWriteRefused}
exec(compile(ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])),
             str(ROOT / 'python/core/pandare2/panda.py'), 'exec'), ns)
Policy = ns['Policy']


class ReplayPolicy(unittest.TestCase):
    def setUp(self):
        self.replay = False
        self.record = False
        self.errors = []
        self.p = Policy()
        self.p.libpanda = SimpleNamespace(
            PANDA_MODE_RR=4,
            rr_in_replay=lambda: self.replay,
            panda_guest_mutation_allowed=lambda: not (self.replay or self.record))
        self.p._callback_raised = self.errors.append
        self.p._exit = False

    def test_live_mutator_and_observer(self):
        self.p._catching(lambda: self.p._check_guest_mutation('write'), 0)()
        self.assertEqual(self.errors, [])
        self.p._catching(lambda: self.p._check_guest_mutation('write'), 0,
                         observe_only=True)()
        self.assertIsInstance(self.errors.pop(), PermissionError)
        self.p._check_guest_mutation('write after observer')

    def test_observer_on_another_thread(self):
        # An observe-only callback running on one thread doesn't refuse a write on another
        inside, release = threading.Event(), threading.Event()
        def observer():
            inside.set()
            release.wait(10)
        t = threading.Thread(target=self.p._catching(observer, 0, observe_only=True))
        t.start()
        self.assertTrue(inside.wait(10))
        try:
            self.p._catching(lambda: self.p._check_guest_mutation('write'), 0)()
            self.p._check_guest_mutation('write outside callbacks')
        finally:
            release.set()
            t.join()
        self.assertEqual(self.errors, [])

    def test_hypercall_handler_is_not_an_observer(self):
        # A hypercall handler's wrapper has no rr check, so its source is an observe-only
        # wrapper's: it must still be told apart from one (code objects compare by content)
        self.p._catching(lambda a: None, 1, observe_only=True)(0)
        self.p._catching(lambda a: self.p._check_guest_mutation('write'), 1, hypercall=True)(0)
        self.assertEqual(self.errors, [])

    def test_nested_mutator_cannot_escape_observer(self):
        inner = self.p._catching(lambda: self.p._check_guest_mutation('write'), 0)
        self.p._catching(inner, 0, observe_only=True)()
        self.assertIsInstance(self.errors.pop(), PermissionError)

    def test_replay_entry_and_late_registration(self):
        early = self.p._catching(lambda: self.fail('mutator executed'), 0)
        self.replay = True
        early()
        self.assertIsInstance(self.errors.pop(), PermissionError)
        with self.assertRaises(ValueError):
            self.p._catching(lambda: None, 0)
        # Logged writes are the engine's to refuse; what it can't log is refused here
        self.p._check_guest_mutation('outside callback')
        with self.assertRaises(PermissionError):
            self.p._check_unlogged_mutation('reset')

    def test_recording_rejects_unlogged_mutators(self):
        early = self.p._catching(lambda: self.fail('mutator executed'), 0)
        self.record = True
        early()
        self.assertIsInstance(self.errors.pop(), PermissionError)
        with self.assertRaises(ValueError):
            self.p._catching(lambda: None, 0)
        with self.assertRaises(PermissionError):
            self.p._check_unlogged_mutation('unlogged write')
        self.p._catching(lambda: None, 0, observe_only=True)()
        self.assertEqual(self.errors, [])

    def test_rr_preflight_checks_python_bridges(self):
        self.p.registered_callbacks = {}
        self.p._ppp_observers = {}
        self.p.hook_list = []
        self.p.hypercalls = {}
        self.p._check_rr_observers()
        self.p._ppp_observers['mutator'] = False
        with self.assertRaises(ValueError):
            self.p._check_rr_observers()
        self.p._ppp_observers['mutator'] = True
        self.p._check_rr_observers()
        self.p.registered_callbacks['unsafe'] = dict(enabled=True, observe_only=False, modes=4)
        with self.assertRaises(ValueError):
            self.p._check_rr_observers()
        self.p.registered_callbacks['unsafe']['enabled'] = False
        self.p._check_rr_observers()
        self.p.registered_callbacks['incompatible'] = dict(enabled=True, observe_only=True, modes=1)
        with self.assertRaises(ValueError):
            self.p._check_rr_observers()
        self.p.registered_callbacks.clear()
        # panda.hook's Hook handles: each knows whether it is enabled and observe-only.
        hook = type('Hook', (), {'enabled': True, 'observe_only': False})()
        self.p.hook_list = [hook]
        with self.assertRaises(ValueError):
            self.p._check_rr_observers()
        hook.enabled = False
        self.p._check_rr_observers()
        hook.enabled = True
        hook.observe_only = True
        self.p._check_rr_observers()
        def hypercall():
            pass
        # A mutating @hypercall handler's writes are recorded and replayed, if it says it mutates
        self.p.hypercalls[hypercall] = [None, 123, False, False]
        with self.assertRaises(ValueError):
            self.p._check_rr_observers()
        self.p.hypercalls[hypercall][3] = True
        self.p._check_rr_observers()
        self.p.hypercalls[hypercall] = [None, 123, True, False]
        self.p._check_rr_observers()
        def hypersyscall():
            pass
        self.p.hypercalls[hypersyscall] = [None, object()]
        with self.assertRaises(ValueError):
            self.p._check_rr_observers()

    def test_public_rr_entry_checks_before_native_requests(self):
        self.p._needs_tcg = lambda operation: None
        self.p._needs_engine = lambda operation: None
        self.p.capabilities = ('record',)
        self.p.registered_callbacks = {'unsafe': dict(enabled=True, observe_only=False, modes=4)}
        self.p._ppp_observers = {}
        self.p.hook_list = []
        self.p.hypercalls = {}
        # No FFI/native request or replay file lookup may happen before rejection.
        with self.assertRaisesRegex(ValueError, 'observe_only'):
            self.p.record('unused')
        with self.assertRaisesRegex(ValueError, 'observe_only'):
            self.p.run_replay('unused')

    def test_observer_results_and_exception_unwind(self):
        self.replay = True
        boolean = SimpleNamespace(cname='_Bool')
        self.assertTrue(self.p._catching(lambda: True, 0, boolean,
                                        observe_only=True)())
        def fail():
            raise RuntimeError('observer failed')
        self.assertIsNone(self.p._catching(fail, 0, observe_only=True)())
        self.assertIsInstance(self.errors.pop(), RuntimeError)

    def test_exception_passthrough_on_rejected_mutator(self):
        callback = self.p._catching(lambda cpu, index: -1, 2,
                                   SimpleNamespace(cname='int'), passthrough=True)
        self.replay = True
        self.assertEqual(callback(None, 23), 23)
        self.assertIsInstance(self.errors.pop(), PermissionError)


if __name__ == '__main__':
    unittest.main()
