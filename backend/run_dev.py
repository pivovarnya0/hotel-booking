"""Локальный запуск без Docker"""
import os
from app import create_app

if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")), threaded=True)
