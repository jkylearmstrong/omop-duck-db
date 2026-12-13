import pickle, sys
import pandas as pd
a = pickle.load(open(sys.argv[1], "rb")); b = pickle.load(open(sys.argv[2], "rb"))
def eq(x, y, path):
    if isinstance(x, pd.DataFrame):
        try: pd.testing.assert_frame_equal(x, y, check_exact=True); return True
        except AssertionError as e: print("DIFF", path, str(e)[:300]); return False
    if isinstance(x, dict):
        if set(x) != set(y): print("KEYS", path, set(x) ^ set(y)); return False
        return all([eq(x[k], y[k], f"{path}.{k}") for k in x])
    if isinstance(x, (list, tuple)):
        if len(x) != len(y): print("LEN", path, x, y); return False
        return all([eq(p, q, f"{path}[{i}]") for i, (p, q) in enumerate(zip(x, y))])
    if x != x and y != y: return True
    if x != y: print("VAL", path, repr(x)[:200], "!=", repr(y)[:200]); return False
    return True
ok = eq(a, b, "root"); print("IDENTICAL" if ok else "DIFFERENT", len(a), "cases"); sys.exit(0 if ok else 1)
