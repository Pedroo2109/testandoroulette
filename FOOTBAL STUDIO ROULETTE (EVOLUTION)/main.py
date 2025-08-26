import os
import asyncio
import logging
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from webdriver_manager.chrome import ChromeDriverManager
from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from concurrent.futures import ThreadPoolExecutor
import traceback
import random
import datetime

# Load environment variables from .env file
load_dotenv()

# Retrieve environment variables
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHANNEL_ID = os.getenv('TELEGRAM_CHANNEL_ID')
WIN_STICKER_ID = os.getenv('WIN_STICKER_ID')
LOSS_STICKER_ID = os.getenv('LOSS_STICKER_ID')
CLOSE_STICKER_ID = os.getenv('CLOSE_STICKER_ID')
OPEN_STICKER_ID = os.getenv('OPEN_STICKER_ID')
LOGIN_USERNAME = os.getenv('LOGIN_USERNAME')
LOGIN_PASSWORD = os.getenv('LOGIN_PASSWORD')

if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHANNEL_ID or not LOGIN_USERNAME or not LOGIN_PASSWORD:
    raise ValueError("TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL_ID, LOGIN_USERNAME, and LOGIN_PASSWORD must be set in the .env file.")

bot = Bot(token=TELEGRAM_BOT_TOKEN)

# === NOVOS MAPEAMENTOS (apenas colunas e dúzias) ===
BET_TYPES = {
    'C1': 'COLUNA 1',
    'C2': 'COLUNA 2',
    'C3': 'COLUNA 3',
    'D1': 'DUZIA 1',
    'D2': 'DUZIA 2',
    'D3': 'DUZIA 3',
    'Z': 'ZERO'
}

BET_MESSAGES = {
    'C1': "🚨 ENTRADA NA {color}",
    'C2': "🚨 ENTRADA NA {color}",
    'C3': "🚨 ENTRADA NA {color}",
    'D1': "🚨 ENTRADA NA {color}",
    'D2': "🚨 ENTRADA NA {color}",
    'D3': "🚨 ENTRADA NA {color}",
}

GALE_MESSAGE = "📉 GALE {attempt}"
PREPARE_MESSAGE = "👀 POSSIVEL ENTRADA"
MAX_GALES = 1
NEWEST_AT_LEFT = True


def get_bet_message(bet_type):
    color = BET_TYPES.get(bet_type, '❔')
    message_template = BET_MESSAGES.get(bet_type, "Bet type not recognized.")
    return message_template.format(color=color)


def get_gale_message(gale_count, bet_type):
    color = BET_TYPES.get(bet_type, '❔')
    return GALE_MESSAGE.format(attempt=gale_count, color=color)


# Conversão para Colunas
def convert_results_to_columns(results):
    converted = []
    for r in results:
        try:
            num = int(r)
            if num == 0:
                converted.append('Z')
            elif num % 3 == 1:
                converted.append('C1')
            elif num % 3 == 2:
                converted.append('C2')
            elif num % 3 == 0:
                converted.append('C3')
        except Exception:
            converted.append('?')
    return converted


# Conversão para Dúzias
def convert_results_to_dozens(results):
    converted = []
    for r in results:
        try:
            num = int(r)
            if num == 0:
                converted.append('Z')
            elif 1 <= num <= 12:
                converted.append('D1')
            elif 13 <= num <= 24:
                converted.append('D2')
            elif 25 <= num <= 36:
                converted.append('D3')
        except Exception:
            converted.append('?')
    return converted


class Scoreboard:
    def __init__(self):
        self.wins = 0
        self.losses = 0
        self.consecutive_wins = 0
        self.total_attempts = 0

    def record_win(self):
        self.wins += 1
        self.consecutive_wins += 1
        self.total_attempts += 1

    def record_loss(self):
        self.losses += 1
        self.total_attempts += 1
        self.consecutive_wins = 0

    def calculate_assertivity_rate(self):
        if self.total_attempts == 0:
            return 0.0
        return round((self.wins / self.total_attempts) * 100, 2)

    def generate_scoreboard_message(self):
        return (
            f"🟢 VITÓRIAS: {self.wins}\n"
            f"🔴 DERROTAS: {self.losses}\n"
            f"🚀 CONSECUTIVAS: {self.consecutive_wins}\n"
            f"🎯 ASSERTIVIDADE: {self.calculate_assertivity_rate()}%"
        )


scoreboard = Scoreboard()


async def send_telegram_message(message=None, is_win=False, is_loss=False, buttons=None):
    try:
        if is_win and WIN_STICKER_ID:
            await bot.send_sticker(chat_id=TELEGRAM_CHANNEL_ID, sticker=WIN_STICKER_ID)
        elif is_loss and LOSS_STICKER_ID:
            await bot.send_sticker(chat_id=TELEGRAM_CHANNEL_ID, sticker=LOSS_STICKER_ID)
        elif message:
            if buttons:
                reply_markup = InlineKeyboardMarkup([[InlineKeyboardButton(text, url=url) for text, url in buttons]])
                sent_message = await bot.send_message(chat_id=TELEGRAM_CHANNEL_ID, text=message, reply_markup=reply_markup)
            else:
                sent_message = await bot.send_message(chat_id=TELEGRAM_CHANNEL_ID, text=message)
            return sent_message.message_id
    except TelegramError as e:
        print(f"❌ Failed to send message: {e}")


class BettingStrategy:
    def __init__(self, strategies, max_gales=MAX_GALES):
        self.strategies = strategies
        self.max_gales = max_gales
        self.is_entry_allowed = True
        self.is_green = False
        self.is_gale_active = False
        self.is_red = False
        self.current_strategy = None
        self.current_bet = None
        self.gale_count = 0
        self.prepare_message_sent = False
        self.prepare_message_id = None
        self.gale_message_ids = []
        self.wait_after_gale = False
        self.stop_requested = False
        self.awaiting_next_result_to_clear = False

    async def execute_strategy(self, results_list):
        if self.stop_requested:
            return

        if self.wait_after_gale:
            self.wait_after_gale = False
            return

        if self.awaiting_next_result_to_clear and self.prepare_message_sent:
            try:
                await bot.delete_message(chat_id=TELEGRAM_CHANNEL_ID, message_id=self.prepare_message_id)
            except TelegramError:
                pass
            self.prepare_message_sent = False
            self.prepare_message_id = None
            self.awaiting_next_result_to_clear = False

        if self.is_entry_allowed:
            for strategy in self.strategies:
                pattern = strategy['pattern']
                bet = strategy['bet']

                if results_list[-len(pattern):] == pattern:
                    if self.prepare_message_sent:
                        try:
                            await bot.delete_message(chat_id=TELEGRAM_CHANNEL_ID, message_id=self.prepare_message_id)
                        except TelegramError:
                            pass
                        self.prepare_message_sent = False
                        self.prepare_message_id = None
                        self.awaiting_next_result_to_clear = False

                    pattern_str = " ➡️ PADRÃO: " + " ".join(pattern)

                    if isinstance(bet, list):
                        bet_names = [BET_TYPES.get(b, b) for b in bet]
                        bet_message = "🚨 ENTRADA NA " + " e ".join(bet_names) + pattern_str
                        await send_telegram_message(bet_message)
                    else:
                        bet_message = get_bet_message(bet) + pattern_str
                        await send_telegram_message(bet_message)

                    self.is_entry_allowed = False
                    self.is_green = True
                    self.is_gale_active = True
                    self.current_strategy = strategy
                    self.current_bet = bet
                    break

                elif results_list[-(len(pattern) - 1):] == pattern[:len(pattern) - 1] and not self.prepare_message_sent:
                    self.prepare_message_id = await send_telegram_message(PREPARE_MESSAGE)
                    self.prepare_message_sent = True
                    self.awaiting_next_result_to_clear = True
                    return
            return

        if not self.current_strategy:
            return

        if (
            (isinstance(self.current_bet, list) and results_list[-1] in self.current_bet)
            or (isinstance(self.current_bet, str) and results_list[-1] == self.current_bet)
        ) and self.is_green:
            scoreboard.record_win()
            await send_telegram_message(is_win=True)
            await send_telegram_message(scoreboard.generate_scoreboard_message())
            await self.delete_gale_messages()
            await self.reset_state(wait_after_gale=True)
            return

        if results_list[-1] == 'Z' and self.is_green:
            scoreboard.record_win()
            await send_telegram_message(is_win=True)
            await send_telegram_message(scoreboard.generate_scoreboard_message())
            await self.delete_gale_messages()
            await self.reset_state(wait_after_gale=True)
            return

        if (
            (isinstance(self.current_bet, list) and results_list[-1] not in self.current_bet)
            or (isinstance(self.current_bet, str) and results_list[-1] != self.current_bet)
        ) and self.is_green and self.is_gale_active:
            self.gale_count += 1
            if isinstance(self.current_bet, list):
                bet_names = [BET_TYPES.get(b, b) for b in self.current_bet]
                bet_message = f"📉 GALE {self.gale_count} -> " + " e ".join(bet_names)
                gale_message_id = await send_telegram_message(bet_message)
                if gale_message_id:
                    self.gale_message_ids.append(gale_message_id)
            else:
                gale_message_id = await send_telegram_message(get_gale_message(self.gale_count, self.current_bet))
                if gale_message_id:
                    self.gale_message_ids.append(gale_message_id)

            if self.gale_count >= self.max_gales:
                self.is_gale_active = False
                self.is_red = True
            return

        if self.is_red:
            scoreboard.record_loss()
            await send_telegram_message(is_loss=True)
            await send_telegram_message(scoreboard.generate_scoreboard_message())
            await self.delete_gale_messages()
            await self.reset_state(wait_after_gale=True)
            return

    async def delete_gale_messages(self):
        for message_id in self.gale_message_ids:
            try:
                await bot.delete_message(chat_id=TELEGRAM_CHANNEL_ID, message_id=message_id)
            except TelegramError:
                pass
        self.gale_message_ids.clear()

    async def reset_state(self, wait_after_gale=False):
        self.is_entry_allowed = True
        self.is_green = False
        self.is_gale_active = False
        self.is_red = False
        self.current_strategy = None
        self.current_bet = None
        self.gale_count = 0
        self.prepare_message_sent = False
        self.prepare_message_id = None
        self.awaiting_next_result_to_clear = False
        self.gale_message_ids.clear()
        self.wait_after_gale = wait_after_gale

    async def request_stop(self):
        self.stop_requested = True


def sync_fetch_results(driver, main_window):
    try:
        driver.switch_to.window(main_window)

        iframe_paths = [
            '/html/body/div[2]/div[1]/div[3]/div/div/div/div[2]/div[2]/div/iframe',
            '/html/body/iframe',
            '/html/body/div[5]/div[2]/iframe'
        ]

        for path in iframe_paths:
            try:
                iframe = WebDriverWait(driver, 35).until(EC.presence_of_element_located((By.XPATH, path)))
                driver.switch_to.frame(iframe)
                body_element = WebDriverWait(driver, 35).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
                webdriver.ActionChains(driver).move_to_element_with_offset(
                    body_element, random.randint(1, 10), random.randint(1, 10)
                ).click().perform()
            except TimeoutException:
                continue

        target_xpath = '//*[@id="root"]/div/div/div[2]/div[6]/div/div[2]/div/div/div[1]/div/div'
        result_element = WebDriverWait(driver, 35).until(EC.presence_of_element_located((By.XPATH, target_xpath)))

        results_text = result_element.text
        results = results_text.split()[:15]
        return {"results": results}

    except NoSuchElementException as e:
        return {"error": f"❌ Element not found: {e}\n{traceback.format_exc()}"}
    except TimeoutException as e:
        return {"error": f"❌ Timeout: {e}\n{traceback.format_exc()}"}
    except Exception as e:
        return {"error": f"❌ General error: {e}\n{traceback.format_exc()}"}
    finally:
        driver.switch_to.default_content()


async def async_fetch_results(executor, driver, main_window):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(executor, sync_fetch_results, driver, main_window)


def start_driver():
    chrome_options = Options()
    chrome_options.add_argument('--headless')
    chrome_options.add_argument('--disable-gpu')
    chrome_options.add_argument('--no-sandbox')
    chrome_options.add_argument('--disable-dev-shm-usage')
    chrome_options.add_argument('--mute-audio')

    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    driver.implicitly_wait(20)
    driver.get('https://www.bettilt642.com/pt/game/football-studio-roulette/real')

    try:
        login_modal = WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.CLASS_NAME, 'modal-content')))
        username_field = login_modal.find_element(By.XPATH, '//input[@type="text" or @name="username"]')
        password_field = login_modal.find_element(By.XPATH, '//input[@type="password" or @name="password"]')
        username_field.send_keys(LOGIN_USERNAME)
        password_field.send_keys(LOGIN_PASSWORD)
        login_button = login_modal.find_element(By.XPATH, '//button[contains(@class, "styles__Button") and @type="submit"]')
        login_button.click()
        WebDriverWait(driver, 20).until(EC.invisibility_of_element((By.CLASS_NAME, 'modal-dialog')))
        print("✅ Login feito com sucesso")
    except TimeoutException:
        print("✅ Já estava logado")

    return driver, driver.window_handles[0]


async def restart_driver_instance(driver):
    try:
        driver.quit()
    except:
        pass

    print("♻ Reiniciando Chrome do zero...")
    await send_telegram_message("♻ Reiniciando o navegador por inatividade...")
    await asyncio.sleep(3)
    return start_driver()


async def run_bot_loop(executor, driver, main_window, betting_strategy_columns, betting_strategy_dozens, initial_results_required, prev_results):
    last_result_time = datetime.datetime.now()
    max_inactivity = 90
    loop_counter = 0

    while True:
        loop_counter += 1
        try:
            result = await async_fetch_results(executor, driver, main_window)
        except Exception as e:
            print(f"[{datetime.datetime.now()}] ❌ Erro no executor: {e}")
            # Reinicia o driver em caso de erro grave
            driver, main_window = await restart_driver_instance(driver)
            await asyncio.sleep(5)
            continue

        if "error" in result:
            print(f"[{datetime.datetime.now()}] ⚠ Erro ao buscar resultado: {result['error']}")
            # Reinicia o driver em caso de erro no fetch
            driver, main_window = await restart_driver_instance(driver)
            await asyncio.sleep(5)
            continue

        raw_results = result.get("results", [])
        if not raw_results:
            print(f"[{datetime.datetime.now()}] ⚠ Nenhum resultado encontrado. Reiniciando driver...")
            driver, main_window = await restart_driver_instance(driver)
            await asyncio.sleep(5)
            continue

        results_list = raw_results[::-1] if NEWEST_AT_LEFT else raw_results
        converted_columns = convert_results_to_columns(results_list)
        converted_dozens = convert_results_to_dozens(results_list)

        if converted_columns != prev_results:
            prev_results = converted_columns.copy()
            last_result_time = datetime.datetime.now()
            print(f"[{last_result_time}] Novo resultado detectado!")
            print("COLUNAS:", converted_columns)
            print("DUZIAS:", converted_dozens)

            if len(prev_results) >= initial_results_required:
                betting_strategy_columns.can_check_patterns = True
                betting_strategy_dozens.can_check_patterns = True

            if betting_strategy_columns.can_check_patterns:
                await betting_strategy_columns.execute_strategy(converted_columns)
            if betting_strategy_dozens.can_check_patterns:
                await betting_strategy_dozens.execute_strategy(converted_dozens)
        else:
            print(f"[{datetime.datetime.now()}] Nenhuma mudança detectada (loop {loop_counter}). Último resultado às {last_result_time}")

        if (datetime.datetime.now() - last_result_time).total_seconds() > max_inactivity:
            print(f"[{datetime.datetime.now()}] ⚠ Inatividade detectada. Reiniciando driver...")
            driver, main_window = await restart_driver_instance(driver)
            last_result_time = datetime.datetime.now()

        await asyncio.sleep(5)


async def main():
    executor = ThreadPoolExecutor(max_workers=1)
    driver, main_window = start_driver()

    strategies_columns = [
        {'pattern': ['C1', 'C1', 'C1', 'C1', 'C1'], 'bet': ['C2', 'C3']},
        {'pattern': ['C2', 'C2', 'C2', 'C2', 'C2'], 'bet': ['C1', 'C3']},
        {'pattern': ['C3', 'C3', 'C3', 'C3', 'C3'], 'bet': ['C1', 'C2']},
        {'pattern': ['C1', 'C2', 'C1', 'C2', 'C1', 'C2', 'C1'], 'bet': ['C3']},
        {'pattern': ['C2', 'C3', 'C2', 'C3', 'C2', 'C3', 'C2'], 'bet': ['C1']},
        {'pattern': ['C3', 'C1', 'C3', 'C1', 'C3', 'C1', 'C3'], 'bet': ['C2']},
    ]

    strategies_dozens = [
        {'pattern': ['D1', 'D1', 'D1', 'D1', 'D1', 'D1', 'D1'], 'bet': ['D2', 'D3']},
        {'pattern': ['D2', 'D2', 'D2', 'D2', 'D2', 'D2', 'D2'], 'bet': ['D1', 'D3']},
        {'pattern': ['D3', 'D3', 'D3', 'D3', 'D3', 'D3', 'D3'], 'bet': ['D1', 'D2']},
    ]

    betting_strategy_columns = BettingStrategy(strategies_columns)
    betting_strategy_dozens = BettingStrategy(strategies_dozens)

    betting_strategy_columns.can_check_patterns = False
    betting_strategy_dozens.can_check_patterns = False

    prev_results = []
    initial_results_required = 5

    try:
        await run_bot_loop(
            executor,
            driver,
            main_window,
            betting_strategy_columns,
            betting_strategy_dozens,
            initial_results_required,
            prev_results
        )
    except Exception as e:
        print(f"[{datetime.datetime.now()}] ❌ Erro fatal: {e}")
        traceback.print_exc()
    finally:
        driver.quit()


if __name__ == "__main__":
    while True:
        try:
            asyncio.run(main())
        except Exception as e:
            print(f"[{datetime.datetime.now()}] ⚠ Bot caiu com erro fatal: {e}")
            print("♻ Reiniciando tudo em 5 segundos...")
            import time; time.sleep(5)
            continue