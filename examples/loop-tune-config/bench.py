"""架空のベンチマーク（llmc の例。決まった式でスループットを計算する。AI はこのファイルを変えられない）。"""
import re, sys
t = open(sys.argv[1], encoding="utf-8").read()
def get(k, lo, hi):
    m = re.search(rf"^\s*{k}:\s*(-?\d+)\s*$", t, re.M)
    if not m:
        print(f"ERROR: {k} が無い"); sys.exit(2)
    v = int(m.group(1))
    if not lo <= v <= hi:
        print(f"ERROR: {k}={v} は範囲 {lo}〜{hi} の外"); sys.exit(3)
    return v
w, q, b, c = get("workers", 1, 16), get("queue", 10, 1000), get("batch", 1, 64), get("size_mb", 0, 512)
if "#" not in t:
    print("ERROR: コメントが消えた"); sys.exit(4)
mem = w * 64 + c + b * 8
if mem > 900:
    print(f"ERROR: メモリ不足（推定 {mem} MB > 900 MB）"); sys.exit(5)
tp = min(w, 8) * 100 * (1 + min(b, 16) / 16) * (1 + min(c, 256) / 512) * min(1.0, q / (w * b * 2)) - max(0, w - 8) * 40
print(f"throughput={tp:.1f}")
print("RESULT: ok")
