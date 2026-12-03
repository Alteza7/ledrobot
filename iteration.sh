#!/usr/bin/env bash
# Layanan iterasi sederhana: menghitung 0 sampai 1.000.000 (murni kerja CPU),
# lalu mencatat berapa lama waktunya. Dipakai sebagai "program lain" yang
# bersaing dengan ledcontrol.sh untuk memperebutkan CPU.
#
# Pakai: ./iteration.sh [putaran] [batas]
#   putaran : berapa kali menghitung (default 10, 0 = tanpa henti)
#   batas   : hitung dari 0 sampai angka ini (default 1000000)
#
# Contoh keluaran:
#   [4321] round 1: counted 0..1000000 in 1412 ms | dipreempt 37x | CPU 1
# "dipreempt" = berapa kali CPU direbut darinya padahal ia masih mau jalan
# (nonvoluntary context switch). Kalau ledcontrol FIFO di core yang sama,
# angka ini ikut naik setiap kali ledcontrol bangun.

ROUNDS="${1:-10}"
LIMIT="${2:-1000000}"

[[ -n $EPOCHREALTIME ]] || { echo "Butuh bash versi 5 atau lebih baru"; exit 1; }

ctx() {                             # baca /proc tanpa fork
  local k v
  while read -r k v; do
    [[ $k == nonvoluntary_ctxt_switches: ]] && NVOL=$v
  done < /proc/$$/status
  local -a s; read -ra s < /proc/$$/stat; CPU=${s[38]}
}

echo "[$$] iteration mulai (putaran=$ROUNDS, batas=$LIMIT)"
round=0
while true; do
  round=$((round + 1))
  ctx; n0=$NVOL
  t0=${EPOCHREALTIME//[.,]/}          # mikrodetik (titik/koma tergantung locale)
  for ((i = 0; i <= LIMIT; i++)); do :; done
  t1=${EPOCHREALTIME//[.,]/}
  ctx
  echo "[$$] round $round: counted 0..$LIMIT in $(( (t1 - t0) / 1000 )) ms | dipreempt $(( NVOL - n0 ))x | CPU $CPU"
  (( ROUNDS > 0 && round >= ROUNDS )) && break
done