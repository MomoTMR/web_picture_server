"""Основной модуль приложения."""

import http.server
import re
import logging
import json
import os
from urllib.parse import urlparse, parse_qs
import uuid
import io
from PIL import Image  # Импорт Pillow для обработки изображений

from database import init_database, get_connection

UPLOAD_DIR = 'images'
THUMBNAIL_DIR = 'thumbnails'  # Новая директория для thumbnails
MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_RESIZE = (1920, 1920)  # Макс размер оригинала
THUMB_SIZE = (200, 200)  # Размер thumbnail
ALLOWED_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.gif']
log_dir = 'logs'

# Создание директорий
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(THUMBNAIL_DIR, exist_ok=True)
os.makedirs(log_dir, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(log_dir, 'app.log')),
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

    # ---------- GET: раздача списка изображений ----------
    def do_GET(self):
        parsed_path = urlparse(self.path)
        if parsed_path.path == '/images-list':
            self._handle_get_images_list(parsed_path)
        else:
            self._handle_get_not_found()

    def _handle_get_images_list(self, parsed_path):
        try:
            query_params = parse_qs(parsed_path.query)
            page = int(query_params.get('page', ['1'])[0])  # Безопасный парсинг
            offset = (page - 1) * 10

            conn = get_connection()
            if not conn:
                raise Exception("Нет подключения к БД")

            with conn.cursor() as cursor:
                # Общее количество
                cursor.execute("SELECT COUNT(*) FROM images")
                total_images = cursor.fetchone()[0]
                total_pages = (total_images + 9) // 10

                # Записи с пагинацией
                cursor.execute("""
                    SELECT id, filename, thumbnail_filename, original_name, size, upload_time, file_type
                    FROM images
                    ORDER BY upload_time DESC
                    LIMIT 10 OFFSET %s
                """, (offset,))

                rows = cursor.fetchall()

            response = {
                'images': [{
                    'id': row[0],
                    'filename': row[1],
                    'thumbnail_filename': row[2],
                    'original_name': row[3],
                    'size': row[4],
                    'upload_time': row[5].isoformat(),
                    'file_type': row[6]
                } for row in rows],
                'pagination': {
                    'current_page': page,
                    'total_pages': total_pages,
                    'has_next': page < total_pages,
                    'has_prev': page > 1
                }
            }

            self._set_headers(200, 'application/json')
            self.wfile.write(json.dumps(response).encode('utf-8'))
            logging.info(f"Получен список изображений: {len(response['images'])} записей")

        except (ValueError, IndexError, KeyError):
            logging.error("Ошибка парсинга query для страницы")
            self._set_headers(400, 'application/json')
            self.wfile.write(json.dumps({'error': 'Неверный параметр page'}).encode('utf-8'))
        except Exception as e:
            logging.error(f"Ошибка получения списка: {e}")
            self._set_headers(500, 'application/json')
            self.wfile.write(json.dumps({'error': str(e)}).encode('utf-8'))

    def _handle_get_not_found(self):
        logging.warning(f"Действие: Неожиданный GET запрос: {self.path}. Возможно, Nginx не настроен корректно или это ошибка клиента.")
        self._set_headers(404, 'text/plain')
        self.wfile.write(b"404 Not Found (Handled by Nginx for static files, or unexpected backend request)")

    # ---------- POST: загрузка файлов с Pillow ----------
    def do_POST(self):
        parsed_path = urlparse(self.path)
        if parsed_path.path != '/upload':
            self._handle_post_not_found()
            return

        self._handle_post_upload()

    def _handle_post_upload(self):
        logging.info("Начата загрузка файла...")
        content_type_header = self.headers.get('Content-Type', '')
        if not content_type_header.startswith('multipart/form-data'):
            logging.warning("Некорректный Content-Type")
            self._send_json_response(400, {"status": "error", "message": "Ожидается multipart/form-data."})
            return

        # Извлечение boundary (улучшено)
        try:
            boundary_match = re.search(r'boundary=([^;,]+)', content_type_header)
            if not boundary_match:
                raise ValueError("Boundary не найден")
            boundary = boundary_match.group(1).encode('utf-8')
        except ValueError:
            self._send_json_response(400, {"status": "error", "message": "Boundary не найден."})
            return

        # Чтение тела
        try:
            content_length = int(self.headers['Content-Length'])
            if content_length > MAX_FILE_SIZE * 1.5:  # Уменьшен запас
                self._send_json_response(413, {"status": "error", "message": "Запрос слишком большой."})
                return
            raw_body = self.rfile.read(content_length)
        except (TypeError, ValueError):
            self._send_json_response(411, {"status": "error", "message": "Некорректный Content-Length."})
            return
        except Exception as e:
            logging.error(f"Ошибка чтения тела: {e}")
            self._send_json_response(500, {"status": "error", "message": "Ошибка чтения запроса."})
            return

        # Парсинг multipart (улучшено: поиск по Content-Disposition)
        parts = raw_body.split(b'--' + boundary + b'\r\n')
        file_data = None
        filename = None
        for part in parts:
            if b'Content-Disposition: form-data; name="file"; filename=' in part:  # Предполагаем поле 'file'
                try:
                    headers_end = part.find(b'\r\n\r\n')
                    if headers_end == -1:
                        continue
                    headers_str = part[:headers_end].decode('utf-8', errors='ignore')
                    filename_match = re.search(r'filename="([^"]+)"', headers_str)
                    if filename_match:
                        filename = filename_match.group(1)
                    file_data = part[headers_end + 4 : part.rfind(b'\r\n--')]  # До следующего boundary
                    break
                except Exception as e:
                    logging.error(f"Ошибка парсинга части: {e}")
                    continue

        if not file_data or not filename:
            self._send_json_response(400, {"status": "error", "message": "Файл не найден."})
            return

        # Проверки
        file_size = len(file_data)
        file_extension = os.path.splitext(filename)[1].lower()
        if file_extension not in ALLOWED_EXTENSIONS:
            self._send_json_response(400, {"status": "error", "message": f"Допустимы: {', '.join(ALLOWED_EXTENSIONS)}"})
            return
        if file_size > MAX_FILE_SIZE:
            self._send_json_response(400, {"status": "error", "message": f"Макс {MAX_FILE_SIZE / (1024*1024):.0f}MB"})
            return

        # Pillow: Валидация и обработка
        try:
            unique_filename, thumb_filename, original_size, thumb_size, file_type = self._process_image_with_pillow(file_data)
        except Exception as e:
            logging.error(f"Pillow ошибка: {e}")
            self._send_json_response(400, {"status": "error", "message": "Неверное изображение."})
            return

        # Сохранение в БД
        conn = get_connection()
        if not conn:
            # Cleanup при ошибке БД
            os.remove(os.path.join(UPLOAD_DIR, unique_filename))
            os.remove(os.path.join(THUMBNAIL_DIR, thumb_filename))
            self._send_json_response(500, {"status": "error", "message": "Ошибка БД."})
            return

        try:
            self._save_to_db(conn, unique_filename, thumb_filename, filename, original_size, thumb_size, file_type)
            logging.info(f"Изображение '{filename}' загружено: {unique_filename}, thumb: {thumb_filename}")
            self._send_success({
                "message": "Файл загружен.",
                "filename": unique_filename,
                "thumbnail": f"/thumbnails/{thumb_filename}",
                "url": f"/images/{unique_filename}"
            })
        except Exception as e:
            logging.error(f"Ошибка БД: {e}")
            # Cleanup
            os.remove(os.path.join(UPLOAD_DIR, unique_filename))
            os.remove(os.path.join(THUMBNAIL_DIR, thumb_filename))
            self._send_json_response(500, {"status": "error", "message": "Ошибка сохранения метаданных."})
        finally:
            conn.close()

    def _process_image_with_pillow(self, file_data):
        image = Image.open(io.BytesIO(file_data))
        if image.format not in ['JPEG', 'PNG', 'GIF']:  # MIME-подобная проверка
            raise ValueError("Неверный формат изображения")
        
        # Ресайз оригинала если нужно
        image = image.convert('RGB') if image.mode in ('RGBA', 'P') else image
        if max(image.size) > max(MAX_RESIZE):
            image.thumbnail(MAX_RESIZE, Image.Resampling.LANCZOS)
        
        # Сохранение оригинала (JPEG для оптимизации)
        unique_filename = f"{uuid.uuid4().hex}.jpg"
        target_path = os.path.join(UPLOAD_DIR, unique_filename)
        image.save(target_path, 'JPEG', quality=85, optimize=True)
        original_size = os.path.getsize(target_path)

        # Thumbnail
        thumb = image.copy()
        thumb.thumbnail(THUMB_SIZE, Image.Resampling.LANCZOS)
        thumb_filename = f"{uuid.uuid4().hex}_thumb.jpg"
        thumb_path = os.path.join(THUMBNAIL_DIR, thumb_filename)
        thumb.save(thumb_path, 'JPEG', quality=80, optimize=True)
        thumb_size = os.path.getsize(thumb_path)

        file_type = 'image/jpeg'  # После обработки
        return unique_filename, thumb_filename, original_size, thumb_size, file_type

    def _save_to_db(self, conn, unique_filename, thumb_filename, filename, original_size, thumb_size, file_type):
        with conn.cursor() as cursor:
            insert_query = """
            INSERT INTO images (filename, thumbnail_filename, original_name, size, thumbnail_size, file_type)
            VALUES (%s, %s, %s, %s, %s, %s)
            """
            cursor.execute(insert_query, (unique_filename, thumb_filename, filename, original_size, thumb_size, file_type))
            conn.commit()

    def _send_success(self, data):
        self._set_headers(200, 'application/json')
        response = {"status": "success", **data}
        self.wfile.write(json.dumps(response).encode('utf-8'))

    def _send_json_response(self, status_code, data):
        self._set_headers(status_code, 'application/json')
        self.wfile.write(json.dumps(data).encode('utf-8'))

    def _handle_post_not_found(self):
        self._set_headers(404, 'text/plain')
        self.wfile.write(b"404 Not Found")

    # ---------- DELETE: удаление ----------
    def do_DELETE(self):
        parsed_path = urlparse(self.path)
        match = re.match(r'/delete/(\d+)', parsed_path.path)
        if not match:
            self._send_json_response(404, {'error': 'Неверный путь'})
            return

        image_id = int(match.group(1))
        self._handle_delete(image_id)

    def _handle_delete(self, image_id):
        conn = get_connection()
        if not conn:
            self._send_json_response(500, {'error': 'Ошибка БД'})
            return

        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT filename, thumbnail_filename FROM images WHERE id = %s", (image_id,))
                result = cursor.fetchone()
                if result:
                    filename, thumb_filename = result
                    file_path = os.path.join(UPLOAD_DIR, filename)
                    thumb_path = os.path.join(THUMBNAIL_DIR, thumb_filename) if thumb_filename else None
                    cursor.execute("DELETE FROM images WHERE id = %s", (image_id,))
                    conn.commit()

                    if os.path.exists(file_path):
                        os.remove(file_path)
                    if thumb_path and os.path.exists(thumb_path):
                        os.remove(thumb_path)

                    logging.info(f"Изображение {filename} удалено")
                    self._send_success({'status': 'success'})
                else:
                    self._send_json_response(404, {'error': 'Не найдено'})
        except Exception as e:
            logging.error(f"Ошибка удаления: {e}")
            self._send_json_response(500, {'error': str(e)})
        finally:
            conn.close()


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
    logging.info("Инициализация приложения...")

    if init_database():
        logging.info("База данных инициализирована и готова")
        return True
    else:
        logging.error("Ошибка инициализации базы данных: таблица не создана")
        return False

if __name__ == '__main__':
    if initialize_app():
        run_server()
    else:
        logging.error("Не удалось инициализировать приложение. Сервер не запущен.")