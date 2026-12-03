#!/usr/bin/env bash
# Запуск эмулятора планшета Shengma (AVD shengma_tab13: Android 13, 800x1280, 240 dpi).
#   scripts/run_emulator.sh          # только запустить эмулятор и дождаться загрузки
#   scripts/run_emulator.sh --run    # дополнительно сделать flutter run на нём
# В эмуляторе нет USB-RS485: связь с платой проверяется только на реальном планшете.
set -euo pipefail

AVD="shengma_tab13"
ADB="${ANDROID_HOME:-$HOME/Android/Sdk}/platform-tools/adb"
[ -x "$ADB" ] || ADB="$(command -v adb)"
cd "$(dirname "$0")/.."

if ! "$ADB" devices | grep -q '^emulator-.*device$'; then
  echo "Запускаю эмулятор $AVD…"
  flutter emulators --launch "$AVD"
fi

echo "Жду загрузки (холодный старт до 2 минут)…"
"$ADB" wait-for-device
for _ in $(seq 1 120); do
  [ "$("$ADB" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ] && break
  sleep 2
done
echo "Готово:"; flutter devices | grep -i emulator || true

if [ "${1:-}" = "--run" ]; then
  exec flutter run -d "$("$ADB" devices | awk '/^emulator-/{print $1; exit}')"
fi
