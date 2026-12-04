# Pecron Telegram Bot

![Pecron в Telegram. Вечернее окно, настольная лампа и портативная станция](docs/images/cover.svg)

Бот читает показания портативной электростанции Pecron из облака и показывает их в Telegram. Есть уведомления о пропадании и возвращении сети, журнал SQLite, графики, PDF и экспорт Excel. Владелец управляет доступом по приглашениям. Дополнительные аккумуляторы отображаются, если облако передаёт их показания.

## Как выглядит бот

Кнопка **«Состояние»** показывает, откуда идёт питание, сколько осталось заряда и на какое время его примерно хватит. Здесь два примера сообщения с вымышленными показаниями.

![Два учебных примера статуса Pecron: питание от сети и работа от станции](docs/images/status.png)

В **«Статистике»** видны начало и конец каждого отключения, время без городской сети, время работы от аккумулятора, заряд и нагрузка.

<details>
<summary>Открыть пример отчёта за сутки</summary>

![Суточный отчёт по учебным замерам: два отключения, шкала питания, заряд и нагрузка](docs/images/statistics.png)

</details>

## Совместимость

Бот запускается из терминала. Сообщения, уведомления и графики открываются в Telegram на компьютере и телефоне.

| Где запустить бота | Что понадобится |
| --- | --- |
| Windows 10 или 11 | Python 3.12 и Git for Windows. Команды для PowerShell ниже. |
| macOS на Apple Silicon или Intel | Python 3.12 и Git. Установщик Python universal2 подходит для обоих типов Mac. |
| Ubuntu | Python 3.11 или 3.12, пакет `venv` для выбранной версии Python и Git. |

Компьютеру с ботом нужен доступ к облаку Pecron и Telegram. Устройство Pecron должно быть добавлено в ваш аккаунт и отображаться онлайн в приложении.

## 1. Установите программу

На GitHub выберите **Code → Download ZIP**, распакуйте архив и откройте терминал в папке, где лежит `bot.py`. Можно также клонировать репозиторий через Git.

### Windows

Установите [Python 3.12 для Windows](https://www.python.org/downloads/windows/) и [Git for Windows](https://git-scm.com/install/windows). Откройте PowerShell в папке проекта.

```powershell
py -3.12 --version
git --version
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.json config.json
notepad config.json
```

Для команд настройки и запуска используйте `.\.venv\Scripts\python.exe` вместо `python`. Активация окружения PowerShell не требуется. Храните `config.json` в папке проекта внутри своего профиля Windows.

### macOS

Установите [Python 3.12 для macOS](https://www.python.org/downloads/macos/) и проверьте наличие Git через `git --version`. Если Git отсутствует, установите [Command Line Tools](https://git-scm.com/install/mac) командой `xcode-select --install`. При установке Python с python.org запустите `Install Certificates.command` из папки **Applications → Python 3.12**.

```bash
python3.12 --version
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp config.example.json config.json
chmod 600 config.json
open -e config.json
```

### Ubuntu

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp config.example.json config.json
chmod 600 config.json
```

Если команда `python3 --version` показывает другую версию Python, создайте окружение через `python3.12 -m venv .venv` после установки Python 3.12 и соответствующего пакета `venv`.

## 2. Создайте своего Telegram-бота

1. В [@BotFather](https://t.me/BotFather) выполните `/newbot` и получите токен. Вставьте его в `telegram.token` файла `config.json`.
2. Откройте **личный чат** с новым ботом и отправьте `/start`.
3. До запуска программы получите числовой ID личного чата.

   ```bash
   python setup_ids.py telegram --config config.json
   ```

4. Запишите ID в `telegram.chat_id` числом, без кавычек. Настраивайте нового бота, с которым переписывались только вы, чтобы в списке был один ID.

## 3. Укажите свою станцию Pecron

1. В `pecron.email` и `pecron.password` укажите логин и пароль от аккаунта в приложении Pecron.
2. В `pecron.region` укажите регион **аккаунта**: `eu` (Европа), `na` (Северная Америка) или `cn` (Китай).
3. В приложении откройте нужную станцию и страницу «Информация об устройстве». Скопируйте «Ключ продукта» в `pecron.product_key`, а «Ключ устройства» — в `pecron.device_key`. Эти поля — строки в кавычках. Также их можно узнать командой:

   ```bash
   python setup_ids.py pecron --config config.json
   ```

4. В `timezone` укажите нужный часовой пояс IANA, например `Europe/Berlin`, `Europe/Moscow` или `UTC`.

| Дополнительное поле | Что указать |
| --- | --- |
| `poll_seconds` | Интервал опроса облака. Минимум 150 секунд. |
| `power_alerts_enabled` | `true` включает уведомления о смене питания. При старте бот сначала запоминает исходное состояние. |
| `power_alerts_auto_enable` | При выключенных оповещениях `true` запускает их после трёх замеров с полным зарядом и питанием от сети. |
| `backup_capacity_wh` | Суммарная номинальная ёмкость в Вт·ч для оценки автономности. Добавьте поле в корневой объект JSON, если знаете ёмкость своей связки. |
| `backup_base_capacity_wh` | Ёмкость встроенной АКБ без расширения. Укажите вместе с суммарной, если есть внешний модуль. |
| `backup_idle_draw_w` | Расчётное собственное потребление станции при включённом AC, в ваттах. Укажите измеренное значение своей модели для оценки при нулевой внешней нагрузке. |

Удаляйте из JSON необязательные поля, которыми не пользуетесь. Название станции можно изменить в `branding.py`.

## 4. Проверьте конфигурацию и запустите

```bash
python bot.py --config config.json --validate
python bot.py --config config.json --check
python bot.py --config config.json --state-dir state
```

Первая команда проверяет заполнение полей. Вторая делает один запрос в облако Pecron и выводит нормализованные показания. Третья запускает мониторинг. После запуска откройте Telegram и отправьте боту `/start`, затем выберите **«Состояние»**. При ручном запуске держите окно терминала открытым. Чтобы остановить бота, нажмите **Ctrl+C**.

В **«Админке»** владелец выдаёт приглашения и управляет уведомлениями. Автоматическое включение AC после разряда выключено по умолчанию. Включайте его только для подходящей схемы питания. Сетевой режим определяется по телеметрии станции, время переключения — по полученным замерам.

## 5. Автозапуск на Ubuntu

Если проект распакован в `~/pecron-bot` и виртуальное окружение создано там же:

```bash
mkdir -p ~/.config/systemd/user
cp pecron-bot.service.example ~/.config/systemd/user/pecron-bot.service
systemctl --user daemon-reload
systemctl --user enable --now pecron-bot
journalctl --user -u pecron-bot -f
```

Для другого пути поправьте `WorkingDirectory` и `ExecStart` в файле службы. Для работы после выхода из сеанса администратор может включить linger командой `sudo loginctl enable-linger "$(whoami)"`. Запускайте один экземпляр на один токен.

## Проверки и зависимости

- Тесты запускаются командой `python -m unittest -q test_bot`.
- Облачный клиент устанавливается из [pecron-monitor](https://github.com/attractify-logan/pecron-monitor) на фиксированной ревизии. Он использует неофициальный API Pecron.
- Архивные тексты в `wiki_facts.json` отформатированы из рубрики [«Знаете ли вы»](https://ru.wikipedia.org/wiki/Проект:Знаете_ли_вы/Архив_рубрики) под [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). Ссылка на выпуск указана в каждой записи. Для обновления базы установите `beautifulsoup4` и запустите `python import_wiki_facts.py`.
- Храните токен, пароль, ключ устройства и выгрузки журнала у себя. Для передачи используйте файлы проекта и пустой `config.example.json`.
