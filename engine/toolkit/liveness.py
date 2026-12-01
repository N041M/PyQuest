"""Liveness: a construct only counts if it can change the behavior.

Construct checks used to scan the whole file, so decorative code (an unused
`x = 1 * 1`, an `if False: pass`, a print() routed to a StringIO) could
satisfy them while a trick computed the real answer. Liveness is mutation
analysis applied to the learner's code: ablate the candidate node (remove the
statement / substitute the expression with a sentinel), re-run the program
against the recorded inputs in-process, and require the behavior to change.
A construct that survives ablation unchanged is decorative and does not count.

Judgment rules (chosen to protect honest code first):
  - statement removal:  any change OR a crash counts as live (removing a
    needed assignment usually crashes with NameError);
  - expression substitution: only a CLEAN run with different output counts as
    live; a crashed run is inconclusive and the next sentinel is tried (so
    type-fragile chaff engineered to crash stays dead). In import mode a
    replayed call that raises where the baseline call didn't (a "\x00RAISES"
    entry that differs from the baseline's) is a crash for this purpose,
    never "changed behavior" -- counting it as change would let crash-chaff
    pass any construct check;
  - containers and all-crash expressions fall back to the reachability
    tripwire (see _tripwire), which likewise accepts a new raise as proof
    the construct executes;
  - if the baseline itself cannot be reproduced in-process, liveness degrades
    to the plain AST check (never block a learner on a harness quirk;
    audit.py would catch any weakening this opens).

Mixin contract -- needs the tape and the guard:
    self.path, self.mode                  (facade)
    self.guard / self._guarded / self.put_file / self.timeout  (RunnersMixin)
    self._runs, self._calls               the tape (RunnersMixin fills it)
    self._tree, self._live_base, self._live_base_done   caches (facade inits)
"""

import ast
import copy
import os
import sys
import tempfile

from .errors import (PuzzleSyntaxError, PuzzleCrashError,
                     LessonNotUsedError)
from .textutil import normalize


class LivenessMixin:

    _SENTINELS = (987654321, "\x00sentinel\x00", 0, 1, "x", "", None, 0.5,
                  ["\x00item"], [("\x00key", 987654321)],
                  {"\x00key": 987654321}, {"\x00elem"})
    _LIVE_TIMEOUT = 2          # seconds per ablated re-run

    # ---- the AST, shared by every source-aware check ------------------------
    def tree(self):
        if self._tree is None:
            try:
                self._tree = ast.parse(self.source())
            except SyntaxError as e:
                raise PuzzleSyntaxError("line %s: %s" % (e.lineno, e.msg))
        return self._tree

    def _find(self, pred):
        """Walk-order indices of nodes matching pred (stable across copies)."""
        return [i for i, n in enumerate(ast.walk(self.tree())) if pred(n)]

    def _node(self, idx):
        return list(ast.walk(self.tree()))[idx]

    # ---- behavior signatures: what the program DOES on the recorded inputs --
    def _live_cases(self):
        """The recorded inputs liveness replays (capped for speed: keep enough
        leading authored edge cases plus trailing randomized runs)."""
        runs = self._runs
        if len(runs) > 12:
            runs = runs[:8] + runs[-4:]
        return runs

    def _exec_script(self, tree, stdin, files):
        """One in-process run of (possibly ablated) script source, capturing
        both stdout and any files written inside a fresh sandbox."""
        code = compile(tree, self.path, "exec")
        saved_sb = self.guard._sandbox
        saved_argv = sys.argv
        with tempfile.TemporaryDirectory(prefix="pyquest_live_") as live_sb:
            self.guard._sandbox = live_sb
            sys.argv = [self.path]
            try:
                for name, content in (files or {}).items():
                    self.put_file(name, content)
                self._guarded("liveness", exec, code,
                              {"__name__": "__main__", "__file__": self.path},
                              _stdin=stdin)
                written = []
                for fn in sorted(os.listdir(live_sb)):
                    fp = os.path.join(live_sb, fn)
                    if os.path.isfile(fp):
                        try:
                            with open(fp, encoding="utf-8", errors="replace") as f:
                                written.append((fn, normalize(f.read())))
                        except OSError:
                            pass
            finally:
                sys.argv = saved_argv
                self.guard._sandbox = saved_sb
        if written:
            return "%s\x00FILES:%r" % (normalize(self.printed), written)
        return normalize(self.printed)

    def _script_sig(self, tree):
        sig = []
        for stdin, files, _ in self._live_cases():
            try:
                sig.append(self._exec_script(tree, stdin, files))
            except BaseException:
                sig.append("\x00CRASH")
        return sig

    def _import_sig(self, tree):
        """Re-import (possibly ablated) source and replay the recorded calls;
        the signature is every result + everything printed."""
        code = compile(tree, self.path, "exec")
        g = {"__name__": "pyquest_solution_under_test", "__file__": self.path}
        try:
            self._guarded("liveness", exec, code, g)
        except BaseException:
            return ["\x00CRASH"]
        sig = ["module:" + normalize(self.printed)]
        for name, args, kwargs in self._calls:
            fn = g.get(name)
            if not callable(fn):
                sig.append(name + ":missing")
                continue
            try:
                a, k = copy.deepcopy(args), copy.deepcopy(kwargs)
            except Exception:
                a, k = args, kwargs
            try:
                r = self._guarded("liveness", fn, *a, **k)
                sig.append("%s:%r|%s" % (name, r, normalize(self.printed)))
            except PuzzleCrashError:
                sig.append(name + ":\x00CRASH")
            except Exception as e:
                # a learner exception, marked so the verdict can tell "raises
                # where the baseline didn't" (a crash) from real output change
                sig.append("%s:\x00RAISES %s" % (name, type(e).__name__))
        sig.extend(self._object_sig(g))
        return sig

    def _object_sig(self, g):
        """Replay the object tape (make/method/attr) against re-imported module
        globals `g`, threading tape-made objects through an index list so the
        indices recorded in call order line up. Each op contributes its result
        (or a crash marker) to the signature. Empty when the tape isn't
        replayable -- some op touched an object the tape never made."""
        if not self._ops or not self._ops_replayable:
            return []
        sig, objs = [], []
        for op in self._ops:
            kind = op[0]
            try:
                if kind == "make":
                    _, cls, args, kwargs = op
                    c = g.get(cls)
                    if not isinstance(c, type):
                        sig.append("make:%s:missing" % cls)
                        objs.append(None)
                        continue
                    a, k = copy.deepcopy(args), copy.deepcopy(kwargs)
                    o = self._guarded("liveness", c, *a, **k)
                    objs.append(o)
                    sig.append("make:%s:ok" % cls)
                elif kind == "method":
                    _, ref, name, args, kwargs = op
                    o = objs[ref]
                    m = getattr(o, name, None)
                    a, k = copy.deepcopy(args), copy.deepcopy(kwargs)
                    r = self._guarded("liveness", m, *a, **k)
                    objs.append(r)
                    sig.append("method:%s:%r|%s"
                               % (name, r, normalize(self.printed)))
                else:                                    # attr
                    _, ref, name = op
                    sig.append("attr:%s:%r" % (name, getattr(objs[ref], name)))
            except PuzzleCrashError:
                sig.append(kind + ":\x00CRASH")
                if kind in ("make", "method"):
                    objs.append(None)
            except Exception as e:
                sig.append("%s:\x00RAISES %s" % (kind, type(e).__name__))
                if kind in ("make", "method"):
                    objs.append(None)
        return sig

    def _signature(self, tree):
        old = self.timeout
        self.timeout = min(self._LIVE_TIMEOUT, old)
        try:
            if self.mode == "script":
                return self._script_sig(tree)
            return self._import_sig(tree)
        finally:
            self.timeout = old

    def _baseline(self):
        """The unablated program's in-process behavior, or None when liveness
        cannot run (nothing recorded / not reproducible) -- degrade safely."""
        if not self._live_base_done:
            self._live_base_done = True
            if self.mode == "script":
                has = self._runs
            else:
                has = self._calls or (self._ops if self._ops_replayable else [])
            if has:
                try:
                    base = self._signature(copy.deepcopy(self.tree()))
                except Exception:
                    base = None
                if base and not any("\x00CRASH" in s for s in base):
                    self._live_base = base
        return self._live_base

    # ---- ablation: one mutated copy of the tree -----------------------------
    @staticmethod
    def _swap_node(tree, target, new):
        """Replace `target` wherever it sits in its parent's fields."""
        for parent in ast.walk(tree):
            for field, value in ast.iter_fields(parent):
                if value is target:
                    setattr(parent, field, new)
                    return True
                if isinstance(value, list):
                    for i, item in enumerate(value):
                        if item is target:
                            value[i] = new
                            return True
        return False

    @staticmethod
    def _bound_names(node):
        """Names assigned or imported by `node` (excluding nested def/class
        scopes), used to stub out statement removal without fake NameErrors."""
        names = []
        stack = [node]
        while stack:
            cur = stack.pop()
            if cur is not node and isinstance(
                    cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                          ast.Lambda)):
                continue
            if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Store):
                if cur.id not in names:
                    names.append(cur.id)
            elif isinstance(cur, (ast.Import, ast.ImportFrom)):
                for alias in cur.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    if bound != "*" and bound not in names:
                        names.append(bound)
            elif isinstance(cur, ast.ExceptHandler) and cur.name:
                if cur.name not in names:
                    names.append(cur.name)
            stack.extend(ast.iter_child_nodes(cur))
        return names

    def _ablate(self, idx, action, payload):
        """A deep copy of the tree with one node ablated, or None if the
        ablation cannot be expressed."""
        tree = copy.deepcopy(self.tree())
        target = list(ast.walk(tree))[idx]      # walk order is copy-stable
        if action == "remove":
            bound = self._bound_names(target)
            if bound:
                stubs = [ast.Assign(
                    targets=[ast.Name(id=n, ctx=ast.Store())],
                    value=ast.Constant(value=987654321)) for n in bound]
                repl = ast.If(test=ast.Constant(value=True),
                              body=stubs, orelse=[])
            else:
                repl = ast.Pass()
            ok = self._swap_node(tree, target, repl)
        elif action == "unwrap_try":
            body = list(target.body) + list(target.finalbody)
            repl = (ast.If(test=ast.Constant(value=True), body=body, orelse=[])
                    if body else ast.Pass())
            ok = self._swap_node(tree, target, repl)
        elif action == "subst":
            new = ast.parse(repr(payload), mode="eval").body
            ok = self._swap_node(tree, target, new)
        elif action == "dropkw":
            target.keywords = [k for k in target.keywords
                               if k.arg != payload]
            ok = True
        elif action == "trim":
            target.args = target.args[:1]
            ok = True
        else:
            ok = False
        if not ok:
            return None
        return ast.fix_missing_locations(tree)

    _ABLATIONS = {
        "stmt": (("remove", None),),
        "try_unwrap": (("unwrap_try", None),),
        "bool": (("subst", True), ("subst", False)),
        "trim": (("trim", None),),
    }

    @staticmethod
    def _entry_crashed(a, b):
        """Did ablated entry `a` crash where baseline entry `b` did not? A
        guard-level crash always counts; a learner exception (\\x00RAISES)
        counts only when the entry differs from the baseline's -- a call that
        raises identically in both runs was simply not affected."""
        return "\x00CRASH" in a or ("\x00RAISES" in a and a != b)

    def _tripwire(self, idx):
        """Reachability: substitute the node with an expression that raises
        the moment it is evaluated. A crash proves the construct executes;
        a clean identical run proves it sits in dead code. The weaker bar for
        constructs whose VALUE can't be probed -- an accumulator dict/set
        starts empty by design, so no sentinel content shows up in the
        output, and a sorted() feeding dict lookups crashes on every foreign
        sentinel key. In import mode the trap surfaces as the replayed call
        raising (a \\x00RAISES entry the baseline lacks), so that counts as
        the crash too."""
        try:
            tree = copy.deepcopy(self.tree())
            target = list(ast.walk(tree))[idx]
            trap = ast.parse("1 // 0", mode="eval").body
            if not self._swap_node(tree, target, trap):
                return True                      # cannot judge: count it
            sig = self._signature(ast.fix_missing_locations(tree))
        except Exception:
            return True                          # cannot judge: count it
        base = self._live_base or []
        return any(self._entry_crashed(a, base[i] if i < len(base) else "")
                   for i, a in enumerate(sig))

    # ---- the verdict ---------------------------------------------------------
    def _is_live(self, idx, kind):
        base = self._baseline()
        if base is None:
            return True                          # cannot judge: count it
        if kind in self._ABLATIONS:
            ablations = self._ABLATIONS[kind]
        elif kind.startswith("kw:"):
            ablations = (("dropkw", kind[3:]),)
        else:                                    # "expr" / "container"
            ablations = tuple(("subst", s) for s in self._SENTINELS)
        clean_seen = False
        for action, payload in ablations:
            try:
                tree = self._ablate(idx, action, payload)
                sig = self._signature(tree) if tree is not None else None
            except Exception:
                sig = None
            if sig is None:
                if kind in ("stmt", "try_unwrap"):
                    return True                  # could not even compile: vital
                continue
            crashed = diffed = False
            for a, b in zip(sig, base):
                if self._entry_crashed(a, b):
                    crashed = True
                elif a != b:
                    diffed = True
            if diffed:
                return True                      # a clean entry changed behavior
            if crashed:
                if kind in ("stmt", "try_unwrap"):
                    return True                  # removal broke it: it mattered
            else:
                clean_seen = True                # a fully clean, unchanged run
        if kind == "container":
            return self._tripwire(idx)           # executing at all is the bar
        if kind in ("expr", "bool") and not clean_seen:
            return self._tripwire(idx)           # every sentinel crashed
        return False

    def _live_filter(self, found, kind, min_count=1):
        """The subset of candidate node-indices that are live, short-circuited
        once min_count are found. Degrades to 'all' when liveness can't run."""
        if self._baseline() is None:
            return found
        live = []
        for idx in found:
            if self._is_live(idx, kind):
                live.append(idx)
                if len(live) >= min_count:
                    break
        return live

    DECORATIVE = ("only in code that never affects the output -- "
                  "decorative code doesn't count")

    def _require_live(self, want, missing, found, kind, because, min_count=1):
        if len(found) < min_count:
            raise LessonNotUsedError(want, missing, because)
        if len(self._live_filter(found, kind, min_count)) < min_count:
            raise LessonNotUsedError(want, self.DECORATIVE, because)

    def require_live(self, want, missing, found, kind, because="",
                     min_count=1):
        """Public extension seam for bespoke puzzle checks.

        A complex puzzle's tests.py can compose its own structural check from
        audited parts: find candidate nodes with `T.tree()` (walk-order
        indices, e.g. via enumerate(ast.walk(T.tree()))), then demand they be
        live. `kind` is "stmt" (removal must change behavior; crash counts),
        "expr" (sentinel substitution must change a clean run), "bool",
        "container" (reachability bar), "trim", or "kw:<name>". Ship a
        dodges.py entry alongside any bespoke check (docs/SCHEMA.md)."""
        self._require_live(want, missing, found, kind, because, min_count)
