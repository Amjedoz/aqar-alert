#!/data/data/com.termux/files/usr/bin/bash
# تركيب بوت عقار على جوال أندرويد (Termux)
set -e
echo ">> تحديث وتركيب الأدوات..."
yes | pkg update -y >/dev/null 2>&1 || true
pkg install -y python git cronie util-linux >/dev/null
pip install requests >/dev/null
pip install --only-binary :all: curl_cffi >/dev/null 2>&1 || echo ">> (curl_cffi غير متوفر على الجوال، بنستخدم requests وهذا كافي من إنترنت البيت)"

cd ~
if [ -d aqar-alert ]; then (cd aqar-alert && git pull -q); else git clone -q https://github.com/Amjedoz/aqar-alert; fi
cd ~/aqar-alert

if ! grep -q "TELEGRAM_TOKEN=." .env 2>/dev/null; then
  read -r -s -p ">> الصق توكن بوت تلغرام واضغط Enter: " T < /dev/tty; echo
  printf 'export TELEGRAM_CHAT_ID=2059215506\nexport TELEGRAM_TOKEN=%s\n' "$T" > .env
  chmod 600 .env
fi

cat > run.sh <<'EOF'
#!/data/data/com.termux/files/usr/bin/bash
cd ~/aqar-alert
. ./.env
echo "=== $(date '+%F %T')" >> run.log
python monitor.py >> run.log 2>&1
tail -n 3000 run.log > run.log.tmp && mv run.log.tmp run.log
EOF
chmod +x run.sh

(crontab -l 2>/dev/null | grep -v aqar-alert; echo "*/10 * * * * flock -n \$PREFIX/tmp/aqar.lock \$HOME/aqar-alert/run.sh") | crontab -

mkdir -p ~/.termux/boot
cat > ~/.termux/boot/start-aqar <<'EOF'
#!/data/data/com.termux/files/usr/bin/bash
termux-wake-lock
pkill crond 2>/dev/null
crond
EOF
chmod +x ~/.termux/boot/start-aqar
termux-wake-lock 2>/dev/null || true
pkill crond 2>/dev/null || true
crond

echo ">> تجربة أولى (تاخذ كم دقيقة)..."
./run.sh || true
grep "pages ok" run.log | tail -n 1
echo ">> تم. البوت بيشتغل لحاله كل ١٠ دقائق."
