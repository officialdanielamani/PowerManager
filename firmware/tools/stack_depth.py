#!/usr/bin/env python3
"""Worst static stack depth of setup() / loop() in a built ELF (sum of the frames along the deepest direct call chain), compared
with the loop task's stack (SET_LOOP_TASK_STACK_SIZE in the .ino). Calls through function pointers / virtual functions are not
seen, so the limit is a share of the stack (default 60 %), not the whole of it.
  stack_depth.py <elf> <ino file> [max share, default 0.6]"""
import glob, os, re, subprocess, sys

elf, ino = sys.argv[1], sys.argv[2]
share = float(sys.argv[3]) if len(sys.argv) > 3 else 0.6
m = re.search(r"SET_LOOP_TASK_STACK_SIZE\(\s*(\d+)\s*\*\s*1024\s*\)", open(ino, encoding="utf-8").read())
stack = int(m.group(1)) * 1024 if m else 8192  # the Arduino default
bin_ = glob.glob(os.path.expanduser("~/.arduino15/packages/esp32/tools/esp-x32/*/bin"))[0]
syms = {}
for l in subprocess.check_output([bin_ + "/xtensa-esp32s3-elf-nm", "-C", elf], text=True).splitlines():
    p = l.split(" ", 2)
    if len(p) == 3 and p[0] and p[1] in "tTwW":
        syms[int(p[0], 16)] = p[2]
frame, calls, cur = {}, {}, None
for l in subprocess.check_output([bin_ + "/xtensa-esp32s3-elf-objdump", "-d", elf], text=True).splitlines():
    h = re.match(r"^([0-9a-f]+) <(.+)>:", l)
    if h:
        cur = int(h.group(1), 16)
        calls[cur] = set()
        continue
    e = re.match(r"^\s*([0-9a-f]+):\s+[0-9a-f]+\s+entry\s+a1, *(0x[0-9a-f]+|\d+)", l)
    if e and cur is not None:
        if int(e.group(1), 16) == cur:  # only the function's own first instruction (data in the code decodes as `entry` too)
            frame[cur] = int(e.group(2), 0)
        continue
    c = re.match(r"^\s*[0-9a-f]+:\s+[0-9a-f]+\s+call(?:0|4|8|12)\s+([0-9a-f]+)", l)
    if c and cur is not None:
        calls[cur].add(int(c.group(1), 16))
sys.setrecursionlimit(100000)
best = {}


def depth(a, path=()):
    if a in best:
        return best[a]
    if a in path:
        return (0, [])
    mx = (0, [])
    for c in calls.get(a, ()):
        d = depth(c, path + (a,))
        if d[0] > mx[0]:
            mx = d
    r = (frame.get(a, 48) + mx[0], [a] + mx[1])
    best[a] = r
    return r


bad = False
for root in ("setup()", "loop()"):
    addr = [a for a, n in syms.items() if n == root]
    if not addr:
        print(f"  ?     {root} not found")
        continue
    d, chain = depth(addr[0])
    ok = d <= stack * share
    bad |= not ok
    print(f"{'PASS' if ok else 'FAIL'}  {root} worst direct call chain {d} B of {stack} B stack (limit {int(stack * share)} B): "
          + " > ".join(syms.get(x, hex(x))[:28] for x in chain[:5]))
sys.exit(1 if bad else 0)
