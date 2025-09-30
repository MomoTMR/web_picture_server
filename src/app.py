"""Основной модуль приложения."""

import http.server
import re
import logging
import json
import os
from urllib.parse import urlparse
import uuid

from database import init_database, test_connection

STATIC_FILES_DIR = 'static'
UPLOAD_DIR = 'images'
MAX_FILE_SIZE = 5 * 1024 * 1024
ALLOWED_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.gif']
log_dir = 'logs'

# Создание директорий, если их нет
if not os.path.exists(UPLOAD_DIR):
    os.makedirs(UPLOAD_DIR)

if not os.path.exists(log_dir):
    os.makedirs(log_dir)

# Настройка логов
logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(log_dir, 'app.log'), encoding='utf-8'),
        logging.StreamHandler()
    ]
)


class ImageHostingHandler(http.server.BaseHTTPRequestHandler):
    def _set_headers(self, status_code=200, content_type='text/html'):
        self.send_response(status_code)
        self.send_header('Content-type', content_type)
        self.end_headers()

    def _get_content_type(self, file_path):
        if file_path.endswith('.html'):
            return 'text/html'
        elif file_path.endswith('.css'):
            return 'text/css'
        elif file_path.endswith('.js'):
            return 'application/javascript'
        elif file_path.endswith(('.png', '.jpg', '.jpeg', '.gif')):
            return 'image/' + file_path.split('.')[-1]
        else:
            return 'application/octet-stream'

    # ---------- GET: раздача картинок и статики ----------
    def do_GET(self):
        parsed_path = urlparse(self.path).path

        # Если путь начинается с /images/, отдаем файл из папки UPLOAD_DIR
        if parsed_path.startswith("/images/"):
            file_name = parsed_path.lstrip("/images/")
            file_path = os.path.join(UPLOAD_DIR, file_name)

            if os.path.isfile(file_path):
                content_type = self._get_content_type(file_path)
                self._set_headers(200, content_type)
                try:
                    with open(file_path, "rb") as f:
                        self.wfile.write(f.read())
                except Exception as e:
                    logging.error(f"Ошибка при чтении файла {file_path}: {e}")
                    self.send_error(500, "Internal Server Error")
            else:
                logging.warning(f"Файл {file_name} не найден.")
                self.send_error(404, "File Not Found")
            return

        # Если путь пустой или это html/css/js из STATIC_FILES_DIR
        if parsed_path == "/" or parsed_path.endswith((".html", ".css", ".js")):
            if parsed_path == "/":
                parsed_path = "/index.html"
            file_path = os.path.join(STATIC_FILES_DIR, parsed_path.lstrip("/"))

            if os.path.isfile(file_path):
                content_type = self._get_content_type(file_path)
                self._set_headers(200, content_type)
                try:
                    with open(file_path, "rb") as f:
                        self.wfile.write(f.read())
                except Exception as e:
                    logging.error(f"Ошибка при чтении {file_path}: {e}")
                    self.send_error(500, "Internal Server Error")
            else:
                logging.warning(f"Статический файл {file_path} не найден.")
                self.send_error(404, "File Not Found")
            return

        # Все остальное — 404
        logging.warning(f"Неизвестный GET запрос: {parsed_path}")
        self.send_error(404, "Not Found")

    # ---------- POST: загрузка файлов ----------
    def do_POST(self):
        parsed_path = urlparse(self.path)
        if parsed_path.path == '/upload':
            logging.info("Начата загрузка файла...")
            content_type_header = self.headers.get('Content-Type')
            if not content_type_header or not content_type_header.startswith('multipart/form-data'):
                logging.error("Ошибка: Content-Type не multipart/form-data")
                self._set_headers(400, 'application/json')
                self.wfile.write(json.dumps({"status": "error", "message": "Ожидается multipart/form-data."}).encode('utf-8'))
                return

            try:
                boundary = content_type_header.split('boundary=')[1].encode('utf-8')
            except IndexError:
                self._set_headers(400, 'application/json')
                self.wfile.write(json.dumps({"status": "error", "message": "Boundary не найден."}).encode('utf-8'))
                return

            try:
                content_length = int(self.headers['Content-Length'])
                if content_length > MAX_FILE_SIZE * 2:
                    self._set_headers(413, 'application/json')
                    self.wfile.write(json.dumps({"status": "error", "message": "Запрос слишком большой."}).encode('utf-8'))
                    return
                raw_body = self.rfile.read(content_length)
            except Exception as e:
                self._set_headers(500, 'application/json')
                self.wfile.write(json.dumps({"status": "error", "message": f"Ошибка: {e}"}).encode('utf-8'))
                return

            parts = raw_body.split(b'--' + boundary)
            file_data = None
            filename = None

            for part in parts:
                if b'Content-Disposition: form-data;' in part and b'filename=' in part:
                    try:
                        headers_end = part.find(b'\r\n\r\n')
                        headers_str = part[0:headers_end].decode('utf-8')
                        filename_match = re.search(r'filename="([^"]+)"', headers_str)
                        if filename_match:
                            filename = filename_match.group(1)
                        file_data = part[headers_end + 4:].strip()
                        break
                    except Exception as e:
                        logging.error(f"Ошибка при парсинге multipart: {e}")
                        continue

            if not file_data or not filename:
                self._set_headers(400, 'application/json')
                self.wfile.write(json.dumps({"status": "error", "message": "Файл не найден."}).encode('utf-8'))
                return

            file_size = len(file_data)
            file_extension = os.path.splitext(filename)[1].lower()

            if file_extension not in ALLOWED_EXTENSIONS:
                logging.warning(f"Ошибка: файл {filename} имеет неподдерживаемый формат {file_extension}")
                self._set_headers(400, 'application/json')
                self.wfile.write(json.dumps({"status": "error", "message": "Неподдерживаемый формат файла."}).encode('utf-8'))
                return

            if file_size > MAX_FILE_SIZE:
                logging.warning(f"Ошибка: файл {filename} превышает лимит {file_size} байт")
                self._set_headers(400, 'application/json')
                self.wfile.write(json.dumps({"status": "error", "message": "Файл слишком большой."}).encode('utf-8'))
                return

            unique_filename = f"{uuid.uuid4().hex}{file_extension}"
            target_path = os.path.join(UPLOAD_DIR, unique_filename)

            try:
                with open(target_path, 'wb') as f:
                    f.write(file_data)

                file_url = f"/images/{unique_filename}"
                self._set_headers(200, 'application/json')
                self.wfile.write(json.dumps({
                    "status": "success",
                    "message": "Файл успешно загружен.",
                    "filename": unique_filename,
                    "url": file_url
                }).encode('utf-8'))
                logging.info(f"Файл '{filename}' успешно загружен как '{unique_filename}' ({file_size} байт)")
            except Exception as e:
                logging.error(f"Ошибка сохранения файла {filename}: {e}")
                self._set_headers(500, 'application/json')
                self.wfile.write(json.dumps({"status": "error", "message": str(e)}).encode('utf-8'))
        else:
            self._set_headers(404, 'text/plain')
            self.wfile.write(b"404 Not Found")


def run_server(server_class=http.server.HTTPServer, handler_class=ImageHostingHandler, port=8000):
    server_address = ('', port)
    httpd = server_class(server_address, handler_class)
    logging.info(f"Сервер запущен на порту {port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    httpd.server_close()
    logging.info("Сервер остановлен.")

def initialize_app():
    """Инициализация приложения: проверяет БД и создает таблицу."""
    logging.info("Инициализация приложения...")

    # 1. Тестируем подключение к БД
    if test_connection():
        logging.info("Подключение к базе данных успешно")

        # 2. Инициализируем таблицы
        if init_database():
            logging.info("База данных инициализирована и готова")
        else:
            logging.error("Ошибка инициализации базы данных: таблица не создана")
            return False
    else:
        logging.error("Не удалось подключиться к базе данных. Проверьте настройки Docker Compose.")
        return False

    return True

if __name__ == '__main__':
    if initialize_app():
        run_server()
    else:
        logging.error("Не удалось инициализировать приложение. Сервер не запущен.")