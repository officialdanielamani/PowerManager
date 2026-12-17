#!/bin/bash
# Boot-crash guard: fails when a function of the built firmware needs a big stack frame. The Arduino main task (setup) once
# overflowed its stack at boot ("Stack canary watchpoint triggered (loopTask)") because one function held a 6.4 KB temporary.
#   firmware/tools/stack_check.sh PowerMeterRBAmp [max bytes, default 1500]
# Needs a build first: firmware/tools/build.sh <sketch>
set -e
cd "$(dirname "$0")/../.."
S=${1:?sketch}; MAX=${2:-1500}
OD=$(ls -d "$HOME"/.arduino15/packages/esp32/tools/esp-x32/*/bin 2>/dev/null | head -1)/xtensa-esp32s3-elf-objdump
ELF=$(ls firmware/build/$S-default/*.elf | head -1)
BAD=$("$OD" -d "$ELF" | grep -E "^[0-9a-f]+ <|entry\s+a1," | awk -v max=$MAX '/^[0-9a-f]+ </{fn=$2; next} {n=$NF; gsub(/[^0-9]/,"",n); if (n+0>max) print n, fn}' | sort -rn)
if [ -n "$BAD" ]; then echo "FAIL $S: functions with a stack frame above $MAX bytes:"; echo "$BAD"; exit 1; fi
echo "PASS $S: no function needs more than $MAX bytes of stack"
