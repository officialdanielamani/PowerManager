#!/bin/bash
# Boot-crash guard: fails when a function of the built firmware needs a big stack frame. The Arduino main task (setup) once
# overflowed its stack at boot ("Stack canary watchpoint triggered (loopTask)") because one function held a 6.4 KB temporary.
# setup() runs on the main task, which has 12 KB (SET_LOOP_TASK_STACK_SIZE in the .ino); the largest frames on its path (settings
# load/save, ~2.2 KB each) plus the NVS library underneath must stay far below that, so a single frame above MAX fails the check.
#   firmware/tools/stack_check.sh PowerMeterRBAmp [max bytes, default 4096]
# Needs a build first: firmware/tools/build.sh <sketch>
set -e
cd "$(dirname "$0")/../.."
S=${1:?sketch}; MAX=${2:-4096}
BIN=$(ls -d "$HOME"/.arduino15/packages/esp32/tools/esp-x32/*/bin 2>/dev/null | head -1)
ELF=$(ls firmware/build/$S-default/*.elf | head -1)
python3 - "$BIN" "$ELF" "$MAX" "$S" <<'P'
import re, subprocess, sys
bin_, elf, mx, sk = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
syms = {}
for l in subprocess.check_output([bin_ + "/xtensa-esp32s3-elf-nm", "-C", elf], text=True).splitlines():
    p = l.split(" ", 2)
    if len(p) == 3 and p[0] and p[1] in "tT": syms[int(p[0], 16)] = p[2]
bad, top = [], []
for l in subprocess.check_output([bin_ + "/xtensa-esp32s3-elf-objdump", "-d", elf], text=True).splitlines():
    m = re.match(r"^\s*([0-9a-f]+):\s+[0-9a-f]+\s+entry\s+a1, *(0x[0-9a-f]+|\d+)", l)
    if not m: continue
    a, n = int(m.group(1), 16), int(m.group(2), 0)
    if a in syms:  # real function starts only (data decoded as code is skipped)
        top.append((n, syms[a]))
top.sort(reverse=True)
bad = [t for t in top if t[0] > mx]
if bad:
    print(f"FAIL {sk}: functions with a stack frame above {mx} bytes:")
    for n, f in bad: print(f"  {n:6d}  {f[:100]}")
    sys.exit(1)
print(f"PASS {sk}: largest stack frame {top[0][0]} bytes ({top[0][1][:60]}), limit {mx}")
P
INO=$(ls firmware/$S/*.ino | head -1)
python3 firmware/tools/stack_depth.py "$ELF" "$INO"
