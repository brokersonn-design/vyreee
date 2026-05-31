#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Telegram-бот + сканер seed-фраз (многопоточный)
Отправляет найденные кошельки в виде .txt файлов с полной информацией.
Управление через бота: запуск, остановка, статус, загрузка файлов.
"""

import os
import sys
import time
import json
import logging
import asyncio
import threading
import hashlib
import concurrent.futures
from datetime import datetime
from typing import Optional, List, Tuple, Dict, Any
from queue import Queue, Empty

# Автоустановка зависимостей
def install_dependencies():
    deps = [
        'python-telegram-bot>=20.0', 'web3', 'mnemonic', 'bip32utils',
        'ecdsa', 'base58', 'requests'
    ]
    for dep in deps:
        try:
            if dep.startswith('python-telegram-bot'):
                __import__('telegram')
            else:
                __import__(dep.replace('-', '_'))
        except ImportError:
            print(f"📦 Устанавливаю {dep}...")
            os.system(f"{sys.executable} -m pip install {dep}")

install_dependencies()

from telegram import Update, BotCommand, Document
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters,
    ContextTypes, CallbackContext
)
from web3 import Web3
from mnemonic import Mnemonic
from bip32utils import BIP32Key
import ecdsa
import base58
import requests

# ================== КОНФИГУРАЦИЯ ==================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "YOUR_BOT_TOKEN_HERE")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0"))  # твой chat_id

# Настройки сканера (можно менять через бота)
DEFAULT_MAX_WORKERS = 15
DEFAULT_CHECK_BITCOIN = True
DEFAULT_CHECK_ETHEREUM = True

# Файлы
SEED_FILE = "seed_phrases.txt"
LOG_FILE = "scanner.log"
FOUND_FILE = "found_wallets.txt"

# Глобальное состояние
scanner_process = None
scanner_queue = None
scanner_running = False
current_config = {
    "max_workers": DEFAULT_MAX_WORKERS,
    "check_btc": DEFAULT_CHECK_BITCOIN,
    "check_eth": DEFAULT_CHECK_ETHEREUM,
}

# ================== ЛОГГИРОВАНИЕ ==================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# ================== КЛАСС СКАНЕРА (работает в отдельном потоке) ==================
class SeedScannerProcess:
    """Сканер, который выполняется в дочернем потоке и отправляет находки через очередь"""
    
    def __init__(self, config: dict, queue: Queue, seed_file: str):
        self.config = config
        self.queue = queue
        self.seed_file = seed_file
        self.mnemo = Mnemonic("english")
        self.checked = 0
        self.found = 0
        self.w3 = None
        
    def log(self, msg: str, level="info"):
        logger.log(getattr(logging, level.upper()), f"[Scanner] {msg}")
        
    def send_found(self, data: dict):
        """Отправка находки в очередь (структурированные данные)"""
        self.queue.put(data)
        
    # ---------- Ethereum ----------
    def init_ethereum(self):
        if not self.config.get("check_eth", True):
            return None
        providers = [
            "https://eth-mainnet.public.blastapi.io",
            "https://rpc.ankr.com/eth",
            "https://cloudflare-eth.com",
            "https://ethereum.publicnode.com",
        ]
        for url in providers:
            try:
                w3 = Web3(Web3.HTTPProvider(url, request_kwargs={'timeout': 20}))
                if w3.is_connected():
                    self.log(f"Подключён к Ethereum: {url}")
                    return w3
            except:
                continue
        self.log("Не удалось подключиться к Ethereum", "warning")
        return None
    
    def derive_eth_address(self, seed_phrase: str, path: str):
        try:
            seed = self.mnemo.to_seed(seed_phrase)
            root = BIP32Key.fromEntropy(seed)
            components = path.split('/')[1:]
            cur = root
            for comp in components:
                if comp.endswith("'"):
                    idx = int(comp[:-1]) + 0x80000000
                else:
                    idx = int(comp)
                cur = cur.ChildKey(idx)
            priv = cur.PrivateKey()
            sk = ecdsa.SigningKey.from_string(priv, curve=ecdsa.SECP256k1)
            vk = sk.get_verifying_key()
            pub = b'\x04' + vk.to_string()
            keccak = hashlib.sha3_256(pub).digest()
            addr = '0x' + keccak[-20:].hex()
            return addr, priv.hex()
        except Exception as e:
            return None, None
    
    def check_eth_balance(self, w3, address: str) -> float:
        try:
            bal_wei = w3.eth.get_balance(Web3.to_checksum_address(address))
            return w3.from_wei(bal_wei, 'ether')
        except:
            return 0.0
    
    def check_erc20(self, w3, address: str) -> List[Tuple[str, float]]:
        tokens = {
            'USDT': ('0xdAC17F958D2ee523a2206206994597C13D831ec7', 6),
            'USDC': ('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48', 6),
            'DAI': ('0x6B175474E89094C44Da98b954EedeAC495271d0F', 18),
            'WBTC': ('0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599', 8),
        }
        abi = '[{"constant":true,"inputs":[{"name":"_owner","type":"address"}],"name":"balanceOf","outputs":[{"name":"balance","type":"uint256"}],"type":"function"}]'
        found = []
        for name, (addr, dec) in tokens.items():
            try:
                contract = w3.eth.contract(address=Web3.to_checksum_address(addr), abi=abi)
                balance = contract.functions.balanceOf(Web3.to_checksum_address(address)).call()
                if balance > 0:
                    amount = balance / 10**dec
                    found.append((name, amount))
            except:
                pass
        return found
    
    # ---------- Bitcoin ----------
    def derive_btc_address(self, seed_phrase: str, addr_type: str) -> Optional[str]:
        try:
            seed = self.mnemo.to_seed(seed_phrase)
            root = BIP32Key.fromEntropy(seed)
            # BIP44 path: m/44'/0'/0'/0/0
            derived = (root
                      .ChildKey(44 + 0x80000000)
                      .ChildKey(0 + 0x80000000)
                      .ChildKey(0 + 0x80000000)
                      .ChildKey(0)
                      .ChildKey(0))
            pub = derived.PublicKey()
            sha256 = hashlib.sha256(pub).digest()
            ripemd160 = hashlib.new('ripemd160', sha256).digest()
            if addr_type == "p2pkh":  # Legacy
                net_byte = b'\x00' + ripemd160
                checksum = hashlib.sha256(hashlib.sha256(net_byte).digest()).digest()[:4]
                return base58.b58encode(net_byte + checksum).decode()
            elif addr_type == "p2sh":  # SegWit (P2SH-P2WPKH)
                net_byte = b'\x05' + ripemd160
                checksum = hashlib.sha256(hashlib.sha256(net_byte).digest()).digest()[:4]
                return base58.b58encode(net_byte + checksum).decode()
            else:
                return None
        except:
            return None
    
    def check_btc_balance(self, address: str) -> float:
        try:
            url = f"https://blockchain.info/q/addressbalance/{address}"
            resp = requests.get(url, timeout=15)
            if resp.status_code == 200:
                return int(resp.text) / 1e8
        except:
            pass
        return 0.0
    
    # ---------- Валидация seed ----------
    def validate_seed(self, phrase: str) -> bool:
        words = phrase.strip().split()
        if len(words) not in [12, 15, 18, 21, 24]:
            return False
        try:
            return self.mnemo.check(phrase)
        except:
            return False
    
    # ---------- Обработка одной фразы ----------
    def process_one(self, seed: str, w3):
        if not self.validate_seed(seed):
            return
        # Ethereum
        if self.config.get("check_eth", True) and w3:
            paths = ["m/44'/60'/0'/0/0", "m/44'/60'/0'/0/1"]
            for path in paths:
                addr, priv = self.derive_eth_address(seed, path)
                if addr:
                    bal = self.check_eth_balance(w3, addr)
                    if bal > 0:
                        tokens = self.check_erc20(w3, addr)
                        self.send_found({
                            "type": "ETH",
                            "seed": seed,
                            "address": addr,
                            "private_key": priv,
                            "balance": bal,
                            "tokens": tokens,
                            "path": path
                        })
                        self.found += 1
        # Bitcoin
        if self.config.get("check_btc", True):
            for typ in ["p2pkh", "p2sh"]:
                addr = self.derive_btc_address(seed, typ)
                if addr:
                    bal = self.check_btc_balance(addr)
                    if bal > 0:
                        self.send_found({
                            "type": "BTC",
                            "seed": seed,
                            "address": addr,
                            "address_type": typ,
                            "balance": bal,
                        })
                        self.found += 1
        self.checked += 1
    
    # ---------- Основной цикл сканирования ----------
    def run(self):
        self.log("Сканер запущен")
        if not os.path.exists(self.seed_file):
            self.send_found({"error": "Файл seed_phrases.txt не найден. Загрузите его через бота."})
            return
        
        with open(self.seed_file, 'r', encoding='utf-8') as f:
            seeds = [line.strip() for line in f if line.strip() and not line.startswith('#')]
        if not seeds:
            self.send_found({"error": "Файл с seed-фразами пуст."})
            return
        
        w3 = self.init_ethereum() if self.config.get("check_eth", True) else None
        total = len(seeds)
        self.send_found({"status": f"🚀 Начинаю сканирование {total} фраз\n⚙️ Потоков: {self.config['max_workers']}"})
        
        start_time = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.config['max_workers']) as executor:
            futures = [executor.submit(self.process_one, seed, w3) for seed in seeds]
            for _ in concurrent.futures.as_completed(futures):
                pass
        
        elapsed = time.time() - start_time
        report = (f"✅ Сканирование завершено!\n"
                  f"⏱ Время: {elapsed:.1f} сек\n"
                  f"🔍 Проверено: {self.checked}\n"
                  f"💰 Найдено кошельков: {self.found}")
        self.send_found({"status": report})
        self.log(report)
        self.send_found({"status": "🏁 Процесс сканирования остановлен."})

# ================== ФУНКЦИИ БОТА ==================
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        await update.message.reply_text("⛔ Доступ запрещён.")
        return
    await update.message.reply_text(
        "🤖 *Бот-сканер seed фраз*\n"
        "Доступные команды:\n"
        "/status – статус сканера\n"
        "/start_scan – запустить сканирование\n"
        "/stop_scan – остановить (если активно)\n"
        "/set_workers <N> – установить число потоков\n"
        "/upload – загрузить файл seed_phrases.txt (отправьте файл после этой команды)\n"
        "/get_found – получить файл с найденными кошельками\n"
        "/get_log – получить лог сканера\n"
        "/help – это сообщение",
        parse_mode="Markdown"
    )

async def status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    global scanner_running
    state = "🟢 Активен" if scanner_running else "🔴 Остановлен"
    msg = f"📊 *Статус сканера*: {state}\n"
    msg += f"🧵 Потоков: {current_config['max_workers']}\n"
    msg += f"₿ Проверка BTC: {'вкл' if current_config['check_btc'] else 'выкл'}\n"
    msg += f"⟠ Проверка ETH: {'вкл' if current_config['check_eth'] else 'выкл'}\n"
    if os.path.exists(SEED_FILE):
        with open(SEED_FILE, 'r') as f:
            lines = sum(1 for _ in f if _.strip() and not _.startswith('#'))
        msg += f"📄 Фраз в файле: {lines}"
    else:
        msg += "📄 Файл с фразами не загружен"
    await update.message.reply_text(msg, parse_mode="Markdown")

async def start_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    global scanner_process, scanner_running, scanner_queue
    if scanner_running:
        await update.message.reply_text("⚠️ Сканер уже запущен. Сначала остановите /stop_scan")
        return
    if not os.path.exists(SEED_FILE):
        await update.message.reply_text("❌ Нет файла seed_phrases.txt. Загрузите через /upload")
        return
    scanner_queue = Queue()
    scanner_process = threading.Thread(
        target=run_scanner_in_thread,
        args=(current_config.copy(), scanner_queue),
        daemon=True
    )
    scanner_process.start()
    scanner_running = True
    await update.message.reply_text("✅ Сканирование запущено. Результаты будут приходить сюда.")

async def stop_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    global scanner_running
    if not scanner_running:
        await update.message.reply_text("Сканер не запущен.")
        return
    scanner_running = False
    await update.message.reply_text("🛑 Сканер будет остановлен после текущей итерации.")

async def set_workers(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    try:
        val = int(ctx.args[0])
        if val < 1 or val > 100:
            raise ValueError
        current_config['max_workers'] = val
        await update.message.reply_text(f"🧵 Количество потоков установлено: {val}")
    except:
        await update.message.reply_text("Использование: /set_workers <число от 1 до 100>")

async def upload_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    await update.message.reply_text("Отправьте файл seed_phrases.txt (каждая фраза на новой строке)")

async def handle_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    doc = update.message.document
    if not doc.file_name.endswith('.txt'):
        await update.message.reply_text("Пожалуйста, отправьте .txt файл.")
        return
    file = await doc.get_file()
    await file.download_to_drive(SEED_FILE)
    await update.message.reply_text(f"✅ Файл {doc.file_name} сохранён как seed_phrases.txt")

async def get_found(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    if os.path.exists(FOUND_FILE):
        with open(FOUND_FILE, 'rb') as f:
            await update.message.reply_document(document=f, filename="found_wallets.txt")
    else:
        await update.message.reply_text("Файл с находками ещё не создан.")

async def get_log(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, 'rb') as f:
            await update.message.reply_document(document=f, filename="scanner.log")
    else:
        await update.message.reply_text("Лог-файл отсутствует.")

# ================== ЗАПУСК СКАНЕРА В ПОТОКЕ ==================

def run_scanner_in_thread(config: dict, queue: Queue):
    """Функция, запускаемая в отдельном потоке. Читает сообщения из очереди и отправляет боту."""
    class BridgeScanner(SeedScannerProcess):
        def send_found(self, data):
            queue.put(data)
    
    scanner = BridgeScanner(config, queue, SEED_FILE)
    scanner.run()
    queue.put(None)  # маркер завершения

async def forward_from_queue(app: Application, queue: Queue):
    """Задача, которая читает очередь и отправляет сообщения/файлы в Telegram"""
    while True:
        try:
            data = queue.get(timeout=1)
            if data is None:
                global scanner_running
                scanner_running = False
                await app.bot.send_message(chat_id=ADMIN_CHAT_ID, text="🔚 Сканер завершил работу.")
                continue
            
            # Обработка статусных сообщений
            if "status" in data:
                await app.bot.send_message(chat_id=ADMIN_CHAT_ID, text=data["status"])
                continue
            if "error" in data:
                await app.bot.send_message(chat_id=ADMIN_CHAT_ID, text=f"❌ {data['error']}")
                continue
            
            # Это находка кошелька
            # Сохраняем в общий файл
            with open(FOUND_FILE, 'a', encoding='utf-8') as f:
                f.write(f"{datetime.now().isoformat()}\n")
                f.write(f"Seed: {data['seed']}\n")
                if data['type'] == 'ETH':
                    f.write(f"Тип: ETH\n")
                    f.write(f"Адрес: {data['address']}\n")
                    f.write(f"Приватный ключ: {data['private_key']}\n")
                    f.write(f"Баланс ETH: {data['balance']:.6f}\n")
                    if data.get('tokens'):
                        tokens_str = ', '.join([f"{t[0]}: {t[1]:.6f}" for t in data['tokens']])
                        f.write(f"Токены: {tokens_str}\n")
                    f.write(f"Путь деривации: {data['path']}\n")
                else:  # BTC
                    f.write(f"Тип: BTC\n")
                    f.write(f"Адрес: {data['address']}\n")
                    f.write(f"Тип адреса: {data['address_type']}\n")
                    f.write(f"Баланс BTC: {data['balance']:.8f}\n")
                f.write("-"*60 + "\n")
            
            # Формируем текстовый файл для отправки
            content = f"=== НАЙДЕН КОШЕЛЕК ===\n"
            content += f"Дата: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            content += f"Seed фраза: {data['seed']}\n\n"
            if data['type'] == 'ETH':
                content += f"Сеть: Ethereum\n"
                content += f"Адрес: {data['address']}\n"
                content += f"Приватный ключ: {data['private_key']}\n"
                content += f"Баланс ETH: {data['balance']:.6f}\n"
                if data.get('tokens'):
                    content += "Токены:\n"
                    for name, val in data['tokens']:
                        content += f"  {name}: {val:.6f}\n"
                content += f"Путь деривации: {data['path']}\n"
            else:
                content += f"Сеть: Bitcoin\n"
                content += f"Адрес: {data['address']}\n"
                content += f"Тип адреса: {data['address_type']}\n"
                content += f"Баланс BTC: {data['balance']:.8f}\n"
            
            filename = f"found_{data['type']}_{int(time.time())}.txt"
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(content)
            
            # Отправляем файл и уведомление с суммой находки
            if data['type'] == 'ETH':
                amount_str = f"{data['balance']:.6f} ETH"
                if data.get('tokens'):
                    amount_str += " + " + ", ".join([f"{val:.6f} {name}" for name, val in data['tokens']])
            else:
                amount_str = f"{data['balance']:.8f} BTC"
            
            caption = f"🎉 *Найдена новая находка!*\n💰 Сумма: {amount_str}"
            with open(filename, 'rb') as fdoc:
                await app.bot.send_document(
                    chat_id=ADMIN_CHAT_ID,
                    document=fdoc,
                    filename=filename,
                    caption=caption,
                    parse_mode="Markdown"
                )
            # Удаляем временный файл
            os.remove(filename)
            
        except Empty:
            await asyncio.sleep(1)
        except Exception as e:
            logger.error(f"Ошибка отправки из очереди: {e}")
            await asyncio.sleep(1)

# ================== MAIN ==================
async def main():
    # Проверка конфигурации
    if TELEGRAM_TOKEN == "YOUR_BOT_TOKEN_HERE" or ADMIN_CHAT_ID == 0:
        print("❌ Ошибка: установите переменные окружения TELEGRAM_TOKEN и ADMIN_CHAT_ID")
        sys.exit(1)
    
    # Создаём приложение
    application = Application.builder().token(TELEGRAM_TOKEN).build()
    
    # Регистрируем команды
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", start))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("start_scan", start_scan))
    application.add_handler(CommandHandler("stop_scan", stop_scan))
    application.add_handler(CommandHandler("set_workers", set_workers))
    application.add_handler(CommandHandler("upload", upload_file))
    application.add_handler(CommandHandler("get_found", get_found))
    application.add_handler(CommandHandler("get_log", get_log))
    application.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    
    # Запускаем очередь для пересылки находок
    queue = Queue()
    asyncio.create_task(forward_from_queue(application, queue))
    
    # Установка команд меню
    commands = [
        BotCommand("start", "Показать меню"),
        BotCommand("status", "Статус сканера"),
        BotCommand("start_scan", "Запустить сканирование"),
        BotCommand("stop_scan", "Остановить сканирование"),
        BotCommand("set_workers", "Установить число потоков"),
        BotCommand("upload", "Загрузить файл с seed-фразами"),
        BotCommand("get_found", "Скачать найденные кошельки"),
        BotCommand("get_log", "Скачать лог"),
    ]
    await application.bot.set_my_commands(commands)
    
    # Запуск бота
    print("🤖 Бот запущен...")
    await application.initialize()
    await application.start()
    await application.updater.start_polling()
    
    # Бесконечное ожидание
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        await application.updater.stop()
        await application.stop()
        print("Бот остановлен.")

if __name__ == "__main__":
    asyncio.run(main())