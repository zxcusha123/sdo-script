# SDO Bot

Python-бот на Playwright для работы с курсами в системе дистанционного обучения. Бот открывает Chromium с постоянным профилем, собирает элементы и текст страницы, отправляет контекст OpenAI-совместимому LLM endpoint и выполняет предложенные действия.

> Бот не обходит авторизацию или защиту СДО. Для работы необходимо вручную войти в аккаунт и открыть нужный урок.

## Возможности

- постоянный профиль Chromium и сохранение сессии;
- работа с текстовыми полями, выпадающими списками, радио-кнопками и чекбоксами;
- поддержка любого OpenAI-совместимого API;
- встроенный режим Ollama;
- обработка вложенных фреймов;
- пауза при зависании и максимум 500 шагов;
- ключевые слова для автоматического перехода к следующему уроку.

## Требования

- Python 3.10 или новее;
- Chromium через Playwright;
- доступ к LLM-сервису.

## Установка

```powershell
python -m venv .venv
.\\.venv\\Scripts\\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
python -m playwright install chromium
```

## Настройка

Настройки задаются переменными окружения PowerShell:

```powershell
$env:LLM_BASE_URL = "http://localhost:11434/v1"
$env:LLM_API_KEY = "ollama"
$env:LLM_MODEL = "qwen2.5:14b-instruct"
$env:SDO_START_URL = "https://example-sdo.example/lesson"
$env:SDO_PROFILE_DIR = "$HOME\.sdo_bot_profile"
```

Для облачного OpenAI-совместимого провайдера укажите его `LLM_BASE_URL`, `LLM_API_KEY` и имя модели в `LLM_MODEL`.

### Локальная GGUF-модель через llama.cpp

Запустите сервер модели в отдельном окне PowerShell:

```powershell
llama-server -m "C:\path\to\model.gguf" -c 8192 -ngl 0 --host 127.0.0.1 --port 8080 --alias local-model
```

В другом окне настройте бота. `LLM_API_KEY` для локального сервера — произвольная строка:

```powershell
$env:LLM_BASE_URL = "http://127.0.0.1:8080/v1"
$env:LLM_API_KEY = "local"
$env:LLM_MODEL = "local-model"
```

Замените путь к GGUF-файлу; `-ngl 0` оставляет вычисления на CPU. Для loopback endpoint бот не использует настройки HTTP-прокси окружения.

Основные параметры таймингов, лимиты шагов и диапазоны текста также находятся в начале `sdo_bot.py`.

## Запуск

```powershell
python sdo_bot.py
```

В браузере вручную войдите в СДО и откройте нужный урок, затем нажмите Enter в терминале.

## Остановка

Нажмите `Ctrl+C`.
