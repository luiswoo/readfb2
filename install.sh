#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$PROJECT_DIR/venv"
BIN_DIR="$HOME/.local/bin"
WRAPPER_PATH="$BIN_DIR/readfb2"

echo "=== Установка readfb2 из $PROJECT_DIR ==="

# 1. Проверка наличия Python 3
if ! command -v python3 >/dev/null 2>&1; then
    echo "Ошибка: python3 не найден в системе." >&2
    exit 1
fi

# 2. Предупреждение, если в системе не установлен python3-speechd
if ! python3 -c "import speechd" >/dev/null 2>&1; then
    echo "Внимание: системный модуль 'speechd' не обнаружен."
    echo "Синтез речи не заработает без установки пакета:"
    echo "  Fedora:        sudo dnf install speech-dispatcher python3-speechd"
    echo "  Debian/Ubuntu: sudo apt install speech-dispatcher python3-speechd"
    echo ""
fi

# 3. Создание виртуального окружения с доступом к системным пакетам
if [ ! -d "$VENV_DIR" ]; then
    echo "Создаю виртуальное окружение (--system-site-packages)..."
    python3 -m venv --system-site-packages "$VENV_DIR"
else
    echo "Виртуальное окружение уже существует: $VENV_DIR"
fi

# 4. Установка зависимостей из requirements.txt
echo "Устанавливаю зависимости Python..."
"$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
"$VENV_DIR/bin/pip" install -r "$PROJECT_DIR/requirements.txt"

# 5. Права на запуск и создание обертки в ~/.local/bin/readfb2
chmod +x "$PROJECT_DIR/readfb2.py"
mkdir -p "$BIN_DIR"

cat << EOF > "$WRAPPER_PATH"
#!/usr/bin/env bash
exec "$VENV_DIR/bin/python" "$PROJECT_DIR/readfb2.py" "\$@"
EOF

chmod +x "$WRAPPER_PATH"
echo "Установлена команда: $WRAPPER_PATH"

# 6. Проверка переменной PATH
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
    echo ""
    echo "Внимание: каталог $BIN_DIR отсутствует в переменной \$PATH."
    echo "Добавьте в ~/.bashrc или ~/.zshrc строку:"
    echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
fi

echo "=== Установка успешно завершена! Запуск: readfb2 ==="

