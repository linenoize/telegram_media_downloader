"""Multi language support"""

# disable pylint: disable = C0301
from enum import Enum


class Language(Enum):
    """Language for ui"""

    EN = 1  # english
    RU = 2  # russian
    UA = 3  # ukrainian


_language = Language.EN


def set_language(language: Language):
    """Set Lanaguage"""
    # pylint: disable = W0603
    global _language
    _language = language


translations = {
    "Forward": ["Переслать", "Переслати"],
    "Total": ["Всего", "Всього"],
    "Success": ["Успешно", "Успішно"],
    "Failed": ["Не удалось", "Не вдалося"],
    "Skipped": ["Пропущено", "Пропущено"],
    "Message ID": ["ID сообщения", "ID повідомлення"],
    "Telegram Media Downloader": [
        "Telegram Media Downloader",
        "Telegram Media Downloader",
    ],
    "Version": ["Версия", "Версія"],
    "Downloading": ["Скачивание", "Скачування"],
    "Available commands:": ["Доступные команды:", "Доступні команди:"],
    "Show available commands": [
        "Показать доступные команды",
        "Показати доступні команди",
    ],
    "Download messages": ["Скачать сообщения", "Скачати повідомлення"],
    "Forward messages": ["Переслать сообщения", "Переслати повідомлення"],
    "Listen for forwarded messages": [
        "Прослушивать пересланные сообщения",
        "Прослуховувати переслані повідомлення",
    ],
    "Set language": ["Установить язык", "Встановити мову"],
    "**Note**: 1 means the start of the entire chat": [
        "**Примечание**: 1 означает начало всего чата",
        "**Увага**: 1 означає початок всього чату",
    ],
    "0 means the end of the entire chat": [
        "0 означает конец всего чата",
        "0 означає кінець всього чату",
    ],
    "means optional, not required": [
        "означает необязательный параметр",
        "означає необов'язковий параметр",
    ],
    "To download the video, use the method to directly enter /download to view": [
        "Чтобы скачать видео, введите /download для просмотра",
        "Щоб скачати відео, введіть /download для перегляду",
    ],
    "Forward video, use the method to directly enter /forward to view": [
        "Переслать видео, введите /forward для просмотра",
        "Переслати відео, введіть /forward для перегляду",
    ],
    "Listen forward, use the method to directly enter /listen_forward to view": [
        "Слушать пересылку, введите /listen_forward для просмотра",
        "Слухати пересилання, введіть /listen_forward для перегляду",
    ],
    "Add download filter, use the method to directly enter /add_filter to view": [
        "Добавить фильтр загрузки, используйте метод, чтобы непосредственно ввести /add_filter для просмотра",
        "Додати фільтр завантаження, використовуйте метод, щоб безпосередньо ввести /add_filter для перегляду",
    ],
    "Help": ["Помощь", "Допомога"],
    "Invalid command format": ["Неверный формат команды", "Невірний формат команди"],
    "Invalid command format. Please use /set_language en/ru/ua": [
        "Неверный формат команды. Пожалуйста, используйте /set_language en/ru/ua",
        "Невірний формат команди. Будь ласка, використовуйте /set_language en/ru/ua",
    ],
    "Language set to English": ["Выбран английский язык", "Обрано англійську мову"],
    "Language set to": ["Выбран язык", "Обрано мову"],
    "Invalid command format. Please use /add_filter your filter": [
        "Неверный формат команды. Пожалуйста, используйте /add_filter ВашФильтр",
        "Невірний формат команди. Будь ласка, використовуйте /add_filter ВашФільтр",
    ],
    "Add download filter": ["Добавить фильтр скачивания", "Додати фільтр скачування"],
    "Check error, please add again": [
        "Ошибка проверки, пожалуйста, добавьте еще раз",
        "Помилка перевірки, будь ласка, додайте ще раз",
    ],
    "Direct download, directly forward the message to your robot": [
        "Скачивание напрямую, пересылка сообщения напрямую вашему роботу",
        "Безпосереднє скачування, безспесередня пересилка повідомлення вашому роботу",
    ],
    "Directly download a single message": [
        "Прямое скачивание одного сообщения",
        "Безпосереднє скачування одного повідомлення",
    ],
    "From": ["От", "Від"],
    "download": ["скачать", "скачати"],
    "error": ["ошибка", "помилка"],
    "Parameter error, please enter according to the reference format": [
        "Ошибка параметра, введите в соответствии с форматом ссылки",
        "Помилка параметра, введіть відповідно до формату посилання",
    ],
    "Download all messages of common group": [
        "Скачать все сообщения общей группы",
        "Скачати всі повідомлення спільної групи",
    ],
    "The private group (channel) link is a random group message link": [
        "Ссылка на частную группу (канал) - это ссылка на случайное сообщение группы",
        "Посилання на приватну групу (канал) - це посилання на випадкове повідомлення групи",
    ],
    "The download starts from the N message to the end of the M message": [
        "Скачивание начинается с сообщения N до конца сообщения M",
        "Скачування починається з повідомлення N до кінця повідомлення M",
    ],
    "When M is 0, it means the last message. The filter is optional": [
        "Когда M равно 0, это означает последнее сообщение. Фильтр необязателен",
        "Коли M дорівнює 0, це означає останнє повідомлення. Фільтр необов'язковий",
    ],
    "chat input error, please enter the channel or group link": [
        "Ошибка ввода чата, введите ссылку на канал или группу",
        "Помилка введеня чату, введіть посилання на канал або групу",
    ],
    "Error type": ["Тип ошибки", "Тип помилки"],
    "Exception message": ["Сообщение исключения", "Повідомлення винятка"],
    "Invalid chat link": ["Ошибочная ссылка на чат", "Помилкове посилання на чат"],
    "Cannot be forwarded to this bot, will cause an infinite loop": [
        "Невозможно переслать этому боту, это вызовет бесконечный цикл",
        "Неможливо переслати цьому боту, це спричинить безкінечний цикл",
    ],
    "Please use": ["Пожалуйста, используйте", "Будь ласка, використовуйте"],
    "Filter": ["Фильтр", "Фільтр"],
    "Error forwarding message": [
        "Ошибка пересылки сообщения",
        "Помилка пересилки повідомлення",
    ],
    "file reference expired, refetching": [
        "Ссылка на файл истекла, повторное получение",
        "Посилання на файл минуло, повторне отримання",
    ],
    "file reference expired for 3 retries, download skipped": [
        "Ссылка на файл истекла после 3 попыток, загрузка пропущена",
        "Посилання на файл минуло після 3 спроб, завантаження пропущено",
    ],
    "Timeout Error occurred when downloading Message": [
        "Ошибка времени ожидания при скачивании сообщения",
        "Помилка часу очікування при скачуванні повідомлення",
    ],
    "retrying": ["повторная попытка", "повторна спроба"],
    "seconds": ["секунд", "секунд"],
    "Timing out after 3 reties, download skipped": [
        "Истекло время ожидания после 3 попыток, загрузка пропущена",
        "Час очікування закінчився після 3 спроб, завантаження пропущено",
    ],
    "could not be downloaded due to following exception": [
        "не может быть скачен по следующей причине",
        "не може бути скачаний з наступної причини",
    ],
    "Downloading files failed during last run": [
        "Скачивание файлов не удалось во время последнего запуска",
        "Скачування файлів не вдалося під час останнього запуску",
    ],
    "Resuming retries for channel": [
        "Возобновление повторных попыток для канала",
        "Відновлення повторних спроб для каналу",
    ],
    "files": ["файлов", "файлів"],
    "batches": ["пакетов", "пакетів"],
    "Continuing now": ["Продолжаем", "Продовжуємо"],
    "See website for list": ["Список на сайте", "Список на сайті"],
    "Failed to send retry notification to admin": [
        "Не удалось отправить уведомление о повторе администратору",
        "Не вдалося надіслати сповіщення про повтор адміністратору",
    ],
    "Successfully started (Press Ctrl+C to stop)": [
        "Запуск успешный (нажмите Ctrl + C для остановки)",
        "Запуск успішний (натисніть Ctrl + C для зупинки)",
    ],
    "KeyboardInterrupt": ["KeyboardInterrupt", "KeyboardInterrupt"],
    "update config": ["обновить конфигурацию", "оновити конфігурацію"],
    "Updated last read message_id to config file": [
        "Обновлен идентификатор последнего прочитанного сообщения в конфигурационном файле",
        "Оновлено ідентифікатор останнього прочитаного повідомлення у конфігураційному файлі",
    ],
    "total download": ["всего скачено", "всього скачано"],
    "total upload file": ["всего скаченных файлов", "всього скачаних файлів"],
    "Stopped": ["остановлено", "зупинено"],
    "already download,download skipped": [
        "уже скачен, скачивание пропущена",
        "вже скачан, скачування пропущено",
    ],
    "Media downloaded with wrong size": [
        "Медиафайл скачен с неправильным размером",
        "Медіафайл скачано з неправильним розміром",
    ],
    "actual": ["фактический", "фактичний"],
    "file name": ["имя файла", "ім'я файлу"],
    "Successfully downloaded": ["Успешно скачано", "Успішно скачано"],
    "Get group and user info from message link": [
        "Получить информацию о группе и пользователе по ссылке на сообщение",
        "Отримайте інформацію про групу та користувача за посиланням у повідомленні",
    ],
    "Upload Progresses": ["Прогресс загрузки", "Прогрес завантаження"],
    "Download Progresses": ["Прогресс скачивания", "Прогрес завантаження"],
    "New Version": ["новая версия", "нова версія"],
    "Stop bot download or forward": [
        "Остановить загрузку или пересылку ботом",
        "Зупинити завантаження або пересилання ботом",
    ],
    "Forward a specific media to a comment section": [
        "Переслать определенное медиа в комментарии",
        "Переслати конкретне медіа в коментарі",
    ],
    "Connection error occurred": ["Ошибка соединения", "Помилка з'єднання"],
    "Connection failed after 3 retries, download skipped.": [
        "Соединение не удалось после 3 попыток, загрузка пропущена.",
        "З'єднання не вдалося після 3 спроб, завантаження пропущено.",
    ],
    "Cleanup manager started": [
        "Менеджер очистки запущен",
        "Менеджер очищення запущено",
    ],
    "No downloads for": ["Нет загрузок в течение", "Немає завантажень протягом"],
    "hours": ["часов", "годин"],
    "starting cleanup": ["начинается очистка", "починається очищення"],
    "Cleanup already running, skipping": [
        "Очистка уже выполняется, пропуск",
        "Очищення вже виконується, пропуск",
    ],
    "Starting cleanup process": ["Начало процесса очистки", "Початок процесу очищення"],
    "Error cleaning up chat": ["Ошибка при очистке чата", "Помилка при очищенні чату"],
    "Error cleaning up bot messages in chat": [
        "Ошибка при очистке сообщений бота в чате",
        "Помилка при очищенні повідомлень бота в чаті",
    ],
    "Cleanup completed": ["Очистка завершена", "Очищення завершено"],
    "Deleted": ["Удалено", "Видалено"],
    "Logged skipped items": [
        "Зарегистрированные пропущенные элементы",
        "Зареєстровані пропущені елементи",
    ],
    "Duration": ["Длительность", "Тривалість"],
    "Error during cleanup": ["Ошибка во время очистки", "Помилка під час очищення"],
    "already-downloaded messages from chat": [
        "уже скачанных сообщений из чата",
        "вже завантажених повідомлень з чату",
    ],
    "Error deleting message batch": [
        "Ошибка при удалении пакета сообщений",
        "Помилка при видаленні пакета повідомлень",
    ],
    "Error in cleanup for chat": [
        "Ошибка при очистке чата",
        "Помилка при очищенні чату",
    ],
    "bot status messages from chat": [
        "сообщений о статусе бота из чата",
        "повідомлень про статус бота з чату",
    ],
    "Error deleting bot messages": [
        "Ошибка при удалении сообщений бота",
        "Помилка при видаленні повідомлень бота",
    ],
    "Error cleaning up bot messages": [
        "Ошибка при очистке сообщений бота",
        "Помилка при очищенні повідомлень бота",
    ],
    "Logged": ["Зарегистрировано", "Зареєстровано"],
    "skipped items to": ["пропущенных элементов в", "пропущених елементів в"],
    "Error logging skipped items": [
        "Ошибка при регистрации пропущенных элементов",
        "Помилка при реєстрації пропущених елементів",
    ],
    "Cleanup manager stopped": [
        "Менеджер очистки остановлен",
        "Менеджер очищення зупинено",
    ],
    "Error in cleanup check": [
        "Ошибка при проверке очистки",
        "Помилка при перевірці очищення",
    ],
    "Cleanup manager enabled": [
        "Менеджер очистки включен",
        "Менеджер очищення увімкнено",
    ],
    "will run after": ["запустится через", "запуститься через"],
    "hours of inactivity": ["часов бездействия", "годин бездіяльності"],
    "Add replace advertisement filter": [
        "Добавить фильтр рекламы",
        "Додати фільтр реклами",
    ],
    "Remove replace advertisement filter": [
        "Удалить фильтр рекламы",
        "Видалити фільтр реклами",
    ],
    "Add filter advertisement filter": [
        "Добавить фильтр рекламы",
        "Додати фільтр реклами",
    ],
    "Remove filter advertisement filter": [
        "Удалить фильтр рекламы",
        "Видалити фільтр реклами",
    ],
    "Set add advertisement": ["Установить рекламу", "Встановити рекламу"],
}


def _t(text: str):
    """Get translation
    Parameters
    ----------
    text : str
    language : str
    Returns
    -------
    str
    """
    if _language is Language.EN:
        return text

    if text in translations:
        return translations[text][_language.value - 2]

    return text
