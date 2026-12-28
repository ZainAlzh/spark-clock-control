#!/usr/bin/env bash
# Boot-time NVIDIA Grace ARMv9 X925 isolation helper (stock OS sysfs only; zero kernel/driver edits).
# Pins mlx5_comp* / mlx5_async* ConnectX-7 IRQs and stray nvidia IRQs onto the 10 A725 efficiency cores
# (0-4, 10-14) and disables cpuidle LPI-1 (42 us wake latency) on the 10 X925 performance cores
# (5-9, 15-19) used for latency-sensitive inference, RDMA/RoCE proxy, and worker threads.
set -euo pipefail

SYSFS_ROOT="${SYSFS_ROOT:-/sys}"
PROC_ROOT="${PROC_ROOT:-/proc}"

A725_CPUS=(0 1 2 3 4 10 11 12 13 14)
X925_CPUS=(5 6 7 8 9 15 16 17 18 19)

MODE="apply"
FORCE=0

usage() {
  cat <<'EOF'
Usage: spark-x925-isolate.sh [--apply | --dry-run | --status | --revert] [--force] [-h|--help]

  --apply    Disable LPI-1 on X925 cores (5-9,15-19) and pin mlx5/nvidia IRQs to A725 cores (default)
  --dry-run  Print planned actions without writing to sysfs or procfs
  --status   Report current X925 LPI-1 state and IRQ counts without modifying anything
  --revert   Re-enable cpuidle LPI-1 on X925 cores
  --force    Skip 20-core Grace topology guard
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --apply) MODE="apply" ;;
    --dry-run) MODE="dry-run" ;;
    --status) MODE="status" ;;
    --revert) MODE="revert" ;;
    --force) FORCE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "FATAL unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

is_x925_cpu() {
  local cpu="$1"
  local x
  for x in "${X925_CPUS[@]}"; do
    if [ "$cpu" = "$x" ]; then
      return 0
    fi
  done
  return 1
}

# Expand a Linux CPU list (e.g. "0-14", "0-4,8-10", "5,15-19") and return 0 if any X925 core is included.
cpulist_overlaps_x925() {
  local list="$1"
  local tok a b c
  IFS=',' read -r -a tokens <<< "$list"
  for tok in "${tokens[@]}"; do
    tok="${tok// /}"
    [ -n "$tok" ] || continue
    if [[ "$tok" =~ ^([0-9]+)-([0-9]+)$ ]]; then
      a="${BASH_REMATCH[1]}"
      b="${BASH_REMATCH[2]}"
      for ((c = a; c <= b; c++)); do
        if is_x925_cpu "$c"; then
          return 0
        fi
      done
    elif [[ "$tok" =~ ^[0-9]+$ ]]; then
      if is_x925_cpu "$tok"; then
        return 0
      fi
    fi
  done
  return 1
}

check_topology() {
  if [ "$FORCE" = "1" ]; then
    return 0
  fi
  local present="${SYSFS_ROOT}/devices/system/cpu/present"
  if [ -r "$present" ]; then
    local val
    val="$(tr -d '[:space:]' < "$present")"
    if [ "$val" != "0-19" ]; then
      echo "FATAL expected 20-core Grace topology (0-19), found '${val}'. Pass --force to override." >&2
      exit 3
    fi
  fi
}

write_file() {
  local val="$1"
  local dst="$2"
  if [ "$MODE" = "dry-run" ]; then
    return 0
  fi
  echo "$val" > "$dst" 2>/dev/null
}

if [ "$MODE" = "status" ]; then
  lpi_disabled=0
  for c in "${X925_CPUS[@]}"; do
    f="${SYSFS_ROOT}/devices/system/cpu/cpu${c}/cpuidle/state1/disable"
    if [ -r "$f" ] && [ "$(tr -d '[:space:]' < "$f")" = "1" ]; then
      lpi_disabled=$((lpi_disabled + 1))
    fi
  done
  echo "[spark-x925-isolate] mode=status x925_lpi1_disabled=${lpi_disabled}/10"
  exit 0
fi

check_topology

if [ "$MODE" = "revert" ]; then
  lpi_reverted=0
  for c in "${X925_CPUS[@]}"; do
    f="${SYSFS_ROOT}/devices/system/cpu/cpu${c}/cpuidle/state1/disable"
    if [ -w "$f" ]; then
      if write_file 0 "$f"; then
        lpi_reverted=$((lpi_reverted + 1))
      fi
    fi
  done
  echo "[spark-x925-isolate] mode=revert x925_lpi1_reenabled=${lpi_reverted}/10"
  exit 0
fi

# 1. Disable LPI-1 (state1) on X925 performance cores only (keep A725 idle states intact for thermals).
lpi_set=0
for c in "${X925_CPUS[@]}"; do
  f="${SYSFS_ROOT}/devices/system/cpu/cpu${c}/cpuidle/state1/disable"
  if [ -w "$f" ]; then
    if write_file 1 "$f"; then
      lpi_set=$((lpi_set + 1))
    fi
  fi
done

# 2. Spread mlx5_comp* and mlx5_async* MSI-X IRQs onto A725 cores (0-4,10-14) so X925 polling cores stay clean.
# Never remap nvme0q* IRQs off their natural 1:1 per-CPU queues for io_uring NVMe reads.
irq_pinned=0
idx=0
interrupts_file="${PROC_ROOT}/interrupts"
if [ -r "$interrupts_file" ]; then
  while read -r irq_raw _; do
    irq="${irq_raw%:}"
    [[ "$irq" =~ ^[0-9]+$ ]] || continue
    target_cpu="${A725_CPUS[$((idx % ${#A725_CPUS[@]}))]}"
    aff_file="${PROC_ROOT}/irq/${irq}/smp_affinity_list"
    if [ -w "$aff_file" ]; then
      if write_file "$target_cpu" "$aff_file"; then
        irq_pinned=$((irq_pinned + 1))
        idx=$((idx + 1))
      fi
    fi
  done < <(grep -E 'mlx5_(comp|async)' "$interrupts_file" || true)

  # Restore writable nvme0q* IRQs to natural 1:1 per-CPU queue mapping (nvme0qN -> CPU N-1).
  nvme_restored=0
  nvme_managed=0
  while read -r irq_raw rest; do
    irq="${irq_raw%:}"
    [[ "$irq" =~ ^[0-9]+$ ]] || continue
    qnum="$(printf '%s\n' "$rest" | sed -n 's/.*nvme0q\([0-9][0-9]*\).*/\1/p')"
    [ -n "$qnum" ] || continue
    if [ "$qnum" -ge 1 ] && [ "$qnum" -le 20 ]; then
      cpu=$((qnum - 1))
      aff_file="${PROC_ROOT}/irq/${irq}/smp_affinity_list"
      if [ -w "$aff_file" ]; then
        if write_file "$cpu" "$aff_file"; then
          nvme_restored=$((nvme_restored + 1))
        fi
      elif [ -r "$aff_file" ]; then
        nvme_managed=$((nvme_managed + 1))
      fi
    fi
  done < <(grep -E 'nvme0q' "$interrupts_file" || true)

  # 3. Move any writable nvidia IRQ overlapping any X925 performance core (5-9, 15-19) onto A725 cores
  # so latency-sensitive inference and RDMA threads on X925 stay uncontested by irq/*-nvidia.
  nvidia_moved=0
  nv_idx=0
  while read -r irq_raw _; do
    irq="${irq_raw%:}"
    [[ "$irq" =~ ^[0-9]+$ ]] || continue
    aff_file="${PROC_ROOT}/irq/${irq}/smp_affinity_list"
    eff_file="${PROC_ROOT}/irq/${irq}/effective_affinity_list"
    [ -w "$aff_file" ] || continue
    cur_aff="$(cat "$eff_file" 2>/dev/null || cat "$aff_file" 2>/dev/null || true)"
    if cpulist_overlaps_x925 "$cur_aff"; then
      target_cpu="${A725_CPUS[$((nv_idx % ${#A725_CPUS[@]}))]}"
      if write_file "$target_cpu" "$aff_file"; then
        nvidia_moved=$((nvidia_moved + 1))
        nv_idx=$((nv_idx + 1))
      fi
    fi
  done < <(grep -iE 'nvidia' "$interrupts_file" || true)
else
  nvme_restored=0
  nvme_managed=0
  nvidia_moved=0
fi

echo "[spark-x925-isolate] mode=${MODE} x925_lpi1_disabled=${lpi_set}/10 mlx5_irqs_a725=${irq_pinned} nvme_irqs_1to1=${nvme_restored} nvme_irqs_managed=${nvme_managed} nvidia_irqs_off_x925=${nvidia_moved}"
