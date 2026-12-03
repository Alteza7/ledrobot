#!/usr/bin/env bash
# Memasang layanan iterasi (iteration@1, iteration@2, ...) sebagai pembanding beban CPU
# untuk ledcontrol.service. Setiap instance menghitung 0..1.000.000 sebanyak 10 putaran
# saat boot, lalu berhenti sendiri (tidak membebani laptop terus-menerus).
#
# Pakai: sudo ./install_iteration.sh [jumlah_instance]   (default 2, misal 4 untuk 4 program)
#        sudo ./install_iteration.sh --remove             (hapus semuanya)
set -e
[[ $EUID -eq 0 ]] || { echo "Jalankan: sudo $0"; exit 1; }

BIN=/usr/local/bin/iteration.sh
UNIT=/etc/systemd/system/iteration@.service

if [[ ${1:-} == --remove ]]; then
  shopt -s nullglob
  for f in /etc/systemd/system/multi-user.target.wants/iteration@*.service; do
    systemctl disable --now "$(basename "$f")" || true
  done
  rm -f "$UNIT" "$BIN"
  systemctl daemon-reload
  echo "Layanan iterasi dihapus."
  exit 0
fi

N="${1:-2}"
[[ $N =~ ^[0-9]+$ && $N -ge 1 ]] || { echo "Jumlah instance harus angka >= 1"; exit 1; }

SRC="$(dirname "$(readlink -f "$0")")/iteration.sh"
[[ -f $SRC ]] || { echo "iteration.sh tidak ditemukan di $(dirname "$SRC")"; exit 1; }
install -m 755 "$SRC" "$BIN"

# satu file template: iteration@1.service, iteration@2.service, ... memakai file yang sama
cat > "$UNIT" <<'EOF'
[Unit]
Description=Iteration load service (count 0..1000000), instance %i

[Service]
Type=simple
ExecStart=/usr/local/bin/iteration.sh 10 1000000
# Opsional, untuk percobaan penjadwalan (hapus tanda # lalu: systemctl daemon-reload):
#CPUSchedulingPolicy=rr
#CPUSchedulingPriority=50
#Nice=-10
#CPUAffinity=0

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
for ((i = 1; i <= N; i++)); do
  systemctl enable --now "iteration@$i.service"
done
echo "Selesai: $N instance terpasang (jalan saat boot, dan sudah dijalankan sekarang)."
echo "Cek: journalctl -u 'iteration@*' -f"
