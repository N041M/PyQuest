"""Engine self-test: every guarantee the execution guard and toolkit make,
verified directly. Split out of audit.py (`python3 tools/audit.py --engine`
dispatches here) because it tests the ENGINE, not the puzzles -- a different
concern from the conformance + anti-sidestep audit, and one that is emphatically
NOT "safe to delete". Run it after any change to engine/toolkit/.
"""

import io
import os
import re
import json
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.toolkit import (Toolkit, PuzzleSyntaxError, MissingSymbolError,
                            WrongResultError, PuzzleCrashError)

# ---- engine self-test: the guard's guarantees, pinned ----------------------
def _engine_selftest():
    """Every protection the execution guard promises, verified directly.
    Run after any change to the toolkit package."""
    results = []

    def case(label, fn):
        try:
            fn()
        except AssertionError as e:
            results.append((label, "FAIL: %s" % e))
        except Exception as e:
            results.append((label, "FAIL: %s: %s" % (type(e).__name__, e)))
        else:
            results.append((label, "ok"))

    def learner(code, mode="import"):
        fd, path = tempfile.mkstemp(suffix=".py", prefix="pyquest_selftest_")
        os.close(fd)
        with open(path, "w") as f:
            f.write(code)
        return path, Toolkit(path, mode, timeout=1)

    def crashes(fn, fragment):
        try:
            fn()
        except PuzzleCrashError as e:
            assert fragment in str(e.detail), (
                "crash message %r lacks %r" % (e.detail, fragment))
            return
        raise AssertionError("expected a translated crash")

    def t_exit():
        path, T = learner("exit()\n")
        crashes(T.load, "exit()")
        os.unlink(path)

    def t_hang_call():
        path, T = learner("def f():\n    while True:\n        pass\n")
        crashes(lambda: T.call("f"), "longer than")
        os.unlink(path)

    def t_hang_unswallowable():
        path, T = learner("def f():\n    while True:\n        try:\n"
                          "            pass\n        except Exception:\n"
                          "            pass\n")
        crashes(lambda: T.call("f"), "longer than")
        os.unlink(path)

    def t_stdin_in_raises():
        path, T = learner("def f():\n    input()\n")
        crashes(lambda: T.raises(ValueError, "f"), "input()")
        os.unlink(path)

    def t_print_captured():
        path, T = learner("def f():\n    print('noise')\n    return 7\n")
        assert T.call("f") == 7
        assert T.printed == "noise\n", "stdout not captured: %r" % T.printed
        os.unlink(path)

    def t_sandbox_files():
        path, T = learner("text = open('in.txt').read()\n"
                          "open('out.txt', 'w').write(text.upper())\n",
                          mode="script")
        T.timeout = 5                      # subprocess startup needs headroom
        T.run(files={"in.txt": "abc"})
        assert T.file("out.txt") == "ABC"
        assert not os.path.exists("out.txt"), "leaked into the project dir"
        os.unlink(path)

    def t_file_missing_translated():
        path, T = learner("pass\n", mode="script")
        T.timeout = 5
        T.run()
        try:
            T.file("never.txt")
        except WrongResultError:
            os.unlink(path)
            return
        raise AssertionError("missing file should be a translated failure")

    def t_classes():
        path, T = learner(
            "class Counter:\n"
            "    def __init__(self, start):\n        self.n = start\n"
            "    def bump(self):\n        self.n += 1\n        return self.n\n")
        obj = T.make("Counter", 5)
        assert T.method(obj, "bump") == 6
        assert T.attr(obj, "n") == 6
        T.uses_class("Counter")             # the named class is present
        try:
            T.attr(obj, "missing")
        except MissingSymbolError:
            pass
        else:
            raise AssertionError("missing attr should be translated")
        os.unlink(path)

    def t_uses_class_named():
        """uses_class(name) ties the check to the symbol under test, so a decoy
        `class X: pass` beside a namedtuple can't satisfy it -- the AST-only
        cover for object puzzles, which have no liveness."""
        from engine.toolkit import LessonNotUsedError
        dodge = ("class _Decoy:\n    pass\n"
                 "from collections import namedtuple\n"
                 "Dog = namedtuple('Dog', ['name', 'age'])\n")
        path, T = learner(dodge)
        T.uses_class()                      # *a* class exists -> generic passes
        try:
            T.uses_class("Dog")             # but no `class Dog:` -> fails
        except LessonNotUsedError:
            os.unlink(path)
            return
        raise AssertionError("a decoy class satisfied uses_class('Dog')")

    def t_does_not_mutate():
        path, T = learner("def sort_copy(nums):\n    nums.sort()\n"
                          "    return nums\n")
        try:
            T.does_not_mutate("sort_copy", [3, 1, 2])
        except WrongResultError:
            os.unlink(path)
            return
        raise AssertionError("in-place sort should be caught")

    def t_does_not_mutate_uncopyable():
        # An uncopyable arg must raise loudly, never silently waive the lesson.
        path, T = learner("def f(x):\n    return x\n")
        try:
            T.does_not_mutate("f", (i for i in range(3)))   # generators: no deepcopy
        except RuntimeError as e:
            assert "deep-copyable" in str(e), "wrong message: %s" % e
            os.unlink(path)
            return
        raise AssertionError("uncopyable arg must raise, not skip the check")

    def t_eq_case_sensitive():
        # Capitalisation is part of the answer by default; leniency is opt-in.
        path, T = learner("pass\n")
        T.eq("Hello, World!", "Hello, World!")              # exact match -> ok
        T.eq("hello", "HELLO", match_case=False)            # opt out -> ok
        try:
            T.eq("hello, world!", "Hello, World!")          # wrong case -> fail
        except WrongResultError:
            os.unlink(path)
            return
        raise AssertionError("eq must reject wrong casing by default")

    def t_deep_approx():
        path, T = learner("pass\n")
        T.approx([1.0000000001, (2.0, 3)], [1, (2, 3.0000000001)])
        T.approx({"a": 0.1 + 0.2}, {"a": 0.3}, tol=1e-9)
        try:
            T.approx([1, 2], [1, 9])
        except WrongResultError:
            os.unlink(path)
            return
        raise AssertionError("wrong nested value should fail")

    def t_new_constructs():
        path, T = learner(
            "import json\nfrom os.path import join\n"
            "with open('x') as f:\n    pass\n"
            "class A:\n    pass\n"
            "def g():\n    yield 1\n"
            "h = lambda x: x\n")
        T.uses_with(); T.uses_import("json"); T.uses_class()
        T.uses_yield(); T.uses_lambda()
        T.uses_import("os.path")            # dotted module, from-import form
        T.uses_import("os")                 # prefix of a dotted from-import
        try:
            T.uses_import("random")
        except WrongResultError:
            os.unlink(path)
            return
        raise AssertionError("uses_import('random') should fail here")

    def t_generator_backstop():
        """is_generator + uses_yield make a generators puzzle sidestep-proof:
        a real generator passes both; a list-returning function with a dead
        yield fails the behavioral check; a bare genexpr fails the AST check."""
        from engine.toolkit import LessonNotUsedError
        # a real yield-based generator passes both checks
        path, T = learner("def g(n):\n    for i in range(n):\n        "
                          "yield i * i\n")
        gen = T.call("g", 3)
        T.is_generator(gen)
        T.uses_yield()
        assert list(gen) == [0, 1, 4]
        os.unlink(path)
        # a list (the obvious sidestep) must fail the behavioral check
        path, T = learner("def g(n):\n    return [i * i for i in range(n)]\n")
        try:
            T.is_generator(T.call("g", 3))
        except WrongResultError:
            os.unlink(path)
        else:
            os.unlink(path)
            raise AssertionError("is_generator must reject a list")
        # a bare generator expression is a generator, but uses no yield
        path, T = learner("def g(n):\n    return (i * i for i in range(n))\n")
        T.is_generator(T.call("g", 3))
        try:
            T.uses_yield()
        except LessonNotUsedError:
            os.unlink(path)
            return
        os.unlink(path)
        raise AssertionError("uses_yield must reject a bare genexpr")

    def t_uses_yield_scoped():
        """uses_yield(name) pins yield to the lesson's role: the named function's
        OWN body must yield. A genexpr target with a decoy yield parked in
        another function (or a dead yield in a nested inner function) passes the
        file-level uses_yield() but must fail the scoped uses_yield(name) -- a
        known Ch10 generator hole."""
        from engine.toolkit import LessonNotUsedError
        # a real yield in the named function passes both forms
        path, T = learner("def gen(n):\n    for i in range(n):\n        yield i\n")
        T.uses_yield()
        T.uses_yield("gen")
        os.unlink(path)
        # yield from in the named function also counts
        path, T = learner("def gen(n):\n    yield from range(n)\n")
        T.uses_yield("gen")
        os.unlink(path)
        # but a yield from delegating to a COMPREHENSION is the forbidden genexpr
        # in disguise -- it must NOT satisfy the scoped check
        path, T = learner("def gen(n):\n    yield from (i for i in range(n))\n")
        try:
            T.uses_yield("gen")
        except LessonNotUsedError:
            os.unlink(path)
        else:
            os.unlink(path)
            raise AssertionError("yield from a genexpr satisfied uses_yield('gen')")
        # genexpr target + a decoy yield in an UNRELATED function: file-level
        # uses_yield() is fooled, scoped uses_yield("gen") is not
        dodge = ("def _decoy():\n    yield 1\n"
                 "def gen(n):\n    return (i for i in range(n))\n")
        path, T = learner(dodge)
        T.uses_yield()                          # fooled by the decoy
        try:
            T.uses_yield("gen")
        except LessonNotUsedError:
            pass
        else:
            os.unlink(path)
            raise AssertionError("decoy yield satisfied uses_yield('gen')")
        os.unlink(path)
        # a DEAD yield buried in a nested inner function is a different scope
        nested = ("def gen(n):\n    def _unused():\n        yield\n"
                  "    return (i for i in range(n))\n")
        path, T = learner(nested)
        try:
            T.uses_yield("gen")
        except LessonNotUsedError:
            os.unlink(path)
            return
        os.unlink(path)
        raise AssertionError("a nested-function yield satisfied uses_yield('gen')")

    def t_with_open_construct():
        """uses_with_open demands the FILE be opened with `with`. A live
        `with io.StringIO()` wrapping a print satisfies the generic uses_with
        but must NOT satisfy uses_with_open while the file is read bare -- the
        files-chapter hole the targeted check closes."""
        from engine.toolkit import LessonNotUsedError
        real = "with open('note.txt') as f:\n    t = f.read()\nprint(t)\n"
        path, T = learner(real, mode="script")
        T.timeout = 5
        T.run(files={"note.txt": "hello"})
        T.uses_with_open()                      # the file is opened with `with`
        os.unlink(path)

        dodge = ("import io\n"
                 "t = open('note.txt').read()\n"
                 "with io.StringIO() as s:\n    print(t)\n")
        path, T = learner(dodge, mode="script")
        T.timeout = 5
        T.run(files={"note.txt": "hello"})
        T.uses_with()                           # the generic check is fooled
        try:
            T.uses_with_open()                  # the targeted check is not
        except LessonNotUsedError:
            os.unlink(path)
            return
        raise AssertionError("an unrelated `with` satisfied uses_with_open")

    def t_hof_role_checks():
        """The higher-order-function role checks anchor a HOF to the lesson:
        the call must work over the INPUT (uses_call_over_param /
        uses_predicate_over_param) or carry the lambda in the right slot
        (uses_lambda_arg). A live wrapper around a precomputed answer, or a
        named function plus a decoy lambda, satisfies the bare uses_call /
        uses_lambda but must fail these -- known ch.14 holes."""
        from engine.toolkit import LessonNotUsedError

        def fails(call):
            try:
                call()
            except LessonNotUsedError:
                return
            raise AssertionError("a sidestep satisfied a HOF role check")

        # map over the input passes; map(identity, [comprehension]) does not
        path, T = learner("def squares(nums):\n"
                          "    return list(map(lambda x: x * x, nums))\n")
        assert T.call("squares", [1, 2, 3]) == [1, 4, 9]
        T.uses_call_over_param("map")
        os.unlink(path)
        path, T = learner("def squares(nums):\n"
                          "    return list(map(lambda v: v, [x * x for x in nums]))\n")
        assert T.call("squares", [1, 2, 3]) == [1, 4, 9]
        T.uses_call("map")                       # the bare check is fooled
        fails(lambda: T.uses_call_over_param("map"))
        os.unlink(path)

        # any over a genexpr on the input passes; any([flag]) from a loop fails
        path, T = learner("def has_neg(nums):\n"
                          "    return any(n < 0 for n in nums)\n")
        assert T.call("has_neg", [1, -2]) is True
        T.uses_predicate_over_param("any")
        os.unlink(path)
        path, T = learner("def has_neg(nums):\n"
                          "    flag = False\n"
                          "    for n in nums:\n"
                          "        if n < 0:\n"
                          "            flag = True\n"
                          "    return any([flag])\n")
        assert T.call("has_neg", [1, -2]) is True
        T.uses_call("any")                       # the bare check is fooled
        fails(lambda: T.uses_predicate_over_param("any"))
        os.unlink(path)

        # a sort key=lambda passes; a named key + decoy lambda fails
        path, T = learner("def by_last(words):\n"
                          "    return sorted(words, key=lambda w: w[-1])\n")
        assert T.call("by_last", ["bc", "a"]) == ["a", "bc"]
        T.uses_lambda_arg("sorted", keyword="key")
        os.unlink(path)
        path, T = learner("def _k(w):\n    return w[-1]\n"
                          "def by_last(words):\n"
                          "    return sorted(words, key=_k)\n"
                          "_decoy = lambda: 0\n")
        assert T.call("by_last", ["bc", "a"]) == ["a", "bc"]
        T.uses_lambda()                          # the bare check is fooled
        fails(lambda: T.uses_lambda_arg("sorted", keyword="key"))
        os.unlink(path)

    def t_object_liveness():
        """make/method/attr are on the tape now, so liveness judges object
        puzzles instead of degrading to AST presence: the class the tests
        instantiate is live (ablating it breaks make), a decoy class beside it
        is dead. A method/attr on an object the tape never made turns replay
        off (safe degrade)."""
        import ast as _ast
        from engine.toolkit import LessonNotUsedError
        code = ("class Thing:\n"
                "    def __init__(self, n):\n        self.n = n\n"
                "    def doubled(self):\n        return self.n * 2\n"
                "class Decoy:\n    pass\n")
        path, T = learner(code)
        t = T.make("Thing", 5)
        assert T.method(t, "doubled") == 10
        assert T.attr(t, "n") == 5
        T.uses_class("Thing")                    # live: make/method need it
        decoy = [i for i, n in enumerate(_ast.walk(T.tree()))
                 if isinstance(n, _ast.ClassDef) and n.name == "Decoy"]
        try:
            T.require_live("the Decoy class", "decoy is dead", decoy, "stmt")
        except LessonNotUsedError:
            pass
        else:
            os.unlink(path)
            raise AssertionError("a decoy class was judged live in an object "
                                 "puzzle")
        os.unlink(path)

        # the tricky tape patterns must not break the replay or false-reject:
        # a method returning self (id reuse), a method returning None, and an
        # unrecorded direct mutation between recorded ops.
        tricky = ("class Counter:\n"
                  "    def __init__(self, start=0):\n        self.n = start\n"
                  "    def inc(self):\n        self.n += 1\n        return self\n"
                  "    def add(self, k):\n        self.n += k\n"
                  "    def value(self):\n        return self.n\n")
        path, T = learner(tricky)
        c = T.make("Counter", 5)
        T.method(c, "inc")                       # returns self -> id reuse
        T.method(c, "add", 3)                    # returns None
        assert T.method(c, "value") == 9
        c.n = 100                                # unrecorded direct mutation
        assert T.attr(c, "n") == 100
        T.uses_class("Counter")                  # still live -> no false reject
        os.unlink(path)

        # touching an object the tape never made turns replay off (degrade to
        # AST presence) instead of crashing or rejecting honest code.
        off = ("class P:\n    def __init__(self, x):\n        self.x = x\n"
               "    @classmethod\n    def from_x(cls, x):\n        return cls(x)\n")
        path, T = learner(off)
        p = T.get("P").from_x(7)                  # built off the tape
        T.attr(p, "x")
        assert T._ops_replayable is False
        T.uses_class("P")                        # degrades, still passes
        os.unlink(path)

    def t_raises_still_works():
        path, T = learner("def f(x):\n    if x < 0:\n"
                          "        raise ValueError('no')\n    return x\n")
        T.raises(ValueError, "f", -1)
        assert T.call("f", 3) == 3
        os.unlink(path)

    def t_liveness_dead_chaff():
        """Decorative code can't satisfy a construct check anymore."""
        path, T = learner("print(14)\nprint(20)\nq = 1 * 1\n"
                          "if False:\n    pass\n", mode="script")
        T.timeout = 5
        T.run()
        for check, arg in ((T.uses_op, "*"), (T.uses_if, None)):
            try:
                check(arg) if arg else check()
            except WrongResultError as e:
                assert "decorative" in str(e.actual), e.actual
                continue
            raise AssertionError("dead chaff satisfied %s" % check.__name__)
        os.unlink(path)

    def t_liveness_real_constructs():
        """...but genuinely used constructs still pass."""
        path, T = learner("print(2 + 3 * 4)\nprint((2 + 3) * 4)\n",
                          mode="script")
        T.timeout = 5
        T.run()
        T.uses_op("*")
        T.uses_op("+", min_count=2)
        T.uses_print()
        os.unlink(path)

    def t_line_checks():
        """The prescribed-expression checks accept the lesson's shape and
        reject the same constants computed another way."""
        path, T = learner("print(2 + 3 * 4)\nprint((2 + 3) * 4)\n",
                          mode="script")
        T.timeout = 5
        T.run()
        T.line_shape(0, "+", "*")
        T.line_shape(1, "*", "+")
        T.line_only_literals(0, {2, 3, 4})
        T.line_uses_op(0, "*")
        try:
            T.line_shape(0, "*", "+")        # line 1 has no parenthesized +
        except WrongResultError:
            os.unlink(path)
            return
        raise AssertionError("line_shape accepted the wrong grouping")

    def t_lesson_not_used():
        """Construct checks raise LessonNotUsedError -- the 'right answer,
        wrong lesson' category checker.py renders as its own screen -- and
        uses_boolop pins a combined condition against the one-modulo dodge."""
        from engine.toolkit import LessonNotUsedError
        path, T = learner("n = int(input())\n"
                          "print(n % 2 == 0 and n % 3 == 0)\n", mode="script")
        T.timeout = 5
        T.run(stdin="12\n"); T.run(stdin="5\n")     # a True case and a False
        T.uses_boolop()                             # a real `and` passes
        os.unlink(path)
        path, T = learner("print(int(input()) % 6 == 0)\n", mode="script")
        T.timeout = 5
        T.run(stdin="12\n"); T.run(stdin="5\n")
        try:
            T.uses_boolop()                         # the dodge has no bool op
        except LessonNotUsedError:
            os.unlink(path)
            return
        raise AssertionError("one-modulo dodge satisfied uses_boolop, or the "
                             "failure wasn't a LessonNotUsedError")

    def t_structural_checks():
        """uses_nested_if tells a body-nested if from an elif chain (they
        differ in the AST), and uses_default_param tells a default parameter
        from an *args fallback -- both raise LessonNotUsedError when missed."""
        from engine.toolkit import LessonNotUsedError
        nested = ("n = int(input())\nif n > 0:\n    if n < 100:\n"
                  "        print('s')\n    else:\n        print('b')\n"
                  "else:\n    print('np')\n")
        flat = ("n = int(input())\nif n <= 0:\n    print('np')\n"
                "elif n < 100:\n    print('s')\nelse:\n    print('b')\n")
        path, T = learner(nested, mode="script")
        T.timeout = 5
        T.run(stdin="50\n"); T.run(stdin="-1\n")
        T.uses_nested_if()                          # real nesting passes
        os.unlink(path)
        path, T = learner(flat, mode="script")
        T.timeout = 5
        T.run(stdin="50\n"); T.run(stdin="-1\n")
        try:
            T.uses_nested_if()                      # an elif chain is not nesting
        except LessonNotUsedError:
            pass
        else:
            raise AssertionError("flat elif chain satisfied uses_nested_if")
        os.unlink(path)
        path, T = learner("def f(a, b='x'):\n    return a + b\n")
        T.uses_default_param("f")                   # a real default passes
        try:
            T.uses_default_param("missing")
        except LessonNotUsedError:
            pass
        else:
            raise AssertionError("uses_default_param matched a missing function")
        os.unlink(path)
        path, T = learner("def f(a, *r):\n    return a\n")
        try:
            T.uses_default_param("f")               # *args is not a default
        except LessonNotUsedError:
            os.unlink(path)
            return
        raise AssertionError("*args satisfied uses_default_param")

    def t_liveness_import_mode():
        """A dead self-call can't fake recursion; a real one passes."""
        path, T = learner(
            "def fact(n):\n"
            "    out = 1\n"
            "    for i in range(2, n + 1):\n"
            "        out *= i\n"
            "    if False:\n"
            "        fact(0)\n"
            "    return out\n")
        assert T.call("fact", 5) == 120
        try:
            T.uses_call("fact")
        except WrongResultError as e:
            assert "decorative" in str(e.actual), e.actual
        else:
            raise AssertionError("dead self-call faked recursion")
        os.unlink(path)
        path, T = learner(
            "def fact(n):\n"
            "    return 1 if n <= 1 else n * fact(n - 1)\n")
        assert T.call("fact", 5) == 120
        T.uses_call("fact")
        os.unlink(path)

    def t_atomic_write_json():
        from engine.config import write_json
        d = tempfile.mkdtemp(prefix="pyquest_selftest_")
        path = os.path.join(d, "x.json")
        write_json(path, {"a": 1})
        write_json(path, {"a": 2})                  # replace, not append
        assert json.load(open(path)) == {"a": 2}
        leftovers = [f for f in os.listdir(d) if f != "x.json"]
        assert not leftovers, "temp files left behind: %r" % leftovers

    def t_corrupt_backup():
        from engine.state import backup_corrupt
        d = tempfile.mkdtemp(prefix="pyquest_selftest_")
        path = os.path.join(d, "progress.json")
        open(path, "w").write("{ not json")
        old_err = sys.stderr
        sys.stderr = io.StringIO()
        try:
            backup = backup_corrupt(path)
        finally:
            sys.stderr = old_err
        assert backup and os.path.exists(backup), "no backup made"
        assert not os.path.exists(path), "corrupt file still in place"
        assert open(backup).read() == "{ not json", "evidence altered"

    def t_username_validation():
        from engine.state import valid_username
        for good in ("alice", "user_2", "a-b", "X" * 32):
            assert valid_username(good), "%r should be valid" % good
        for bad in ("../evil", "/tmp/x", "a b", "", ".", "x" * 33, "a.b"):
            assert not valid_username(bad), "%r should be rejected" % bad

    def t_user_lifecycle():
        # delete/rename move whole profile folders; pin both, plus their
        # refusals (missing source, occupied target). Uses clearly-namespaced
        # throwaway profiles and cleans up, so it never touches real users.
        import shutil
        from engine.state import (delete_user, rename_user, list_users,
                                  ensure_user, user_dir)
        a, b = "_selftest_a", "_selftest_b"
        for n in (a, b):
            if os.path.isdir(user_dir(n)):
                shutil.rmtree(user_dir(n))
        try:
            ensure_user(a)
            assert a in list_users()
            assert rename_user(a, b)                  # a -> b
            assert b in list_users() and a not in list_users()
            assert not rename_user("_nope_", a)       # missing source refused
            ensure_user(a)
            assert not rename_user(b, a)              # occupied target refused
            assert delete_user(a) and delete_user(b)
            assert a not in list_users() and b not in list_users()
            assert not delete_user(b)                 # already gone
        finally:
            for n in (a, b):
                if os.path.isdir(user_dir(n)):
                    shutil.rmtree(user_dir(n))

    def _sandbox_users():
        """A throwaway users/ dir wired into config + state, returned with a
        restore callback. Lets user-switch tests run without touching real
        profiles or the real settings.json (the active user)."""
        import tempfile
        import shutil
        import engine.config as cfg
        import engine.state as state
        saved = (cfg.USERS_DIR, cfg.SETTINGS_PATH, cfg._LEGACY_SETTINGS,
                 state.USERS_DIR)
        sand = tempfile.mkdtemp(prefix="pyquest_selftest_")
        cfg.USERS_DIR = os.path.join(sand, "users")
        cfg.SETTINGS_PATH = os.path.join(cfg.USERS_DIR, "settings.json")
        cfg._LEGACY_SETTINGS = os.path.join(sand, "nope.json")
        state.USERS_DIR = cfg.USERS_DIR
        os.makedirs(cfg.USERS_DIR, exist_ok=True)

        def restore():
            (cfg.USERS_DIR, cfg.SETTINGS_PATH, cfg._LEGACY_SETTINGS,
             state.USERS_DIR) = saved
            shutil.rmtree(sand, ignore_errors=True)
        return cfg, state, restore

    def t_reseed_on_switch():
        """Switching profile reseeds work.py to the INCOMING profile's current
        puzzle, so a stale workspace left in that folder can't survive the switch
        and get archived under the wrong id (the profile-desync bug)."""
        import json
        from engine.content import discover, read_starter
        from engine.commands.profiles import cmd_user
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}

            def setj(path, obj):
                with open(path, "w") as f:
                    json.dump(obj, f)
            setj(cfg.SETTINGS_PATH, {"user": "alice"})
            state.ensure_user("alice")
            setj(state.progress_path("alice"), state.default_progress(puzzles))
            setj(os.path.join(cfg.USERS_DIR, "alice", "answers.json"), {})
            # bob is on the 2nd puzzle, but his work.py is a stale leftover
            state.ensure_user("bob")
            target = puzzles[1]
            bp = state.default_progress(puzzles)
            bp["current"], bp["active"] = target["id"], True
            setj(state.progress_path("bob"), bp)
            setj(os.path.join(cfg.USERS_DIR, "bob", "answers.json"), {})
            with open(os.path.join(cfg.USERS_DIR, "bob", "work.py"), "w") as f:
                f.write("STALE-LEFTOVER\n")
            prog, _ = state.load_progress(puzzles)              # alice
            cmd_user("bob", puzzles, by_id, prog)               # switch to bob
            got = state.read_work()
            assert "STALE-LEFTOVER" not in got, "switch left a stale work.py"
            assert got == read_starter(target), \
                "work.py not reseeded to the incoming profile's current puzzle"
        finally:
            restore()

    def t_no_bytecode_in_data():
        """Importing a puzzle's tests.py (every check does) and a learner file in
        import mode must not drop a __pycache__ next to the source -- chapters/ is
        pure data and users/<name>/ is state; neither should collect bytecode."""
        import shutil as _sh
        import tempfile
        from engine.content import load_tests
        from engine.toolkit import Toolkit
        d = tempfile.mkdtemp(prefix="pyquest_selftest_")
        try:
            with open(os.path.join(d, "tests.py"), "w") as f:
                f.write("def check(T):\n    pass\n")
            load_tests(d)
            assert not os.path.isdir(os.path.join(d, "__pycache__")), \
                "load_tests wrote bytecode into the lesson folder"
            work = os.path.join(d, "work.py")
            with open(work, "w") as f:
                f.write("value = 42\n")
            Toolkit(work, "import").load()                  # import-mode runner
            assert not os.path.isdir(os.path.join(d, "__pycache__")), \
                "import-mode run wrote bytecode next to the learner file"
        finally:
            _sh.rmtree(d, ignore_errors=True)

    def t_discover_tolerates_bad_meta():
        from engine.config import CHAPTERS_DIR
        from engine.content import discover
        bad_dir = os.path.join(CHAPTERS_DIR, "98_selftest_tmp", "01_bad")
        os.makedirs(bad_dir, exist_ok=True)
        try:
            with open(os.path.join(bad_dir, "meta.json"), "w") as f:
                f.write("{ not json")
            old_err = sys.stderr
            sys.stderr = io.StringIO()
            try:
                ids = [p["id"] for p in discover()]
            finally:
                sys.stderr = old_err
            assert ids, "discovery returned nothing"
            assert not any(i.startswith("98.") for i in ids), \
                "broken puzzle was not skipped"
        finally:
            import shutil
            shutil.rmtree(os.path.join(CHAPTERS_DIR, "98_selftest_tmp"))

    def t_textbook_omits_empty():
        # The textbook is a per-topic reference: each entry a section headed by
        # its `syntax` (code-formatted) or title, body = concept until a
        # reference.md exists. A puzzle with neither a concept nor a why earns no
        # entry, and a chapter with nothing to teach drops entirely.
        from engine.commands.views import _textbook_md, _has_entry

        def P(ch, title, concept=None, why=None, syntax=None):
            m = {"title": title}
            for k, v in (("concept", concept), ("why", why), ("syntax", syntax)):
                if v:
                    m[k] = v
            return {"ch_num": ch, "ch_title": "Ch%d" % ch, "meta": m}

        assert _has_entry(P(1, "x", concept="c"))
        assert _has_entry(P(1, "x", why="w"))
        assert not _has_entry(P(1, "x"))          # neither -> no entry

        shown = [P(1, "Indexing", concept="char by position", syntax="s[i]"),
                 P(1, "Drill only"),              # no entry -> omitted
                 P(2, "Cap A"), P(2, "Cap B"),    # whole chapter empty -> gone
                 P(3, "Tip only", why="mind the edges")]
        md = _textbook_md(shown, full=False, total=2)
        assert "### `s[i]`" in md and "char by position" in md  # syntax head + body
        assert "Drill only" not in md             # entry-less puzzle omitted
        assert "Cap A" not in md and "Ch2" not in md  # empty chapter dropped
        assert "### Tip only" in md and "mind the edges" in md  # why -> the body
        assert "### Syntax" not in md and "### Tips" not in md  # old bundles gone
        assert "2 of 2 topics" in md              # count is entries, not puzzles
        assert not md.rstrip().endswith("---")    # no rule left dangling

    def t_textbook_fresh_shows_current():
        """A fresh profile's textbook opens on the CURRENT puzzle (the topic it
        is pointed at), not blank -- while still hiding everything ahead, so the
        reveal stays progressive."""
        import json
        from engine.content import discover
        from engine.commands.views import cmd_textbook, _has_entry
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}

            def setj(path, obj):
                with open(path, "w") as f:
                    json.dump(obj, f)
            setj(cfg.SETTINGS_PATH, {"user": "newbie"})
            state.ensure_user("newbie")
            prog = state.default_progress(puzzles)          # fresh: active False
            setj(state.progress_path("newbie"), prog)
            setj(os.path.join(cfg.USERS_DIR, "newbie", "answers.json"), {})
            cmd_textbook(puzzles, by_id, prog, None)         # bare `textbook`
            md = open(state.textbook_path()).read()
            first = puzzles[0]
            # exactly the current topic shows (one section) when it has an entry,
            # and nothing ahead -- so the count is 1, not the whole language.
            expected = 1 if _has_entry(first) else 0
            assert md.count("### ") == expected, \
                "fresh textbook has %d topic sections, want %d" % (
                    md.count("### "), expected)
            entries_total = sum(1 for p in puzzles if _has_entry(p))
            assert entries_total > expected, "test premise: course has more topics"
        finally:
            restore()

    def t_command_registry():
        from engine.commands.registry import (canonical, suggest,
                                              NEEDS_PUZZLE, CANONICAL)
        # aliases fold to their canonical verb; empty input is status
        assert canonical("load") == "goto"
        assert canonical("replay") == "retry"
        assert canonical("users") == "user"
        assert canonical("current") == "status"
        assert canonical("") == "status"
        # did-you-mean catches near-misses and gives up on noise
        assert suggest("helpp") == "help", suggest("helpp")
        assert suggest("chekc") == "check", suggest("chekc")
        assert suggest("zzzzz") is None
        # the puzzle-context set is exactly the verbs that act on a loaded puzzle
        assert {"check", "hint", "solution", "next", "skip", "retry",
                "restart"} <= NEEDS_PUZZLE
        assert not (NEEDS_PUZZLE & {"status", "goto", "menu", "map", "help"})
        assert NEEDS_PUZZLE <= CANONICAL
        # dispatch and registry must not drift: every verb app.main switches on
        # is a registry verb, and every registry verb is dispatched.
        from engine.config import ROOT
        src = open(os.path.join(ROOT, "engine", "app.py")).read()
        dispatched = set(re.findall(r'cmd == "([a-z]+)"', src))
        assert dispatched == CANONICAL, \
            "dispatch/registry drift: %s" % sorted(dispatched ^ CANONICAL)

    def t_transfer_sanitize():
        # An imported bundle is untrusted: it may be stale (ids gone from this
        # version), hand-edited (inflated highest to unlock the course), or
        # malformed. The sanitizers must scrub it back to something safe before
        # it becomes a profile -- pin both directions: hostile in, clean out;
        # already-valid in, unchanged out. Pure functions, so no filesystem.
        from engine.commands.transfer import (_sanitize_progress,
                                              _sanitize_answers)
        puzzles = [{"id": "1.1", "index": 0}, {"id": "1.2", "index": 1},
                   {"id": "2.1", "index": 2}]
        by_id = {p["id"]: p for p in puzzles}

        hostile = {
            "mode": "wizard",                       # not a real mode
            "completed": ["1.1", "9.9", "1.1", "2.1"],  # unknown id + duplicate
            "highest": 999,                         # inflated to skip the gate
            "stats": {"1.1": {"attempts": 3, "hints_used": 1},
                      "9.9": {"attempts": 5}},      # stat for a gone puzzle
            "current": "9.9",                       # parked on a gone puzzle
            "active": False,
        }
        out, dropped = _sanitize_progress(hostile, by_id, puzzles)
        assert out["mode"] == "normal", out["mode"]
        assert out["completed"] == ["1.1", "2.1"], out["completed"]  # drop+dedupe
        assert out["stats"] == {"1.1": {"attempts": 3, "hints_used": 1}}, \
            out["stats"]
        assert out["current"] == "1.1", out["current"]   # gone -> first puzzle
        assert out["highest"] == 2, out["highest"]        # recomputed, not 999
        assert out["active"] is True, out["active"]       # has progress
        assert dropped == 2, dropped                      # 9.9 + the duplicate

        # a clean, valid profile must pass through untouched (idempotent)
        good = {"mode": "hard", "completed": ["1.1"], "highest": 7,
                "stats": {}, "current": "1.2", "active": True}
        out2, dropped2 = _sanitize_progress(good, by_id, puzzles)
        assert dropped2 == 0, dropped2
        assert out2["mode"] == "hard" and out2["completed"] == ["1.1"]
        assert out2["current"] == "1.2"
        assert out2["highest"] == 1, out2["highest"]      # max(idx 1.1=0, 1.2=1)

        ans = _sanitize_answers({"1.1": {"solved": True, "code": "print(1)"},
                                 "9.9": {"solved": True, "code": "x"},  # gone
                                 "2.1": "not a dict"},                  # malformed
                                by_id)
        assert set(ans) == {"1.1"}, set(ans)
        assert ans["1.1"] == {"solved": True, "code": "print(1)"}, ans["1.1"]

    def t_meta_audit():
        """The static meta-audit helpers, pinned (the audit auditing itself):
        check_inventory reads T.* calls from source; lesson_guard flags a
        varying-output construct lesson that pins no check and clears one that
        does; _strip_lesson_checks removes exactly the construct layer and
        leaves a runnable check()."""
        import shutil
        # the meta-audit helpers live in audit.py; import them at call time so
        # this module never imports audit at top (which would be a cycle).
        from audit import (check_inventory, lesson_guard, _strip_lesson_checks,
                           LESSON_CHECKS, GUARDED_OK)
        d = tempfile.mkdtemp(prefix="pyquest_selftest_")

        def write_tests(body):
            with open(os.path.join(d, "tests.py"), "w") as f:
                f.write(body)

        class Rec:                              # a stand-in Recorder
            def __init__(self, runs):
                self.stdin_runs = runs

        try:
            # check_inventory: exactly the T.<attr> names the source uses
            write_tests("def check(T):\n    T.eq(T.run(stdin='x'), 'y')\n"
                        "    T.uses_op('+')\n")
            inv = check_inventory(d)
            assert inv == {"eq", "run", "uses_op"}, inv
            assert inv & LESSON_CHECKS == {"uses_op"}, inv & LESSON_CHECKS

            teach = {"title": "t", "concept": "c", "mode": "script"}
            drill = {"title": "t", "mode": "script"}
            varying = Rec([("1\n", "a"), ("2\n", "b")])
            fixed = Rec([("1\n", "a"), ("2\n", "a")])

            def guard(meta, rec, pid="z.z"):
                return lesson_guard({"id": pid, "dir": d, "meta": meta}, rec)

            # teaches a construct + varies + no construct check -> EXPOSED
            write_tests("def check(T):\n    T.eq(T.run(), 'y')\n")
            assert guard(teach, varying) == "exposed"
            # a documented residual reports as allowed, never exposed
            assert guard(teach, varying, pid=sorted(GUARDED_OK)[0]) == "allowed"
            # fixed-output script -> synth already covers it -> not flagged
            assert guard(teach, fixed) is None
            # a drill (no concept) is never the lesson-guard's business
            assert guard(drill, varying) is None
            # ...and a construct check clears the exposure
            write_tests("def check(T):\n    T.eq(T.run(), 'y')\n"
                        "    T.uses_op('+')\n")
            assert guard(teach, varying) is None

            # _strip_lesson_checks: drop the construct calls, keep behavior,
            # and the survivor still runs
            check, removed = _strip_lesson_checks(
                "def check(T):\n    T.eq(1, 1)\n    T.uses_op('+')\n"
                "    T.uses_call('len')\n")
            assert removed == 2, removed

            class DummyT:                       # only eq should survive the strip
                def eq(self, a, b, **k):
                    assert a == b
                def uses_op(self, *a, **k):
                    raise AssertionError("uses_op was not stripped")
                def uses_call(self, *a, **k):
                    raise AssertionError("uses_call was not stripped")
            check(DummyT())
            none_check, none_removed = _strip_lesson_checks(
                "def check(T):\n    T.eq(1, 1)\n")
            assert none_removed == 0 and none_check is None
        finally:
            shutil.rmtree(d)

    def t_key_decode():
        """The stdlib key reader (engine/keys.py, the curses alternative): its
        import is platform-safe (termios/msvcrt stay lazy), and decode() maps
        each keypress's raw bytes to the right token -- CSI and SS3 arrows,
        Enter/Backspace/Tab, a lone ESC, EOF, and printables. Pure, so it is
        verified without a terminal; supported() is False in this piped run."""
        from engine import keys
        saved_out = sys.stdout
        sys.stdout = io.StringIO()
        try:
            assert not keys.supported(), "raw input claimed under a pipe"
        finally:
            sys.stdout = saved_out
        d = keys.decode
        assert d(b"\x1b[A") == keys.UP and d(b"\x1bOA") == keys.UP
        assert d(b"\x1b[B") == keys.DOWN and d(b"\x1b[C") == keys.RIGHT
        assert d(b"\x1b[D") == keys.LEFT
        assert d(b"\r") == keys.ENTER and d(b"\n") == keys.ENTER
        assert d(b"\x7f") == keys.BACKSPACE and d(b"\t") == keys.TAB
        assert d(b"\x1b") == keys.ESC                  # lone ESC, no sequence
        assert d(b"") == keys.INTERRUPT and d(b"\x03") == keys.INTERRUPT
        assert d(b"q") == "q" and d(b"5") == "5"
        assert d(b"\x1b[Z") == keys.ESC                # unmapped CSI -> ESC
        assert d(b"\x01") == keys.ESC                  # non-printable control

    def t_i18n():
        """The language piping: English is the default + fallback, a valid pack
        translates via t(), a partial pack falls back per missing key, and a
        broken pack is rejected with a reason naming what's wrong -- never left
        active. (No language is shipped translated; this pins the plumbing.)"""
        import json
        import shutil
        from engine import i18n
        saved = i18n.LANG_DIR
        d = tempfile.mkdtemp(prefix="pyquest_selftest_")
        i18n.LANG_DIR = d

        def pack(code, files):
            os.makedirs(os.path.join(d, code))
            for name, content in files.items():
                with open(os.path.join(d, code, name), "w", encoding="utf-8") as f:
                    f.write(content)
        try:
            i18n.set_language("en")
            assert i18n.t("k", "Eng") == "Eng"            # default, no pack
            # a valid, PARTIAL pack
            pack("xx", {"pack.json": '{"name": "Test", "code": "xx"}',
                        "strings.json": '{"menu.play": "TR"}'})
            ok, msg = i18n.set_language("xx")
            assert ok and msg is None and i18n.current() == "xx"
            assert i18n.t("menu.play", "play") == "TR"          # translated
            assert i18n.t("menu.learn", "learn") == "learn"     # missing -> fallback
            assert ("xx", "Test") in i18n.available()
            # broken: no pack.json -> rejected, names it, reverts to English
            pack("yy", {"strings.json": "{}"})
            ok, msg = i18n.set_language("yy")
            assert not ok and "pack.json" in msg, msg
            assert i18n.current() == "en" and i18n.t("menu.play", "play") == "play"
            assert not any(c == "yy" for c, _ in i18n.available())
            # broken: invalid JSON -> rejected with a reason, reverts
            pack("zz", {"pack.json": "{ not json"})
            ok, msg = i18n.set_language("zz")
            assert not ok and "JSON" in msg and i18n.current() == "en", msg
            # plural rules: cs has few, pt counts 0 as one (CLDR), unknown
            # codes use the safe English split
            for code, n, want in (("cs", 1, "one"), ("cs", 3, "few"),
                                  ("cs", 5, "other"), ("pt", 0, "one"),
                                  ("pt", 1, "one"), ("pt", 2, "other"),
                                  ("qq", 0, "other"), ("qq", 1, "one")):
                got = i18n._plural_category(code, n)
                assert got == want, "%s(%d) -> %r, want %r" % (code, n, got, want)
        finally:
            i18n.LANG_DIR = saved
            i18n.set_language("en")
            shutil.rmtree(d)

    def t_i18n_content():
        """File-backed content overrides: a valid pack may translate the learner
        content files (reference.md, hints.md, brief.md) under a mirrored
        chapters/ tree. The loaders serve the override when present and fall back
        to the English file per-topic when not. A path outside chapters/ is never
        redirected (no traversal)."""
        import shutil
        from engine import i18n
        from engine.content import load_reference, load_hints, brief_path
        saved_lang, saved_ch = i18n.LANG_DIR, i18n.CHAPTERS_DIR
        root = tempfile.mkdtemp(prefix="pyquest_selftest_")
        chdir, lang = os.path.join(root, "chapters"), os.path.join(root, "lang")
        pz = os.path.join(chdir, "01_x", "01_y")
        os.makedirs(pz)
        for name, text in (("reference.md", "English reference\n"),
                           ("hints.md", "English hint\n"),
                           ("brief.md", "English brief\n")):
            with open(os.path.join(pz, name), "w", encoding="utf-8") as f:
                f.write(text)

        def valid_pack(code, files=None):
            pdir = os.path.join(lang, code)
            os.makedirs(pdir, exist_ok=True)
            with open(os.path.join(pdir, "pack.json"), "w", encoding="utf-8") as f:
                f.write('{"name": "%s", "code": "%s"}' % (code.upper(), code))
            with open(os.path.join(pdir, "strings.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            for rel, content in (files or {}).items():
                fp = os.path.join(pdir, rel)
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(content)

        def at(*parts):
            return os.path.join("chapters", "01_x", "01_y", *parts)

        i18n.LANG_DIR, i18n.CHAPTERS_DIR = lang, chdir
        try:
            # xx overrides all three files; yy is a valid pack translating none
            valid_pack("xx", {at("reference.md"): "Translated ref\n",
                              at("hints.md"): "Translated hint\n",
                              at("brief.md"): "Translated brief\n"})
            valid_pack("yy")
            i18n.set_language("en")                                    # defaults
            assert load_reference(pz).strip() == "English reference"
            assert load_hints(pz) == ["English hint"]
            assert brief_path(pz) == os.path.join(pz, "brief.md")
            ok, _ = i18n.set_language("xx")                            # overrides
            assert ok and load_reference(pz).strip() == "Translated ref"
            assert load_hints(pz) == ["Translated hint"]
            assert brief_path(pz) == os.path.join(lang, "xx", at("brief.md"))
            ok, _ = i18n.set_language("yy")                            # fallback
            assert ok and load_reference(pz).strip() == "English reference"
            assert load_hints(pz) == ["English hint"]
            assert brief_path(pz) == os.path.join(pz, "brief.md")
            # a path outside chapters/ is returned untouched, even with a pack on
            assert i18n.localized(os.path.join(root, "elsewhere.md")) == \
                os.path.join(root, "elsewhere.md")
        finally:
            i18n.LANG_DIR, i18n.CHAPTERS_DIR = saved_lang, saved_ch
            i18n.set_language("en")
            shutil.rmtree(root)

    def t_check_pack():
        """The pack validator classifies content overrides: a file mirroring a
        real translatable puzzle file is valid; a mistyped path or a
        non-translatable filename is a problem."""
        import shutil
        import check_pack
        saved_lang, saved_ch = check_pack.LANG_DIR, check_pack.CHAPTERS_DIR
        root = tempfile.mkdtemp(prefix="pyquest_selftest_")
        lang, chdir = os.path.join(root, "lang"), os.path.join(root, "chapters")
        pz = os.path.join(chdir, "02_x", "01_y")
        os.makedirs(pz)
        with open(os.path.join(pz, "reference.md"), "w", encoding="utf-8") as f:
            f.write("EN\n")

        def put(rel, text="x\n"):
            p = os.path.join(lang, "xx", rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)

        cp = os.path.join("chapters", "02_x", "01_y")
        put(os.path.join(cp, "reference.md"), "TR\n")           # valid override
        put(os.path.join("chapters", "02_x", "01_z", "reference.md"))  # bad path
        put(os.path.join(cp, "starter.py"))                     # not translatable
        check_pack.LANG_DIR, check_pack.CHAPTERS_DIR = lang, chdir
        try:
            ok, problems = check_pack._content_issues("xx")
            assert ok == [os.path.join("lang", "xx", cp, "reference.md")], ok
            reasons = [r for _, r in problems]
            assert len(problems) == 2, problems
            assert any("not a translatable" in r for r in reasons), reasons
            assert any("no puzzle file" in r for r in reasons), reasons
            # a <code>.translations/ WORKSHEET folder is not a pack: the
            # no-arg scan must skip it, never fail it
            os.makedirs(os.path.join(lang, "xx.translations"))
            assert check_pack._pack_codes() == ["xx"], check_pack._pack_codes()
        finally:
            check_pack.LANG_DIR, check_pack.CHAPTERS_DIR = saved_lang, saved_ch
            shutil.rmtree(root)

    def t_lang_worksheet():
        """The per-chapter TRANSLATIONS folder round-trips: `new` writes one file
        per chapter (plus 00_meta.py for the pack name + UI strings), each value
        prefilled with the English; editing values and `apply` merges the files
        and writes just the changed pieces, unchanged values staying English.
        Read with ast.literal_eval, so a value's backslashes survive verbatim. A
        legacy single lang/<code>.translations.py still applies, and `split`
        converts one into the folder."""
        import io
        import json
        import shutil
        import contextlib
        import lang_worksheet as lw
        saved = (lw.ENGINE_DIR, lw.CHAPTERS_DIR, lw.LANG_DIR)
        root = tempfile.mkdtemp(prefix="pyquest_selftest_")
        eng = os.path.join(root, "engine")
        pz = os.path.join(root, "chapters", "01_x", "01_y")
        lang = os.path.join(root, "lang")
        os.makedirs(eng)
        os.makedirs(pz)
        os.makedirs(lang)
        with open(os.path.join(eng, "m.py"), "w", encoding="utf-8") as f:
            f.write('i18n.t("menu.play", "play")\n')
        with open(os.path.join(pz, "meta.json"), "w", encoding="utf-8") as f:
            f.write('{"id": "1.1"}')
        with open(os.path.join(pz, "brief.md"), "w", encoding="utf-8") as f:
            f.write('regex `\\d` keeps its backslash\n')      # the hard case
        with open(os.path.join(pz, "hints.md"), "w", encoding="utf-8") as f:
            f.write("a hint\n")
        lw.ENGINE_DIR = eng
        lw.CHAPTERS_DIR = os.path.join(root, "chapters")
        lw.LANG_DIR = lang
        wdir = os.path.join(lang, "cs.translations")             # the folder
        meta_f = os.path.join(wdir, "00_meta.py")                # name + ui
        chap_f = os.path.join(wdir, "01_x.py")                   # chapter 01_x
        ov = os.path.join(lang, "cs", "chapters", "01_x", "01_y")

        def hush(fn, *a):
            with contextlib.redirect_stdout(io.StringIO()):
                return fn(*a)
        try:
            # new -> a folder: 00_meta.py (name + ui) + one file per chapter
            assert hush(lw.new, "cs") == 0
            assert os.path.isdir(wdir) and not os.path.exists(wdir + ".py")
            assert os.path.isfile(meta_f) and os.path.isfile(chap_f)
            meta_data = lw.parse(open(meta_f, encoding="utf-8").read())
            chap_data = lw.parse(open(chap_f, encoding="utf-8").read())
            assert "name" in meta_data and "ui menu.play" in meta_data
            assert "1.1 brief" not in meta_data        # content lives per chapter
            assert {"1.1 brief", "1.1 hints"} <= set(chap_data)
            # values start as the English -- and a backslash survives parsing
            assert chap_data["1.1 hints"] == "a hint\n"
            assert meta_data["ui menu.play"] == "play"
            assert chap_data["1.1 brief"] == "regex `\\d` keeps its backslash\n"
            # _load merges every file in the folder into one dict
            merged = lw._load("cs")
            assert {"name", "ui menu.play", "1.1 brief"} <= set(merged)
            # translate name, the string, and brief; leave 1.1 hints English
            fill = {"name": "Test", "ui menu.play": "hrat", "1.1 brief": "# Ahoj\n"}
            lw._write_split("cs", [(label, fill.get(label, en))
                                   for label, en in lw._entries()])
            assert hush(lw.apply, "cs") == 0
            meta = json.load(open(os.path.join(lang, "cs", "pack.json")))
            assert meta == {"name": "Test", "code": "cs"}, meta
            strings = json.load(open(os.path.join(lang, "cs", "strings.json")))
            assert strings == {"menu.play": "hrat"}, strings
            assert open(os.path.join(ov, "brief.md")).read() == "# Ahoj\n"
            # the untranslated hint was NOT written -> it falls back to English
            assert not os.path.exists(os.path.join(ov, "hints.md"))
            # duplicate key across two files is rejected by _load
            with open(os.path.join(wdir, "99_dup.py"), "w", encoding="utf-8") as f:
                f.write('TRANSLATIONS = {"1.1 brief": "x"}\n')
            try:
                lw._load("cs")
                assert False, "expected a duplicate-key error"
            except ValueError as e:
                assert "1.1 brief" in str(e), e
            os.remove(os.path.join(wdir, "99_dup.py"))

            # legacy single file: `apply` still reads it, and `split` converts it
            shutil.rmtree(wdir)
            single = os.path.join(lang, "cs.translations.py")
            open(single, "w", encoding="utf-8").write(
                lw.serialize([(label, fill.get(label, en))
                              for label, en in lw._entries()]))
            assert hush(lw.apply, "cs") == 0          # legacy path still works
            assert json.load(open(os.path.join(lang, "cs", "pack.json")))["name"] \
                == "Test"
            assert hush(lw.split, "cs") == 0          # convert to the folder
            assert os.path.isdir(wdir) and not os.path.exists(single)
            after = lw._load("cs")
            assert after["name"] == "Test" and after["1.1 brief"] == "# Ahoj\n"
        finally:
            lw.ENGINE_DIR, lw.CHAPTERS_DIR, lw.LANG_DIR = saved
            shutil.rmtree(root)

    def t_lang_worksheet_update():
        """`update` refreshes a worksheet in place after the source moves on:
        new t()/tp()/registry-help labels appear (tp as per-category entries,
        seeded from the live pack's strings.json when it already carries a
        hand-added form), existing translations are kept, and labels that no
        longer name anything are dropped."""
        import io
        import json
        import shutil
        import contextlib
        import lang_worksheet as lw
        saved = (lw.ENGINE_DIR, lw.CHAPTERS_DIR, lw.LANG_DIR)
        root = tempfile.mkdtemp(prefix="pyquest_selftest_")
        eng = os.path.join(root, "engine")
        cmds = os.path.join(eng, "commands")
        pz = os.path.join(root, "chapters", "01_x", "01_y")
        lang = os.path.join(root, "lang")
        os.makedirs(cmds)
        os.makedirs(pz)
        os.makedirs(lang)
        with open(os.path.join(eng, "m.py"), "w", encoding="utf-8") as f:
            f.write('i18n.t("menu.play", "play")\n')
        with open(os.path.join(pz, "meta.json"), "w", encoding="utf-8") as f:
            f.write('{"id": "1.1"}')
        with open(os.path.join(pz, "brief.md"), "w", encoding="utf-8") as f:
            f.write("b\n")
        lw.ENGINE_DIR = eng
        lw.CHAPTERS_DIR = os.path.join(root, "chapters")
        lw.LANG_DIR = lang

        def hush(fn, *a):
            with contextlib.redirect_stdout(io.StringIO()):
                return fn(*a)
        try:
            assert hush(lw.new, "xx") == 0
            # translate a piece, then move the source on: a tp() plural and a
            # registry verb appear, and menu.play disappears
            fill = dict(lw._load("xx"))
            fill["1.1 brief"] = "prelozeno\n"
            lw._write_split("xx", list(fill.items()))
            with open(os.path.join(eng, "m.py"), "w", encoding="utf-8") as f:
                f.write('tp("n.items", n, one="%d item", other="%d items")\n')
            with open(os.path.join(cmds, "registry.py"), "w",
                      encoding="utf-8") as f:
                f.write('VERBS = [\n    ("go", "go", (), "always", "move"),\n]\n')
            # the live pack already carries a hand-added plural form: update
            # must seed it into the worksheet rather than lose it on apply
            os.makedirs(os.path.join(lang, "xx"))
            with open(os.path.join(lang, "xx", "strings.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"n.items.few": "%d kusy"}, f)
            with open(os.path.join(lang, "xx", "pack.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"name": "Xxish", "code": "xx"}, f)
            assert hush(lw.update, "xx") == 0
            data = lw._load("xx")
            assert data["1.1 brief"] == "prelozeno\n", "translation lost"
            assert "ui menu.play" not in data, "stale label kept"
            assert data["ui n.items.one"] == "%d item"     # tp -> per-category
            assert data["ui n.items.few"] == "%d kusy", \
                "pack's hand-added plural not seeded"
            assert data["ui help.desc.go"] == "move", "registry help missing"
            assert data["name"] == "Xxish", "pack name not seeded"
            # applying the refreshed sheet keeps the seeded plural alive
            assert hush(lw.apply, "xx") == 0
            strings = json.load(open(os.path.join(lang, "xx", "strings.json")))
            assert strings.get("n.items.few") == "%d kusy", strings
        finally:
            lw.ENGINE_DIR, lw.CHAPTERS_DIR, lw.LANG_DIR = saved
            shutil.rmtree(root)

    def t_new_puzzle():
        """The scaffolder stamps the required files: a lesson puzzle gets
        concept + reference.md, a project puzzle gets a kind and neither."""
        import json
        import shutil
        import new_puzzle as npz
        root = tempfile.mkdtemp(prefix="pyquest_selftest_")
        try:
            lesson = os.path.join(root, "17_demo", "01_thing")
            npz.scaffold(lesson, "17.1", "A thing", mode="import",
                         concept="x does y", why="because")
            for name in npz.REQUIRED + ("reference.md", "dodges.py"):
                assert os.path.isfile(os.path.join(lesson, name)), name
            meta = json.load(open(os.path.join(lesson, "meta.json")))
            assert meta["id"] == "17.1" and meta["mode"] == "import"
            assert meta.get("concept") and meta["chapter"] == "Demo"
            # a project step: kind, no concept, no reference.md
            step = os.path.join(root, "18_proj", "01_step")
            npz.scaffold(step, "18.1", "Step", kind="build")
            m2 = json.load(open(os.path.join(step, "meta.json")))
            assert m2.get("kind") == "build" and "concept" not in m2
            assert not os.path.exists(os.path.join(step, "reference.md"))
            # never clobbers
            try:
                npz.scaffold(step, "18.1", "Step", kind="build")
            except FileExistsError:
                pass
            else:
                raise AssertionError("scaffold overwrote an existing folder")
        finally:
            shutil.rmtree(root)

    def t_seed_reproducible():
        """init_seed records the seed (PYQUEST_SEED or an auto-picked one) so a
        run is reproducible: the same seed replays the same 'random' inputs, and
        even with no env var a (random) seed is still recorded in ACTIVE_SEED."""
        from engine import inputs
        try:
            assert inputs.init_seed({"PYQUEST_SEED": "42"}) == 42
            assert inputs.ACTIVE_SEED == 42
            a = [inputs.random_int(0, 10 ** 6) for _ in range(5)]
            a.append(inputs.random_word())
            inputs.init_seed({"PYQUEST_SEED": "42"})
            b = [inputs.random_int(0, 10 ** 6) for _ in range(5)]
            b.append(inputs.random_word())
            assert a == b, (a, b)
            # no env var -> still records a seed, so the run is replayable
            auto = inputs.init_seed({})
            assert isinstance(auto, int) and inputs.ACTIVE_SEED == auto
        finally:
            inputs.init_seed({})                           # restore randomness

    def t_project_checks():
        """The projects framework's conformance rules: a `kind` must be known;
        project puzzles may carry 0-3 hints (lesson puzzles still need exactly
        3); and a `debug` puzzle's starter MUST fail its tests -- a starter that
        already passes means there is no bug to fix."""
        import shutil
        from audit import conformance_issues, PROJECT_KINDS
        assert "debug" in PROJECT_KINDS
        root = tempfile.mkdtemp(prefix="pyquest_selftest_")

        def setup(meta_extra, starter_src, n_hints):
            # a fresh dir per scenario: distinct file paths, so re-running with
            # different source can't hit a same-path bytecode-cache artifact
            # (real puzzles always have distinct solution.py / starter.py paths).
            d = tempfile.mkdtemp(dir=root)
            with open(os.path.join(d, "tests.py"), "w") as f:
                f.write("def check(T):\n    T.eq(T.call('f'), 1)\n")
            with open(os.path.join(d, "solution.py"), "w") as f:
                f.write("def f():\n    return 1\n")
            with open(os.path.join(d, "starter.py"), "w") as f:
                f.write(starter_src)
            with open(os.path.join(d, "brief.md"), "w") as f:
                f.write("brief\n")
            with open(os.path.join(d, "hints.md"), "w") as f:
                f.write("\n\n---\n\n".join("h%d" % i for i in range(n_hints)))
            meta = {"id": "9.9", "title": "t", "mode": "import"}
            meta.update(meta_extra)
            return {"id": "9.9", "dir": d, "meta": meta}

        passes = "def f():\n    return 1\n"          # matches tests -> passes
        broken = "def f():\n    return 2\n"          # fails tests -> a real bug
        try:
            # debug starter that already passes -> flagged
            iss = conformance_issues(setup({"kind": "debug"}, passes, 1))
            assert any("already passes" in i for i in iss), iss
            # debug starter that is broken -> clean (1 hint is fine for a project)
            iss = conformance_issues(setup({"kind": "debug"}, broken, 1))
            assert not any("already passes" in i or "hints" in i for i in iss), iss
            # unknown kind -> flagged
            iss = conformance_issues(setup({"kind": "frob"}, broken, 3))
            assert any("unknown kind" in i for i in iss), iss
            # project puzzle with 0 hints -> no hint complaint
            iss = conformance_issues(setup({"kind": "build"}, passes, 0))
            assert not any("hints" in i for i in iss), iss
            # lesson puzzle (no kind) with 0 hints -> hint complaint
            iss = conformance_issues(setup({}, passes, 0))
            assert any("hints" in i for i in iss), iss
        finally:
            shutil.rmtree(root)

    def t_syntax_translated():
        """A file Python can't parse becomes PuzzleSyntaxError (with the line)
        in both modes -- the 'syntax error' learner screen, never a raw
        traceback."""
        path, T = learner("def f(:\n    pass\n")
        try:
            T.load()
        except PuzzleSyntaxError as e:
            assert "line" in str(e.detail), e.detail
        else:
            os.unlink(path)
            raise AssertionError("import mode: expected PuzzleSyntaxError")
        os.unlink(path)
        path, T = learner("print('unclosed\n", mode="script")
        T.timeout = 5
        try:
            T.run()
        except PuzzleSyntaxError:
            os.unlink(path)
            return
        os.unlink(path)
        raise AssertionError("script mode: expected PuzzleSyntaxError")

    def t_any_of_unordered():
        """The alternative-answer asserts: any_of accepts any listed answer
        (case-sensitive by default, like eq), unordered compares ignoring
        order -- both raise the translated failure otherwise."""
        path, T = learner("pass\n")
        T.any_of("Yes", ("Yes", "No"))
        T.any_of("yes\n", ("YES",), match_case=False)     # normalize + casefold
        T.any_of(3, (1, 2, 3))
        try:
            T.any_of("maybe", ("Yes", "No"))
        except WrongResultError:
            pass
        else:
            raise AssertionError("any_of accepted an unlisted answer")
        try:
            T.any_of("yes", ("Yes",))                     # wrong case, strict
        except WrongResultError:
            pass
        else:
            raise AssertionError("any_of must stay case-sensitive by default")
        T.unordered([3, 1, 2], [1, 2, 3])
        T.unordered((1, "a"), (1, "a"))                   # unsortable -> as-is
        try:
            T.unordered([1, 2], [1, 3])
        except WrongResultError:
            os.unlink(path)
            return
        raise AssertionError("unordered accepted different items")

    def t_prints_computed():
        """prints_computed demands a live print() SHOWING a computed value:
        no print at all fails, a typed-in literal fails, computing passes."""
        from engine.toolkit import LessonNotUsedError
        path, T = learner("print(2 + 3)\n", mode="script")
        T.timeout = 5
        T.run()
        T.prints_computed()
        os.unlink(path)
        path, T = learner("print(5)\n", mode="script")
        T.timeout = 5
        T.run()
        try:
            T.prints_computed()
        except LessonNotUsedError as e:
            assert "literal" in str(e.actual), e.actual
        else:
            os.unlink(path)
            raise AssertionError("a typed-in literal satisfied prints_computed")
        os.unlink(path)
        path, T = learner("import sys\nsys.stdout.write('5\\n')\n",
                          mode="script")
        T.timeout = 5
        T.run()
        try:
            T.prints_computed()
        except LessonNotUsedError:
            os.unlink(path)
            return
        os.unlink(path)
        raise AssertionError("no print() at all satisfied prints_computed")

    def t_perf_helpers():
        """The bonus(T) timing helpers: time_call returns best-of wall-clock
        seconds; scales() passes a linear function and flags a quadratic one
        (the doubling experiment). Deliberately generous margins -- the
        quadratic is ~100x over a 20x threshold -- so timing noise can't flip
        the verdict."""
        path, T = learner(
            "def lin(n):\n"
            "    total = 0\n"
            "    for i in range(n):\n"
            "        total += i\n"
            "    return total\n"
            "def quad(n):\n"
            "    total = 0\n"
            "    for i in range(n):\n"
            "        for j in range(n):\n"
            "            total += 1\n"
            "    return total\n")
        dt = T.time_call("lin", 1000, runs=2)
        assert isinstance(dt, float) and dt >= 0, dt
        T.scales("lin", lambda n: n, 400, 4000, runs=1)   # linear -> passes
        try:
            T.scales("quad", lambda n: n, 400, 4000, runs=1)
        except WrongResultError:
            os.unlink(path)
            return
        os.unlink(path)
        raise AssertionError("scales() let a quadratic pass as linear")

    def t_object_tape_inputs():
        """The object tape snapshots make/method arguments BEFORE the call:
        a method that mutates its argument must not poison the replay (the
        tape used to record the post-call, drained value)."""
        code = ("class Bag:\n"
                "    def __init__(self):\n        self.items = []\n"
                "    def take_all(self, src):\n"
                "        while src:\n"
                "            self.items.append(src.pop())\n"
                "        return len(self.items)\n")
        path, T = learner(code)
        b = T.make("Bag")
        assert T.method(b, "take_all", [1, 2, 3]) == 3
        kind, _ref, name, args, _kw = T._ops[-1]
        assert (kind, name) == ("method", "take_all"), T._ops[-1]
        assert args == ([1, 2, 3],), \
            "tape recorded post-call args: %r" % (args,)
        T.uses_class("Bag")             # replay with the true inputs still works
        os.unlink(path)

    def t_liveness_raise_chaff():
        """Import mode judges crash-chaff like script mode: a decorative
        construct engineered to RAISE under sentinel substitution stays dead
        (a raise where the baseline didn't raise is a crash, not 'changed
        behavior') -- while an honest construct whose every substitution
        raises is rescued by the tripwire."""
        from engine.toolkit import LessonNotUsedError
        path, T = learner("def f():\n"
                          "    x = (1 * 1) + 0\n"     # dead; str sentinel raises
                          "    return 42\n")
        assert T.call("f") == 42
        try:
            T.uses_op("*")
        except LessonNotUsedError as e:
            assert "decorative" in str(e.actual), e.actual
        else:
            os.unlink(path)
            raise AssertionError("raise-chaff satisfied uses_op in import mode")
        os.unlink(path)
        # honest: the product only ever feeds a subscript, so EVERY sentinel
        # raises -- the tripwire must still judge it live, not reject it
        path, T = learner("def pick(s, i):\n    return s[i * 2]\n")
        assert T.call("pick", "abcdef", 1) == "c"
        T.uses_op("*")
        os.unlink(path)

    def t_paint_role_names():
        """Every colour role painted anywhere in the engine must exist in the
        theme palette -- a paint(text, 'no-such-role') only explodes on a real
        TTY (COLOR on), which no piped run ever sees (the bmagenta bug)."""
        import ast as _ast
        from engine import theme
        valid = set(theme._ROLES) | {"bold", "dim", "reset"}
        bad = []
        eng = os.path.join(ROOT, "engine")
        for dirpath, dirs, files in os.walk(eng):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                with open(os.path.join(dirpath, fn), encoding="utf-8") as f:
                    tree = _ast.parse(f.read())
                for node in _ast.walk(tree):
                    if isinstance(node, _ast.Call):
                        fu = node.func
                        called = (fu.attr if isinstance(fu, _ast.Attribute)
                                  else fu.id if isinstance(fu, _ast.Name)
                                  else None)
                        if called == "paint":
                            for a in node.args[1:]:
                                if (isinstance(a, _ast.Constant)
                                        and isinstance(a.value, str)
                                        and a.value not in valid):
                                    bad.append((fn, a.value))
                    if isinstance(node, _ast.FunctionDef) and node.args.defaults:
                        args = node.args.args[-len(node.args.defaults):]
                        for arg, dflt in zip(args, node.args.defaults):
                            if ("color" in arg.arg or arg.arg == "border") \
                                    and isinstance(dflt, _ast.Constant) \
                                    and isinstance(dflt.value, str) \
                                    and dflt.value not in valid:
                                bad.append((fn, dflt.value))
        assert not bad, "unknown paint role(s): %r" % bad

    def t_save_tip_translates():
        """The 'did you save work.py?' tip honours the ACTIVE language: it is
        built per failure screen, not frozen in English at import time (the
        pack is only activated after the engine modules import)."""
        import shutil
        from engine import i18n
        from engine.checker import _save_tip
        saved = i18n.LANG_DIR
        d = tempfile.mkdtemp(prefix="pyquest_selftest_")
        i18n.LANG_DIR = d
        try:
            os.makedirs(os.path.join(d, "xx"))
            with open(os.path.join(d, "xx", "pack.json"), "w",
                      encoding="utf-8") as f:
                f.write('{"name": "Test", "code": "xx"}')
            with open(os.path.join(d, "xx", "strings.json"), "w",
                      encoding="utf-8") as f:
                f.write('{"check.save_tip": "TIP-XX"}')
            ok, _ = i18n.set_language("xx")
            assert ok and "TIP-XX" in _save_tip(), _save_tip()
            i18n.set_language("en")
            assert "work.py" in _save_tip()
        finally:
            i18n.LANG_DIR = saved
            i18n.set_language("en")
            shutil.rmtree(d)

    def t_progress_shape_guard():
        """A progress/answers file that is valid JSON but not an object is
        treated like a corrupt one: moved aside as .corrupt, fresh state
        returned -- not handed to the engine to crash on."""
        from engine import state
        d = tempfile.mkdtemp(prefix="pyquest_selftest_")
        ppath = os.path.join(d, "progress.json")
        apath = os.path.join(d, "answers.json")
        open(ppath, "w").write("[]")             # valid JSON, wrong shape
        open(apath, "w").write('"just a string"')
        saved_p, saved_a = state.progress_path, state.answers_path
        state.progress_path = lambda user=None: ppath
        state.answers_path = lambda user=None: apath
        old_err = sys.stderr
        sys.stderr = io.StringIO()
        try:
            prog, fresh = state.load_progress([{"id": "1.1"}])
            answers = state.load_answers()
        finally:
            sys.stderr = old_err
            state.progress_path, state.answers_path = saved_p, saved_a
        assert isinstance(prog, dict) and "stats" in prog, prog
        assert answers == {}, answers
        assert os.path.exists(ppath + ".corrupt"), "no progress backup"
        assert os.path.exists(apath + ".corrupt"), "no answers backup"

    def t_dispatch_adopts_import():
        """`import` switches the active profile and returns the imported prog;
        dispatch must ADOPT it (regression: the cockpit kept the pre-import
        prog, checked the old puzzle against the imported workspace, and saved
        the old profile's state over the imported one)."""
        from engine.content import discover
        from engine.app import dispatch
        from engine.config import write_json
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}
            first, later = puzzles[0], puzzles[3]
            write_json(cfg.SETTINGS_PATH, {"user": "default"})
            state.ensure_user("default")
            dp = state.default_progress(puzzles)
            dp["active"] = True
            write_json(state.progress_path("default"), dp)
            write_json(state.answers_path("default"), {})
            bundle = {"format": "pyquest-progress", "format_version": 1,
                      "user": "alice",
                      "progress": {"mode": "normal", "current": later["id"],
                                   "completed": [first["id"]], "stats": {},
                                   "active": True},
                      "answers": {}}
            bpath = os.path.join(os.path.dirname(cfg.USERS_DIR), "bundle.json")
            write_json(bpath, bundle)
            prog, _ = state.load_progress(puzzles)
            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                got = dispatch(["import", bpath], puzzles, by_id, prog)
            finally:
                sys.stdout = old
            assert state.current_user() == "alice", state.current_user()
            assert got is not prog and got.get("current") == later["id"], \
                "dispatch kept the pre-import prog (current=%r)" % \
                got.get("current")
            assert got.get("completed") == [first["id"]], got.get("completed")
        finally:
            restore()

    def t_wipe_returns_fresh():
        """`wipe profile` replaces prog: dispatch must return the FRESH one
        (regression: a cockpit that kept the old dict re-saved the erased
        progress on its next verb, silently undoing the wipe -- and invariant
        10 promises a true reset). Bare `wipe`, the explainer, keeps prog."""
        from engine.content import discover
        from engine.app import dispatch
        from engine.config import write_json
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}
            write_json(cfg.SETTINGS_PATH, {"user": "default"})
            state.ensure_user("default")
            dp = state.default_progress(puzzles)
            dp["active"], dp["completed"] = True, [puzzles[0]["id"]]
            write_json(state.progress_path("default"), dp)
            write_json(state.answers_path("default"),
                       {puzzles[0]["id"]: {"solved": True, "code": "x = 1\n"}})
            prog, _ = state.load_progress(puzzles)
            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                kept = dispatch(["wipe"], puzzles, by_id, prog)
                fresh = dispatch(["wipe", "profile"], puzzles, by_id, prog)
            finally:
                sys.stdout = old
            assert kept is prog, "bare wipe must keep the incoming prog"
            assert fresh is not prog and not fresh.get("active") \
                and fresh.get("completed") == [], fresh
            # saving the ADOPTED prog must keep the wipe wiped
            state.save_progress(fresh)
            with open(state.progress_path("default")) as f:
                ondisk = json.load(f)
            assert ondisk.get("completed") == [] and not ondisk.get("active"), \
                "the save after a wipe resurrected the erased progress"
        finally:
            restore()

    def t_solve_raises_highest():
        """Solving raises the goto high-water mark: a puzzle completed via an
        easy-mode free jump stays revisitable after switching to normal/hard
        (the same entitlement import's sanitizer recomputes from `completed`)."""
        import shutil
        from engine.content import discover
        from engine.checker import cmd_check
        from engine.commands.cards import _jump
        from engine.config import write_json
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}
            target = puzzles[5]
            write_json(cfg.SETTINGS_PATH, {"user": "default"})
            state.ensure_user("default")
            dp = state.default_progress(puzzles)
            dp["current"], dp["active"], dp["mode"] = target["id"], True, "easy"
            write_json(state.progress_path("default"), dp)
            write_json(state.answers_path("default"), {})
            shutil.copyfile(os.path.join(target["dir"], "solution.py"),
                            state.work_path())
            prog, _ = state.load_progress(puzzles)
            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                cmd_check(puzzles, by_id, prog)
            finally:
                sys.stdout = old
            assert target["id"] in prog["completed"], "solution did not pass"
            assert prog["highest"] >= target["index"], \
                "solving did not raise highest (%r < %r)" % (
                    prog["highest"], target["index"])
            prog["mode"], prog["current"] = "normal", puzzles[0]["id"]
            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                ok = _jump(target, puzzles, by_id, prog)
            finally:
                sys.stdout = old
            assert ok, "goto back to an own-solved puzzle stayed locked"
        finally:
            restore()

    def t_wipe_everything():
        """`wipe everything` is the factory reset: it deletes EVERY profile and
        the settings with them -- but only after the learner types ERASE at a
        real prompt. A pipe (no TTY) is refused outright, a wrong phrase
        cancels, and both leave every file in place; the real thing removes
        users/ wholesale and returns a fresh, inactive prog."""
        from engine.content import discover
        from engine.commands.profiles import cmd_wipe
        from engine.config import write_json
        cfg, state, restore = _sandbox_users()
        saved_stdin = sys.stdin
        try:
            puzzles = discover()
            write_json(cfg.SETTINGS_PATH, {"user": "default"})
            for name in ("default", "alice"):
                state.ensure_user(name)
                dp = state.default_progress(puzzles)
                dp["active"], dp["completed"] = True, [puzzles[0]["id"]]
                write_json(state.progress_path(name), dp)
            prog, _ = state.load_progress(puzzles)

            class _Tty(io.StringIO):
                def isatty(self):
                    return True

            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                sys.stdin = io.StringIO()            # a pipe: refused outright
                kept = cmd_wipe(puzzles, prog, "everything")
                assert kept is prog and "alice" in state.list_users(), \
                    "wipe everything must refuse without a TTY"
                sys.stdin = _Tty("nope\n")           # wrong phrase: cancelled
                kept = cmd_wipe(puzzles, prog, "everything")
                assert kept is prog and "alice" in state.list_users(), \
                    "a wrong phrase must cancel"
                sys.stdin = _Tty("ERASE\n")          # the real thing ('all' alias)
                fresh = cmd_wipe(puzzles, prog, "all")
            finally:
                sys.stdout = old
            assert not os.path.isdir(cfg.USERS_DIR), \
                "users/ survived the factory reset"
            assert fresh is not prog and not fresh.get("active") \
                and fresh.get("completed") == [], fresh
        finally:
            sys.stdin = saved_stdin
            restore()

    def t_check_unchanged_notice():
        """A failing check whose work.py is byte-for-byte the SAME as the last
        attempt names the real problem (an unsaved editor buffer) instead of
        guessing; the notice vanishes as soon as the file actually changes."""
        from engine.content import discover
        from engine.checker import cmd_check
        from engine.config import write_json
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}
            write_json(cfg.SETTINGS_PATH, {"user": "default"})
            state.ensure_user("default")
            dp = state.default_progress(puzzles)
            dp["active"] = True
            write_json(state.progress_path("default"), dp)
            write_json(state.answers_path("default"), {})
            state.write_work("print('not the answer')\n")
            prog, _ = state.load_progress(puzzles)

            def check_out():
                old = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    cmd_check(puzzles, by_id, prog)
                    return sys.stdout.getvalue()
                finally:
                    sys.stdout = old
            first = check_out()
            assert "byte-for-byte" not in first, "notice on the FIRST attempt"
            second = check_out()
            assert "byte-for-byte" in second, "unchanged retry not detected"
            state.write_work("print('not the answer, edited')\n")
            third = check_out()
            assert "byte-for-byte" not in third, "notice survived a real edit"
        finally:
            restore()

    def t_first_diff():
        """The wrong-result screen points at the first differing line: the
        helper finds it (or stays quiet for one-liners / non-strings), and
        quote_block draws the marker -- including on a row one side is missing."""
        from engine.checker import _first_diff
        from engine.render import quote_block
        assert _first_diff("a\nb\nc", "a\nX\nc") == 1
        assert _first_diff("a\nb\nc", "a\nb") == 2      # got ended early
        assert _first_diff("a\nb", "a\nb") is None       # identical
        assert _first_diff("one", "two") is None         # single lines: noise
        assert _first_diff(5, "x") is None               # not string output
        marked = quote_block("a\nb", mark=1).split("\n")
        assert marked[0] == "    | a" and marked[1].endswith(" | b") \
            and not marked[1].startswith("    |"), marked
        missing = quote_block("a", mark=1).split("\n")   # mark past the end
        assert len(missing) == 2 and missing[1].rstrip().endswith("|"), missing

    def t_map_folds():
        """`map` folds a fully-solved chapter to one line (the tree must stay
        scannable as the course grows); the current puzzle's chapter never
        folds, and `map all` expands everything."""
        from engine.content import discover
        from engine.commands.views import cmd_map
        puzzles = [p for p in discover() if p["ch_num"] <= 2]
        by_id = {p["id"]: p for p in puzzles}
        ch1 = [p["id"] for p in puzzles if p["ch_num"] == 1]
        cur = next(p for p in puzzles if p["ch_num"] == 2)
        prog = {"mode": "normal", "completed": list(ch1), "current": cur["id"],
                "highest": 99, "stats": {}, "active": True}

        def map_out(arg=None):
            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                cmd_map(puzzles, by_id, prog, arg)
                return sys.stdout.getvalue()
            finally:
                sys.stdout = old
        folded = map_out()
        assert "1.1" not in folded, "solved chapter did not fold"
        assert "all %d solved" % len(ch1) in folded, folded[-300:]
        assert cur["id"] in folded, "current chapter must stay expanded"
        expanded = map_out("all")
        assert "1.1" in expanded, "map all did not expand"
        prog["current"] = ch1[0]                 # current inside the solved ch.
        assert "1.1" in map_out(), "chapter holding the current puzzle folded"

    def t_brief_prints():
        """`brief` prints the current puzzle's brief.md in the terminal -- the
        pane names the puzzle and the body is the file's own text."""
        from engine.content import discover, brief_path
        from engine.commands.views import cmd_brief
        puzzles = discover()
        by_id = {p["id"]: p for p in puzzles}
        cur = puzzles[0]
        prog = {"mode": "normal", "completed": [], "current": cur["id"],
                "highest": 0, "stats": {}, "active": True}
        with open(brief_path(cur["dir"]), encoding="utf-8") as f:
            first_line = next(ln.strip() for ln in f if ln.strip())
        old = sys.stdout
        sys.stdout = io.StringIO()
        try:
            cmd_brief(puzzles, by_id, prog)
            out = sys.stdout.getvalue()
        finally:
            sys.stdout = old
        assert cur["id"] in out, "pane does not name the puzzle"
        assert first_line.lstrip("#").strip() in out, \
            "brief body missing from the output"

    def t_doctor_smoke():
        """`doctor` prints the environment report (versions, terminal, profile,
        content counts) without touching any state."""
        import platform
        from engine.content import discover
        from engine.commands.views import cmd_doctor
        puzzles = discover()
        old = sys.stdout
        sys.stdout = io.StringIO()
        try:
            cmd_doctor(puzzles)
            out = sys.stdout.getvalue()
        finally:
            sys.stdout = old
        assert platform.python_version() in out, "python version missing"
        assert ("%d puzzles" % len(puzzles)) in out, "content count missing"

    def t_crash_glossary():
        """A crash screen adds a one-line beginner explanation for the common
        exception names -- under the raw error, never instead of it -- and
        stays quiet for names it doesn't know."""
        from engine.checker import _crash_tip
        from engine.content import discover
        from engine.checker import cmd_check
        from engine.config import write_json
        assert "isn't defined yet" in _crash_tip("NameError: name 'x' ...")
        assert "dictionary" in _crash_tip("KeyError: 'speed'")
        assert "positions start at 0" in _crash_tip("IndexError: list index")
        assert _crash_tip("SomeCustomError: whatever") is None
        assert _crash_tip(None) is None
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}
            write_json(cfg.SETTINGS_PATH, {"user": "default"})
            state.ensure_user("default")
            dp = state.default_progress(puzzles)
            dp["active"] = True
            write_json(state.progress_path("default"), dp)
            write_json(state.answers_path("default"), {})
            state.write_work("print(undefined_name)\n")
            prog, _ = state.load_progress(puzzles)
            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                cmd_check(puzzles, by_id, prog)
                out = sys.stdout.getvalue()
            finally:
                sys.stdout = old
            assert "isn't defined yet" in out, "glossary tip missing on screen"
        finally:
            restore()

    def t_locale_pack():
        """The first-run language nudge matches the shell locale against the
        installed packs -- and stays silent for English, unknown codes, or no
        locale at all."""
        from engine import app
        saved = {k: os.environ.get(k) for k in ("LC_ALL", "LC_MESSAGES", "LANG")}
        try:
            for k in saved:
                os.environ.pop(k, None)
            assert app._locale_pack() is None
            os.environ["LANG"] = "en_US.UTF-8"
            assert app._locale_pack() is None
            os.environ["LANG"] = "xx_XX.UTF-8"
            assert app._locale_pack() is None
            os.environ["LANG"] = "cs_CZ.UTF-8"
            got = app._locale_pack()
            assert got and got[0] == "cs", got
            os.environ["LC_ALL"] = "pt_PT.UTF-8"      # LC_ALL outranks LANG
            got = app._locale_pack()
            assert got and got[0] == "pt", got
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def t_chapter_intro():
        """`next` crossing into a new chapter prints the arrival banner (name,
        category, topic list); advancing within a chapter does not."""
        from engine.content import discover
        from engine.commands.navigate import cmd_next
        from engine.config import write_json
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}
            ch1 = [p for p in puzzles if p["ch_num"] == 1]
            ch2_title = next(p for p in puzzles if p["ch_num"] == 2)["ch_title"]
            write_json(cfg.SETTINGS_PATH, {"user": "default"})
            state.ensure_user("default")
            dp = state.default_progress(puzzles)
            dp["completed"] = [p["id"] for p in ch1]
            dp["current"], dp["active"] = ch1[-1]["id"], True
            dp["highest"] = ch1[-1]["index"]
            write_json(state.progress_path("default"), dp)
            write_json(state.answers_path("default"), {})
            prog, _ = state.load_progress(puzzles)

            def next_out():
                old = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    cmd_next(puzzles, by_id, prog)
                    return sys.stdout.getvalue()
                finally:
                    sys.stdout = old
            out = next_out()
            assert ("chapter 2 · %s" % ch2_title) in out, \
                "no arrival banner crossing into chapter 2"
            assert "2 ·" in out
            prog["completed"].append(prog["current"])    # solve 2.1, stay in ch2
            out = next_out()
            assert ("chapter 2 · %s" % ch2_title) not in out.split("\n")[1], \
                "banner repeated inside the same chapter"
        finally:
            restore()

    def t_textbook_topic():
        """`textbook <chapter|word>` writes just that slice: a chapter number
        scopes to the chapter, a word matches titles/syntax, and a miss says so
        without touching the file."""
        from engine.content import discover
        from engine.commands.views import cmd_textbook
        from engine.config import write_json
        cfg, state, restore = _sandbox_users()
        try:
            puzzles = discover()
            by_id = {p["id"]: p for p in puzzles}
            write_json(cfg.SETTINGS_PATH, {"user": "default"})
            state.ensure_user("default")
            dp = state.default_progress(puzzles)
            write_json(state.progress_path("default"), dp)
            prog, _ = state.load_progress(puzzles)

            def run(arg):
                old = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    cmd_textbook(puzzles, by_id, prog, arg)
                    return sys.stdout.getvalue()
                finally:
                    sys.stdout = old
            run("2")
            with open(state.textbook_path(), encoding="utf-8") as f:
                md = f.read()
            assert "Chapter 2" in md and "Chapter 3" not in md, \
                "chapter scope leaked other chapters"
            out = run("zzznotopic")
            assert "no chapter or topic matches" in out
            with open(state.textbook_path(), encoding="utf-8") as f:
                assert "Chapter 3" not in f.read(), "a miss rewrote the file"
        finally:
            restore()

    def t_sparkline():
        """The stats sparkline: zeros render as dim dots, values scale to the
        series max (the max is always the tallest block), length is preserved."""
        from engine.render import sparkline
        assert len(sparkline([0, 0, 0])) >= 3          # dots (maybe painted)
        flat = sparkline([0, 0, 0])
        assert "█" not in flat and "·" in flat
        line = sparkline([1, 0, 4])
        assert "█" in line and "·" in line
        assert sparkline([]) == ""

    def t_keys_utf8_and_csi():
        """POSIX key reading decodes multi-byte UTF-8 characters intact and
        consumes full CSI sequences (e.g. Delete ESC [ 3 ~) without leaking
        trailing bytes."""
        if os.name == "nt":
            return
        from engine import keys
        r_fd, w_fd = os.pipe()
        saved_in = sys.stdin
        try:
            os.write(w_fd, "č".encode("utf-8") + b"\x1b[3~a")
            os.close(w_fd)
            w_fd = None
            sys.stdin = os.fdopen(r_fd, "r", closefd=False)
            assert keys._read_posix() == "č"
            assert keys._read_posix() == keys.ESC
            assert keys._read_posix() == "a"
        finally:
            sys.stdin.close()
            sys.stdin = saved_in
            os.close(r_fd)
            if w_fd is not None:
                os.close(w_fd)

    def t_object_tape_make_crash():
        """A failing constructor during object-tape replay still pushes a slot
        onto objs so later make/attr references stay aligned."""
        code = ("class A:\n    def __init__(self, x):\n        self.x = x\n"
                "class B:\n    def __init__(self, y):\n        self.y = y\n")
        path, T = learner(code)
        try:
            a = T.make("A", 1)
            b = T.make("B", 2)
            assert T.attr(a, "x") == 1 and T.attr(b, "y") == 2
            g = {"A": type("A", (), {"__init__": lambda self, x: 1 / 0}),
                 "B": type("B", (), {"__init__": lambda self, y: setattr(self, "y", y)})}
            sig = T._object_sig(g)
            assert any("attr:y:2" in s for s in sig), sig
        finally:
            T.close()
            os.unlink(path)

    def t_shortcuts_windows():
        """On Windows, shortcuts.py targets shell/pyquest.ps1 instead of zsh."""
        from engine.commands import shortcuts
        orig_name = shortcuts.os.name
        try:
            shortcuts.os.name = "nt"
            script, rc = shortcuts._shortcuts_paths()
            assert script.endswith("pyquest.ps1") and not rc.endswith(".zshrc")
        finally:
            shortcuts.os.name = orig_name

    def t_search_when_rename_guards():
        """Multi-word search, midnight calendar date in _when, rename failure
        check, malformed JSON guards, and sandbox cleanup."""
        import datetime
        import shutil
        import contextlib
        from engine import app, config, state
        from engine.commands import profiles
        from engine.commands.transfer import _sanitize_progress
        from engine.commands.views import _when
        # multi-word search
        puzzles = [
            {"id": "1.1", "index": 0, "ch_num": 1, "ch_title": "Basics",
             "dir": "", "meta": {"title": "Word count", "concept": ""}},
            {"id": "5.10", "index": 1, "ch_num": 5, "ch_title": "Tools",
             "dir": "", "meta": {"title": "Capstone: word report", "concept": ""}},
        ]
        by_id = {p["id"]: p for p in puzzles}
        prog = {"mode": "normal", "completed": [], "stats": {},
                "highest": 0, "current": "1.1", "active": False}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app.dispatch(["search", "word", "report"], puzzles, by_id, prog)
        assert "5.10" in buf.getvalue() and "1.1" not in buf.getvalue()
        # _when across midnight
        yday = datetime.datetime.combine(
            datetime.date.today() - datetime.timedelta(days=1),
            datetime.time(23, 59, 0))
        assert "yesterday" in _when(yday.isoformat())
        # _user_rename checks return value
        saved = (profiles.list_users, profiles.rename_user,
                 profiles.current_user, profiles.set_setting)
        calls = []
        try:
            profiles.list_users = lambda: ["alice"]
            profiles.rename_user = lambda o, n: False
            profiles.current_user = lambda: "alice"
            profiles.set_setting = lambda k, v: calls.append((k, v))
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                profiles._user_rename("alice", "Alice", {})
            assert not calls and "Renamed" not in buf2.getvalue()
        finally:
            (profiles.list_users, profiles.rename_user,
             profiles.current_user, profiles.set_setting) = saved
        # malformed JSON guards
        assert state.valid_username(123) is False
        out, _ = _sanitize_progress(
            {"completed": [{"x": 1}, "1.1"], "stats": ["bad"]}, by_id, puzzles)
        assert out["completed"] == ["1.1"] and out["stats"] == {}
        out2, _ = _sanitize_progress(
            {"completed": "bad", "stats": {"1.1": {"attempts": "abc"}}},
            by_id, puzzles)
        assert out2["completed"] == [] and out2["stats"]["1.1"]["attempts"] == 0
        # sandbox cleanup
        path, T = learner("pass\n")
        try:
            sb = T.sandbox()
            assert os.path.isdir(sb)
            T.close()
            assert not os.path.exists(sb)
        finally:
            os.unlink(path)

    def t_grader_hardening():
        """File-writing liveness, empty-stdout lesson_guard, bool/int strict
        asserts, runtime SyntaxError classification, and all liveness/construct
        bypass regressions."""
        import shutil
        from audit import lesson_guard
        from engine.toolkit import LessonNotUsedError

        # 1. combined with-open on file-writing script is live
        path, T = learner(
            'with open("in.txt") as s, open("out.txt", "w") as d:\n'
            '    d.write(s.read().upper())\n', mode="script")
        try:
            T.run(files={"in.txt": "hi\n"})
            T.eq(T.file("out.txt"), "HI")
            T.uses_with_open()
        finally:
            T.close()
            os.unlink(path)

        # 2. lesson_guard flags empty-stdout file script
        d = tempfile.mkdtemp(prefix="pyquest_selftest_")
        try:
            with open(os.path.join(d, "tests.py"), "w", encoding="utf-8") as f:
                f.write("def check(T):\n    T.run()\n    T.eq(T.file('a'), 'x')\n")
            class Rec:
                stdin_runs = [("", ""), ("hi\n", "")]
            assert lesson_guard(
                {"id": "z.z", "dir": d,
                 "meta": {"title": "t", "concept": "c", "mode": "script"}},
                Rec()) == "exposed"
        finally:
            shutil.rmtree(d)

        # 3. bool vs int strictness + runtime eval SyntaxError is PuzzleCrashError
        path, T = learner('print(eval("07"))\n', mode="script")
        try:
            for fn in (lambda: T.eq(1, True), lambda: T.approx(True, 1.0)):
                try:
                    fn()
                except WrongResultError:
                    pass
                else:
                    raise AssertionError("bool/int mismatch accepted")
            try:
                T.run()
            except PuzzleCrashError:
                pass
            except PuzzleSyntaxError:
                raise AssertionError("runtime eval SyntaxError misclassified")
        finally:
            T.close()
            os.unlink(path)

        # 4. bypasses that must raise LessonNotUsedError
        def must_reject(code, mode, run_fn, check_fn, label):
            p, tk = learner(code, mode=mode)
            try:
                run_fn(tk)
                try:
                    check_fn(tk)
                except LessonNotUsedError:
                    return
                raise AssertionError(label)
            finally:
                tk.close()
                os.unlink(p)

        must_reject(
            'import sys, os\n_ = __file__\nsys.stdin.fileno()\n'
            'sys.stdout.fileno()\nif os.path.basename(sys.argv[0]) == "x": 1/0\n'
            'if False:\n    int("0")\nprint(eval(input()) * 2)\n',
            "script",
            lambda tk: tk.eq(tk.run(stdin="5\n"), "10"),
            lambda tk: tk.uses_call("int"),
            "env check killed script liveness")
        must_reject(
            'def fact(n):\n'
            '    if fact.__code__.co_filename == "<liveness>": raise SystemExit()\n'
            '    if False:\n        fact(0)\n'
            '    r = 1\n    for i in range(2, n + 1): r *= i\n    return r\n',
            "import",
            lambda tk: tk.eq(tk.call("fact", 5), 120),
            lambda tk: tk.uses_call("fact"),
            "co_filename killed import liveness")
        must_reject(
            'n = int(input())\ni = 0\nwhile i < n:\n    print(i)\n    i += 1\n'
            'for _d in [0]:\n    pass\n_ = _d\n',
            "script",
            lambda tk: tk.eq(tk.run(stdin="3\n"), "0\n1\n2"),
            lambda tk: tk.uses_for(),
            "NameError chaff passed uses_for")
        must_reject(
            's = input()\nout = ""\nfor i in range(min(3, len(s))): out += s[i]\n'
            'if len(str("a"[:1])) > 2: 1 / 0\nprint(out)\n',
            "script",
            lambda tk: tk.eq(tk.run(stdin="hello\n"), "hel"),
            lambda tk: tk.uses_slice(),
            "tripwire chaff passed uses_slice")
        must_reject(
            'if False:\n    print(2 + 3 * 4)\n'
            'import sys\nsys.stdout.write("14\\n")\n',
            "script",
            lambda tk: tk.eq(tk.run(), "14"),
            lambda tk: tk.line_uses_op(0, "*"),
            "dead print satisfied line_uses_op")
        must_reject(
            'def safe_div(a, b):\n    try:\n        if b == 0: return None\n'
            '        return a / b\n    except ZeroDivisionError:\n        return None\n',
            "import",
            lambda tk: (tk.eq(tk.call("safe_div", 6, 2), 3.0),
                        tk.eq(tk.call("safe_div", 6, 0), None)),
            lambda tk: tk.uses_try(),
            "LBYL in try/except bypassed uses_try")
        must_reject(
            'n = int(input())\ntotal = 0\nfor _ in range(n): total += int(input())\n'
            'box = []\nbox.append(total)\nprint(sum(box))\n',
            "script",
            lambda tk: tk.eq(tk.run(stdin="2\n3\n5\n"), "8"),
            lambda tk: tk.uses_call_on_collection("sum"),
            "empty list + scalar append bypassed uses_call_on_collection")
        must_reject(
            'def squares(nums):\n    res = [x * x for x in nums]\n'
            '    return list(map(lambda x: x, nums and res))\n',
            "import",
            lambda tk: tk.eq(tk.call("squares", [2, 3]), [4, 9]),
            lambda tk: tk.uses_call_over_param("map"),
            "BoolOp bypassed uses_call_over_param")
        must_reject(
            'def has_neg(nums):\n    flag = False\n'
            '    for x in nums:\n        if x < 0: flag = True\n'
            '    return any(flag for _ in nums)\n',
            "import",
            lambda tk: tk.eq(tk.call("has_neg", [1, -2]), True),
            lambda tk: tk.uses_predicate_over_param("any"),
            "unused loop var bypassed uses_predicate_over_param")
        must_reject(
            'def evens(nums):\n    yield from list(x for x in nums if x % 2 == 0)\n',
            "import",
            lambda tk: tk.eq(list(tk.call("evens", [1, 2, 3, 4])), [2, 4]),
            lambda tk: tk.uses_yield("evens"),
            "yield from list(genexpr) bypassed uses_yield")
        must_reject(
            'def chain(a, b):\n    for x in a: yield x\n    for x in b: yield x\n',
            "import",
            lambda tk: tk.eq(list(tk.call("chain", [1], [2])), [1, 2]),
            lambda tk: tk.uses_yield("chain", yield_from=True),
            "plain yield passed uses_yield(yield_from=True)")
        must_reject(
            'import math\ndef f(a, b): return math.gcd(a, b)\n',
            "import",
            lambda tk: tk.eq(tk.call("f", 6, 4), 2),
            lambda tk: tk.uses_import("math", from_=True),
            "plain import passed uses_import(from_=True)")
        must_reject(
            'import math\ndef f(a, b): return math.gcd(a, b)\n',
            "import",
            lambda tk: tk.eq(tk.call("f", 6, 4), 2),
            lambda tk: tk.uses_import("math", alias=True),
            "unaliased import passed uses_import(alias=True)")
        must_reject(
            'def greet(*args, _unused=0): return args[0]\n',
            "import",
            lambda tk: tk.eq(tk.call("greet", "hi"), "hi"),
            lambda tk: tk.uses_default_param("greet"),
            "unused default param bypassed uses_default_param")

    for fn in (t_exit, t_hang_call, t_hang_unswallowable, t_stdin_in_raises,
               t_print_captured, t_sandbox_files, t_file_missing_translated,
               t_classes, t_uses_class_named,
               t_does_not_mutate, t_does_not_mutate_uncopyable,
               t_eq_case_sensitive, t_deep_approx, t_new_constructs,
               t_generator_backstop, t_uses_yield_scoped, t_with_open_construct,
               t_hof_role_checks, t_object_liveness,
               t_raises_still_works, t_liveness_dead_chaff,
               t_liveness_real_constructs, t_line_checks, t_lesson_not_used,
               t_structural_checks,
               t_liveness_import_mode, t_atomic_write_json, t_corrupt_backup,
               t_username_validation, t_user_lifecycle,
               t_reseed_on_switch, t_no_bytecode_in_data,
               t_discover_tolerates_bad_meta, t_textbook_omits_empty,
               t_textbook_fresh_shows_current,
               t_command_registry, t_transfer_sanitize, t_meta_audit,
               t_key_decode, t_i18n, t_i18n_content, t_check_pack,
               t_lang_worksheet, t_lang_worksheet_update, t_new_puzzle,
               t_seed_reproducible,
               t_project_checks,
               t_syntax_translated, t_any_of_unordered, t_prints_computed,
               t_perf_helpers, t_object_tape_inputs, t_liveness_raise_chaff,
               t_paint_role_names, t_save_tip_translates,
               t_progress_shape_guard, t_dispatch_adopts_import,
               t_wipe_returns_fresh, t_solve_raises_highest,
               t_wipe_everything, t_check_unchanged_notice, t_first_diff,
               t_map_folds, t_brief_prints, t_doctor_smoke,
               t_crash_glossary, t_locale_pack, t_chapter_intro,
               t_textbook_topic, t_sparkline,
               t_keys_utf8_and_csi, t_object_tape_make_crash,
               t_shortcuts_windows, t_search_when_rename_guards,
               t_grader_hardening):
        case(fn.__name__[2:], fn)

    bad = 0
    for label, verdict in results:
        print("%-26s %s" % (label, verdict))
        if verdict != "ok":
            bad += 1
    print("\n%d/%d engine self-tests pass" % (len(results) - bad, len(results)))
    return 1 if bad else 0


