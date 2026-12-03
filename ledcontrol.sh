#!/usr/bin/env bash
# PC <-> STM32 lewat terminal (shell script)
# Frame 8 byte: [FF FE ID CMD 00 00 00 CHK]
# CHK = XOR byte 0..6
# STM mengirim hello (CMD 0xFF) saat boot/reset -> PC membalas CMD 1 (LED ON)
#
# Pakai: ./ledcontrol.sh [port] [baud] [mode] [periode_ms]
#   mode normal (default): LED ON saat STM terdeteksi, lalu menunggu (untuk service saat boot)
#   mode blink           : LED kedip tiap periode_ms (default 200) sambil mengukur
#                          keterlambatan bangun -> untuk eksperimen beban / preempt
# Contoh: ./ledcontrol.sh /dev/stm32 115200 blink 100

PORT="${1:-/dev/stm32}"
BAUD="${2:-115200}"
MODE="${3:-normal}"
PERIOD_MS="${4:-200}"
REPORT_EVERY=25                     # blink: cetak ringkasan tiap 25 kedipan
H1=255; H2=254; STM_ID=$((0x67)); FRAME_LEN=8; CMD_HELLO=255

[[ -n $EPOCHREALTIME ]] || { echo "Butuh bash versi 5 atau lebih baru"; exit 1; }
[[ $MODE == normal || $MODE == blink ]] || { echo "Mode harus normal atau blink"; exit 1; }

# ---------- waktu & log (builtin saja, tanpa fork) ----------
now_us() { NOW=${EPOCHREALTIME//[.,]/}; }            # mikrodetik
log() {
  local us=${EPOCHREALTIME//[.,]/} ts
  printf -v ts '%(%H:%M:%S)T.%03d' "${us:0:-6}" "$(( 10#${us: -6} / 1000 ))"
  echo "$ts $*"
}
fmt_ms() { local v=$1; (( v < 0 )) && v=0; printf -v MS '%d.%d' $(( v / 1000 )) $(( v % 1000 / 100 )); }
hexs()   { local s="" h b; for b in "$@"; do printf -v h '%02X ' "$b"; s+=$h; done; HEX=${s% }; }

# tunggu port muncul (penting saat boot)
log "PID $$, mode $MODE. Menunggu port $PORT ..."
while [[ ! -e $PORT ]]; do sleep 1; done

stty -F "$PORT" "$BAUD" raw -echo -echoe -echok cs8 -cstopb -parenb -hupcl min 1 time 0 \
  || { echo "Gagal konfigurasi $PORT"; exit 1; }
exec 3<>"$PORT"

send_cmd() {                        # $1 = cmd, $2 = "quiet" -> tanpa log
  local cmd=$1 quiet=$2
  local -a f=($H1 $H2 $STM_ID "$cmd" 0 0 0 0)
  local chk=0 i out="" h b
  for ((i = 0; i < FRAME_LEN - 1; i++)); do chk=$(( chk ^ f[i] )); done
  f[7]=$chk
  for b in "${f[@]}"; do printf -v h '\\x%02x' "$b"; out+=$h; done
  printf "$out" >&3
  [[ -n $quiet ]] && return
  hexs "${f[@]}"; log "[TX] $HEX"
}

handle_frame() {                    # $1 = waktu byte pertama frame (us), sisanya isi frame
  local t_first=$1; shift
  local -a f=("$@")
  local id
  hexs "${f[@]}"; printf -v id '0x%02X' "${f[2]}"
  if (( f[2] == STM_ID )); then
    log "[RX] $HEX"
    if (( f[3] == CMD_HELLO )); then
      log "[STM terdeteksi/reset] ID=$id -> kirim LED ON"
      send_cmd 1
      now_us; fmt_ms $(( NOW - t_first ))
      log "[LATENSI] byte pertama hello -> LED ON terkirim: $MS ms"
    fi
  else
    log "[RX ID asing $id] $HEX"
  fi
}

rx_loop() {
  local -a buf=() tbuf=()           # tbuf = waktu tiap byte diterima
  local b chk i
  while true; do
    b=$(dd bs=1 count=1 <&3 2>/dev/null | od -An -v -tu1)
    b=${b//[[:space:]]/}
    [[ -z $b ]] && { sleep 0.01; continue; }
    now_us
    buf+=("$b"); tbuf+=("$NOW")

    while (( ${#buf[@]} >= FRAME_LEN )); do
      # cari header
      if (( buf[0] != H1 || buf[1] != H2 )); then
        buf=("${buf[@]:1}"); tbuf=("${tbuf[@]:1}"); continue
      fi
      # cek checksum (XOR byte 0..6)
      chk=0
      for ((i = 0; i < FRAME_LEN - 1; i++)); do chk=$(( chk ^ buf[i] )); done
      if (( chk != buf[7] )); then
        buf=("${buf[@]:1}"); tbuf=("${tbuf[@]:1}"); continue
      fi
      handle_frame "${tbuf[0]}" "${buf[@]:0:FRAME_LEN}"
      buf=("${buf[@]:FRAME_LEN}"); tbuf=("${tbuf[@]:FRAME_LEN}")
    done
  done
}

blink_loop() {
  # Jadwal tetap: kedip pada t0 + k*periode. "terlambat" = seberapa telat proses ini
  # benar-benar dapat CPU setelah waktunya bangun. Inilah ukuran beban yang dirasakan.
  local period=$(( PERIOD_MS * 1000 )) next rem late t_send s state=0
  local n=0 sum_late=0 max_late=0 sum_send=0 max_send=0 a b c
  log "[BLINK] kedip tiap $PERIOD_MS ms, ringkasan tiap $REPORT_EVERY kedipan"
  now_us; next=$(( NOW + period ))
  while true; do
    now_us; rem=$(( next - NOW ))
    if (( rem > 0 )); then
      printf -v s '%d.%06d' $(( rem / 1000000 )) $(( rem % 1000000 ))
      sleep "$s"
    fi
    now_us; late=$(( NOW - next ))
    state=$(( 1 - state ))
    send_cmd "$state" quiet
    t_send=$(( ${EPOCHREALTIME//[.,]/} - NOW ))

    n=$(( n + 1 )); sum_late=$(( sum_late + late )); sum_send=$(( sum_send + t_send ))
    (( late > max_late )) && max_late=$late
    (( t_send > max_send )) && max_send=$t_send
    if (( n == REPORT_EVERY )); then
      fmt_ms $(( sum_late / n )); a=$MS; fmt_ms $max_late; b=$MS
      fmt_ms $(( sum_send / n )); c=$MS; fmt_ms $max_send
      log "[BLINK] terlambat bangun: rata2 $a ms, maks $b ms | kirim frame: rata2 $c ms, maks $MS ms"
      n=0; sum_late=0; max_late=0; sum_send=0; max_send=0
    fi
    next=$(( next + period ))
    (( next < NOW )) && next=$(( NOW + period ))   # tertinggal jauh: jangan dikejar
  done
}

cleanup() {
  trap - INT TERM EXIT
  [[ -n $RX_PID ]] && { pkill -P "$RX_PID" 2>/dev/null; kill "$RX_PID" 2>/dev/null; }
  exec 3>&-
  exit 0
}
trap cleanup INT TERM EXIT

rx_loop &
RX_PID=$!

# kalau STM sudah menyala duluan, langsung kirim LED ON
log "Menunggu STM dengan ID 0x67 ..."
sleep 0.3
send_cmd 1

if [[ $MODE == blink ]]; then
  blink_loop
elif [[ -t 0 ]]; then
  # mode manual (dijalankan dari terminal)
  echo "Ketik 1 = LED ON, 0 = LED OFF, q = keluar"
  while read -rp "> " s; do
    case "$s" in
      1) send_cmd 1 ;;
      0) send_cmd 0 ;;
      q) break ;;
      *) echo "Input hanya 0 atau 1" ;;
    esac
  done
else
  # mode service (tanpa terminal): tetap jalan di latar belakang
  wait "$RX_PID"
fi